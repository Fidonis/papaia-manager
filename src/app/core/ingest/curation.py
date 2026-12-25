"""Quality flags, review decisions and the block list of an ingest job.

The ingester (qdrant-ingest 1.3) flags documents whose extraction looks bad, holds new
documents back until somebody approves them (`review` of a job) and keeps blocked documents
out of the index. This module calls those routes, says what a flag means and writes the audit
entries. An audit entry carries counts and the decision, never the name of a document and
never the reason somebody typed, which may contain one.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from app.core.ingest.errors import IngestRejected, IngestTooOld, InvalidRequest, NotFound
from app.core.ingest.jobs_service import IngesterState, JobsService
from app.i18n import N_, gettext

FEATURE_QUALITY = "quality"
FEATURE_REVIEW = "review"
FEATURE_BLOCKS = "blocks"

STATUS_PENDING = "pending_review"

# The limits of the ingester's request bodies.
MAX_SOURCES = 500
MAX_REASON = 500
_MAX_BY = 200

Decision = Literal["approve", "reject"]

# The flags the ingester is known to set. One it adds later is shown by its raw name.
FLAG_TEXT: dict[str, str] = {
    "empty": N_("No text"),
    "scanned": N_("Scan without text"),
    "garbled": N_("Unreadable text"),
    "partial": N_("Partly read"),
}
FLAG_HELP: dict[str, str] = {
    "empty": N_("The file has no text at all, so nothing of it is searchable."),
    "scanned": N_("The pages are images. Only text recognition makes them searchable."),
    "garbled": N_("The text that was read looks damaged, so searches may not find it."),
    "partial": N_("Only a part of the document could be read; the rest is not searchable."),
}

REVIEW_TEXT: dict[str, str] = {
    "off": N_("Off: every document becomes searchable at once"),
    "new": N_("New documents wait until an administrator approves them"),
    "flagged": N_("Only new documents with a quality flag wait"),
}


@dataclass(frozen=True)
class Flag:
    name: str
    text: str
    help: str


def offered(state: IngesterState) -> bool:
    """The ingester has all three: a job that holds documents back needs the way to release
    them, so neither the tab nor the setting is offered without the others."""
    return all(state.has(f) for f in (FEATURE_QUALITY, FEATURE_REVIEW, FEATURE_BLOCKS))


def flags(value: Any) -> list[Flag]:
    """The flags of a document in the language of the request, whatever shape they have."""
    names = value.get("flags") if isinstance(value, Mapping) else value
    if not isinstance(names, list):
        return []
    return [
        Flag(
            name,
            gettext(FLAG_TEXT[name]) if name in FLAG_TEXT else name,
            gettext(FLAG_HELP[name]) if name in FLAG_HELP else "",
        )
        for name in names
        if isinstance(name, str) and name
    ]


def _sources(sources: Sequence[str]) -> list[str]:
    unique = list(dict.fromkeys(sources))
    if not unique or not all(unique):
        raise InvalidRequest(gettext("Select at least one document."))
    return unique


def _count(result: Mapping[str, Any], key: str) -> int:
    value = result.get(key)
    return value if isinstance(value, int) else 0


class Curation:
    def __init__(self, jobs: JobsService) -> None:
        self._jobs = jobs
        self._client = jobs.client

    async def _call(
        self, method: str, job_id: str, what: str, *, missing: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        """One request; `missing` names what a 404 is about when the job itself is known."""
        try:
            return await self._client.curation(method, job_id, what, **kwargs)
        except IngestRejected as exc:
            # A route the ingester does not have answers with the framework's bare "Not Found";
            # an unknown job or block names itself.
            if exc.status == 405 or (exc.status == 404 and exc.detail == "Not Found"):
                raise IngestTooOld(
                    gettext(
                        "This ingester knows neither quality flags nor approvals of documents. "
                        "Use a newer release."
                    )
                ) from exc
            if exc.status == 404:
                unknown_job = exc.detail.startswith("unknown job")
                raise NotFound(job_id if unknown_job or not missing else missing) from exc
            if exc.status == 422:
                raise InvalidRequest(
                    gettext("The ingester refused the request: %(detail)s") % {"detail": exc.detail}
                ) from exc
            raise

    # ── reading ─────────────────────────────────────────────────────────────

    async def flagged(self, job_id: str, *, limit: int, offset: int) -> dict[str, Any]:
        """One page of the documents with a quality flag, by path."""
        result = await self._call(
            "GET", job_id, "quality", params={"limit": limit, "offset": offset}
        )
        return _page(result)

    async def waiting(self, job_id: str, *, limit: int, offset: int) -> dict[str, Any]:
        """One page of the documents held back until somebody decides."""
        result = await self._call(
            "GET",
            job_id,
            "documents",
            params={"status": STATUS_PENDING, "limit": limit, "offset": offset},
        )
        return _page(result)

    async def blocked(self, job_id: str) -> list[dict[str, Any]]:
        result = await self._call("GET", job_id, "blocks")
        return _rows(result)

    # ── deciding ────────────────────────────────────────────────────────────

    async def review(
        self,
        job_id: str,
        sources: Sequence[str],
        decision: Decision,
        *,
        reason: str | None = None,
        user: str,
    ) -> dict[str, int]:
        """Approve documents, which the next run indexes, or reject them, which blocks them."""
        chosen = _sources(sources)
        result = await self._call(
            "POST",
            job_id,
            "review",
            json={"sources": chosen, "decision": decision, **_who(user, reason)},
        )
        counts = {key: _count(result, key) for key in ("approved", "rejected", "removed")}
        self._jobs.audit(
            user, "rag.ingest.review", job_id, decision=decision, documents=len(chosen), **counts
        )
        return counts

    async def block(
        self, job_id: str, sources: Sequence[str], *, reason: str | None = None, user: str
    ) -> dict[str, int]:
        """Take documents out of the index now and keep every later run from adding them."""
        chosen = _sources(sources)
        result = await self._call(
            "POST", job_id, "blocks", json={"sources": chosen, **_who(user, reason)}
        )
        counts = {key: _count(result, key) for key in ("blocked", "removed")}
        self._jobs.audit(user, "rag.ingest.block", job_id, documents=len(chosen), **counts)
        return counts

    async def unblock(self, job_id: str, source: str, *, user: str) -> None:
        """Take one document off the block list; the next run indexes it as a new one."""
        chosen = _sources([source])
        await self._call(
            "DELETE", job_id, "blocks", missing=chosen[0], params={"source": chosen[0]}
        )
        self._jobs.audit(user, "rag.ingest.unblock", job_id, documents=1)


def _who(user: str, reason: str | None) -> dict[str, str]:
    """`by` and `reason` as the ingester stores them; an empty reason is none."""
    said = (reason or "").strip()
    return {"by": user[:_MAX_BY], **({"reason": said} if said else {})}


def _rows(result: Mapping[str, Any]) -> list[dict[str, Any]]:
    items = result.get("items")
    return [row for row in items if isinstance(row, dict)] if isinstance(items, list) else []


def _page(result: Mapping[str, Any]) -> dict[str, Any]:
    return {"total": _count(result, "total"), "items": _rows(result)}
