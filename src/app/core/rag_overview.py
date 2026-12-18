"""The RAG overview: one row per collection, and the files that failed across all jobs.

Built only from what the other RAG pages already read, so it needs no API of its own:

* the collections of one connection (`CollectionStore.snapshot`): points, embedding model and
  data class;
* the jobs of the catalog as the ingester serves them (`JobsService.overview`): which jobs write
  into a collection, their last run, their next scheduled run and the documents they failed on;
* the documents of each job (`GET /v1/jobs/{id}/documents`, the `documents` feature), filtered
  by the two failure statuses, for the list of failed files.

A collection that a job targets but that does not exist yet is a row as well (the job has not
run, or the collection was deleted), and a collection without a job is a row without run data.
Nothing here writes: a retry is a run of the job, started through the job API.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.core.ingest.errors import IngestError
from app.core.ingest.jobs_service import (
    FEATURE_DOCUMENTS,
    CatalogView,
    JobRow,
    JobsService,
)
from app.core.ingest.runs import RunView
from app.core.rag_collections import CollectionInfo, CollectionsView

# The statuses of a document the ingester could not embed (`documents` feature).
FAILED_STATUSES = ("failed_extract", "failed_embed")
# Failed files listed per job and status; the job's Files tab has the rest.
FAILED_PER_JOB = 25
# Jobs asked for their documents at the same time.
CONCURRENCY = 4

# The status of a row, worst first: what the badge says and how the rows sort.
STATUS_ORDER = ("failed", "attention", "running", "ok", "idle", "missing")


@dataclass(frozen=True)
class FailedFile:
    job_id: str
    collection: str
    rel_path: str
    source: str
    status: str
    error: str
    run_id: str
    when: str


@dataclass(frozen=True)
class CollectionRow:
    name: str
    exists: bool
    points: int | None
    embedding_model: str | None
    data_class: str
    data_class_title: str
    jobs: tuple[JobRow, ...]
    last_run: RunView | None
    next_run_at: str | None
    failed_files: int
    status: str

    @property
    def job_ids(self) -> tuple[str, ...]:
        return tuple(job.id for job in self.jobs)


@dataclass(frozen=True)
class Overview:
    connection: str
    collections_available: bool
    collections_reason: str
    ingester_usable: bool
    ingester_reason: str
    # The ingester reports the documents of a job, so failed files can be listed.
    documents_supported: bool
    rows: tuple[CollectionRow, ...]
    failed: tuple[FailedFile, ...] = ()
    # Jobs whose documents could not be read, with the reason.
    unread: tuple[tuple[str, str], ...] = ()
    # Failed files counted but not listed (more than FAILED_PER_JOB in a job).
    failed_hidden: int = 0
    totals: dict[str, int] = field(default_factory=dict)


def _latest(runs: Iterable[RunView | None]) -> RunView | None:
    seen = [run for run in runs if run is not None]
    return max(seen, key=lambda run: run.started_at or "", default=None)


def _soonest(values: Iterable[str | None]) -> str | None:
    seen = [value for value in values if value]
    return min(seen, default=None)


def row_status(exists: bool, jobs: tuple[JobRow, ...], failed: int) -> str:
    """What the badge of a row says, from the jobs writing into the collection."""
    if any(job.active_run is not None for job in jobs):
        return "running"
    last = _latest(job.last_run for job in jobs)
    if any(job.last_run is not None and job.last_run.status != "success" for job in jobs):
        return "failed"
    if failed or any(job.state != "loaded" for job in jobs):
        return "attention"
    if not exists:
        return "missing"
    if not jobs or last is None:
        return "idle"
    return "ok"


def _info_of(view: CollectionsView) -> dict[str, CollectionInfo]:
    return {info.name: info for info in view.collections} if view.available else {}


def build_rows(
    collections: CollectionsView, catalog: CatalogView, failed_counts: dict[str, int]
) -> tuple[CollectionRow, ...]:
    """The rows of the overview: every collection of the connection and every job target on it."""
    infos = _info_of(collections)
    connection = collections.connection
    by_collection: dict[str, list[JobRow]] = {}
    for job in catalog.jobs:
        # A job without a connection writes to the default connection.
        if (job.connection or "default") != connection or not job.collection:
            continue
        by_collection.setdefault(job.collection, []).append(job)

    rows: list[CollectionRow] = []
    for name in sorted(set(infos) | set(by_collection)):
        info = infos.get(name)
        jobs = tuple(sorted(by_collection.get(name, []), key=lambda job: job.id))
        failed = sum(failed_counts.get(job.id, 0) for job in jobs)
        rows.append(
            CollectionRow(
                name=name,
                exists=info is not None,
                points=info.points if info else None,
                embedding_model=info.embedding_model if info else None,
                data_class=info.data_class if info else "",
                data_class_title=info.data_class_title if info else "",
                jobs=jobs,
                last_run=_latest(job.last_run for job in jobs),
                next_run_at=_soonest(job.next_run_at for job in jobs if job.enabled),
                failed_files=failed,
                status=row_status(info is not None, jobs, failed),
            )
        )
    rows.sort(key=lambda row: (STATUS_ORDER.index(row.status), row.name))
    return tuple(rows)


def _failed_file(job: JobRow, item: dict[str, Any]) -> FailedFile:
    return FailedFile(
        job_id=job.id,
        collection=job.collection,
        rel_path=str(item.get("rel_path") or item.get("source") or ""),
        source=str(item.get("source") or ""),
        status=str(item.get("status") or ""),
        error=str(item.get("last_error") or ""),
        run_id=str(item.get("run_id") or item.get("last_run_id") or ""),
        when=str(item.get("indexed_at") or item.get("updated_at") or ""),
    )


async def _failed_of(
    service: JobsService, job: JobRow
) -> tuple[int, list[FailedFile], int]:
    """How many files of a job failed, the first of them, and how many were left out."""
    first = await service.documents(job.id, limit=1, offset=0)
    if first is None:
        return 0, [], 0
    raw_counts = first.get("counts")
    counts: dict[str, Any] = raw_counts if isinstance(raw_counts, dict) else {}
    found: list[FailedFile] = []
    total = 0
    hidden = 0
    for status in FAILED_STATUSES:
        count = counts.get(status)
        if not isinstance(count, int) or count <= 0:
            continue
        total += count
        page = await service.documents(job.id, status=status, limit=FAILED_PER_JOB, offset=0)
        items = page.get("items") if isinstance(page, dict) else None
        listed = [item for item in items or [] if isinstance(item, dict)]
        found.extend(_failed_file(job, item) for item in listed)
        hidden += max(0, count - len(listed))
    return total, found, hidden


async def failed_files(
    service: JobsService, jobs: Iterable[JobRow]
) -> tuple[dict[str, int], list[FailedFile], list[tuple[str, str]], int]:
    """The failed files of every job: counts per job, the listed files, unreadable jobs."""
    gate = asyncio.Semaphore(CONCURRENCY)
    chosen = [job for job in jobs if job.state in ("loaded", "stale")]

    async def one(job: JobRow) -> tuple[JobRow, Any]:
        async with gate:
            try:
                return job, await _failed_of(service, job)
            except IngestError as exc:
                return job, exc

    counts: dict[str, int] = {}
    files: list[FailedFile] = []
    unread: list[tuple[str, str]] = []
    hidden = 0
    for job, result in await asyncio.gather(*(one(job) for job in chosen)):
        if isinstance(result, IngestError):
            unread.append((job.id, str(result)))
            continue
        total, listed, left_out = result
        counts[job.id] = total
        files.extend(listed)
        hidden += left_out
    files.sort(key=lambda item: (item.when or ""), reverse=True)
    return counts, files, unread, hidden


async def build(service: JobsService, collections: CollectionsView) -> Overview:
    """The whole overview of one connection; never raises for an unreachable service."""
    catalog = await service.overview()
    state = catalog.ingester
    documents = state.usable and state.has(FEATURE_DOCUMENTS)
    counts: dict[str, int] = {}
    files: list[FailedFile] = []
    unread: list[tuple[str, str]] = []
    hidden = 0
    if documents:
        on_connection = [
            job for job in catalog.jobs if (job.connection or "default") == collections.connection
        ]
        counts, files, unread, hidden = await failed_files(service, on_connection)
    else:
        # Without the documents feature the last run's count is the best there is.
        counts = {
            job.id: job.last_run.failed_documents for job in catalog.jobs if job.last_run
        }
    rows = build_rows(collections, catalog, counts)
    totals = {status: sum(1 for row in rows if row.status == status) for status in STATUS_ORDER}
    totals["failed_files"] = sum(row.failed_files for row in rows)
    return Overview(
        connection=collections.connection,
        collections_available=collections.available,
        collections_reason=collections.reason,
        ingester_usable=state.usable,
        ingester_reason=state.reason,
        documents_supported=documents,
        rows=rows,
        failed=tuple(files),
        unread=tuple(unread),
        failed_hidden=hidden,
        totals=totals,
    )
