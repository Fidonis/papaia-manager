"""Moving a stored credential of the ingester into the connection registry, once.

A source credential kept in `secrets.yaml` (`${env:QI_SECRET_X}`) can become an account of
papaia Connect owned by the ingester's service account (`${connect:<account>}`, see
`app.core.connect_registry`). The move is one action with four steps, in an order that never
leaves a job without a working credential:

1. add the account in the registry, with the stored value (decrypted in memory for that call);
2. rewrite every reference in `jobs.yaml` (jobs and named sources) and check the result, with
   the manager's rules and the ingester's own `validate`;
3. write the file and make the ingester load it; a refusal or a failure restores the file;
4. remove the stored value, only after the ingester took the new references.

A failure in step 2 or 3 removes the new account again, unless the file could not be restored
and still names it. A credential defined in `ai/rag/.env`
is not moved: the manager does not hold its value. One credential can move only when every
source that uses it uses it for the same field and is of a type the registry takes (WebDAV,
SMB, S3, SFTP); an S3 access key id is the account's user name, not a credential of its own,
and does not move alone.
"""
from __future__ import annotations

import contextlib
import copy
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import anyio

from app.config import Settings
from app.core import connect_registry
from app.core.ingest import jobspec
from app.core.ingest import secrets as secrets_store
from app.core.ingest.errors import (
    CatalogRejected,
    Conflict,
    IngestError,
    IngestTooOld,
    IngestUnavailable,
    InvalidJob,
    InvalidRequest,
)
from app.core.ingest.jobs_service import JobsService
from app.core.ingest.jobspec import Issue
from app.core.ingest.sources_service import referencing_jobs
from app.core.rag import connect_service_account, environment_credentials, rag_secrets
from app.core.vectordb import catalog_io
from app.i18n import gettext

log = logging.getLogger(__name__)

FEATURE_CONNECT_REGISTRY = "connect_registry"


@dataclass(frozen=True)
class Use:
    """One secret field of one source that names the credential."""

    where: str  # a job id, or "source:<name>"
    field: str
    source_type: str
    user: str
    host: str
    # The port the source connects to; None when the source does not tell.
    port: int | None = None


@dataclass(frozen=True)
class MovePlan:
    name: str
    uses: tuple[Use, ...]
    # Why the credential cannot move; empty when it can.
    problem: str

    @property
    def field(self) -> str:
        return self.uses[0].field if self.uses else ""

    @property
    def protocol(self) -> str:
        if not self.uses:
            return ""
        return connect_registry.protocol_of(self.uses[0].source_type) or ""

    @property
    def user(self) -> str:
        users = {use.user for use in self.uses if use.user}
        return users.pop() if len(users) == 1 else ""

    @property
    def servers(self) -> tuple[tuple[str, int | None], ...]:
        """Host and port of every use, each once. A source that names no server (S3 without an
        endpoint) counts as `("", None)`: the move rewrites it as well, so it is a server of
        its own and no target is chosen for the others alone."""
        return tuple(dict.fromkeys((u.host.lower(), u.port) for u in self.uses))

    @property
    def used_by(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(use.where for use in self.uses))


def _host(source: Mapping[str, Any]) -> str:
    host = source.get("host")
    if isinstance(host, str) and host:
        return host
    for key in ("url", "endpoint"):
        value = source.get(key)
        if isinstance(value, str) and value:
            return urlsplit(value if "//" in value else f"//{value}").hostname or ""
    return ""


_USUAL_PORT = {"https": 443, "http": 80, "sftp": 22, "smb": 445}


def _port(source: Mapping[str, Any]) -> int | None:
    """The port next to `_host`: the one the source names, else the usual one."""
    if isinstance(source.get("host"), str) and source["host"]:
        named = source.get("port")
        if named in (None, ""):
            return _USUAL_PORT.get(str(source.get("type") or ""))
        text = str(named)
        return int(text) if text.isascii() and text.isdigit() else None
    for key in ("url", "endpoint"):
        value = source.get(key)
        if isinstance(value, str) and value:
            parts = urlsplit(value if "//" in value else f"//{value}")
            try:
                return parts.port or _USUAL_PORT.get(parts.scheme)
            except ValueError:
                return None
    return None


def _sources_with_place(document: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Every source definition of a catalog that can hold a credential, with where it is."""
    found: list[tuple[str, dict[str, Any]]] = []
    named = document.get("sources")
    for entry in named if isinstance(named, list) else []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            found.append((f"source:{entry['name']}", entry))
    jobs = document.get("jobs")
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict):
            continue
        source = job.get("source")
        if isinstance(source, dict) and not jobspec.is_source_ref(source):
            found.append((str(job.get("id") or "?"), source))
    return found


def plan(document: Mapping[str, Any], name: str) -> MovePlan:
    """Where a stored credential is used, and whether it can move into the registry."""
    uses: list[Use] = []
    for where, source in _sources_with_place(document):
        source_type = str(source.get("type") or "")
        for key in sorted(jobspec.secret_keys_of(source_type)):
            if jobspec.secret_name(source.get(key)) == name:
                uses.append(
                    Use(where, key, source_type, str(source.get("user") or ""), _host(source),
                        _port(source))
                )
    problem = ""
    if not uses:
        problem = gettext("%(name)s is not used by any job or source.") % {"name": name}
    elif len({use.field for use in uses}) > 1:
        problem = gettext(
            "%(name)s is used for different fields; move it only when every source uses it "
            "the same way."
        ) % {"name": name}
    elif uses[0].field not in connect_registry.SECRET_FIELDS:
        problem = gettext(
            "%(name)s is used as %(field)s, which the registry keeps as the user name of an "
            "account, not as a credential of its own."
        ) % {"name": name, "field": uses[0].field}
    elif len({connect_registry.protocol_of(use.source_type) for use in uses}) != 1 or (
        connect_registry.protocol_of(uses[0].source_type) is None
    ):
        problem = gettext(
            "%(name)s is used by a source the registry does not take (it takes WebDAV, SMB, S3 "
            "and SFTP)."
        ) % {"name": name}
    return MovePlan(name, tuple(uses), problem)


def rewrite(document: Mapping[str, Any], name: str, account: str) -> dict[str, Any]:
    """The catalog with every `${env:<name>}` of a source replaced by `${connect:<account>}`."""
    out = copy.deepcopy(dict(document))
    for _, source in _sources_with_place(out):
        for key in jobspec.secret_keys_of(str(source.get("type") or "")):
            if jobspec.secret_name(source.get(key)) == name:
                source[key] = jobspec.connect_ref(account)
    return out


def _referencing(document: Mapping[str, Any], used_by: tuple[str, ...]) -> tuple[str, ...]:
    """The jobs that reference one of the named sources in `used_by`."""
    return tuple(
        job_id
        for where in used_by
        if where.startswith("source:")
        for job_id in referencing_jobs(document, where.removeprefix("source:"))
    )


def _affected(issue: Issue, used_by: tuple[str, ...], referencing: tuple[str, ...]) -> bool:
    for where in used_by:
        if where.startswith("source:"):
            source = where.removeprefix("source:")
            if issue.field == f"sources.{source}" or issue.field.startswith(f"sources.{source}."):
                return True
        elif issue.job_id == where:
            return True
    # What is wrong with a location may be reported under a job that references it; only
    # errors of the job's source count, not whatever else the job has.
    return issue.job_id in referencing and (
        issue.field == "source" or issue.field.startswith("source.")
    )


async def move(
    service: JobsService,
    settings: Settings,
    name: str,
    *,
    target: str,
    label: str,
    username: str,
    path: str,
    access_token: str,
    cid: str,
    user: str,
) -> str:
    """Move a stored credential into the registry; returns the new account's id."""
    config_dir = settings.papaia_config_dir
    try:
        full = secrets_store.full_name(name)
    except secrets_store.SecretProblem as exc:
        raise InvalidRequest(str(exc)) from exc
    if full in environment_credentials(config_dir):
        raise Conflict(
            gettext(
                "%(full)s comes from the settings of the RAG module; the manager does not hold "
                "its value and cannot move it."
            )
            % {"full": full}
        )
    state, _ = await service.ingester()
    if not state.has(FEATURE_CONNECT_REGISTRY):
        raise IngestTooOld(
            gettext(
                "The ingester does not read credentials from the connection registry. It needs "
                "qdrant-ingest 1.3 or later with the address of the registry set."
            )
        )
    repo = service.catalog_repo
    snapshot = repo.snapshot()
    if snapshot.structural_error is not None:
        raise CatalogRejected(
            gettext("jobs.yaml cannot be changed: %(structural_error)s")
            % {"structural_error": snapshot.structural_error}
        )
    found = plan(snapshot.document, full)
    if found.problem:
        raise InvalidRequest(found.problem)
    store = secrets_store.SecretsRepository(config_dir, rag_secrets(config_dir).connections_secret)
    try:
        secret = {connect_registry.SECRET_FIELDS[found.field]: store.value(full)}
    except secrets_store.SecretProblem as exc:
        raise InvalidRequest(str(exc)) from exc
    owner = connect_service_account(config_dir)
    try:
        account = await anyio.to_thread.run_sync(
            lambda: connect_registry.add_service_owned(
                settings,
                access_token,
                cid,
                service_account=owner,
                target=target,
                label=label or full,
                username=username or found.user,
                secret=secret,
                path=path,
            )
        )
    finally:
        secret.clear()

    async def undo() -> None:
        try:
            await anyio.to_thread.run_sync(
                lambda: connect_registry.delete_service_owned(
                    settings, access_token, cid, account.id
                )
            )
        except connect_registry.ConnectError as exc:
            log.warning("registry account %s could not be removed again: %s", account.id, exc)

    written = None
    try:
        candidate = rewrite(snapshot.document, full, account.id)
        referencing = _referencing(candidate, found.used_by)
        issues = [
            issue
            for issue in jobspec.check_catalog(candidate, service.rules())
            if _affected(issue, found.used_by, referencing)
        ]
        if not issues:
            try:
                verdict = await service.client.validate(catalog_io.dump_document(candidate))
            except IngestError:
                verdict = None
            for item in (verdict or {}).get("errors") or []:
                if not isinstance(item, dict):
                    continue
                issue = Issue(
                    item.get("job_id") if isinstance(item.get("job_id"), str) else None,
                    str(item.get("field") or ""),
                    str(item.get("message") or ""),
                )
                if _affected(issue, found.used_by, referencing):
                    issues.append(issue)
        if issues:
            raise InvalidJob(issues)
        written = repo.update(lambda document: document.update(rewrite(document, full, account.id)))
        try:
            await service.client.reload()
            config = await service.client.config()
        except IngestUnavailable:
            config = None
        refused = [
            f"{item.get('field')}: {item.get('message')}"
            for item in ((config or {}).get("errors") or [])
            if isinstance(item, dict)
            and _affected(
                Issue(
                    item.get("job_id") if isinstance(item.get("job_id"), str) else None,
                    str(item.get("field") or ""),
                    "",
                ),
                found.used_by,
                referencing,
            )
        ]
        if refused:
            raise CatalogRejected(
                gettext("The ingester refused the new references: %(problems)s")
                % {"problems": "; ".join(refused)},
                tuple(refused),
            )
    except BaseException:
        # The account goes only when nothing on disk names it: not written yet, or the
        # file restored.
        if written is None or repo.restore(written):
            await undo()
            if written is not None:
                with contextlib.suppress(IngestError):
                    await service.client.reload()
        else:
            log.warning(
                "jobs.yaml changed again; the move of %s was not rolled back and the account "
                "%s stays",
                full,
                account.id,
            )
        raise
    # The value goes only once the ingester took the references; if it could not be asked, or
    # kept its previous catalog, the stored value stays as a fallback until it is deleted by hand.
    removed = False
    if config is not None and config.get("applied") is not False:
        removed = store.delete(full)
    service.audit(
        user,
        "rag.ingest.secret.move",
        full,
        account=account.id,
        registry_target=target,
        used_by=list(found.used_by),
        local_removed=removed,
    )
    return account.id
