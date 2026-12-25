"""Background refresh of the add-on catalogs, and the record of each catalog's last refresh.

The Refresh button on the Catalogs page fetches one catalog as a job. This module does the
same without anybody pressing it:

* `CatalogRefresher` fetches every enabled git catalog whose `auto_refresh` is on, every
  `catalogs.interval_hours` of the manager's settings (Settings > Catalogs), the first time
  `FIRST_PASS_DELAY_SECONDS` after the manager starts;
* `CatalogRefresher.request_if_stale` does it when the Add-ons page is opened and the last
  attempt is older than `STALE_AFTER_SECONDS`, without making the page wait.

A refresh only fetches: it changes which versions the add-on pages offer and never installs
or upgrades anything.

A background pass is one job on the queue (`catalog:auto-refresh`, user `scheduler`), so it
never runs alongside an install or an upgrade that stages from the same clone. It is only
queued while the queue is idle and no restore, upgrade or node lock is in the way; otherwise
the pass is skipped and the next one tries again. The job does not fail when a catalog
cannot be fetched: the error goes to the record below and to the audit log, and nothing else.
A failed job would mail the recipients of the notification `job_failed` at every pass of an
installation without internet access. Each git command is bounded by `GIT_TIMEOUT_SECONDS`.

The record is `$PAPAIA_CONFIG_DIR/manager/catalog-refresh.yaml`, one entry per catalog with the
time of the last attempt, the last success and the last error. Both paths write it, the
button included, so the Catalogs page can say when a catalog was last refreshed. A damaged
file reads as "never refreshed": the next pass then refreshes every catalog and writes it anew.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from papaia_kit.correlation import new_correlation_id

from app.config import Settings
from app.core import core_catalogs, kit_audit, nodes
from app.core.addon_upgrades import invalidate_outdated_count
from app.core.audit import redact_params, write_audit_entry
from app.core.backup_run import blocking_runner
from app.core.catalogs import Catalog, load_registry, refresh_catalog_clone
from app.core.jobs import JobContext, JobQueue
from app.core.settings_store import catalog_settings

logger = logging.getLogger(__name__)

SCHEDULE = "schedule"
STALE = "stale"
MANUAL = "manual"

FIRST_PASS_DELAY_SECONDS = 120.0
# How often the loop looks whether a catalog is due. The interval itself is hours; this only
# decides how soon a changed setting or a missed pass is noticed.
TICK_SECONDS = 300.0
STALE_AFTER_SECONDS = 3600.0
GIT_TIMEOUT_SECONDS = 120.0
# The error kept in the record is the end of git's output, where the reason is.
MAX_ERROR_CHARS = 500

SCHEDULER_USER = "scheduler"

# Credentials written into a catalog URL, wherever the URL stands in an error message.
_USERINFO_IN_TEXT_RE = re.compile(r"(://)[^/\s'\"@]+@")


@dataclass(frozen=True)
class CatalogState:
    last_attempt: datetime | None = None
    last_ok: datetime | None = None
    error: str | None = None
    error_at: datetime | None = None
    trigger: str | None = None
    # What an attached catalog wants confirmed; nothing of it was taken over.
    pending: str | None = None

    @property
    def failing(self) -> bool:
        """The last attempt failed (an error newer than the last success)."""
        if self.error_at is None:
            return False
        return self.last_ok is None or self.error_at >= self.last_ok


def _state_path(config_dir: str) -> Path:
    return Path(config_dir) / "manager" / "catalog-refresh.yaml"


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def load_state(config_dir: str) -> dict[str, CatalogState]:
    """Every catalog's record. Never raises: anything unreadable is "never refreshed"."""
    try:
        raw = yaml.safe_load(_state_path(config_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        # ValueError: bytes that are not UTF-8, or a date no calendar has.
        logger.warning("catalog-refresh.yaml unreadable, treating every catalog as stale: %s", exc)
        return {}
    entries = raw.get("catalogs") if isinstance(raw, dict) else None
    if not isinstance(entries, dict):
        return {}
    states: dict[str, CatalogState] = {}
    for name, entry in entries.items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        error = entry.get("error")
        trigger = entry.get("trigger")
        pending = entry.get("pending")
        states[name] = CatalogState(
            last_attempt=_parse_time(entry.get("last_attempt")),
            last_ok=_parse_time(entry.get("last_ok")),
            error=error if isinstance(error, str) else None,
            error_at=_parse_time(entry.get("error_at")),
            trigger=trigger if isinstance(trigger, str) else None,
            pending=pending if isinstance(pending, str) else None,
        )
    return states


def _save_state(config_dir: str, states: dict[str, CatalogState]) -> None:
    path = _state_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "catalogs": {
            name: {
                key: value
                for key, value in {
                    "last_attempt": _iso(state.last_attempt),
                    "last_ok": _iso(state.last_ok),
                    "error": state.error,
                    "error_at": _iso(state.error_at),
                    "trigger": state.trigger,
                    "pending": state.pending,
                }.items()
                if value is not None
            }
            for name, state in sorted(states.items())
        }
    }
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(
        "# papaia-manager: when each add-on catalog was last refreshed. Written by the manager.\n"
        + yaml.dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    tmp.replace(path)


def short_error(exc: BaseException) -> str:
    """The part of an error worth keeping: the end of the message, at most MAX_ERROR_CHARS."""
    text = " ".join(str(exc).split()) or type(exc).__name__
    text = _USERINFO_IN_TEXT_RE.sub(r"\1***@", text)
    return text if len(text) <= MAX_ERROR_CHARS else "…" + text[-(MAX_ERROR_CHARS - 1):]


def record_result(
    config_dir: str,
    name: str,
    *,
    trigger: str,
    at: datetime,
    error: str | None = None,
    pending: str | None = None,
) -> None:
    """Write one attempt into the record: a success when `error` is None, a failure else.

    A failure keeps the time of the last success, so the page can still say how old the
    catalog it shows is. Never raises: the record is a convenience, the refresh is not.
    """
    try:
        states = load_state(config_dir)
        previous = states.get(name, CatalogState())
        if error is None:
            states[name] = CatalogState(
                last_attempt=at, last_ok=at, trigger=trigger, pending=pending
            )
        else:
            states[name] = CatalogState(
                last_attempt=at,
                last_ok=previous.last_ok,
                error=error,
                error_at=at,
                trigger=trigger,
                pending=previous.pending,
            )
        _save_state(config_dir, states)
    except OSError:
        logger.exception("could not record the refresh of catalog %s", name)


def forget(config_dir: str, name: str) -> None:
    """Drop a catalog's record: what was fetched under this name is no longer what it names.

    Never raises, like `record_result`.
    """
    try:
        states = load_state(config_dir)
        if states.pop(name, None) is not None:
            _save_state(config_dir, states)
    except OSError:
        logger.exception("could not drop the refresh record of catalog %s", name)


def auto_catalogs(config_dir: str) -> list[Catalog]:
    """The catalogs the background refresh fetches: enabled, git, `auto_refresh` on."""
    return [
        c
        for c in load_registry(config_dir).catalogs
        if c.enabled and c.type == "git" and c.auto_refresh
    ]


def failing_catalogs(config_dir: str) -> list[tuple[Catalog, CatalogState]]:
    """Enabled git catalogs whose last refresh, by the button or in the background, failed.

    For the notice of the Add-ons page: the registry and the record only, no git and no
    network. A catalog switched off for the background refresh still counts, because the
    versions it offers are just as old.
    """
    states = load_state(config_dir)
    out: list[tuple[Catalog, CatalogState]] = []
    for catalog in load_registry(config_dir).catalogs:
        state = states.get(catalog.name)
        if catalog.enabled and catalog.type == "git" and state is not None and state.failing:
            out.append((catalog, state))
    return out


def due(
    catalogs: list[Catalog],
    states: dict[str, CatalogState],
    *,
    now: datetime,
    max_age_seconds: float,
) -> list[Catalog]:
    """The catalogs whose last attempt is older than `max_age_seconds`, or that have none.

    The last attempt, not the last success: a catalog that cannot be reached is tried again
    after the same interval, not at every pass.
    """
    result = []
    for catalog in catalogs:
        last = states.get(catalog.name, CatalogState()).last_attempt
        if last is None or (now - last).total_seconds() >= max_age_seconds:
            result.append(catalog)
    return result


class CatalogRefresher:
    """Fetches the catalogs in the background. One instance, started in the startup hook."""

    def __init__(
        self,
        settings: Settings,
        queue: JobQueue,
        *,
        clock: Callable[[], datetime] | None = None,
        first_pass_delay: float = FIRST_PASS_DELAY_SECONDS,
        tick: float = TICK_SECONDS,
        stale_after: float = STALE_AFTER_SECONDS,
        git_timeout: float = GIT_TIMEOUT_SECONDS,
    ) -> None:
        self._settings = settings
        self._queue = queue
        self._clock = clock or (lambda: datetime.now(UTC))
        self._first_delay = first_pass_delay
        self._tick = tick
        self._stale_after = stale_after
        self._git_timeout = git_timeout
        self._task: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None
        # Set by shutdown: a refresher whose event loop and queue are gone starts nothing more.
        self._closed = False
        self._pending: set[asyncio.Task[Any]] = set()
        # One pass at a time across the loop, every open tab and the stale trigger: a page
        # opened while a pass is queued or running asks for nothing.
        self._busy = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Begin the loop. Needs the running event loop, so it is called from the startup hook."""
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(
                self._run(), name="catalog-refresh"
            )

    def shutdown(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            self._stopping, self._task = self._task, None
        for task in list(self._pending):
            task.cancel()

    async def stopped(self) -> None:
        """Wait until a cancelled loop is gone (used by the tests)."""
        task = self._stopping
        if task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await task
            self._stopping = None

    async def _run(self) -> None:
        await asyncio.sleep(self._first_delay)
        # The first pass after a start takes every catalog not tried within the last hour,
        # whatever the interval: a manager restarted after a while catches up at once, one
        # restarted twice in a row does not fetch twice.
        first = True
        while True:
            started = time.monotonic()
            try:
                await self.run_due(SCHEDULE, self._stale_after if first else None)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("a catalog refresh pass failed; it will be tried again")
            first = False
            await asyncio.sleep(max(0.0, started + self._tick - time.monotonic()))

    # -- triggers ------------------------------------------------------------

    def request_if_stale(self) -> bool:
        """Start a pass in the background when a catalog's last attempt is over an hour old.

        For the Add-ons page: it returns at once and never raises. True when a pass was
        started. The page shows the catalogs as they are; the next view shows the new ones.
        """
        try:
            if self._closed or self._busy or not self._due(self._stale_after):
                return False
            task = asyncio.get_running_loop().create_task(self.run_due(STALE, self._stale_after))
        except Exception:
            logger.exception("could not check whether the catalogs are stale")
            return False
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        return True

    def _interval_seconds(self) -> float:
        return catalog_settings(self._settings.papaia_config_dir).interval_hours * 3600.0

    def _due(self, max_age_seconds: float) -> list[Catalog]:
        config_dir = self._settings.papaia_config_dir
        if not catalog_settings(config_dir).auto_refresh:
            return []
        return due(
            auto_catalogs(config_dir),
            load_state(config_dir),
            now=self._clock(),
            max_age_seconds=max_age_seconds,
        )

    async def run_due(self, trigger: str, max_age_seconds: float | None = None) -> str | None:
        """Queue one refresh of every catalog that is due; the job's id, or None if none.

        Skipped (None) while another pass is in flight, while the queue has work, while a
        restore or upgrade runner is active or the installation is locked: the next pass
        tries again.
        """
        if self._closed or self._busy:
            return None
        age = self._interval_seconds() if max_age_seconds is None else max_age_seconds
        catalogs = self._due(age)
        if not catalogs:
            return None
        # Claimed before the first await: two page views at once, or one next to the loop,
        # must not both queue a pass.
        self._busy = True
        queued = False
        try:
            reason = await self._blocked()
            if reason:
                logger.info("catalog refresh skipped: %s", reason)
                return None
            # The stale trigger runs in a copy of a request's context. The pass is the
            # manager's own work, so its audit rows must not name whoever opened the page.
            with kit_audit.bound(None, new_correlation_id()):
                job = await self._queue.enqueue(
                    action="catalog:auto-refresh",
                    target=",".join(c.name for c in catalogs),
                    user=SCHEDULER_USER,
                    params={"trigger": trigger},
                    callback=self._callback(catalogs, trigger),
                )
            queued = True
        finally:
            if not queued:
                self._busy = False
        return job.id

    async def _blocked(self) -> str:
        # The queue is asked last: a job queued while docker was answering counts as well.
        runner = await blocking_runner()
        if runner is not None:
            return f"a {runner.label} is running"
        if self._queue.active_job() is not None:
            return "another job is queued or running"
        return nodes.lock_reason(
            self._settings.papaia_config_dir, self._settings.papaia_workspace_dir
        )

    def _callback(
        self, catalogs: list[Catalog], trigger: str
    ) -> Callable[[JobContext], Any]:
        async def _refresh(ctx: JobContext) -> None:
            try:
                await refresh_catalogs(
                    self._settings,
                    catalogs,
                    trigger=trigger,
                    log=ctx.log,
                    clock=self._clock,
                    git_timeout=self._git_timeout,
                    job_id=ctx.job.id,
                )
            finally:
                self._busy = False

        return _refresh


async def _refresh_attached(
    settings: Settings, catalog: Catalog, log: Callable[[str], None]
) -> str | None:
    """`papaia-ctl catalog refresh`, which takes over only what needs no confirmation; what
    else there is, or None. Nothing here confirms."""
    outcome = await core_catalogs.refresh(
        catalog.name,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
    )
    if outcome.status != "confirmation_required":
        return None
    pending = ", ".join(str(r) for r in outcome.document.get("reasons") or [])
    log(f"[warn] catalog {catalog.name!r}: nothing was changed, it wants a confirmation: {pending}")
    return pending or outcome.status


async def refresh_catalogs(
    settings: Settings,
    catalogs: list[Catalog],
    *,
    trigger: str,
    log: Callable[[str], None],
    clock: Callable[[], datetime],
    git_timeout: float | None,
    job_id: str | None = None,
) -> int:
    """Fetch each catalog, record and audit the result; the number that failed.

    Never raises for a catalog that cannot be fetched: that is the record's and the audit
    log's to say, and the next catalog is still fetched.
    """
    config_dir = settings.papaia_config_dir
    failed = 0
    for queued in catalogs:
        # The entry as it is now: fetching one deleted or switched off since the pass was
        # queued would publish its clone again, and an edited one has another source.
        catalog = next((c for c in auto_catalogs(config_dir) if c.name == queued.name), None)
        if catalog is None:
            log(f"[info] catalog {queued.name!r} is no longer refreshed automatically")
            continue
        log(f"[info] refreshing catalog {catalog.name!r} from {catalog.url} ({trigger})")
        error: str | None = None
        pending: str | None = None
        try:
            if catalog.core is not None:
                pending = await _refresh_attached(settings, catalog, log)
            else:
                for line in await refresh_catalog_clone(
                    catalog, settings.papaia_workspace_dir, git_timeout=git_timeout
                ):
                    log(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = short_error(exc)
            failed += 1
            log(f"[warn] catalog {catalog.name!r} not refreshed: {error}")
        record_result(
            config_dir, catalog.name, trigger=trigger, at=clock(), error=error, pending=pending
        )
        params: dict[str, Any] = {"trigger": trigger}
        if catalog.url:
            params["url"] = catalog.url
        if error is not None:
            params["error"] = error
        write_audit_entry(
            config_dir,
            user=SCHEDULER_USER,
            action="catalog-refresh",
            target=catalog.name,
            params=redact_params(params),
            job_id=job_id,
            result="ok" if error is None else "error",
        )
    await core_catalogs.sync_attached(config_dir, settings.papaia_workspace_dir)
    invalidate_outdated_count()
    log("[info] done" if not failed else f"[info] done, {failed} catalog(s) not refreshed")
    return failed
