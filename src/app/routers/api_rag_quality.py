"""REST API — the search test and the gold sets of a collection.

Every search goes through the search server with the signed-in person's own token
(`app.core.search_server`), so it finds what the chat finds for that person. The gold sets are
the manager's own files (`app.core.rag_eval`). A refusal of the server for one search (the data
class of the collection is above the route class, no grant) is an answer the page explains,
not an error; a server that cannot be asked at all is a 503.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from papaia_kit.correlation import new_correlation_id
from pydantic import BaseModel, Field

from app.auth.csrf import verify_csrf
from app.auth.oidc import OIDCClaims
from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core import data_classes, kit_audit, rag_eval
from app.core.audit import write_audit_entry
from app.core.search_server import Searcher, SearchRefused, SearchUnavailable
from app.i18n import N_
from app.i18n import gettext as _
from app.routers.rag_deps import RagAdmin

router = APIRouter(prefix="/api/v1/rag/quality")

UNAVAILABLE_TEXT = {
    "exchange": N_(
        "The manager could not sign in to the search server for you. Keycloak has to allow the "
        "manager to exchange the sign-in of the signed-in person for the search server."
    ),
    "unreachable": N_("The search server is not reachable (%(detail)s)."),
    "token_refused": N_("The search server refused the sign-in (%(detail)s)."),
    "failed": N_("The search server could not answer (%(detail)s)."),
    "unreadable": N_("The search server sent an answer the manager could not read."),
    "no_search": N_("This search server has no text search."),
}
REFUSAL_TEXT = {
    "class_exceeded": N_(
        "The search server refused the collection: its data class is above the route class of "
        "the request. The chat gets the same answer on a route of that class."
    ),
    "denied": N_("The search server refused the search: you hold no grant on this collection."),
    "client_denied": N_(
        "The search server does not release its search to the manager's client. Name the "
        "manager's client with the effect r in the search server's client effects "
        "(RBAC_CLIENT_EFFECTS, for example papaia-manager=r)."
    ),
    "not_found": N_("The search server does not know this collection."),
    "error": N_("The search server could not run the search: %(detail)s"),
}


def unavailable_text(exc: SearchUnavailable) -> str:
    template = _(UNAVAILABLE_TEXT.get(exc.code, UNAVAILABLE_TEXT["failed"]))
    return template % {"detail": exc.detail or exc.code} if "%(" in template else template


def refusal_text(code: str, detail: str = "") -> str:
    template = _(REFUSAL_TEXT.get(code, REFUSAL_TEXT["error"]))
    return template % {"detail": detail or code} if "%(" in template else template


async def person_token(request: Request) -> str:
    try:
        return await user_access_token(request)
    except UserTokenUnavailable:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=_("session expired")
        ) from None


TokenDep = Annotated[str, Depends(person_token)]


def correlation_id() -> str:
    return kit_audit.current_binding().correlation_id or new_correlation_id()


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


def _route_class(value: str | None) -> str | None:
    if not value:
        return None
    if value not in data_classes.scale():
        raise HTTPException(status_code=422, detail=_("Not a data class of the platform."))
    return value


def _collection(name: str) -> str:
    if not rag_eval.valid_name(name):
        raise HTTPException(status_code=422, detail=_("Not a valid collection name."))
    return name


class SearchBody(BaseModel):
    collection: str = Field(min_length=1, max_length=255)
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=10, ge=1, le=50)
    # The route class the request names (`X-Papaia-Route-Class`); none is what the chat sends.
    route_class: str | None = Field(default=None, max_length=32)


class GoldItemBody(BaseModel):
    question: str = Field(default="", max_length=2000)
    expected: list[str] = Field(default_factory=list, max_length=20)


class GoldBody(BaseModel):
    items: list[GoldItemBody] = Field(default_factory=list, max_length=200)


class GoldRunBody(BaseModel):
    k: int = Field(default=rag_eval.DEFAULT_K, ge=1, le=rag_eval.MAX_K)
    route_class: str | None = Field(default=None, max_length=32)


@router.post("/search")
async def search(
    request: Request,
    body: SearchBody,
    user: RagAdmin,
    token: TokenDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """What the search server returns for a question, with the person's rights."""
    verify_csrf(request)
    collection = _collection(body.collection)
    route_class = _route_class(body.route_class)
    answer: dict[str, Any] = {"collection": collection, "route_class": route_class, "hits": []}
    try:
        async with Searcher(settings, token, correlation_id(), route_class) as searcher:
            hits = await searcher.search(collection, body.query.strip(), body.limit)
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail=unavailable_text(exc)) from None
    except SearchRefused as exc:
        return {**answer, "refusal": {"code": exc.code, "text": refusal_text(exc.code, exc.detail)}}
    return {**answer, "hits": [hit.as_dict() for hit in hits]}


@router.get("/gold/{collection}")
async def gold_set(
    collection: str,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    try:
        return rag_eval.load(settings.papaia_config_dir, _collection(collection))
    except rag_eval.GoldSetError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.put("/gold/{collection}")
async def save_gold_set(
    collection: str,
    request: Request,
    body: GoldBody,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    verify_csrf(request)
    name = _collection(collection)
    try:
        items = rag_eval.parse_items(item.model_dump() for item in body.items)
        saved = rag_eval.save_items(settings.papaia_config_dir, name, items, by=_user_id(user))
    except rag_eval.GoldSetError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.eval.gold.update",
        target=name,
        params={"questions": len(items)},
    )
    return saved


@router.post("/gold/{collection}/run")
async def run_gold_set(
    collection: str,
    request: Request,
    body: GoldRunBody,
    user: RagAdmin,
    token: TokenDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Ask every question of the gold set and record Hit@k and MRR."""
    verify_csrf(request)
    name = _collection(collection)
    route_class = _route_class(body.route_class)
    items = rag_eval.items_of(settings.papaia_config_dir, name)
    if not items:
        raise HTTPException(status_code=409, detail=_("The gold set has no questions yet."))
    if not any(item.expected for item in items):
        raise HTTPException(
            status_code=409, detail=_("No question of the gold set names an expected document.")
        )
    try:
        async with Searcher(settings, token, correlation_id(), route_class) as searcher:
            results = await rag_eval.evaluate(searcher.search, name, items)
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail=unavailable_text(exc)) from None
    metrics = rag_eval.metrics_of(results, body.k)
    run = rag_eval.record_run(
        settings.papaia_config_dir,
        name,
        metrics,
        results,
        by=_user_id(user),
        route_class=route_class,
    )
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.eval.gold.run",
        target=name,
        params={**metrics.as_dict(), "route_class": route_class},
    )
    return {
        "run": run,
        "metrics": metrics.as_dict(),
        "results": [
            {**result.as_dict(), "error_text": refusal_text(result.error) if result.error else ""}
            for result in results
        ],
    }
