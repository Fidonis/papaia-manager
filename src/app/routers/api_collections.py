"""REST API — Qdrant collections of the RAG system and their access roles.

Every route works on the connection named by the `connection` query parameter (the
default connection when it is absent), through `get_store`.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.auth.csrf import verify_csrf
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import data_classes, rag_collections_file
from app.core.audit import redact_params, write_audit_entry
from app.core.ingest.jobs_service import JobsService
from app.core.ingest.sources_service import FEATURE_NAMED_SOURCES
from app.core.qdrant import QdrantError, QdrantUnavailable
from app.core.rag_collections import (
    CollectionExists,
    CollectionNotFound,
    CollectionStore,
    InvalidInput,
    LoweringNotConfirmed,
    RoleGrant,
)
from app.i18n import gettext as _
from app.routers.rag_deps import HttpTransport, JobsServiceDep, RagAdmin, get_store

router = APIRouter(prefix="/api/v1/rag/collections")


async def _tell_the_map(
    settings: Settings, user: OIDCClaims, store: CollectionStore, transport: Any
) -> None:
    """Bring `platform/rag-collections.json` of the knowledge map up to date after a change
    of grants or a class. Never raises: the change has happened.

    The file describes the integrated Qdrant alone (the one whose roles are enforced, under
    whatever connection name): after a change on another one nothing reads the integrated
    one."""
    if not store.roles_enforced:
        return
    from app.main import _job_queue  # noqa: PLC0415 - set when the app starts

    await rag_collections_file.refresh(
        settings,
        queue=_job_queue,
        user=_user_id(user),
        after_change=True,
        transport=transport,
    )


class RoleBody(BaseModel):
    role: str
    access: Literal["r", "rw"] = "r"


class CollectionCreateBody(BaseModel):
    name: str
    vector_size: int
    # The model the ingester will embed with. Empty means "not known yet": the
    # ingester records it on its first run.
    embedding_model: str | None = None
    roles: list[RoleBody] = Field(default_factory=list)
    # The class of the platform's scale the content belongs to (`_collection_meta`).
    data_class: str = data_classes.DEFAULT


class RolesBody(BaseModel):
    roles: list[RoleBody]


class IdentityBody(BaseModel):
    # Filter the collection by the caller's persons and groups (the MCP server's marker on
    # every grant of the collection).
    on: bool


class DataClassBody(BaseModel):
    data_class: str
    # A lower class lets the content reach callers it did not reach before, so it is
    # written only when the page asked the person first and says so.
    confirm_lower: bool = False


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


def _grants(roles: list[RoleBody]) -> list[RoleGrant]:
    return [RoleGrant(item.role, item.access) for item in roles]


def _roles_param(roles: list[RoleBody]) -> list[dict[str, str]]:
    return [{"role": item.role.strip(), "access": item.access} for item in roles]


@contextmanager
def _translated(name: str = "") -> Iterator[None]:
    """Answer a store failure with the status code the other admin routes use."""
    try:
        yield
    except InvalidInput as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CollectionExists as exc:
        raise HTTPException(
            status_code=409, detail=_("collection %(name)r already exists") % {"name": name}
        ) from exc
    except CollectionNotFound as exc:
        raise HTTPException(status_code=404, detail=_(
            "collection %(name)r not found"
        ) % {"name": name}) from exc
    except LoweringNotConfirmed as exc:
        raise HTTPException(
            status_code=409,
            detail=_(
                "lowering the data class of %(name)r from %(current)s to %(wanted)s has to be "
                "confirmed"
            ) % {"name": name, "current": exc.current, "wanted": exc.wanted},
        ) from exc
    except QdrantUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except QdrantError as exc:
        raise HTTPException(
            status_code=502,
            detail=_("Qdrant: %(detail)s") % {"detail": exc.detail},
        ) from exc


async def _require_class_kept(service: JobsService, data_class: str) -> None:
    """Refuse a class above the default when the ingester would drop it again.

    qdrant-ingest before 1.4.0 rewrites a collection's `_collection_meta` point as a whole on
    every run, without `data_class`; the collection would count as `internal` afterwards and
    its text could go to a model cleared for less than it was recorded as. The ingester does
    not report that ability by itself, so a feature of the same release stands for it.
    """
    if not data_classes.is_known(data_class):
        return  # the store refuses it with its own message
    if data_classes.rank(data_class) <= data_classes.rank(data_classes.DEFAULT):
        return
    state, _report = await service.ingester()
    if not state.has(FEATURE_NAMED_SOURCES):
        raise HTTPException(
            status_code=409,
            detail=_(
                "A data class above internal needs qdrant-ingest 1.4.0 or later and a running "
                "ingester; an older one removes the class at its next run."
            ),
        )


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_collection(
    request: Request,
    body: CollectionCreateBody,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
    jobs: JobsServiceDep,
    transport: HttpTransport,
) -> dict[str, Any]:
    verify_csrf(request)
    await _require_class_kept(jobs, body.data_class)
    with _translated(body.name):
        await store.create(
            body.name,
            body.vector_size,
            body.embedding_model,
            _grants(body.roles),
            data_class=body.data_class,
        )
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.collection.create",
        target=body.name,
        params=redact_params(
            {
                "connection": store.connection,
                "vector_size": body.vector_size,
                "embedding_model": (body.embedding_model or "").strip() or None,
                "roles": _roles_param(body.roles),
                "data_class": body.data_class,
            }
        ),
    )
    await _tell_the_map(settings, user, store, transport)
    return {"name": body.name, "vector_size": body.vector_size, "data_class": body.data_class}


@router.put("/{name}/roles")
async def set_roles(
    name: str,
    request: Request,
    body: RolesBody,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
    transport: HttpTransport,
) -> dict[str, Any]:
    verify_csrf(request)
    with _translated(name):
        await store.set_roles(name, _grants(body.roles))
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.collection.roles.update",
        target=name,
        params=redact_params(
            {"connection": store.connection, "roles": _roles_param(body.roles)}
        ),
    )
    await _tell_the_map(settings, user, store, transport)
    return {"name": name, "roles": _roles_param(body.roles)}


@router.put("/{name}/data-class")
async def set_data_class(
    name: str,
    request: Request,
    body: DataClassBody,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
    jobs: JobsServiceDep,
    transport: HttpTransport,
) -> dict[str, Any]:
    verify_csrf(request)
    await _require_class_kept(jobs, body.data_class)
    with _translated(name):
        previous = await store.set_data_class(
            name, body.data_class, confirm_lower=body.confirm_lower
        )
    if previous != body.data_class:
        write_audit_entry(
            settings.papaia_config_dir,
            user=_user_id(user),
            action="rag.collection.data_class.update",
            target=name,
            params={
                "connection": store.connection,
                "from": previous,
                "to": body.data_class,
                "lowered": data_classes.rank(body.data_class) < data_classes.rank(previous),
            },
        )
    if previous != body.data_class:
        await _tell_the_map(settings, user, store, transport)
    return {"name": name, "data_class": body.data_class, "previous": previous}


@router.put("/{name}/identity-filter")
async def set_identity_filter(
    name: str,
    request: Request,
    body: IdentityBody,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    """Switch the identity filter of a collection by marking its grants (qdrant-mcp-rbac 0.7)."""
    verify_csrf(request)
    with _translated(name):
        previous = await store.set_identity_filter(name, body.on)
    if previous != body.on:
        write_audit_entry(
            settings.papaia_config_dir,
            user=_user_id(user),
            action="rag.collection.identity_filter.update",
            target=name,
            params={"connection": store.connection, "from": previous, "to": body.on},
        )
    return {"name": name, "on": body.on, "previous": previous}


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_collection(
    name: str,
    request: Request,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
    transport: HttpTransport,
) -> Response:
    verify_csrf(request)
    with _translated(name):
        await store.delete(name)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.collection.delete",
        target=name,
        params={"connection": store.connection},
    )
    await _tell_the_map(settings, user, store, transport)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/operator-grant")
async def sync_operator_grant(
    request: Request,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, bool]:
    """Write the ingest operator's global grant if it is missing."""
    verify_csrf(request)
    with _translated():
        written = await store.ensure_operator_grant()
    if written:
        write_audit_entry(
            settings.papaia_config_dir,
            user=_user_id(user),
            action="rag.collection.operator-grant",
            target="*",
            params={"connection": store.connection},
        )
    return {"written": written}
