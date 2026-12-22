"""REST API for other modules: the operations the manager offers in the platform catalog.

These routes are not used by a browser. They take a bearer token for the audience
`MANAGER_API_AUDIENCE` and nothing else: no session cookie and no CSRF token are read, so a
signed-in browser cannot be made to call them (see `app.auth.service_token`). The catalog
entry the core publishes for them is `catalog/exposes.yaml` of this repository.
"""
from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from papaia_kit.authz import Effect, IdentityKind, Principal
from pydantic import BaseModel, Field, ValidationError

from app.auth.service_token import verify
from app.config import Settings, get_settings
from app.core import kit_audit
from app.core.audit import write_audit_entry
from app.core.ingest import service_uploads as uploads
from app.core.ingest.client import IngestClient
from app.core.ingest.errors import Conflict, InvalidRequest, NotFound, TooLarge
from app.core.ingest.jobs_service import JobsService
from app.core.rag import documents_dir, rag_active, rag_secrets
from app.i18n import gettext as _
from app.routers.rag_deps import HttpTransport

router = APIRouter(prefix="/api/v1/service")

PUT_DOCUMENT_PATH = "/rag/uploads/documents"
# What the JSON adds to the base64 text of the document, generously.
_BODY_OVERHEAD = 64 * 1024


class PutDocumentBody(BaseModel):
    """The input of `rag.uploads/put_document@1` (`catalog/exposes.yaml` declares the same)."""

    model_config = {"extra": "forbid"}

    collection: str = Field(min_length=1, max_length=255)
    folder: str = Field(default="", max_length=1024)
    name: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1)


def _actor(principal: Principal) -> kit_audit.Actor:
    service = principal.identity_kind is IdentityKind.SERVICE
    return kit_audit.Actor(
        sub=principal.sub,
        identity_kind="service" if service else "person",
        azp=principal.azp,
        service_account=principal.azp if service else None,
    )


async def _read_body(request: Request, limit: int) -> PutDocumentBody:
    """The JSON body, read no further than `limit` bytes whatever the header says."""
    declared = request.headers.get("content-length", "")
    too_large = HTTPException(
        status_code=413,
        detail=_("The document is larger than the limit of %(mb)s MiB.")
        % {"mb": limit // 2**20},
    )
    if declared.isdigit() and int(declared) > limit + _BODY_OVERHEAD:
        raise too_large
    received = bytearray()
    async for chunk in request.stream():
        received += chunk
        if len(received) > limit + _BODY_OVERHEAD:
            raise too_large
    try:
        payload = json.loads(bytes(received))
    except ValueError:
        raise HTTPException(status_code=422, detail=_("The body is not valid JSON.")) from None
    try:
        return PutDocumentBody.model_validate(payload)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise HTTPException(status_code=422, detail=problems) from None


@router.post(PUT_DOCUMENT_PATH, status_code=status.HTTP_201_CREATED)
async def put_document(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    transport: HttpTransport,
) -> dict[str, Any]:
    """`rag.uploads/put_document@1`: put one document into a job's folder and run the job."""
    principal = await verify(
        request,
        settings,
        catalog_id=uploads.CATALOG_ID,
        operation=uploads.OPERATION,
        effect=Effect.WRITE,
        # A workflow acts with its own service token or with a person's delegated token.
        identity_kinds=frozenset({IdentityKind.SERVICE, IdentityKind.PERSON}),
    )
    config_dir = settings.papaia_config_dir
    client_name = principal.azp
    who = f"service:{client_name}" if principal.identity_kind is IdentityKind.SERVICE else (
        f"{client_name}:{principal.sub}"
    )
    with kit_audit.bound(_actor(principal), principal.correlation_id):
        if not rag_active(config_dir):
            raise HTTPException(
                status_code=404, detail=_("The RAG system is not enabled on this deployment")
            )
        docs = documents_dir(config_dir, settings.papaia_workspace_dir)
        if docs.path is None:
            raise HTTPException(status_code=503, detail=docs.reason)
        max_bytes = settings.rag_service_upload_max_mb * 2**20
        body = await _read_body(request, (max_bytes + 2) // 3 * 4)
        token = rag_secrets(config_dir).ingest_api_token
        ingest = IngestClient(settings.qdrant_ingest_url, token, transport=transport)
        service = JobsService(settings, client=ingest)
        audit_target = f"{body.collection}:{body.folder or '/'}"
        try:
            try:
                name, extension = uploads.check_name(body.name)
                if extension not in uploads.allowed_types(settings.rag_service_upload_types):
                    raise InvalidRequest(
                        _("Documents of the type %(type)s are not accepted.")
                        % {"type": extension}
                    )
                target = uploads.resolve(
                    service,
                    config_dir,
                    client=client_name,
                    collection=body.collection,
                    folder=body.folder,
                )
                if not uploads.read_by_job(target, target.relative(name)):
                    raise InvalidRequest(
                        _("The job %(job)s does not read %(name)s: its filters leave it out.")
                        % {"job": target.job_id, "name": name}
                    )
                content = uploads.decode_content(body.content_base64, max_bytes)
                if not uploads.looks_like(extension, content):
                    raise InvalidRequest(
                        _("The content is not a document of the type %(type)s.")
                        % {"type": extension}
                    )
                written = uploads.write(docs.path, target, name, content)
            except uploads.NotApproved as exc:
                write_audit_entry(
                    config_dir, user=who, action="rag.uploads.put_document",
                    target=audit_target, result="denied",
                )  # fmt: skip
                raise HTTPException(status_code=403, detail=str(exc)) from None
            except TooLarge as exc:
                raise HTTPException(status_code=413, detail=str(exc)) from None
            except InvalidRequest as exc:
                write_audit_entry(
                    config_dir, user=who, action="rag.uploads.put_document",
                    target=audit_target, result="refused", params={"reason": "invalid"},
                )  # fmt: skip
                raise HTTPException(status_code=422, detail=str(exc)) from None
            except Conflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from None
            except NotFound:
                raise HTTPException(
                    status_code=404, detail=_("The folder of the job does not exist.")
                ) from None
            except OSError as exc:
                raise HTTPException(
                    status_code=503,
                    detail=_("The document could not be stored (%(error)s).")
                    % {"error": exc.strerror or type(exc).__name__},
                ) from None
            run_id: str | None = None
            try:
                run_id = await uploads.start_run(service, config_dir, target.job_id, client_name)
            except NotFound:
                run_id = None
            write_audit_entry(
                config_dir,
                user=who,
                action="rag.uploads.put_document",
                target=f"{target.collection}:{target.job_id}",
                params={
                    "bytes": written.bytes,
                    "type": extension,
                    "replaced": written.replaced,
                    "run": "started" if run_id else "queued",
                },
            )
        finally:
            await ingest.aclose()
    return {
        "collection": target.collection,
        "job_id": target.job_id,
        "path": written.path,
        "bytes": written.bytes,
        "replaced": written.replaced,
        "run": {"state": "started" if run_id else "queued", "run_id": run_id},
    }
