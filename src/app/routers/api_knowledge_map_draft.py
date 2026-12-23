"""REST API — a drafted map entry for a collection (`app.core.knowledge_map_draft`).

The Collections page links to `/knowledge-map?draft_collection=<name>`; the map page asks this
route for a draft and opens it in the entry editor, where it is probed and saved only after the
administrator confirmed it. This route stores nothing.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth.csrf import verify_csrf
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import knowledge_map as km
from app.core import knowledge_map_draft as draft
from app.core import knowledge_map_entries as entries
from app.core import model_client
from app.core.audit import write_audit_entry
from app.core.rag_collections import CollectionStore
from app.core.search_server import Searcher, SearchRefused, SearchUnavailable
from app.i18n import current_locale
from app.i18n import gettext as _
from app.routers.api_rag_quality import TokenDep, correlation_id, refusal_text, unavailable_text
from app.routers.rag_deps import RagAdmin, get_store

router = APIRouter(prefix="/api/v1/knowledge-map")


class DraftBody(BaseModel):
    collection: str = Field(min_length=1, max_length=255)


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


def _exists(config_dir: str, entry_id: str) -> bool:
    try:
        entries.form(config_dir, entry_id)
    except km.KnowledgeMapError:
        return False
    return True


@router.post("/drafts/collection")
async def draft_for_collection(
    request: Request,
    body: DraftBody,
    user: RagAdmin,
    token: TokenDep,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    """A drafted entry for a collection of the default connection; nothing is stored."""
    verify_csrf(request)
    entry_id = draft.entry_id_for(body.collection)
    if entry_id is None:
        raise HTTPException(
            status_code=422,
            detail=_("The name of the collection cannot be an entry id of the map."),
        )
    view = await store.snapshot()
    if not view.available:
        # Document text goes to the model: without the recorded class nothing is sent.
        raise HTTPException(
            status_code=503,
            detail=_(
                "The data class of the collection cannot be read, so no text is sent to a model."
            ),
        )
    info = next((c for c in view.collections if c.name == body.collection), None)
    if info is None:
        raise HTTPException(status_code=404, detail=_("The collection does not exist."))
    data_class = info.data_class
    gate = model_client.gate(settings, data_class)
    if not gate.usable:
        raise HTTPException(status_code=409, detail=gate.reason)
    try:
        async with Searcher(settings, token, correlation_id(), data_class) as searcher:
            found = await draft.sample(searcher, info.name)
    except SearchUnavailable as exc:
        raise HTTPException(status_code=503, detail=unavailable_text(exc)) from None
    except SearchRefused as exc:
        raise HTTPException(status_code=409, detail=refusal_text(exc.code, exc.detail)) from None
    if not found.excerpts:
        raise HTTPException(
            status_code=409,
            detail=_("The search server shows you no text of this collection to describe."),
        )
    try:
        answer = await model_client.chat(
            settings, data_class, draft.messages(info.name, found, str(current_locale()))
        )
    except model_client.ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.text) from exc
    try:
        drafted = draft.draft_from(answer)
    except draft.NoDraft:
        raise HTTPException(
            status_code=502, detail=_("The model's answer holds no usable draft.")
        ) from None
    # The map shows an entry without required roles to everyone, so a collection no role is
    # granted on (only people or groups, or nobody) is drafted for the operator role.
    roles = sorted(g.role for g in info.grants if g.holder_type == "role")
    if not roles and view.operator_role:
        roles = [view.operator_role]
    fields = draft.entry_fields(info.name, drafted, roles)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="knowledge_map.draft",
        target=entry_id,
        params={
            "model": gate.alias,
            "data_class": data_class,
            "documents": found.documents,
            "excerpts": len(found.excerpts),
            "topics": len(fields.get("topics") or []),
            "questions": len(fields.get("example_queries") or []),
        },
    )
    return {
        "collection": info.name,
        "entry_id": entry_id,
        "exists": _exists(settings.papaia_config_dir, entry_id),
        "data_class": data_class,
        "model": gate.alias,
        "sampled": {"documents": found.documents, "excerpts": len(found.excerpts)},
        "fields": fields,
    }
