"""Named sources of the ingester's catalog: one source definition shared by several jobs.

qdrant-ingest 1.3 reads a top-level `sources:` list in `jobs.yaml`, and a job may point at one
of its entries with `source: {ref, path?, label?}` instead of carrying a definition of its own
(see `jobspec.resolve_source`). The Sources page lists, creates, changes and deletes these
entries. Three things decide the rest of this module:

* **A source change is a change of every job that references it.** The ingester resolves the
  reference before it validates a job, so a broken source fails each of them. A change is
  therefore checked against the whole catalog, and the problems of the referencing jobs count
  as problems of the source.
* **A source still referenced is never deleted.** Only the file says who references it: the
  ingester knows the applied catalog only, which may lag behind the file.
* **There is no connection test in the ingester.** The manager cannot reach the source itself
  (it has neither the credential nor rclone), and the ingester's preview lists its local cache,
  not the source. The test therefore checks what can be checked without touching the source:
  the definition, the catalog as the ingester would load it, and whether the ingester serves
  the source. Reaching the source is what a dry run of a job that uses it shows.

Like the jobs, a source is written compare-and-swap; the previous file is kept as
`jobs.yaml.bak`, and a write the ingester refuses is rolled back.
"""
from __future__ import annotations

import copy
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.config import Settings
from app.core.audit import redact_params, write_audit_entry
from app.core.ingest import catalog, egress, job_forms, jobspec
from app.core.ingest.client import IngestClient
from app.core.ingest.errors import (
    CatalogConflict,
    CatalogRejected,
    Conflict,
    IngestError,
    IngestUnavailable,
    InvalidJob,
    NotFound,
)
from app.core.ingest.jobs_service import IngesterState, JobsService
from app.core.ingest.jobspec import Issue
from app.core.vectordb import catalog_io
from app.core.vectordb.ingest_file import entry_etag
from app.i18n import gettext

log = logging.getLogger(__name__)

FEATURE_NAMED_SOURCES = "named_sources"
FEATURE_RIGHTS_PROVIDER = "rights_provider"
FEATURE_CONNECT_REGISTRY = "connect_registry"

# The connection test's verdict on reaching the source (see the module docstring).
REACH_NOT_AVAILABLE = "not_available"


@dataclass(frozen=True)
class CredentialUse:
    """One secret field of a source and where its value comes from (never the value)."""

    field: str
    origin: str  # "local" or "connect"
    reference: str


@dataclass(frozen=True)
class SourceRow:
    name: str
    type: str
    type_title: str
    detail: str
    credentials: tuple[CredentialUse, ...]
    # The jobs of the file that reference the source, enabled or not.
    jobs: tuple[str, ...]
    rights: bool
    group_map: dict[str, str]
    problems: tuple[str, ...]
    # The ingester serves the source as written (None while it cannot be asked).
    loaded: bool | None
    etag: str

    @property
    def deletable(self) -> bool:
        return not self.jobs


@dataclass(frozen=True)
class SourcesView:
    ingester: IngesterState
    items: tuple[SourceRow, ...]
    file_problem: str | None
    writable: bool
    # Problems of entries that are not valid sources at all (no name, not a mapping).
    problems_elsewhere: tuple[str, ...]

    @property
    def supported(self) -> bool | None:
        """Whether the ingester reads named sources; None while it cannot be asked."""
        if not self.ingester.reachable:
            return None
        return self.ingester.has(FEATURE_NAMED_SOURCES)

    @property
    def editable(self) -> bool:
        return self.file_problem is None and self.writable and self.supported is not False


@dataclass(frozen=True)
class SourceSaved:
    name: str
    created: bool
    applied: bool
    verified: bool
    note: str = ""
    # The allow list of papaia-egress after the write (app.core.ingest.egress).
    egress: egress.Followed = field(default_factory=lambda: egress.Followed(None))


@dataclass(frozen=True)
class SourceTest:
    """What the connection test found, check by check."""

    name: str
    issues: tuple[Issue, ...]
    # The ingester's own verdict on the catalog as it is (None when it could not be asked).
    ingester_ok: bool | None
    ingester_note: str
    # The ingester serves this source (lists it under /v1/sources).
    served: bool | None
    reach: str
    jobs: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.issues and self.ingester_ok is not False and self.served is not False


def _sources_of(document: Mapping[str, Any]) -> list[Any]:
    value = document.get("sources")
    return value if isinstance(value, list) else []


def _index_of(sources: list[Any], name: str) -> int | None:
    for index, entry in enumerate(sources):
        if isinstance(entry, dict) and entry.get("name") == name:
            return index
    return None


def referencing_jobs(document: Mapping[str, Any], name: str) -> tuple[str, ...]:
    """The ids of the jobs of a catalog whose source is a reference to `name`."""
    jobs = document.get("jobs")
    found = []
    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict):
            continue
        source = job.get("source")
        if isinstance(source, Mapping) and jobspec.is_source_ref(source) and (
            source.get("ref") == name
        ):
            job_id = job.get("id")
            found.append(str(job_id) if job_id else "?")
    return tuple(found)


def _concerns(issue: Issue, name: str, jobs: tuple[str, ...]) -> bool:
    field = issue.field
    return (
        field == f"sources.{name}"
        or field.startswith(f"sources.{name}.")
        # A job's problems count only where they are about its source: a job with a broken
        # target is no reason to refuse or fail a location it uses.
        or (
            issue.job_id is not None
            and issue.job_id in jobs
            and (field in ("", "source") or field.startswith("source."))
        )
    )


def _credentials(definition: Mapping[str, Any]) -> tuple[CredentialUse, ...]:
    out = []
    for key in sorted(jobspec.secret_keys_of(str(definition.get("type") or ""))):
        value = definition.get(key)
        origin = jobspec.credential_origin(value)
        if origin is not None and isinstance(value, str):
            out.append(CredentialUse(key, origin, value.strip()))
    return tuple(out)


class SourcesService:
    """The Sources page's reads and writes, against the catalog and the ingester."""

    def __init__(self, settings: Settings, *, client: IngestClient) -> None:
        self._settings = settings
        self._client = client
        self._jobs = JobsService(settings, client=client)
        self._repo = catalog.JobsFileRepository(settings.papaia_config_dir)

    def _audit(self, user: str, action: str, target: str, **params: Any) -> None:
        write_audit_entry(
            self._settings.papaia_config_dir,
            user=user or "manager",
            action=action,
            target=target,
            params=redact_params(params),
        )

    async def ingester(self) -> IngesterState:
        state, _ = await self._jobs.ingester()
        return state

    # ── the list ────────────────────────────────────────────────────────────

    async def overview(self) -> SourcesView:
        snapshot = self._repo.snapshot()
        state, config = await self._jobs.ingester()
        document = snapshot.document if snapshot.structural_error is None else {}
        served: dict[str, dict[str, Any]] | None = None
        if state.usable and state.has(FEATURE_NAMED_SOURCES):
            try:
                listed = await self._client.sources()
            except IngestError as exc:
                log.warning("could not read the named sources of the ingester: %s", exc)
                listed = None
            if listed is not None:
                served = {str(row.get("name")): row for row in listed if row.get("name")}
        loader_errors = [
            Issue(
                item.get("job_id") if isinstance(item.get("job_id"), str) else None,
                str(item.get("field") or ""),
                str(item.get("message") or ""),
            )
            for item in (config.get("errors") or [])
            if isinstance(item, dict)
        ]
        manager_issues = jobspec.check_catalog(document, self._jobs.rules()) if document else []

        rows: list[SourceRow] = []
        elsewhere: list[str] = []
        names: set[str] = set()
        for entry in _sources_of(document):
            name = entry.get("name") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name or name in names:
                continue
            names.add(name)
            assert isinstance(entry, dict)
            definition = {key: value for key, value in entry.items() if key != "name"}
            jobs = referencing_jobs(document, name)
            source_type = str(definition.get("type") or "")
            problems = [
                str(issue)
                for issue in [*manager_issues, *loader_errors]
                if issue.field == f"sources.{name}" or issue.field.startswith(f"sources.{name}.")
            ]
            rights = definition.get("rights")
            group_map = rights.get("group_map") if isinstance(rights, Mapping) else None
            pairs = group_map.items() if isinstance(group_map, Mapping) else ()
            loaded = None if served is None else _served_as_written(served.get(name), definition)
            rows.append(
                SourceRow(
                    name=name,
                    type=source_type,
                    type_title=job_forms.source_title(source_type),
                    detail=job_forms.source_detail(definition),
                    credentials=_credentials(definition),
                    jobs=jobs,
                    rights=isinstance(rights, Mapping),
                    group_map={str(key): str(value) for key, value in pairs},
                    problems=tuple(dict.fromkeys(problems)),
                    loaded=loaded,
                    etag=entry_etag(entry),
                )
            )
        for issue in manager_issues:
            if issue.job_id is None and issue.field.startswith("sources") and not any(
                issue.field.startswith(f"sources.{name}") for name in names
            ):
                elsewhere.append(str(issue))
        rows.sort(key=lambda row: row.name)
        return SourcesView(
            ingester=state,
            items=tuple(rows),
            file_problem=snapshot.structural_error,
            writable=snapshot.writable,
            problems_elsewhere=tuple(dict.fromkeys(elsewhere)),
        )

    def names(self) -> list[dict[str, Any]]:
        """The named sources of the file, for the job editor's selector: name, type, where."""
        snapshot = self._repo.snapshot()
        if snapshot.structural_error is not None:
            return []
        sources, _ = jobspec.parse_sources(snapshot.document)
        return [
            {
                "name": name,
                "type": named.type,
                "title": job_forms.source_title(named.type),
                "detail": job_forms.source_detail(named.definition),
                "takes_path": named.type in jobspec.PATH_FIELDS,
            }
            for name, named in sorted(sources.items())
        ]

    # ── opening one ─────────────────────────────────────────────────────────

    def editor(self, name: str | None) -> dict[str, Any]:
        snapshot = self._repo.snapshot()
        if snapshot.structural_error is not None:
            raise CatalogRejected(
                gettext("jobs.yaml cannot be read: %(structural_error)s")
                % {"structural_error": snapshot.structural_error}
            )
        if name is None:
            return {
                "name": "",
                "state": job_forms.named_source_state({"type": "webdav", "vendor": "nextcloud"}),
                "etag": "",
                "jobs": [],
            }
        sources = _sources_of(snapshot.document)
        index = _index_of(sources, name)
        if index is None:
            raise NotFound(name)
        entry = sources[index]
        definition = {key: value for key, value in entry.items() if key != "name"}
        return {
            "name": name,
            "state": job_forms.named_source_state(definition),
            "etag": entry_etag(entry),
            "jobs": list(referencing_jobs(snapshot.document, name)),
        }

    # ── checking and writing ────────────────────────────────────────────────

    @staticmethod
    def entry_of(name: str, state: Mapping[str, Any]) -> dict[str, Any]:
        """The entry to write for the editor's state: the name, then the minimal definition."""
        source = job_forms.authored_source({**state, "label": ""})
        rights = state.get("rights")
        if isinstance(rights, Mapping) and rights.get("provider"):
            source["rights"] = {
                "provider": rights.get("provider"),
                "group_map": {
                    str(key).strip(): (value.strip() if isinstance(value, str) else value)
                    for key, value in (rights.get("group_map") or {}).items()
                    if str(key).strip()
                }
                if isinstance(rights.get("group_map"), Mapping)
                else rights.get("group_map"),
                "timeout_seconds": rights.get("timeout_seconds"),
            }
        else:
            source.pop("rights", None)
        return {"name": name, **jobspec.minimise_named_source(source)}

    def _candidate(
        self, name: str, state: Mapping[str, Any], *, create: bool, original: str | None
    ) -> tuple[dict[str, Any], dict[str, Any], list[Issue]]:
        snapshot = self._repo.snapshot()
        if snapshot.structural_error is not None:
            raise CatalogRejected(
                gettext("jobs.yaml cannot be changed: %(structural_error)s")
                % {"structural_error": snapshot.structural_error}
            )
        issues: list[Issue] = []
        problem = jobspec.id_problem(name) if create else None
        if problem:
            issues.append(Issue(None, f"sources.{name or '?'}.name", problem))
        document = copy.deepcopy(snapshot.document)
        sources = document.setdefault("sources", [])
        if not isinstance(sources, list):
            raise CatalogRejected(gettext("sources must be a list"))
        index = _index_of(sources, name)
        if create and index is not None:
            issues.append(
                Issue(
                    None, f"sources.{name}.name", gettext("a source with this name already exists")
                )
            )
        if not create and original is not None and original != name:
            issues.append(
                Issue(
                    None,
                    f"sources.{original}.name",
                    gettext("the name of a source cannot change while jobs refer to it by name"),
                )
            )
        entry = self.entry_of(name, state)
        if index is None:
            sources.append(entry)
        else:
            stored = {key: value for key, value in sources[index].items() if key != "name"}
            issues.extend(
                jobspec.lost_job_fields(
                    None, [f"sources.{name}.{f}" for f in jobspec.unknown_source_fields(stored)]
                )
            )
            sources[index] = entry
        jobs = referencing_jobs(document, name)
        issues.extend(
            issue
            for issue in jobspec.check_catalog(document, self._jobs.rules())
            if _concerns(issue, name, jobs)
        )
        return entry, document, issues

    async def _ask_ingester(self, document: Mapping[str, Any], name: str) -> list[Issue]:
        try:
            result = await self._client.validate(catalog_io.dump_document(document))
        except IngestError:
            return []
        if result is None:
            return []
        jobs = referencing_jobs(document, name)
        found = [
            Issue(
                item.get("job_id") if isinstance(item.get("job_id"), str) else None,
                str(item.get("field") or ""),
                str(item.get("message") or ""),
            )
            for item in result.get("errors") or []
            if isinstance(item, dict)
        ]
        return [issue for issue in found if _concerns(issue, name, jobs)]

    async def validate(
        self, name: str, state: Mapping[str, Any], *, create: bool, original: str | None = None
    ) -> list[Issue]:
        _, document, issues = self._candidate(name, state, create=create, original=original)
        if not issues:
            issues.extend(await self._ask_ingester(document, name))
        return issues

    async def save(
        self,
        name: str,
        state: Mapping[str, Any],
        *,
        create: bool,
        etag: str | None,
        user: str,
        original: str | None = None,
    ) -> SourceSaved:
        """Write a named source, make the ingester load it, undo the write if it refuses."""
        entry, document, issues = self._candidate(name, state, create=create, original=original)
        if not issues:
            issues.extend(await self._ask_ingester(document, name))
        if issues:
            raise InvalidJob(issues)
        context = self._jobs.rules()

        def mutate(current: dict[str, Any]) -> None:
            sources = current.setdefault("sources", [])
            if not isinstance(sources, list):
                raise CatalogRejected(gettext("sources must be a list"))
            index = _index_of(sources, name)
            if create:
                if index is not None:
                    raise CatalogConflict(
                        gettext("A source named %(name)r already exists.") % {"name": name}
                    )
                sources.append(copy.deepcopy(entry))
                return
            if index is None:
                raise CatalogConflict(
                    gettext("The location %(name)r is no longer in the job file.") % {"name": name}
                )
            if etag and entry_etag(sources[index]) != etag:
                raise CatalogConflict(
                    gettext(
                        "The source %(name)r was changed meanwhile. Reload the page to see the "
                        "current version."
                    )
                    % {"name": name}
                )
            sources[index] = copy.deepcopy(entry)

        def rules(candidate: dict[str, Any]) -> list[str]:
            jobs = referencing_jobs(candidate, name)
            return [
                str(issue)
                for issue in jobspec.check_catalog(candidate, context)
                if _concerns(issue, name, jobs)
            ]

        written = self._repo.update(mutate, rules)
        applied, verified, note = await self._after_write(written, name)
        followed = (
            await egress.follow_catalog(self._settings)
            if written.changed
            else egress.Followed(None)
        )
        self._audit(
            user,
            "rag.ingest.source.create" if create else "rag.ingest.source.update",
            name,
            type=entry.get("type"),
            rights=isinstance(entry.get("rights"), Mapping),
            jobs=list(referencing_jobs(written.after.document, name)),
            applied=applied,
        )
        return SourceSaved(name, create, applied, verified, note, followed)

    async def _after_write(self, written: catalog.Written, name: str) -> tuple[bool, bool, str]:
        """Reload and check the ingester's verdict; roll the write back if it refuses."""
        if not written.changed:
            return True, True, ""
        try:
            await self._client.reload()
            config = await self._client.config()
        except IngestUnavailable as exc:
            return False, False, gettext("Saved, but not checked: %(exc)s") % {"exc": exc}
        except IngestError:
            if not self._repo.restore(written):
                log.warning("jobs.yaml changed again; source %s was not rolled back", name)
            raise
        jobs = referencing_jobs(written.after.document, name)
        refused = [
            f"{item.get('field')}: {item.get('message')}"
            for item in config.get("errors") or []
            if isinstance(item, dict)
            and _concerns(
                Issue(
                    item.get("job_id") if isinstance(item.get("job_id"), str) else None,
                    str(item.get("field") or ""),
                    "",
                ),
                name,
                jobs,
            )
        ]
        if refused:
            if not self._repo.restore(written):
                log.warning("jobs.yaml changed again; source %s was not rolled back", name)
            raise CatalogRejected(
                gettext("The ingester refused the source: %(problems)s")
                % {"problems": "; ".join(refused)},
                tuple(refused),
            )
        applied = config.get("applied") is not False
        note = (
            ""
            if applied
            else gettext(
                "The ingester found problems elsewhere in the job file and keeps its previous "
                "catalog, so the change is not active yet."
            )
        )
        return applied, True, note

    async def delete(self, name: str, *, etag: str | None, user: str) -> egress.Followed:
        """Remove a named source no job of the file references.

        Answers what became of the allow list of papaia-egress, which still names the source
        until it is rendered again.
        """

        def mutate(document: dict[str, Any]) -> None:
            sources = _sources_of(document)
            index = _index_of(sources, name)
            if index is None:
                raise CatalogConflict(
                    gettext("The location %(name)r is no longer in the job file.") % {"name": name}
                )
            jobs = referencing_jobs(document, name)
            if jobs:
                raise Conflict(
                    gettext(
                        "The source %(name)r is still used by %(jobs)s. Change or delete these "
                        "jobs first."
                    )
                    % {"name": name, "jobs": ", ".join(jobs)},
                    {"jobs": list(jobs)},
                )
            if etag and entry_etag(sources[index]) != etag:
                raise CatalogConflict(
                    gettext(
                        "The source %(name)r was changed meanwhile. Reload the page to see the "
                        "current version."
                    )
                    % {"name": name}
                )
            del sources[index]
            if not sources:
                document.pop("sources", None)

        if _index_of(_sources_of(self._repo.snapshot().document), name) is None:
            raise NotFound(name)
        written = self._repo.update(mutate)
        try:
            await self._client.reload()
        except IngestError as exc:
            log.info("reload after deleting source %s failed: %s", name, exc)
        followed = (
            await egress.follow_catalog(self._settings, removed=True)
            if written.changed
            else egress.Followed(None)
        )
        self._audit(user, "rag.ingest.source.delete", name)
        return followed

    # ── the connection test ─────────────────────────────────────────────────

    async def test(self, name: str) -> SourceTest:
        """Check a named source as far as it can be checked without reaching it."""
        snapshot = self._repo.snapshot()
        if snapshot.structural_error is not None:
            raise CatalogRejected(
                gettext("jobs.yaml cannot be read: %(structural_error)s")
                % {"structural_error": snapshot.structural_error}
            )
        document = snapshot.document
        if _index_of(_sources_of(document), name) is None:
            raise NotFound(name)
        jobs = referencing_jobs(document, name)
        issues = [
            issue
            for issue in jobspec.check_catalog(document, self._jobs.rules())
            if _concerns(issue, name, jobs)
        ]
        state, _ = await self._jobs.ingester()
        ingester_ok: bool | None = None
        note = state.reason
        served: bool | None = None
        if state.usable:
            ingester_issues = await self._ask_ingester(document, name)
            ingester_ok = not ingester_issues
            issues.extend(i for i in ingester_issues if i not in issues)
            try:
                listed = await self._client.sources()
            except IngestError as exc:
                listed, note = None, str(exc)
            if listed is not None:
                served = any(row.get("name") == name for row in listed)
        return SourceTest(
            name=name,
            issues=tuple(issues),
            ingester_ok=ingester_ok,
            ingester_note=note,
            served=served,
            reach=REACH_NOT_AVAILABLE,
            jobs=jobs,
        )


def _served_as_written(row: Mapping[str, Any] | None, definition: Mapping[str, Any]) -> bool:
    """Whether the ingester's listing carries the definition the file holds."""
    if row is None:
        return False
    served = row.get("definition")
    return isinstance(served, Mapping) and dict(served) == dict(definition)
