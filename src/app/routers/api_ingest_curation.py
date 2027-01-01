"""REST API — quality flags, approvals and the block list of an ingest job.

For administrators of a deployment that runs the RAG system, with the CSRF check first in every
handler that changes something. The person who decides is the signed-in account: a request cannot
name somebody else, `by` is no field of it. A document is named by its `source` in the body or
the query, never in the path, because it contains slashes.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth.csrf import verify_csrf
from app.auth.oidc import OIDCClaims
from app.core.ingest.curation import MAX_REASON, MAX_SOURCES, Curation
from app.core.ingest.filetree import FileTree, FolderResult
from app.routers.rag_deps import JobsServiceDep, RagAdmin, translated

router = APIRouter(prefix="/api/v1/rag/ingest/jobs/{job_id}")

Source = Annotated[str, Field(min_length=1, max_length=4096)]


def get_curation(service: JobsServiceDep) -> Curation:
    return Curation(service)


CurationDep = Annotated[Curation, Depends(get_curation)]


def get_file_tree(service: JobsServiceDep) -> FileTree:
    return FileTree(service)


FileTreeDep = Annotated[FileTree, Depends(get_file_tree)]


class BlockBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[Source] = Field(min_length=1, max_length=MAX_SOURCES)
    reason: str | None = Field(default=None, max_length=MAX_REASON)


class FolderBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(min_length=1, max_length=1024)
    reason: str | None = Field(default=None, max_length=300)


class ReviewBody(BlockBody):
    decision: Literal["approve", "reject"]


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


@router.get("/quality")
async def flagged_documents(
    job_id: str,
    user: RagAdmin,
    curation: CurationDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    """The documents whose extraction looks bad, with the flags and the reason of each."""
    with translated():
        return await curation.flagged(job_id, limit=limit, offset=offset)


@router.post("/review")
async def review_documents(
    job_id: str, request: Request, body: ReviewBody, user: RagAdmin, curation: CurationDep
) -> dict[str, int]:
    """Approve or reject documents that wait. Approving starts no run."""
    verify_csrf(request)
    with translated():
        return await curation.review(
            job_id, body.sources, body.decision, reason=body.reason, user=_user_id(user)
        )


@router.get("/blocks")
async def blocked_documents(job_id: str, user: RagAdmin, curation: CurationDep) -> dict[str, Any]:
    with translated():
        return {"items": await curation.blocked(job_id)}


@router.post("/blocks")
async def block_documents(
    job_id: str, request: Request, body: BlockBody, user: RagAdmin, curation: CurationDep
) -> dict[str, int]:
    """Remove documents from the index at once and keep every later run from adding them."""
    verify_csrf(request)
    with translated():
        return await curation.block(job_id, body.sources, reason=body.reason, user=_user_id(user))


@router.delete("/blocks")
async def unblock_document(
    job_id: str,
    request: Request,
    user: RagAdmin,
    curation: CurationDep,
    source: Annotated[str, Query(min_length=1, max_length=4096)],
) -> dict[str, str]:
    """Take a document off the block list. 404 when it is not on it."""
    verify_csrf(request)
    with translated():
        await curation.unblock(job_id, source, user=_user_id(user))
    return {"unblocked": source}


def _folder_payload(result: FolderResult) -> dict[str, Any]:
    return {"documents": result.documents, "applied": result.applied, "note": result.note}


@router.post("/folders/block")
async def block_folder(
    job_id: str, request: Request, body: FolderBody, user: RagAdmin, tree: FileTreeDep
) -> dict[str, Any]:
    """Exclude a folder from the job and remove its documents from the index at once."""
    verify_csrf(request)
    with translated():
        return _folder_payload(
            await tree.block_folder(job_id, body.path, reason=body.reason, user=_user_id(user))
        )


@router.delete("/folders/block")
async def allow_folder(
    job_id: str,
    request: Request,
    user: RagAdmin,
    tree: FileTreeDep,
    path: Annotated[str, Query(min_length=1, max_length=1024)],
) -> dict[str, Any]:
    """Allow an excluded folder again. 404 when the job does not exclude it."""
    verify_csrf(request)
    with translated():
        return _folder_payload(await tree.allow_folder(job_id, path, user=_user_id(user)))
