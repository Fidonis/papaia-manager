"""HTML pages — the RAG overview and the search test of a collection.

The overview reads the collections of one connection and the jobs of the ingester and shows
them side by side: one row per collection and the files that failed across all jobs. Like the
other RAG pages it is a thin page that loads its body from a partial; a retry is a run of the
job and goes through the job API (`api_ingest_jobs`).

The search test page lists the collections of the integrated Qdrant and asks the search server
whether it can search for the signed-in person; the searches and the gold sets themselves go
through the JSON API (`api_rag_quality`).
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse

from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core import data_classes, rag_eval, rag_overview
from app.core.rag import rag_backend
from app.core.rag_collections import CollectionStore
from app.core.search_server import SEARCH_TOOL, Searcher, SearchRefused, SearchUnavailable
from app.core.vectordb.service import DEFAULT_NAME as DEFAULT_CONNECTION
from app.i18n import gettext
from app.routers.api_rag_quality import (
    correlation_id,
    refusal_text,
    unavailable_text,
)
from app.routers.rag_deps import ConnectionServiceDep, JobsServiceDep, RagAdmin, get_store
from app.routers.ui import _ctx, _no_store
from app.routers.ui_ingest import FILE_STATUS_TEXT
from app.templating import templates as _templates

router = APIRouter()


def _connection_options(service: ConnectionServiceDep) -> list[str]:
    service.ensure_default()
    state = service.state()
    options = [view.name for view in state.connections if view.collections]
    if DEFAULT_CONNECTION not in options:
        options.insert(0, DEFAULT_CONNECTION)
    return options


def _status_text() -> dict[str, str]:
    return {key: gettext(text) for key, text in FILE_STATUS_TEXT.items()}


@router.get("/rag/overview", response_class=HTMLResponse)
async def overview_page(
    request: Request,
    user: RagAdmin,
    service: ConnectionServiceDep,
    connection: Annotated[str, Query(max_length=64)] = DEFAULT_CONNECTION,
) -> HTMLResponse:
    """Every collection of a connection with the state of the jobs writing into it."""
    options = _connection_options(service)
    selected = connection if connection in options else DEFAULT_CONNECTION
    return _templates.TemplateResponse(
        request,
        "rag_overview.html",
        _ctx(
            request,
            user,
            connection_options=options,
            selected_connection=selected,
            default_connection=DEFAULT_CONNECTION,
        ),
    )


@router.get("/partials/rag/overview", response_class=HTMLResponse)
async def partial_overview(
    request: Request,
    user: RagAdmin,
    jobs: JobsServiceDep,
    store: Annotated[CollectionStore, Depends(get_store)],
) -> HTMLResponse:
    collections = await store.snapshot()
    view = await rag_overview.build(jobs, collections)
    extra: dict[str, Any] = {"view": view, "status_text": _status_text(), "tz": jobs.timezone()}
    return _no_store(
        _templates.TemplateResponse(
            request, "partials/rag_overview_body.html", _ctx(request, user, **extra)
        )
    )


async def search_status(
    settings: Settings, request: Request, route_class: str | None = None
) -> tuple[bool, str]:
    """Whether the search server can run a text search for this person, and why not."""
    try:
        token = await user_access_token(request)
    except UserTokenUnavailable:
        return False, gettext("session expired")
    try:
        async with Searcher(settings, token, correlation_id(), route_class) as searcher:
            tools = await searcher.tools()
    except SearchUnavailable as exc:
        return False, unavailable_text(exc)
    except SearchRefused as exc:
        return False, refusal_text(exc.code, exc.detail)
    if SEARCH_TOOL not in tools:
        return False, unavailable_text(SearchUnavailable("no_search"))
    return True, ""


@router.get("/rag/search", response_class=HTMLResponse)
async def search_page(
    request: Request,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    service: ConnectionServiceDep,
    store: Annotated[CollectionStore, Depends(get_store)],
    collection: Annotated[str, Query(max_length=255)] = "",
) -> HTMLResponse:
    """The search test and the gold set of a collection of the integrated Qdrant.

    The search server reads the integrated Qdrant only, so the page works on the default
    connection and says so when that connection points elsewhere.
    """
    service.ensure_default()
    integrated = service.resolve(DEFAULT_CONNECTION).integrated
    view = await store.snapshot()
    system = rag_backend(settings.papaia_config_dir).system_collections
    collections = [
        {"name": info.name, "data_class": info.data_class, "title": info.data_class_title}
        for info in view.collections
        if info.name not in system and not info.name.startswith("_")
    ]
    names = [entry["name"] for entry in collections]
    selected = collection if collection in names else (names[0] if names else "")
    available, reason = await search_status(settings, request)
    values = {
        "collections": collections,
        "collection": selected,
        "classes": [
            {"id": name, "title": data_classes.title(name)} for name in data_classes.scale()
        ],
        "available": available,
        "reason": reason,
        "k": rag_eval.DEFAULT_K,
        "maxK": rag_eval.MAX_K,
    }
    return _templates.TemplateResponse(
        request,
        "rag_search.html",
        _ctx(
            request,
            user,
            values=values,
            collections_reason=view.reason if not view.available else "",
            integrated=integrated,
            available=available,
            reason=reason,
        ),
    )
