"""REST API — the tuning wizard of a job (`app.core.rag_tuning`).

Offered when the ingester announces the features `chunk_preview` and `sandbox`, for a job on
the default connection (the search server reads the integrated Qdrant only). The browser starts
a session, calls `step` until it is done, and may then ask the model for an explanation and
apply the variant it chooses to the job.
"""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.auth.csrf import verify_csrf
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import model_client, rag_eval, rag_tuning
from app.core.audit import write_audit_entry
from app.core.ingest import catalog
from app.core.ingest.errors import CatalogRejected, NotFound
from app.core.ingest.jobs_service import (
    FEATURE_CHUNK_PREVIEW,
    FEATURE_DOCUMENTS,
    FEATURE_SANDBOX,
    FEATURE_SANDBOX_READERS,
    JobRow,
    JobsService,
)
from app.core.rag import RagBackend, rag_backend
from app.core.rag_collections import CollectionStore, RoleGrant
from app.core.search_server import Searcher, SearchUnavailable
from app.core.vectordb.service import DEFAULT_NAME as DEFAULT_CONNECTION
from app.i18n import current_locale
from app.i18n import gettext as _
from app.routers.api_ingest_jobs import save_payload
from app.routers.api_rag_quality import TokenDep, correlation_id, unavailable_text
from app.routers.rag_deps import JobsServiceDep, RagAdmin, get_store, translated

router = APIRouter(prefix="/api/v1/rag/tuning")

PROPOSAL_FILES = 3
# A sandbox name of the ingester's form, matched against the identity patterns.
_PROBE_SANDBOX = "0" * 12
PROPOSAL_CHUNKS = 4
PROPOSAL_CHARS = 1500


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


# The claims of the manager's session that the search server can match a person by; it can
# also match `email`, which the session does not hold.
_READER_CLAIMS = ("preferred_username", "sub")


def _readers_usable(backend: RagBackend) -> bool:
    """Whether the sandbox points can name the administrator the way the search server
    matches a person: the ingester writes readers into `acl_users`."""
    return (
        backend.identity_user_field == "acl_users"
        and backend.identity_user_claim in _READER_CLAIMS
    )


def sandbox_readers(backend: RagBackend, user: OIDCClaims) -> dict[str, list[str]] | None:
    """The administrator running the session as the only reader of its sandboxes, by the claim
    the search server matches; None when the manager cannot name them that way."""
    if not _readers_usable(backend):
        return None
    value = getattr(user, backend.identity_user_claim, "")
    return {"users": [value]} if isinstance(value, str) and value else None


async def tuning_reason(service: JobsService, row: JobRow | None) -> str:
    """Why the wizard cannot run for this job; empty when it can."""
    state, _config = await service.ingester()
    if not (state.has(FEATURE_CHUNK_PREVIEW) and state.has(FEATURE_SANDBOX)):
        return _(
            "The ingester offers no sandboxes. Tuning needs qdrant-ingest 1.3 or later with "
            "chunk preview and sandboxes."
        )
    if row is None:
        return _("The ingester does not know this job.")
    if row.connection not in ("", DEFAULT_CONNECTION):
        return _(
            "The job writes to another connection than the default one. The search server "
            "reads only the integrated Qdrant, so the variants cannot be measured."
        )
    backend = rag_backend(service.settings.papaia_config_dir)
    if backend.identity_configured(rag_tuning.sandbox_collection(_PROBE_SANDBOX)) and not (
        state.has(FEATURE_SANDBOX_READERS) and _readers_usable(backend)
    ):
        # The search server would let the administrator see only the sandbox points that list
        # the administrator, and without explicit readers the ingester writes the points of a
        # job with a rights provider for nobody: every variant would score zero and look like
        # a result. With readers each sandbox lists exactly the administrator.
        return _(
            "The search server filters the sandbox collections (%(prefix)s*) by identity, so "
            "the administrator does not see their content and the variants cannot be measured."
        ) % {"prefix": rag_tuning.SANDBOX_PREFIX}
    return ""


async def _row(service: JobsService, job_id: str) -> JobRow:
    with translated(job_id):
        return await service.job_row(job_id)


async def _require(service: JobsService, job_id: str) -> JobRow:
    row = await _row(service, job_id)
    reason = await tuning_reason(service, row)
    if reason:
        raise HTTPException(status_code=409, detail=reason)
    return row


def _defaults(service: JobsService, job_id: str) -> dict[str, Any]:
    try:
        editor = service.editor(job_id)
    except (NotFound, CatalogRejected):  # a job of the ingester only has no editor
        return {"words": None, "overlap": None, "strategy": None, "etag": "", "editable": False}
    chunking = editor["state"].get("chunking") or {}
    return {
        "words": chunking.get("words"),
        "overlap": chunking.get("overlap"),
        "strategy": chunking.get("strategy"),
        "etag": editor["etag"],
        "editable": not editor["managed"],
    }


async def _recorded_class(store: CollectionStore, collection: str) -> str | None:
    """The data class recorded for the collection; None when it cannot be read."""
    try:
        info = await store.describe(collection)
    except Exception:  # noqa: BLE001 - unreadable is answered by the caller
        return None
    return info.data_class if info is not None else None


async def _data_class(store: CollectionStore, collection: str) -> str:
    """The class for the route of a search: a wrong guess only makes the server refuse."""
    return await _recorded_class(store, collection) or "internal"


def _tools(
    settings: Settings, service: JobsService, store: CollectionStore, searcher: Searcher | None
) -> rag_tuning.Tools:
    async def grant(collection: str) -> None:
        await store.set_roles(collection, [RoleGrant(settings.manager_admin_role, "r")])

    async def purge(collection: str) -> None:
        await store.delete(collection)

    return rag_tuning.Tools(
        ingest=service.client,
        grant=grant,
        purge=purge,
        search=searcher.search if searcher is not None else None,
        settle_seconds=rag_tuning.SETTLE_SECONDS,
    )


def _payload(session: dict[str, Any] | None) -> dict[str, Any] | None:
    if session is None:
        return None
    best = rag_tuning.ranked(session)
    return {**session, "ranking": [variant["key"] for variant in best]}


@router.get("/jobs/{job_id}")
async def tuning_state(
    job_id: str,
    user: RagAdmin,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    """Whether the wizard can run, the job's chunking, the gold set and the last session."""
    try:
        row: JobRow | None = await service.job_row(job_id)
    except NotFound:
        row = None
    reason = await tuning_reason(service, row)
    collection = row.collection if row is not None else ""
    data_class = await _data_class(store, collection) if collection else "internal"
    gate = model_client.gate(settings, data_class)
    gold = rag_eval.load(settings.papaia_config_dir, collection) if collection else None
    return {
        "available": not reason,
        "reason": reason,
        "collection": collection,
        "data_class": data_class,
        "managed": bool(row and row.managed) or catalog.is_managed(job_id),
        "chunking": _defaults(service, job_id),
        "model": {"usable": gate.usable, "alias": gate.alias, "reason": gate.reason},
        "gold": {"items": gold["items"] if gold else []},
        "session": _payload(rag_tuning.load(settings.papaia_config_dir, job_id)),
        "limits": {
            "variants": rag_tuning.MAX_VARIANTS,
            "files": rag_tuning.MAX_SAMPLE_FILES,
            "min_words": rag_tuning.MIN_WORDS,
            "max_words": rag_tuning.MAX_WORDS,
            "strategies": list(rag_tuning.STRATEGIES),
        },
    }


class StartBody(BaseModel):
    sizes: list[int] = Field(min_length=1, max_length=9)
    overlaps: list[int] = Field(default_factory=lambda: [0], max_length=9)
    strategy: str | None = Field(default=None, max_length=32)
    k: int = Field(default=rag_eval.DEFAULT_K, ge=1, le=rag_eval.MAX_K)


@router.post("/jobs/{job_id}/start")
async def start(
    job_id: str,
    request: Request,
    body: StartBody,
    user: RagAdmin,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    """Start a session with a grid of variants; a running one is cancelled first."""
    verify_csrf(request)
    row = await _require(service, job_id)
    try:
        variants = rag_tuning.variants_of(body.sizes, body.overlaps, body.strategy)
    except rag_tuning.TuningError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    items = rag_eval.items_of(settings.papaia_config_dir, row.collection)
    items = tuple(item for item in items if item.expected)
    if not items:
        raise HTTPException(
            status_code=409,
            detail=_(
                "The gold set of the collection has no question with an expected document. "
                "Add questions first, by hand or proposed by the model."
            ),
        )
    state, _config = await service.ingester()
    warnings: list[str] = []
    if state.has(FEATURE_DOCUMENTS):
        with translated(job_id):
            listing = await service.documents(job_id, status="indexed", limit=500)
        indexed = [
            str(entry.get("rel_path"))
            for entry in (listing or {}).get("items") or []
            if isinstance(entry, dict) and entry.get("rel_path")
        ]
        files, usable, left_out = rag_tuning.choose_sample(items, indexed)
        if not usable:
            raise HTTPException(
                status_code=409,
                detail=_(
                    "No expected document of the gold set is among the indexed files of this job."
                ),
            )
        if left_out:
            warnings.append(
                _("%(count)s questions are left out: their document is not in the sample.")
                % {"count": len(left_out)}
            )
    else:
        files, usable = [], list(range(len(items)))
        warnings.append(
            _(
                "The ingester does not list the job's files, so it picks the sample itself. "
                "Questions whose document is not in it count as misses."
            )
        )
    async with rag_tuning.lock(job_id):
        previous = rag_tuning.load(settings.papaia_config_dir, job_id)
        if previous is not None and previous.get("status") == "running":
            with translated(job_id):
                await rag_tuning.cancel(previous, _tools(settings, service, store, None))
        data_class = await _data_class(store, row.collection)
        readers = (
            sandbox_readers(rag_backend(settings.papaia_config_dir), user)
            if state.has(FEATURE_SANDBOX_READERS)
            else None
        )
        session = rag_tuning.new_session(
            job_id=job_id,
            collection=row.collection,
            data_class=data_class,
            items=items,
            usable=usable,
            files=files,
            variants=variants,
            k=body.k,
            by=_user_id(user),
            warnings=warnings,
            readers=readers,
        )
        with translated(job_id):
            await rag_tuning.step(session, _tools(settings, service, store, None))
        rag_tuning.save(settings.papaia_config_dir, session)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.tuning.start",
        target=job_id,
        params={"variants": len(variants), "files": len(files), "questions": len(usable)},
    )
    return {"session": _payload(session)}


@router.post("/jobs/{job_id}/step")
async def step(
    job_id: str,
    request: Request,
    user: RagAdmin,
    token: TokenDep,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    """Move the session on: poll the sandboxes, measure the ready ones, start the next."""
    verify_csrf(request)
    async with rag_tuning.lock(job_id):
        session = rag_tuning.load(settings.papaia_config_dir, job_id)
        if session is None:
            raise HTTPException(status_code=404, detail=_("There is no tuning session."))
        if session.get("status") != "running":
            return {"session": _payload(session)}
        settling = any(v["status"] == "settling" for v in session["variants"])
        try:
            if settling:
                async with Searcher(
                    settings, token, correlation_id(), session.get("data_class")
                ) as searcher:
                    await rag_tuning.step(session, _tools(settings, service, store, searcher))
            else:
                await rag_tuning.step(session, _tools(settings, service, store, None))
        except SearchUnavailable as exc:
            session["note"] = unavailable_text(exc)
        rag_tuning.save(settings.papaia_config_dir, session)
    return {"session": _payload(session)}


@router.post("/jobs/{job_id}/cancel")
async def cancel(
    job_id: str,
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    verify_csrf(request)
    async with rag_tuning.lock(job_id):
        session = rag_tuning.load(settings.papaia_config_dir, job_id)
        if session is None:
            raise HTTPException(status_code=404, detail=_("There is no tuning session."))
        with translated(job_id):
            await rag_tuning.cancel(session, _tools(settings, service, store, None))
        rag_tuning.save(settings.papaia_config_dir, session)
    return {"session": _payload(session)}


class ProposeBody(BaseModel):
    count: int = Field(default=5, ge=1, le=20)


@router.post("/jobs/{job_id}/propose")
async def propose(
    job_id: str,
    request: Request,
    body: ProposeBody,
    user: RagAdmin,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    store: Annotated[CollectionStore, Depends(get_store)],
) -> dict[str, Any]:
    """Questions proposed by the model from a few chunks of sample files; nothing is stored."""
    verify_csrf(request)
    row = await _require(service, job_id)
    # Document text goes to the model: without the recorded class nothing is sent.
    data_class = await _recorded_class(store, row.collection)
    if data_class is None:
        raise HTTPException(
            status_code=503,
            detail=_(
                "The data class of the collection cannot be read, so no text is sent to a model."
            ),
        )
    gate = model_client.gate(settings, data_class)
    if not gate.usable:
        raise HTTPException(status_code=409, detail=gate.reason)
    with translated(job_id):
        preview = await service.client.chunk_preview(
            job_id, {"sample": PROPOSAL_FILES, "max_chunks": PROPOSAL_CHUNKS}
        )
    excerpts: list[tuple[str, str]] = []
    for entry in preview.get("files") or []:
        if not isinstance(entry, dict) or entry.get("status") != "ok":
            continue
        text = "\n".join(
            str(chunk.get("text") or "") for chunk in entry.get("chunks") or []
            if isinstance(chunk, dict)
        )[:PROPOSAL_CHARS]
        if text.strip():
            excerpts.append((str(entry.get("rel_path")), text))
    if not excerpts:
        raise HTTPException(
            status_code=409, detail=_("The sample files of the job hold no text to ask about.")
        )
    messages = rag_tuning.proposal_messages(excerpts, body.count, str(current_locale()))
    try:
        answer = await model_client.chat(settings, data_class, messages)
    except model_client.ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=exc.text) from exc
    items = rag_tuning.proposals_from(answer, [path for path, _text in excerpts], body.count)
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.tuning.propose",
        target=job_id,
        params={"model": gate.alias, "data_class": data_class, "questions": len(items)},
    )
    return {"items": items}


@router.post("/jobs/{job_id}/explain")
async def explain(
    job_id: str,
    request: Request,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """The model's explanation of the ranking; it is sent metrics and parameters only."""
    verify_csrf(request)
    async with rag_tuning.lock(job_id):
        session = rag_tuning.load(settings.papaia_config_dir, job_id)
        if session is None or not rag_tuning.ranked(session):
            raise HTTPException(status_code=409, detail=_("No variant has been measured yet."))
        data_class = str(session.get("data_class") or "internal")
        messages = rag_tuning.explanation_messages(session, str(current_locale()))
        try:
            session["explanation"] = await model_client.chat(
                settings, data_class, messages, max_tokens=600
            )
        except model_client.ModelUnavailable as exc:
            raise HTTPException(status_code=503, detail=exc.text) from exc
        rag_tuning.save(settings.papaia_config_dir, session)
    return {"session": _payload(session)}


class ApplyBody(BaseModel):
    variant: str = Field(min_length=1, max_length=16)
    etag: str | None = Field(default=None, max_length=64)


@router.post("/jobs/{job_id}/apply")
async def apply(
    job_id: str,
    request: Request,
    body: ApplyBody,
    user: RagAdmin,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Write the chosen variant's chunking into the job. The next run embeds every file again."""
    verify_csrf(request)
    session = rag_tuning.load(settings.papaia_config_dir, job_id)
    variant = next(
        (v for v in (session or {}).get("variants") or [] if v.get("key") == body.variant), None
    )
    if variant is None or not variant.get("metrics"):
        raise HTTPException(status_code=404, detail=_("There is no measured variant of that name."))
    if catalog.is_managed(job_id):
        raise HTTPException(
            status_code=409, detail=_("The Embedding page manages this job; it cannot be changed.")
        )
    with translated(job_id):
        editor = service.editor(job_id)
        state = dict(editor["state"])
        chunking = dict(state.get("chunking") or {})
        chunking["words"] = variant["words"]
        chunking["overlap"] = variant["overlap"]
        if variant.get("strategy"):
            chunking["strategy"] = variant["strategy"]
        state["chunking"] = chunking
        result = await service.save(
            state,
            create=False,
            etag=body.etag or editor["etag"],
            user=_user_id(user),
            original_id=job_id,
        )
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="rag.tuning.apply",
        target=job_id,
        params={
            "words": variant["words"],
            "overlap": variant["overlap"],
            "strategy": variant.get("strategy"),
        },
    )
    return save_payload(result)

