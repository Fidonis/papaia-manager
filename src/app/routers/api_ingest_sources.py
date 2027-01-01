"""REST API — named sources, their rights sync, and registry accounts of the ingester.

For administrators of a deployment that runs the RAG system, with the CSRF check first in
every handler that changes something. Next to the job routes of `api_ingest_jobs`:

* **sources** (`/sources`): the named sources of `jobs.yaml` (qdrant-ingest 1.3), their
  editor, create, change, delete (refused while a job uses one) and the connection test;
* **groups** (`/groups/check`): whether group paths a group map names exist in Keycloak;
* **rights** (`/jobs/{id}/rights`, `/collection-rights`): what a rights provider derived
  at the last run, per job and per collection;
* **registry** (`/registry/...`): the accounts of the connection registry the ingester can
  read, and the one-time move of a stored credential there.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from papaia_kit.correlation import new_correlation_id
from pydantic import BaseModel, Field

from app.auth.csrf import verify_csrf
from app.auth.oidc import OIDCClaims
from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core import connect_registry, data_classes, kit_audit
from app.core.ingest import registry_move
from app.core.ingest.client import IngestClient
from app.core.ingest.errors import IngestError
from app.core.ingest.sources_service import (
    FEATURE_CONNECT_REGISTRY,
    FEATURE_RIGHTS_PROVIDER,
    SourceRow,
    SourcesService,
    SourcesView,
    SourceTest,
)
from app.core.keycloak_users import KeycloakError, KeycloakUsers, admin_endpoint
from app.core.qdrant import tls_verify
from app.core.rag import connect_service_account
from app.i18n import gettext as _
from app.routers.api_ingest_jobs import issues_payload, state_payload
from app.routers.rag_deps import JobsServiceDep, RagAdmin, get_ingest_client
from app.routers.rag_deps import translated as _translated
from app.routers.users_deps import KeycloakTransport

router = APIRouter(prefix="/api/v1/rag/ingest")

# Group paths one check may ask Keycloak about.
MAX_GROUPS = 200


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


def get_sources_service(
    settings: Annotated[Settings, Depends(get_settings)],
    client: Annotated[IngestClient, Depends(get_ingest_client)],
) -> SourcesService:
    return SourcesService(settings, client=client)


SourcesServiceDep = Annotated[SourcesService, Depends(get_sources_service)]


async def person_token(request: Request, _user: RagAdmin) -> str:
    """The signed-in person's access token; without one the browser signs in again."""
    try:
        return await user_access_token(request)
    except UserTokenUnavailable:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=_("session expired")
        ) from None


TokenDep = Annotated[str, Depends(person_token)]


def _cid() -> str:
    return kit_audit.current_binding().correlation_id or new_correlation_id()


# ---------------------------------------------------------------------------
# What goes in
# ---------------------------------------------------------------------------


class SourceBody(BaseModel):
    name: str = Field(max_length=64)
    # The editor's state of the source (see `job_forms.named_source_state`).
    source: dict[str, Any]
    etag: str | None = Field(default=None, max_length=64)
    original_name: str | None = Field(default=None, max_length=64)


class SourceValidateBody(SourceBody):
    create: bool = False


class GroupsBody(BaseModel):
    groups: list[str] = Field(max_length=MAX_GROUPS)


class MoveBody(BaseModel):
    target: str = Field(min_length=1, max_length=128)
    label: str = Field(default="", max_length=200)
    username: str = Field(default="", max_length=256)
    path: str = Field(default="", max_length=1024)


# ---------------------------------------------------------------------------
# What comes out
# ---------------------------------------------------------------------------


def source_payload(row: SourceRow) -> dict[str, Any]:
    return {
        "name": row.name,
        "type": row.type,
        "type_title": row.type_title,
        "detail": row.detail,
        "credentials": [
            {"field": item.field, "origin": item.origin, "reference": item.reference}
            for item in row.credentials
        ],
        "jobs": list(row.jobs),
        "rights": row.rights,
        "group_map": dict(row.group_map),
        "problems": list(row.problems),
        "loaded": row.loaded,
        "etag": row.etag,
        "deletable": row.deletable,
    }


def sources_payload(view: SourcesView) -> dict[str, Any]:
    return {
        "ingester": state_payload(view.ingester),
        "items": [source_payload(row) for row in view.items],
        "file_problem": view.file_problem,
        "writable": view.writable,
        "supported": view.supported,
        "editable": view.editable,
        "problems_elsewhere": list(view.problems_elsewhere),
    }


def test_payload(result: SourceTest) -> dict[str, Any]:
    return {
        "name": result.name,
        "ok": result.ok,
        "issues": issues_payload(list(result.issues)),
        "ingester_ok": result.ingester_ok,
        "ingester_note": result.ingester_note,
        "served": result.served,
        "reach": result.reach,
        "jobs": list(result.jobs),
    }


# ---------------------------------------------------------------------------
# Named sources
# ---------------------------------------------------------------------------


@router.get("/sources")
async def list_sources(user: RagAdmin, service: SourcesServiceDep) -> dict[str, Any]:
    with _translated():
        return sources_payload(await service.overview())


@router.get("/sources/{name}/editor")
async def source_editor(name: str, user: RagAdmin, service: SourcesServiceDep) -> dict[str, Any]:
    """The state the editor opens a source with. `new` opens a blank one."""
    with _translated(name):
        return service.editor(None if name == "new" else name)


@router.post("/sources/validate")
async def validate_source(
    request: Request, body: SourceValidateBody, user: RagAdmin, service: SourcesServiceDep
) -> dict[str, Any]:
    """The problems with an edit of a source and of the jobs using it. Writes nothing."""
    verify_csrf(request)
    with _translated(body.name):
        issues = await service.validate(
            body.name, body.source, create=body.create, original=body.original_name
        )
    return {"ok": not issues, "issues": issues_payload(issues)}


@router.post("/sources", status_code=status.HTTP_201_CREATED)
async def create_source(
    request: Request, body: SourceBody, user: RagAdmin, service: SourcesServiceDep
) -> dict[str, Any]:
    verify_csrf(request)
    with _translated(body.name):
        saved = await service.save(
            body.name, body.source, create=True, etag=None, user=_user_id(user)
        )
    return {
        "name": saved.name,
        "created": saved.created,
        "applied": saved.applied,
        "verified": saved.verified,
        "note": saved.note,
        "egress": saved.egress.done,
        "egress_note": saved.egress.note,
    }


@router.put("/sources/{name}")
async def update_source(
    name: str, request: Request, body: SourceBody, user: RagAdmin, service: SourcesServiceDep
) -> dict[str, Any]:
    verify_csrf(request)
    with _translated(name):
        saved = await service.save(
            body.name or name,
            body.source,
            create=False,
            etag=body.etag,
            user=_user_id(user),
            original=body.original_name or name,
        )
    return {
        "name": saved.name,
        "created": saved.created,
        "applied": saved.applied,
        "verified": saved.verified,
        "note": saved.note,
        "egress": saved.egress.done,
        "egress_note": saved.egress.note,
    }


@router.delete("/sources/{name}")
async def delete_source(
    name: str,
    request: Request,
    user: RagAdmin,
    service: SourcesServiceDep,
    etag: Annotated[str | None, Query(max_length=64)] = None,
) -> dict[str, Any]:
    """Delete a named source; refused (409, `detail` names the jobs) while a job uses it.

    `egress`/`egress_note`: the allow list of papaia-egress after the delete, as after a save.
    """
    verify_csrf(request)
    with _translated(name):
        followed = await service.delete(name, etag=etag, user=_user_id(user))
    return {"name": name, "egress": followed.done, "egress_note": followed.note}


@router.post("/sources/{name}/test")
async def test_source(
    name: str, request: Request, user: RagAdmin, service: SourcesServiceDep
) -> dict[str, Any]:
    """Check a source as far as it can be checked without reaching it (`reach` says so)."""
    verify_csrf(request)
    with _translated(name):
        return test_payload(await service.test(name))


@router.get("/source-names")
async def source_names(user: RagAdmin, service: SourcesServiceDep) -> dict[str, Any]:
    """The named sources a job can refer to, for the job editor."""
    state = await service.ingester()
    return {
        "supported": state.reachable and state.has("named_sources"),
        "items": service.names(),
    }


# ---------------------------------------------------------------------------
# Groups of a group map
# ---------------------------------------------------------------------------


async def get_group_checker(
    user: RagAdmin,
    token: TokenDep,
    settings: Annotated[Settings, Depends(get_settings)],
    transport: KeycloakTransport,
) -> AsyncIterator[KeycloakUsers | None]:
    """A Keycloak admin client with the person's own token, or None where there is none."""
    endpoint = admin_endpoint(settings.oidc_issuer_kc_token)
    if endpoint is None:
        yield None
        return
    client = KeycloakUsers(
        endpoint, token, verify=tls_verify(settings.ssl_cert_file), transport=transport
    )
    try:
        yield client
    finally:
        await client.aclose()


@router.post("/groups/check")
async def check_groups(
    request: Request,
    body: GroupsBody,
    user: RagAdmin,
    keycloak: Annotated[KeycloakUsers | None, Depends(get_group_checker)],
) -> dict[str, Any]:
    """Whether each group path exists in the identity provider.

    `checked` is false when the manager cannot ask (no Keycloak of its own, or the person may
    not read groups there); the editor then checks the form only.
    """
    verify_csrf(request)
    paths = list(dict.fromkeys(group.strip() for group in body.groups if group.strip()))
    if keycloak is None:
        return {
            "checked": False,
            "reason": _("The identity provider is not the bundled Keycloak."),
            "groups": {},
        }
    found: dict[str, bool] = {}
    try:
        for path in paths:
            found[path] = await keycloak.group_exists(path)
    except KeycloakError as exc:
        return {"checked": False, "reason": exc.detail, "groups": {}}
    return {"checked": True, "reason": "", "groups": found}


# ---------------------------------------------------------------------------
# Rights derived by a rights provider
# ---------------------------------------------------------------------------


@router.get("/jobs/{job_id}/rights")
async def job_rights(job_id: str, user: RagAdmin, service: JobsServiceDep) -> dict[str, Any]:
    """What the job's rights provider derived at its last run (`rights` null: nothing yet)."""
    state, _config = await service.ingester()
    if not (state.usable and state.has(FEATURE_RIGHTS_PROVIDER)):
        return {"supported": False if state.reachable else None, "rights": None}
    with _translated(job_id):
        rights = await service.client.job_rights(job_id)
    return {"supported": True, "rights": rights}


@router.get("/collection-rights")
async def collection_rights(
    user: RagAdmin,
    service: JobsServiceDep,
    collection: Annotated[str, Query(min_length=1, max_length=255)],
    connection: Annotated[str | None, Query(max_length=128)] = None,
) -> dict[str, Any]:
    """The document rights of the jobs writing into a collection, from their last runs."""
    state, _config = await service.ingester()
    supported = state.usable and state.has(FEATURE_RIGHTS_PROVIDER)
    with _translated():
        view = await service.overview()
    jobs = [
        row
        for row in view.jobs
        if row.collection == collection and (connection is None or row.connection == connection)
    ]
    out: list[dict[str, Any]] = []
    for row in jobs:
        rights: dict[str, Any] | None = None
        if supported:
            try:
                rights = await service.client.job_rights(row.id)
            except IngestError:
                rights = None
        out.append(
            {
                "job_id": row.id,
                "source_title": row.source_title,
                "source_detail": row.source_detail,
                "source_ref": row.source_ref,
                "rights": rights,
            }
        )
    return {
        "supported": supported if state.reachable else None,
        "collection": collection,
        "jobs": out,
    }


# ---------------------------------------------------------------------------
# The connection registry
# ---------------------------------------------------------------------------


def registry_reason(reason: str) -> str:
    return {
        "no_role": _(
            "You need the administrator role of the connection registry to see its accounts."
        ),
        "not_connected": _(
            "This installation does not connect the manager with the connection registry yet. "
            "Credentials stay in the encrypted store of the RAG system."
        ),
        "certificate": _(
            "The manager cannot use its certificate for the connection registry. Its log names "
            "the cause."
        ),
        "unauthenticated": _("Your sign-in could not be passed on. Sign in again and retry."),
        "not_paired": _(
            "The manager may not call the connection registry: the pairing papaia-manager → "
            "papaia-connect is not active. An administrator checks it on the host with "
            "papaia-ctl pairing list."
        ),
        "exchange": _(
            "Keycloak could not pass the sign-in on to the connection registry. The log of the "
            "manager names the cause."
        ),
        "unreachable": _("The manager cannot reach the connection registry at its address."),
        "tls": _(
            "The TLS connection to the connection registry failed: one side does not accept the "
            "certificate of the other. The log of the manager names the cause."
        ),
        "closed": _(
            "The connection registry closed the connection without an answer. If it is running, "
            "it probably does not accept the certificate of the manager."
        ),
        "not_accepted": _(
            "The connection registry did not accept the sign-in the manager passed on. An "
            "administrator checks whether the registry admits papaia-manager."
        ),
        "unsupported": _(
            "The connection registry does not offer accounts of services. It needs "
            "papaia-connect 0.2.0 or later."
        ),
        "not_found": _("The account or target was not found in the connection registry."),
        "invalid": _("The connection registry refused the values."),
        "target_not_approved": _("The target is not approved, or no longer."),
        "four_eyes": _(
            "You proposed this target yourself. The four-eyes principle asks for another person."
        ),
        "state": _("Someone decided about this target in the meantime. Look at the list again."),
    }.get(reason, _("The connection registry does not answer."))


@router.get("/registry/accounts")
async def registry_accounts(
    user: RagAdmin,
    token: TokenDep,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    source_type: Annotated[str, Query(alias="type", max_length=32)] = "",
) -> dict[str, Any]:
    """The registry accounts the ingester can read, optionally only those for one source type.

    `available` is false (with `reason`) when the platform has no registry, the ingester does
    not read from one, or the person may not see its accounts.
    """
    state, _config = await service.ingester()
    owner = connect_service_account(settings.papaia_config_dir)
    base = {"owner": owner, "accounts": [], "targets": []}
    if not connect_registry.available(settings):
        return {**base, "available": False, "reason": _("No connection registry runs here.")}
    if not state.has(FEATURE_CONNECT_REGISTRY):
        return {
            **base,
            "available": False,
            "reason": _(
                "The ingester does not read credentials from the connection registry. It needs "
                "qdrant-ingest 1.3 or later with the address of the registry set."
            ),
        }
    if not connect_registry.connected(settings):
        return {**base, "available": False, "reason": registry_reason("not_connected")}
    cid = _cid()
    try:
        owned = await anyio.to_thread.run_sync(
            lambda: connect_registry.service_owned(settings, token, cid)
        )
        targets = await anyio.to_thread.run_sync(
            lambda: connect_registry.targets(settings, token, cid)
        )
    except connect_registry.ConnectError as exc:
        return {**base, "available": False, "reason": registry_reason(exc.reason)}
    if source_type:
        accounts = connect_registry.usable_accounts(owned, owner, source_type)
    else:
        accounts = tuple(a for a in owned.accounts if a.owner == f"service:{owner}")
    protocol = connect_registry.protocol_of(source_type) if source_type else None
    return {
        **base,
        "available": True,
        "reason": "",
        "owner_known": owner in owned.service_accounts,
        "accounts": [
            {
                "id": account.id,
                "label": account.label,
                "username": account.username,
                "protocol": account.target.protocol if account.target else "",
                "host": account.target.host if account.target else "",
            }
            for account in accounts
        ],
        "targets": [
            {
                "id": t.id,
                "protocol": t.protocol,
                "host": t.host,
                "port": t.port,
                "max_class": t.max_class,
                "class_title": data_classes.title(t.max_class) if t.max_class else "",
                "tls": t.tls,
            }
            for t in targets
            if t.state == "approved" and (protocol is None or t.protocol == protocol)
        ],
    }


@router.get("/secrets/{name}/move")
async def secret_move_plan(
    name: str, user: RagAdmin, service: JobsServiceDep
) -> dict[str, Any]:
    """Where a stored credential is used and whether it can move into the registry."""
    repo = service.catalog_repo
    plan = registry_move.plan(repo.snapshot().document, name)
    return {
        "name": name,
        "problem": plan.problem,
        "field": plan.field,
        "protocol": plan.protocol,
        "user": plan.user,
        "used_by": list(plan.used_by),
        "hosts": sorted({use.host for use in plan.uses if use.host}),
        "servers": [{"host": host, "port": port} for host, port in plan.servers],
    }


@router.post("/secrets/{name}/move")
async def move_secret(
    name: str,
    request: Request,
    body: MoveBody,
    user: RagAdmin,
    token: TokenDep,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Move a stored credential into the registry: account, references, then the local value."""
    verify_csrf(request)
    if not connect_registry.available(settings):
        raise HTTPException(status_code=409, detail=_("No connection registry runs here."))
    if not connect_registry.connected(settings):
        raise HTTPException(status_code=409, detail=registry_reason("not_connected"))
    cid = _cid()
    try:
        with _translated(name):
            account = await registry_move.move(
                service,
                settings,
                name,
                target=body.target,
                label=body.label,
                username=body.username,
                path=body.path,
                access_token=token,
                cid=cid,
                user=_user_id(user),
            )
    except connect_registry.ConnectError as exc:
        code = 403 if exc.reason == "no_role" else 422 if exc.reason == "invalid" else 502
        raise HTTPException(status_code=code, detail=registry_reason(exc.reason)) from exc
    return {"name": name, "account": account, "reference": f"${{connect:{account}}}"}

