"""Single-flight job queue with FIFO ordering and persistent log store."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.core import kit_audit
from app.core.audit import write_audit_entry

logger = logging.getLogger(__name__)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass
class Job:
    id: str
    action: str
    target: str
    user: str
    created_at: datetime
    status: JobStatus = JobStatus.QUEUED
    started_at: datetime | None = None
    finished_at: datetime | None = None
    exit_code: int | None = None
    params: dict[str, Any] = field(default_factory=dict)
    # What an add-on install leaves to do by hand. Not a parameter of the job: the parameters
    # go into the audit log, and these are texts of the add-on.
    install_notes: list[str] = field(default_factory=list)


@dataclass
class JobContext:
    job: Job
    log_path: Path

    def log(self, line: str) -> None:
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        logger.debug("[job %s] %s", self.job.id, line)


JobCallback = Callable[[JobContext], Coroutine[Any, Any, None]]


class JobQueue:
    """Single-flight FIFO queue: at most one job runs at a time.

    Instantiate once at startup and call ``start()`` to begin processing.
    """

    def __init__(self, config_dir: str) -> None:
        self._config_dir = config_dir
        self._jobs: dict[str, Job] = {}
        self._callbacks: dict[str, JobCallback] = {}
        # Who queued each job and under which correlation id: the job's audit rows name that
        # person and that request, not the worker (app.core.kit_audit). Only the audit binding
        # travels; the request's language does not, job logs stay in English.
        self._bindings: dict[str, kit_audit.Binding] = {}
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._lock = asyncio.Lock()
        self._worker_task: asyncio.Task[None] | None = None
        self._finished_listeners: list[Callable[[Job], None]] = []

    @property
    def jobs_dir(self) -> Path:
        return Path(self._config_dir) / "manager" / "jobs"

    def start(self) -> None:
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker(), name="job-worker")

    def stop(self) -> None:
        if self._worker_task and not self._worker_task.done():
            self._worker_task.cancel()

    def add_finished_listener(self, listener: Callable[[Job], None]) -> None:
        """Call `listener(job)` when a job has ended, whether it succeeded or failed.

        Synchronous and called from the worker, so it must return at once: anything slow is
        for the listener to hand to a task of its own. An exception it raises is logged and
        goes no further -- the worker is the queue, and one that dies stops every job after it.
        """
        self._finished_listeners.append(listener)

    def _notify_finished(self, job: Job) -> None:
        for listener in self._finished_listeners:
            try:
                listener(job)
            except Exception:
                logger.exception("a job listener failed for job %s", job.id)

    async def enqueue(
        self,
        *,
        action: str,
        target: str,
        user: str,
        params: dict[str, Any] | None = None,
        callback: JobCallback,
    ) -> Job:
        job = Job(
            id=str(uuid.uuid4()),
            action=action,
            target=target,
            user=user,
            created_at=datetime.now(tz=UTC),
            params=params or {},
        )
        self._jobs[job.id] = job
        self._callbacks[job.id] = callback
        self._bindings[job.id] = kit_audit.current_binding()
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self._append_index(job)
        await self._queue.put(job.id)
        return job

    def get_job(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list_jobs(self, limit: int = 50) -> list[Job]:
        all_jobs = sorted(
            self._jobs.values(), key=lambda j: j.created_at, reverse=True
        )
        return all_jobs[:limit]

    def active_job(self) -> Job | None:
        """The oldest job that has not finished yet, or None when idle.

        The one place that answers "is something in flight". Callers that refuse
        to start work while the queue is busy, and the UI that has to keep saying
        so across a page change, must agree on that answer -- three copies of the
        same predicate is what let them drift apart in the first place.

        Oldest first: with a single-flight worker that is the job actually
        holding the lock, so its action is the one worth naming in a message.
        """
        for job in sorted(self._jobs.values(), key=lambda j: j.created_at):
            if job.status in (JobStatus.QUEUED, JobStatus.RUNNING):
                return job
        return None

    def read_log(self, job_id: str, offset: int = 0) -> str:
        log_path = self.jobs_dir / f"{job_id}.log"
        if not log_path.exists():
            return ""
        lines = log_path.read_text(encoding="utf-8").splitlines()
        return "\n".join(lines[offset:])

    def _append_index(self, job: Job) -> None:
        index_path = self.jobs_dir / "index.jsonl"
        record: dict[str, Any] = {
            "id": job.id,
            "action": job.action,
            "target": job.target,
            "user": job.user,
            "status": job.status.value,
            "created_at": job.created_at.isoformat(),
        }
        with index_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    async def _worker(self) -> None:
        logger.info("job worker started")
        while True:
            job_id = await self._queue.get()
            job = self._jobs.get(job_id)
            callback = self._callbacks.pop(job_id, None)
            binding = self._bindings.pop(job_id, None) or kit_audit.current_binding()
            if job is None or callback is None:
                self._queue.task_done()
                continue

            async with self._lock:
                with kit_audit.rebound(binding):
                    job.status = JobStatus.RUNNING
                    job.started_at = datetime.now(tz=UTC)
                    self._append_index(job)

                    log_path = self.jobs_dir / f"{job_id}.log"
                    ctx = JobContext(job=job, log_path=log_path)
                    try:
                        await callback(ctx)
                        job.status = JobStatus.SUCCEEDED
                        job.exit_code = 0
                    except Exception as exc:
                        logger.exception("job %s failed", job_id)
                        ctx.log(f"--- ERROR: {exc} ---")
                        job.status = JobStatus.FAILED
                        job.exit_code = 1
                        # One place for every job failure, rather than a change to each
                        # of the callbacks above -- which otherwise only ever write an
                        # entry on success.
                        write_audit_entry(
                            self._config_dir,
                            user=job.user,
                            action=job.action,
                            target=job.target,
                            job_id=job.id,
                            result="error",
                            # The job's own params too: which action, which version.
                            params={**job.params, "error": type(exc).__name__},
                        )
                    finally:
                        job.finished_at = datetime.now(tz=UTC)
                        self._append_index(job)

            # After the lock is released and `finished_at` is set: the listener sees the job
            # as `JobQueue.get_job` would show it.
            self._notify_finished(job)
            self._queue.task_done()
