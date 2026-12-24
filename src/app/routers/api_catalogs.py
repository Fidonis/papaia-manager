"""REST API — catalog CRUD and refresh jobs.

With a core that attaches catalogs (ADR 0049, app.core.core_catalogs), adding, attaching,
confirming, refreshing and deleting a catalog runs `papaia-ctl catalog`. A change the core wants
confirmed is answered with 409 and `detail.proposal`, what it would accept; the same request with
`accept` set to the proposal's `confirmation` accepts exactly that.
"""
from __future__ import annotations

from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, field_validator

from app.auth.csrf import verify_csrf
from app.auth.deps import AdminUser
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import core_catalogs
from app.core.addon_upgrades import invalidate_outdated_count
from app.core.audit import redact_params, write_audit_entry
from app.core.catalog_refresh import MANUAL, forget, record_result, short_error
from app.core.catalogs import (
    Catalog,
    load_registry,
    refresh_catalog_clone,
    save_registry,
    validate_catalog_name,
    validate_catalog_url,
    validate_local_path,
    validate_ref,
)
from app.core.core_catalogs import CatalogCommandError, Outcome
from app.core.jobs import JobContext
from app.core.module_source import SUITE_CATALOG
from app.i18n import gettext as _
from app.routers.stack_guard import require_idle_stack

router = APIRouter(prefix="/api/v1/catalogs")


class CatalogCreateBody(BaseModel):
    name: str
    type: Literal["git", "local"]
    url: str | None = None
    path: str | None = None
    ref: str = "main"
    enabled: bool = True
    auto_refresh: bool = True
    token: str | None = None
    token_env: str | None = None
    username: str = "x-access-token"
    # The publisher's PEM public key, and the hash of what was shown; core 1.15.0 and newer.
    key: str | None = None
    accept: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        validate_catalog_name(v)
        return v


class CatalogUpdateBody(BaseModel):
    url: str | None = None
    ref: str | None = None
    enabled: bool | None = None
    auto_refresh: bool | None = None
    token: str | None = None
    path: str | None = None


class AttachBody(BaseModel):
    accept: str | None = None
    key: str | None = None


class ConfirmBody(BaseModel):
    # Another branch or publisher key; left out, the accepted ones stay.
    accept: str | None = None
    key: str | None = None
    ref: str | None = None


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


@router.get("")
async def list_catalogs(
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> list[dict[str, Any]]:
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    registry = load_registry(settings.papaia_config_dir)
    return [_catalog_summary(c) for c in registry.catalogs]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_catalog(
    request: Request,
    body: CatalogCreateBody,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    verify_csrf(request)
    if body.type == "git":
        if not body.url:
            raise HTTPException(status_code=400, detail=_("url is required for git catalogs"))
        validate_catalog_url(body.url)
        validate_ref(body.ref)
    else:
        if not body.path:
            raise HTTPException(status_code=400, detail=_("path is required for local catalogs"))
        validate_local_path(body.path, settings.papaia_workspace_dir)

    registry = load_registry(settings.papaia_config_dir)
    if any(c.name == body.name for c in registry.catalogs):
        raise HTTPException(status_code=409, detail=_(
            "catalog %(name)r already exists"
        ) % {"name": body.name})

    catalog = Catalog(
        name=body.name,
        type=body.type,
        url=body.url,
        ref=body.ref,
        path=body.path,
        enabled=body.enabled,
        auto_refresh=body.auto_refresh,
    )
    attached = core_catalogs.core_supports_catalogs(settings.papaia_workspace_dir)
    if attached:
        await require_idle_stack()
        await _attach(settings, catalog, key=body.key, accept=body.accept)
        # Loaded again: the request has waited for papaia-ctl meanwhile.
        registry = load_registry(settings.papaia_config_dir)
        registry.catalogs = [c for c in registry.catalogs if c.name != body.name]
    registry.catalogs.append(catalog)
    save_registry(settings.papaia_config_dir, registry)
    if attached:
        await core_catalogs.sync_attached(
            settings.papaia_config_dir, settings.papaia_workspace_dir
        )
        catalog = _find(settings, body.name)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="catalog-create",
        target=body.name,
        params=redact_params(
            {
                "type": body.type,
                "url": body.url,
                "ref": body.ref,
                "enabled": body.enabled,
                "auto_refresh": body.auto_refresh,
                "path": body.path,
                "accept": body.accept if attached else None,
            }
        ),
    )
    return _catalog_summary(catalog)


@router.post("/{name}/attach")
async def attach_catalog(
    name: str,
    request: Request,
    body: AttachBody,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Attach a catalog the manager already lists to the core."""
    verify_csrf(request)
    _require_core_catalogs(settings)
    await require_idle_stack()
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    catalog = _find(settings, name)
    if catalog.core is not None:
        raise HTTPException(status_code=409, detail=_(
            "catalog %(name)r is attached already"
        ) % {"name": name})
    await _attach(settings, catalog, key=body.key, accept=body.accept)
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    forget(settings.papaia_config_dir, name)
    invalidate_outdated_count()
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="catalog-attach",
        target=name,
        params=redact_params({"url": catalog.url, "path": catalog.path, "accept": body.accept}),
    )
    return _catalog_summary(_find(settings, name))


@router.post("/{name}/confirm")
async def confirm_catalog(
    name: str,
    request: Request,
    body: ConfirmBody,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Take over what an attached catalog changed, `papaia-ctl catalog confirm`."""
    verify_csrf(request)
    _require_core_catalogs(settings)
    await require_idle_stack()
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    catalog = _find(settings, name)
    if catalog.core is None:
        raise HTTPException(status_code=409, detail=_(
            "catalog %(name)r is not attached"
        ) % {"name": name})
    if body.ref is not None:
        validate_ref(body.ref)
    outcome = await _core(core_catalogs.confirm(
        name,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
        ref=body.ref,
        key=body.key,
        accept=body.accept,
    ))
    _refuse_unconfirmed(outcome)
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    if outcome.status == "unchanged":
        # Looked at just now with nothing to confirm: the note of an earlier refresh is over.
        record_result(settings.papaia_config_dir, name, trigger=MANUAL, at=datetime.now(UTC))
    if outcome.status == "updated":
        forget(settings.papaia_config_dir, name)
        invalidate_outdated_count()
        write_audit_entry(
            settings.papaia_config_dir,
            user=_user_id(user),
            action="catalog-confirm",
            target=name,
            params=redact_params({"ref": body.ref, "accept": body.accept}),
        )
    return {"status": outcome.status, "catalog": _catalog_summary(_find(settings, name))}


@router.put("/{name}")
async def update_catalog(
    name: str,
    request: Request,
    body: CatalogUpdateBody,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    verify_csrf(request)
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    registry = load_registry(settings.papaia_config_dir)
    catalog = next((c for c in registry.catalogs if c.name == name), None)
    if catalog is None:
        raise HTTPException(
            status_code=404,
            detail=_("catalog %(name)r not found") % {"name": name},
        )
    if catalog.core is not None:
        _keep_source(catalog, body)

    changed: dict[str, Any] = {}
    source_before = (catalog.url, catalog.ref)
    if body.url is not None:
        validate_catalog_url(body.url)
        catalog.url = body.url
        changed["url"] = body.url
    if body.ref is not None:
        validate_ref(body.ref)
        catalog.ref = body.ref
        changed["ref"] = body.ref
    if body.enabled is not None:
        catalog.enabled = body.enabled
        changed["enabled"] = body.enabled
    if body.auto_refresh is not None:
        catalog.auto_refresh = body.auto_refresh
        changed["auto_refresh"] = body.auto_refresh
    if body.path is not None:
        validate_local_path(body.path, settings.papaia_workspace_dir)
        catalog.path = body.path
        changed["path"] = body.path

    save_registry(settings.papaia_config_dir, registry)
    if (catalog.url, catalog.ref) != source_before:
        # The recorded fetch was of the former source.
        forget(settings.papaia_config_dir, name)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="catalog-update",
        target=name,
        params=redact_params(changed),
    )
    return _catalog_summary(catalog)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_catalog(
    name: str,
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    verify_csrf(request)
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    catalog = _find(settings, name)
    if catalog.core is not None and core_catalogs.core_supports_catalogs(
        settings.papaia_workspace_dir
    ):
        await require_idle_stack()
        # Refused while add-ons of the catalog are installed; the entry stays then.
        await _core(core_catalogs.detach(
            name,
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        ))
    registry = load_registry(settings.papaia_config_dir)
    registry.catalogs = [c for c in registry.catalogs if c.name != name]
    save_registry(settings.papaia_config_dir, registry)
    forget(settings.papaia_config_dir, name)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="catalog-delete",
        target=name,
    )


@router.post("/{name}/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_catalog(
    name: str,
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, str]:
    verify_csrf(request)
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    registry = load_registry(settings.papaia_config_dir)
    catalog = next((c for c in registry.catalogs if c.name == name), None)
    if catalog is None:
        raise HTTPException(
            status_code=404,
            detail=_("catalog %(name)r not found") % {"name": name},
        )
    if catalog.core is not None:
        # `papaia-ctl catalog refresh` changes what the core holds.
        await require_idle_stack()

    from app.main import _job_queue  # noqa: PLC0415

    if _job_queue is None:
        raise HTTPException(status_code=503, detail=_("job queue not initialized"))

    _catalog = catalog
    _username = user.preferred_username or user.sub

    async def _callback(ctx: JobContext) -> None:
        if _catalog.core is not None:
            await _refresh_attached(ctx, _catalog, settings)
        elif _catalog.type == "local":
            ctx.log("[info] local catalog — no git refresh needed")
        else:
            ctx.log(f"[info] refreshing catalog {_catalog.name!r} from {_catalog.url}")
            try:
                lines = await refresh_catalog_clone(_catalog, settings.papaia_workspace_dir)
            except Exception as exc:
                # Recorded for the Catalogs page; the job still fails, as before.
                record_result(
                    settings.papaia_config_dir,
                    _catalog.name,
                    trigger=MANUAL,
                    at=datetime.now(UTC),
                    error=short_error(exc),
                )
                raise
            record_result(
                settings.papaia_config_dir, _catalog.name, trigger=MANUAL, at=datetime.now(UTC)
            )
            for line in lines:
                ctx.log(line)
            invalidate_outdated_count()
            ctx.log("[info] done")
        write_audit_entry(
            settings.papaia_config_dir,
            user=_username,
            action="catalog-refresh",
            target=name,
            params=redact_params({"url": _catalog.url}) if _catalog.url else None,
            job_id=ctx.job.id,
        )

    job = await _job_queue.enqueue(
        action="catalog:refresh",
        target=name,
        user=_username,
        callback=_callback,
    )
    return {"job_id": job.id, "status": "queued"}


async def _refresh_attached(ctx: JobContext, catalog: Catalog, settings: Settings) -> None:
    """`papaia-ctl catalog refresh`: the core takes over what needs no confirmation."""
    ctx.log(f"[ctl] papaia-ctl catalog refresh {catalog.name}")
    try:
        outcome = await core_catalogs.refresh(
            catalog.name,
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        )
    except CatalogCommandError as exc:
        record_result(
            settings.papaia_config_dir,
            catalog.name,
            trigger=MANUAL,
            at=datetime.now(UTC),
            error=short_error(exc),
        )
        raise
    pending = None
    if outcome.status == "confirmation_required":
        pending = ", ".join(str(r) for r in outcome.document.get("reasons") or [])
        ctx.log(f"[warn] nothing was changed; confirm on the Catalogs page: {pending}")
    for line in outcome.document.get("changes") or []:
        ctx.log(f"[info] {line}")
    for warning in outcome.document.get("warnings") or []:
        ctx.log(f"[warn] {warning}")
    record_result(
        settings.papaia_config_dir,
        catalog.name,
        trigger=MANUAL,
        at=datetime.now(UTC),
        pending=pending,
    )
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    invalidate_outdated_count()
    ctx.log("[info] done")


def _require_core_catalogs(settings: Settings) -> None:
    if not core_catalogs.core_supports_catalogs(settings.papaia_workspace_dir):
        raise HTTPException(status_code=409, detail=_(
            "Attaching catalogs needs papAIa core %(version)s or newer."
        ) % {"version": core_catalogs.MIN_CORE_VERSION})


def _find(settings: Settings, name: str) -> Catalog:
    registry = load_registry(settings.papaia_config_dir)
    catalog = next((c for c in registry.catalogs if c.name == name), None)
    if catalog is None:
        raise HTTPException(
            status_code=404,
            detail=_("catalog %(name)r not found") % {"name": name},
        )
    return catalog


async def _core[T](call: Awaitable[T]) -> T:
    """A `papaia-ctl catalog` call; its refusal is the answer of the request."""
    try:
        return await call
    except CatalogCommandError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _refuse_unconfirmed(outcome: Outcome) -> None:
    if outcome.status == "confirmation_required":
        raise HTTPException(status_code=409, detail={
            "message": _("Nothing was changed: the catalog has to be confirmed."),
            "proposal": outcome.document,
        })


async def _attach(
    settings: Settings, catalog: Catalog, *, key: str | None, accept: str | None
) -> None:
    """`papaia-ctl catalog add` for `catalog`; 409 with the proposal until `accept` is the
    hash of what it would accept."""
    # Attached as a catalog of its own, the modules would be refused as names of the platform.
    if catalog.name == SUITE_CATALOG:
        raise HTTPException(status_code=409, detail=_(
            "The catalog of the modules belongs to the platform and is not attached."
        ))
    git = catalog.type == "git"
    outcome = await _core(core_catalogs.add(
        (catalog.url if git else catalog.path) or "",
        name=catalog.name,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
        ref=catalog.ref if git else None,
        key=key,
        token_env=catalog.auth.token_env if catalog.auth else None,
        accept=accept,
    ))
    _refuse_unconfirmed(outcome)


def _keep_source(catalog: Catalog, body: CatalogUpdateBody) -> None:
    """Where an attached catalog comes from is the core's to change: a branch or a key with
    `confirm`, another address by deleting and adding it again."""
    changed = [
        value
        for value, current in (
            (body.url, catalog.url), (body.ref, catalog.ref), (body.path, catalog.path)
        )
        if value is not None and value != current
    ]
    if changed:
        raise HTTPException(status_code=409, detail=_(
            "An attached catalog keeps its source. Change its branch with Review changes, or "
            "delete it and add it again."
        ))


def _catalog_summary(c: Catalog) -> dict[str, Any]:
    d: dict[str, Any] = {
        "name": c.name,
        "type": c.type,
        "enabled": c.enabled,
    }
    if c.type == "git":
        d["url"] = c.url
        d["ref"] = c.ref
        d["auto_refresh"] = c.auto_refresh
        if c.auth:
            d["auth"] = {"token_env": c.auth.token_env, "username": c.auth.username}
    else:
        d["path"] = c.path
    d["attached"] = c.core is not None
    if c.core is not None:
        d["content"] = c.core.content
        d["publisher"] = c.core.publisher
        d["key"] = c.core.key
        d["namespaces"] = list(c.core.namespaces)
    return d
