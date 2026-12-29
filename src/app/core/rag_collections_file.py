"""`platform/rag-collections.json`: what the knowledge map of the core takes of the collections.

The core renders the map without a running search server and without Qdrant's key, so the
manager writes down what it knows of each collection: the data class, the realm roles that
may read it and the end of the last successful ingest run. The format
`papaia.rag-collections/1` is the contract with the core (Fidonis/papaia,
docs/knowledge-map.md); tests/fixtures/rag-collections.json is the example both sides test.

Listed is a collection of the integrated Qdrant that jobs of the ingest catalog fill. A name
that a job also writes to another connection is left out: the core groups the jobs by the
name alone. What the core would refuse (a name or role it cannot show, a class outside the
scale) is left out too, so one such entry does not cost the others their values. Left out
means visible to the administrators only.

The file is written shortly after the manager started, then every hour, and after a change
of grants or a class on the Collections page. If it cannot be written after such a change it
is deleted, so that a grant that was taken away does not stay on the map.

A render records what it took from the file (`rag_collections` in the map's lints.yaml). Where
that differs from the file in classes, roles or the day of a last run, a render is queued, but
only while a container of the knowledge map runs: `start` would otherwise bring up a map that
was stopped by hand, and a stopped one reads the file at its next start. A core that records
nothing does not read the file, so nothing is queued for it. After a job that failed, or
left the record behind, a new day alone queues nothing for a day; a change of classes or roles
is rendered at once.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from app.config import Settings
from app.core import data_classes, knowledge_map_jobs, services
from app.core import knowledge_map as km
from app.core.config import modules
from app.core.ingest import catalog, jobspec
from app.core.ingest.client import IngestClient
from app.core.ingest.display import parse_iso
from app.core.ingest.errors import IngestError
from app.core.ingest.jobs_service import JobsService
from app.core.jobs import JobContext, JobQueue, JobStatus
from app.core.qdrant import QdrantClient, tls_verify
from app.core.rag import rag_active, rag_backend, rag_secrets
from app.core.rag_collections import ACCESS_LEVELS, CollectionStore, RoleGrant
from app.core.vectordb.service import DEFAULT_NAME, ConnectionService

log = logging.getLogger(__name__)

REL_PATH = "platform/rag-collections.json"
FORMAT = "papaia.rag-collections/1"
# The first pass waits, so that it does not render the map while the start that brought the
# manager up is still at work.
FIRST_DELAY = 120.0
INTERVAL = 3600.0
# After a pass that could not write the file, for example while Qdrant is still starting.
RETRY_INTERVAL = 300.0
MAX_NAME = 255
# How far back a job's successful runs are searched for one that was no dry run.
RUNS_PER_JOB = 20
FILE_MODE = 0o600
# After a job that failed or left the record behind, for the same classes and roles.
RETRY_FAILED_RENDER = 24 * 3600.0
# Container states in which the knowledge map is switched on and was not stopped by hand.
RUNNING_STATES = ("running", "restarting")

# One writer at a time: a pass that read the grants before a change must not be the one that
# writes last.
_LOCK = asyncio.Lock()
# Per config directory: (classes and roles, time) of the last render job that did not end well.
_FAILED: dict[str, tuple[dict[str, tuple[str, ...]], float]] = {}


class Unavailable(Exception):  # noqa: N818 - reads as the state it names
    """What the file is made of cannot be read; nothing is written."""


def file_path(config_dir: str | Path) -> Path:
    return Path(config_dir) / REL_PATH


def _usable(name: str) -> bool:
    return (
        0 < len(name) <= MAX_NAME
        and name == name.strip()
        and not any(unicodedata.category(char).startswith("C") for char in name)
    )


def _reader(grant: RoleGrant) -> bool:
    """A grant to a realm role that lets it read; groups and people have no place on the map."""
    return (
        grant.access in ACCESS_LEVELS
        and _usable(grant.role)
        and "|" not in grant.role
        and not grant.role.lower().startswith(("group:", "user:"))
    )


def _jobs_by_collection(settings: Settings) -> dict[str, list[str]]:
    """The collections of the integrated Qdrant the ingest catalog fills, with their jobs."""
    config_dir = settings.papaia_config_dir
    snapshot = catalog.JobsFileRepository(config_dir).snapshot()
    if snapshot.structural_error is not None:
        raise Unavailable(f"jobs.yaml: {snapshot.structural_error}")
    state = ConnectionService(settings).state()
    integrated = {view.name for view in state.connections if view.integrated}
    if not state.default_stored:
        integrated.add(DEFAULT_NAME)  # the stack's own settings stand in for it
    defaults = snapshot.document.get("defaults")
    defaults = defaults if isinstance(defaults, Mapping) else {}
    found: dict[str, list[str]] = {}
    elsewhere: set[str] = set()
    for job in snapshot.document.get("jobs") or []:
        if not isinstance(job, Mapping):
            continue
        target = jobspec.effective(job, defaults).get("target")
        if not isinstance(target, Mapping):
            continue
        name = target.get("collection")
        if not isinstance(name, str) or not _usable(name):
            continue
        if (target.get("connection") or DEFAULT_NAME) in integrated:
            found.setdefault(name, []).append(str(job.get("id") or ""))
        else:
            elsewhere.add(name)
    return {name: ids for name, ids in found.items() if name not in elsewhere}


async def _last_successes(
    settings: Settings, jobs: Mapping[str, list[str]], transport: Any
) -> dict[str, str] | None:
    """The end of the newest successful run that wrote, per collection; None while the
    ingester cannot be asked."""
    token = rag_secrets(settings.papaia_config_dir).ingest_api_token
    found: dict[str, str] = {}
    try:
        async with IngestClient(
            settings.qdrant_ingest_url, token, transport=transport
        ) as client:
            service = JobsService(settings, client=client)
            for collection, job_ids in jobs.items():
                ends = []
                for job_id in filter(None, job_ids):
                    runs = await service.runs(
                        job_id=job_id, status="success", limit=RUNS_PER_JOB
                    )
                    run = next((r for r in runs if not r.dry_run), None)  # newest first
                    end = parse_iso(run.finished_at or run.started_at) if run else None
                    if end is not None:
                        ends.append(end)
                if ends:
                    found[collection] = _stamp(max(ends))
    except IngestError as exc:
        log.info("the last ingest runs are not known: %s", exc)
        return None
    return found


async def collect(
    settings: Settings, *, transport: Any = None, known: Mapping[str, str] | None = None
) -> list[dict[str, Any]]:
    """The collections of the file, sorted by name. `known` are the last runs of the file
    before, which stand while the ingester cannot be asked. Raises `Unavailable`."""
    config_dir = settings.papaia_config_dir
    api_key = rag_secrets(config_dir).api_key
    if not api_key:
        raise Unavailable("the api-key of the integrated Qdrant is not set")
    jobs = _jobs_by_collection(settings)
    async with QdrantClient(
        settings.qdrant_url,
        api_key,
        verify=tls_verify(settings.ssl_cert_file),
        transport=transport,
    ) as client:
        view = await CollectionStore(client, rag_backend(config_dir)).snapshot()
    if not view.available:
        raise Unavailable(view.reason)
    listed = [
        info
        for info in view.collections
        if info.name in jobs and data_classes.is_known(info.data_class)
    ]
    ends = await _last_successes(settings, {i.name: jobs[i.name] for i in listed}, transport)
    if ends is None:
        ends = dict(known or {})
    return [
        {
            "collection": info.name,
            "data_class": info.data_class,
            "read_roles": sorted({g.role for g in info.grants if _reader(g)}),
            "last_success_at": ends.get(info.name),
        }
        for info in sorted(listed, key=lambda i: i.name)
    ]


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def document(collections: list[dict[str, Any]], now: datetime) -> bytes:
    body = {"format": FORMAT, "generated_at": _stamp(now), "collections": collections}
    return (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _read(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except OSError:
        return None


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _rows(data: bytes | None) -> list[dict[str, Any]]:
    """The entries of a file as far as they can be read."""
    if data is None:
        return []
    try:
        rows = json.loads(data)["collections"]
        return [row for row in rows if isinstance(row, dict) and "collection" in row]
    except (ValueError, KeyError, TypeError):
        return []


def _shown_row(row: Mapping[str, Any]) -> tuple[str, ...]:
    """What the map shows of one entry: class, day of the last run, read roles."""
    roles = row.get("read_roles")
    return (
        str(row.get("data_class")),
        str(row.get("last_success_at") or "")[:10],
        *map(str, roles if isinstance(roles, list) else []),
    )


def _shown(data: bytes | None) -> dict[str, tuple[str, ...]]:
    """What a render of the map takes of a file, per collection; nothing without a file."""
    return {str(row["collection"]): _shown_row(row) for row in _rows(data)}


def _rendered(config_dir: str) -> dict[str, tuple[str, ...]] | None:
    """What the core says its last render of the map took from the file, or None where it
    says nothing: a core that does not read the file, or a map that was never rendered."""
    lints = Path(config_dir) / km.MAP_DIR / "lints.yaml"
    try:
        document = yaml.safe_load(lints.read_text(encoding="utf-8"))
        rows = document["rag_collections"]["collections"]
        return {str(name): _shown_row(row) for name, row in rows.items()}
    except (OSError, ValueError, yaml.YAMLError, KeyError, TypeError, AttributeError):
        return None


def _without_days(shown: Mapping[str, tuple[str, ...]]) -> dict[str, tuple[str, ...]]:
    return {name: (row[0], *row[2:]) for name, row in shown.items()}


async def _map_running(settings: Settings) -> bool:
    """Whether a container of the knowledge map runs. Not knowing counts as not running."""
    snapshot = await asyncio.get_running_loop().run_in_executor(
        None,
        services.load_snapshot,
        settings.papaia_config_dir,
        settings.papaia_workspace_dir,
    )
    return any(
        container.state in RUNNING_STATES
        for module in snapshot.core
        if km.PROFILE in module.profiles
        for container in module.containers
    )


async def _due(settings: Settings) -> dict[str, tuple[str, ...]] | None:
    """What a render would have to take from the file, or None when none is to be run."""
    config_dir = settings.papaia_config_dir
    if km.PROFILE not in modules.active(config_dir):
        return None
    rendered = _rendered(config_dir)
    wanted = _shown(_read(file_path(config_dir)))
    if rendered is None or rendered == wanted:
        return None
    failed = _FAILED.get(config_dir)
    if (
        failed is not None
        and failed[0] == _without_days(wanted)
        and time.monotonic() - failed[1] < RETRY_FAILED_RENDER
    ):
        return None
    return wanted if await _map_running(settings) else None


async def _queue_render(settings: Settings, queue: JobQueue | None, user: str) -> None:
    config_dir = settings.papaia_config_dir
    if queue is None:
        return
    action = knowledge_map_jobs.RENDER_ACTION
    # A render that has not started yet reads this file; one that runs may have read it.
    if any(j.action == action and j.status is JobStatus.QUEUED for j in queue.list_jobs()):
        return
    if await _due(settings) is None:
        return
    render = knowledge_map_jobs.render_callback(
        user=user, workspace_dir=settings.papaia_workspace_dir, config_dir=config_dir
    )

    async def _render_if_still_due(ctx: JobContext) -> None:
        # Asked again: the map may have been stopped or rendered while the job waited.
        services.invalidate_snapshot()
        wanted = await _due(settings)
        if wanted is None:
            ctx.log("[info] the AI map is not running or already up to date; nothing to do")
            return
        succeeded = False
        try:
            await render(ctx)
            succeeded = True
        finally:
            # A `start` can fail after its render; every new day would then fail again.
            if succeeded and _rendered(config_dir) == wanted:
                _FAILED.pop(config_dir, None)
            else:
                _FAILED[config_dir] = (_without_days(wanted), time.monotonic())

    await queue.enqueue(
        action=action,
        target="knowledge-map:collections",
        user=user,
        callback=_render_if_still_due,
    )


async def refresh(
    settings: Settings,
    *,
    queue: JobQueue | None,
    user: str,
    after_change: bool = False,
    transport: Any = None,
    now: datetime | None = None,
) -> bool:
    """Write the file, and queue a render of the map if one is due. Returns whether the file
    is current. Never raises."""
    if not rag_active(settings.papaia_config_dir):
        return True
    path = file_path(settings.papaia_config_dir)
    try:
        async with _LOCK:
            previous = _read(path)
            current = False
            try:
                known = {
                    str(row["collection"]): str(row["last_success_at"])
                    for row in _rows(previous)
                    if row.get("last_success_at")
                }
                collections = await collect(settings, transport=transport, known=known)
                _write(path, document(collections, now or datetime.now(UTC)))
                current = True
            except Exception as exc:  # noqa: BLE001 - whatever fails, the file is not current
                log.warning("%s is not written: %s", REL_PATH, exc)
                if after_change:
                    path.unlink(missing_ok=True)
        await _queue_render(settings, queue, user)
        return current
    except Exception:
        log.exception("%s could not be brought up to date", REL_PATH)
        return False


class CollectionsFileWriter:
    """The hourly writer of the file."""

    def __init__(
        self,
        settings: Settings,
        queue: JobQueue | None,
        *,
        transport: Any = None,
        delay: float = FIRST_DELAY,
        interval: float = INTERVAL,
        retry: float = RETRY_INTERVAL,
    ) -> None:
        self._settings = settings
        self._queue = queue
        self._transport = transport
        self._delay = delay
        self._interval = interval
        self._retry = retry
        self._task: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Begin writing. Needs the running event loop, so it is called from the startup hook."""
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="rag-collections-file"
            )

    def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._stopping, self._task = self._task, None

    async def stopped(self) -> None:
        """Wait until a cancelled task is gone (used by the tests)."""
        task = self._stopping
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._stopping = None

    async def _run(self) -> None:
        await asyncio.sleep(self._delay)
        while True:
            current = await refresh(
                self._settings,
                queue=self._queue,
                user="manager",
                transport=self._transport,
            )
            await asyncio.sleep(self._interval if current else self._retry)
