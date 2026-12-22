"""The background refresh of the add-on catalogs (app.core.catalog_refresh).

What is pinned here: when a catalog is due, which catalogs the switches leave out, that a pass
waits for an idle queue and never runs twice, that a catalog that cannot be fetched fails
neither the pass nor the job (no `job_failed` mail at every interval), what the record keeps,
and that a git command that hangs is stopped. The clock is injected; nothing sleeps.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml

from app.config import Settings
from app.core import catalog_refresh, catalogs, kit_audit
from app.core.catalog_refresh import (
    CatalogRefresher,
    CatalogState,
    auto_catalogs,
    due,
    load_state,
    record_result,
)
from app.core.catalogs import Catalog, GitTimeoutError, _run_git
from app.core.jobs import JobQueue, JobStatus

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    return directory


@pytest.fixture
def settings(config_dir: Path, tmp_path: Path) -> Settings:
    return cast(
        Settings,
        SimpleNamespace(
            papaia_config_dir=str(config_dir), papaia_workspace_dir=str(tmp_path / "ws")
        ),
    )


def _registry(config_dir: Path, *catalogs: dict[str, Any]) -> None:
    (config_dir / "manager" / "catalogs.yaml").write_text(
        yaml.safe_dump({"version": 1, "catalogs": list(catalogs)}), encoding="utf-8"
    )


def _git(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "type": "git", "url": f"https://example.org/{name}.git", **extra}


def _settings_file(config_dir: Path, **catalogs: Any) -> None:
    (config_dir / "manager" / "settings.yaml").write_text(
        yaml.safe_dump({"catalogs": catalogs}), encoding="utf-8"
    )


def _audit(config_dir: Path) -> list[dict[str, Any]]:
    path = config_dir / "manager" / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stands in for git: records each fetch, fails the catalogs named `broken*`."""
    calls: list[str] = []

    async def _refresh(
        catalog: Catalog, workspace_dir: str, *, git_timeout: Any = None
    ) -> list[str]:
        calls.append(catalog.name)
        if catalog.name.startswith("broken"):
            raise RuntimeError("fetch failed (128): fatal: unable to access the remote")
        return ["From example.org"]

    async def _no_runner() -> None:
        return None

    monkeypatch.setattr(catalog_refresh, "refresh_catalog_clone", _refresh)
    monkeypatch.setattr(catalog_refresh, "blocking_runner", _no_runner)
    monkeypatch.setattr(catalog_refresh, "invalidate_outdated_count", lambda: None)
    return calls


def _refresher(
    settings: Settings, queue: JobQueue, clock: Callable[[], datetime] = lambda: NOW
) -> CatalogRefresher:
    return CatalogRefresher(settings, queue, clock=clock, first_pass_delay=0, tick=3600)


async def _drain(queue: JobQueue) -> None:
    queue.start()
    await asyncio.wait_for(queue._queue.join(), 5)  # noqa: SLF001
    queue.stop()


# ---------------------------------------------------------------------------
# the record
# ---------------------------------------------------------------------------


def test_a_failure_keeps_the_time_of_the_last_success(config_dir: Path) -> None:
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW - timedelta(hours=6))
    record_result(str(config_dir), "acme", trigger="stale", at=NOW, error="offline")

    state = load_state(str(config_dir))["acme"]

    assert state.last_ok == NOW - timedelta(hours=6)
    assert state.last_attempt == NOW
    assert (state.error, state.trigger) == ("offline", "stale")
    assert state.failing


def test_a_success_clears_the_error(config_dir: Path) -> None:
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW, error="offline")
    record_result(str(config_dir), "acme", trigger="manual", at=NOW + timedelta(minutes=1))

    state = load_state(str(config_dir))["acme"]

    assert state.error is None
    assert not state.failing
    assert state.last_ok == NOW + timedelta(minutes=1)


@pytest.mark.parametrize("text", ["::: not yaml", "- a list\n", "catalogs: 3\n"])
def test_a_damaged_record_reads_as_never_refreshed(config_dir: Path, text: str) -> None:
    (config_dir / "manager" / "catalog-refresh.yaml").write_text(text, encoding="utf-8")

    assert load_state(str(config_dir)) == {}
    # And the next attempt writes it anew.
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW)
    assert load_state(str(config_dir))["acme"].last_ok == NOW


# ---------------------------------------------------------------------------
# which catalogs, and when
# ---------------------------------------------------------------------------


def test_only_enabled_git_catalogs_with_the_switch_on_are_fetched(config_dir: Path) -> None:
    _registry(
        config_dir,
        _git("acme"),
        _git("off", auto_refresh=False),
        _git("disabled", enabled=False),
        {"name": "local", "type": "local", "path": "/tmp/x"},
    )

    assert [c.name for c in auto_catalogs(str(config_dir))] == ["acme"]


def test_a_catalog_is_due_when_never_tried_or_tried_an_interval_ago() -> None:
    catalogs = [Catalog(name=n, type="git") for n in ("new", "old", "fresh", "failed")]
    states = {
        "old": CatalogState(last_attempt=NOW - timedelta(hours=6)),
        "fresh": CatalogState(last_attempt=NOW - timedelta(hours=5, minutes=59)),
        # The attempt counts, not the success: an unreachable catalog waits an interval too.
        "failed": CatalogState(last_attempt=NOW - timedelta(hours=1), error="offline"),
    }

    result = due(catalogs, states, now=NOW, max_age_seconds=6 * 3600)

    assert [c.name for c in result] == ["new", "old"]


# ---------------------------------------------------------------------------
# a pass
# ---------------------------------------------------------------------------


async def test_a_due_pass_queues_one_job_that_fetches_records_and_audits(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"), _git("other"))
    queue = JobQueue(str(config_dir))

    job_id = await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE)
    assert job_id is not None
    await _drain(queue)

    job = queue.get_job(job_id)
    assert job is not None
    assert (job.action, job.user, job.status) == (
        "catalog:auto-refresh", "scheduler", JobStatus.SUCCEEDED
    )
    assert job.params == {"trigger": "schedule"}
    assert fetches == ["acme", "other"]
    states = load_state(str(config_dir))
    assert states["acme"].last_ok == NOW
    assert states["other"].trigger == "schedule"
    entries = [e for e in _audit(config_dir) if e["action"] == "catalog-refresh"]
    assert [(e["target"], e["user"], e["result"]) for e in entries] == [
        ("acme", "scheduler", "ok"),
        ("other", "scheduler", "ok"),
    ]


async def test_a_catalog_that_cannot_be_fetched_fails_neither_the_pass_nor_the_job(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("broken"), _git("acme"))
    queue = JobQueue(str(config_dir))
    finished: list[JobStatus] = []
    queue.add_finished_listener(lambda job: finished.append(job.status))

    await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE)
    await _drain(queue)

    # A failed job would mail `job_failed` at every pass of an installation without internet.
    assert finished == [JobStatus.SUCCEEDED]
    assert fetches == ["broken", "acme"]
    states = load_state(str(config_dir))
    assert states["broken"].failing
    assert "unable to access the remote" in (states["broken"].error or "")
    assert states["acme"].last_ok == NOW
    broken = next(e for e in _audit(config_dir) if e["target"] == "broken")
    assert broken["result"] == "error"
    assert "unable to access" in broken["params"]["error"]


async def test_nothing_is_queued_when_nothing_is_due(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW - timedelta(hours=1))
    queue = JobQueue(str(config_dir))

    assert await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE) is None
    assert queue.list_jobs() == []


async def test_the_interval_comes_from_the_settings(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW - timedelta(hours=2))
    _settings_file(config_dir, interval_hours=1)
    queue = JobQueue(str(config_dir))

    assert await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE) is not None


async def test_the_global_switch_turns_every_pass_off(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    _settings_file(config_dir, auto_refresh=False)
    queue = JobQueue(str(config_dir))
    refresher = _refresher(settings, queue)

    assert await refresher.run_due(catalog_refresh.SCHEDULE) is None
    assert refresher.request_if_stale() is False
    assert queue.list_jobs() == []


async def test_a_pass_waits_for_an_idle_queue(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))

    async def _other(_ctx: Any) -> None:
        return None

    await queue.enqueue(action="addon:install", target="x", user="u", callback=_other)

    assert await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE) is None
    assert [j.action for j in queue.list_jobs()] == ["addon:install"]


async def test_a_pass_is_skipped_while_a_restore_or_upgrade_runs(
    settings: Settings, config_dir: Path, fetches: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))

    async def _upgrade() -> Any:
        return SimpleNamespace(label="upgrade", target="1.13.0")

    monkeypatch.setattr(catalog_refresh, "blocking_runner", _upgrade)

    assert await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE) is None
    assert queue.list_jobs() == []


async def test_only_one_pass_is_in_flight(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    refresher = _refresher(settings, queue)

    first = await refresher.run_due(catalog_refresh.SCHEDULE)
    second = await refresher.run_due(catalog_refresh.STALE, 0)

    assert first is not None
    assert second is None
    await _drain(queue)
    # Once the pass has ended, the next one may run.
    assert await refresher.run_due(catalog_refresh.STALE, 0) is not None


async def test_opening_the_add_ons_page_fetches_catalogs_older_than_an_hour(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW - timedelta(minutes=30))
    refresher = _refresher(settings, queue)

    assert refresher.request_if_stale() is False

    record_result(str(config_dir), "acme", trigger="schedule", at=NOW - timedelta(minutes=61))
    assert refresher.request_if_stale() is True
    await asyncio.gather(*refresher._pending)  # noqa: SLF001
    await _drain(queue)

    assert fetches == ["acme"]
    assert load_state(str(config_dir))["acme"].trigger == "stale"


async def test_the_loop_runs_a_first_pass_after_its_delay(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    queue.start()
    refresher = _refresher(settings, queue)

    refresher.start()
    for _ in range(100):
        if load_state(str(config_dir)):
            break
        await asyncio.sleep(0.01)
    refresher.shutdown()
    await refresher.stopped()
    queue.stop()

    assert fetches == ["acme"]


async def test_the_first_pass_after_a_start_catches_up_on_catalogs_older_than_an_hour(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    # Tried two hours ago: not due within the six-hour interval, but the manager was down.
    _registry(config_dir, _git("acme"), _git("recent"))
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW - timedelta(hours=2))
    record_result(str(config_dir), "recent", trigger="schedule", at=NOW - timedelta(minutes=10))
    queue = JobQueue(str(config_dir))
    queue.start()
    refresher = _refresher(settings, queue)

    refresher.start()
    for _ in range(100):
        if load_state(str(config_dir))["acme"].last_attempt == NOW:
            break
        await asyncio.sleep(0.01)
    refresher.shutdown()
    await refresher.stopped()
    queue.stop()

    assert fetches == ["acme"]


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------


async def test_a_command_that_hangs_is_stopped() -> None:
    with pytest.raises(GitTimeoutError, match="did not finish within"):
        await _run_git(["sleep", "5"], 0.2)


async def test_git_never_waits_for_a_password(monkeypatch: pytest.MonkeyPatch) -> None:
    code, lines = await _run_git(["sh", "-c", "echo $GIT_TERMINAL_PROMPT"], 5)

    assert (code, lines) == (0, ["0"])


async def test_a_refresher_that_was_shut_down_starts_nothing(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    refresher = _refresher(settings, queue)

    refresher.shutdown()

    # Its loop and queue may already be gone with the event loop they ran on.
    assert refresher.request_if_stale() is False
    assert await refresher.run_due(catalog_refresh.SCHEDULE) is None
    assert queue.list_jobs() == []


# ---------------------------------------------------------------------------
# the notice of the Add-ons page
# ---------------------------------------------------------------------------


def test_only_enabled_git_catalogs_whose_last_refresh_failed_are_named(config_dir: Path) -> None:
    _registry(
        config_dir,
        _git("broken"),
        _git("broken-off", auto_refresh=False),
        _git("broken-disabled", enabled=False),
        _git("recovered"),
        _git("fine"),
        {"name": "local", "type": "local", "path": "/tmp/x"},
    )
    for name in ("broken", "broken-off", "broken-disabled", "recovered", "local"):
        record_result(str(config_dir), name, trigger="schedule", at=NOW, error="offline")
    record_result(str(config_dir), "recovered", trigger="manual", at=NOW + timedelta(minutes=5))
    record_result(str(config_dir), "fine", trigger="schedule", at=NOW)

    names = [c.name for c, _ in catalog_refresh.failing_catalogs(str(config_dir))]

    # Switched off for the background refresh, its versions are just as old.
    assert names == ["broken", "broken-off"]


# ---------------------------------------------------------------------------
# what a stopped command and concurrent requests must not break
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
async def test_a_hanging_helper_of_git_is_stopped_with_it() -> None:
    # git runs an https fetch in a child that holds the output pipe open.
    started = time.monotonic()

    with pytest.raises(GitTimeoutError):
        await _run_git(["sh", "-c", "sleep 30; echo late"], 0.2)

    assert time.monotonic() - started < 10


async def test_a_clone_that_was_stopped_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch" / "acme"
    monkeypatch.setattr(catalogs, "_scratch_clone_dir", lambda name: scratch)

    async def _stopped(cmd: list[str], limit: float | None) -> tuple[int, list[str]]:
        (scratch / ".git").mkdir(parents=True, exist_ok=True)
        raise GitTimeoutError("git clone did not finish within 1 s")

    monkeypatch.setattr(catalogs, "_run_git", _stopped)
    catalog = Catalog(name="acme", type="git", url="https://example.org/acme.git")

    with pytest.raises(GitTimeoutError):
        await catalogs.refresh_catalog_clone(catalog, str(tmp_path / "ws"), git_timeout=1)

    # The next refresh clones afresh instead of fetching into half a repository.
    assert not scratch.exists()


async def test_two_passes_asked_for_at_once_queue_one_job(
    settings: Settings, config_dir: Path, fetches: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _slow_runner() -> None:
        await asyncio.sleep(0.01)

    monkeypatch.setattr(catalog_refresh, "blocking_runner", _slow_runner)
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    refresher = _refresher(settings, queue)

    ids = await asyncio.gather(
        refresher.run_due(catalog_refresh.STALE, 0), refresher.run_due(catalog_refresh.STALE, 0)
    )

    assert [i for i in ids if i is not None] == [ids[0]]
    assert len(queue.list_jobs()) == 1


async def test_a_pass_started_by_a_page_view_is_not_recorded_as_that_person(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    refresher = _refresher(settings, queue)

    with kit_audit.bound(kit_audit.person("someone", azp="manager"), "request-1"):
        job_id = await refresher.run_due(catalog_refresh.STALE, 0)

    assert job_id is not None
    binding = queue._bindings[job_id]  # noqa: SLF001
    assert binding.actor is None
    assert binding.correlation_id != "request-1"


async def test_a_catalog_deleted_after_the_pass_was_queued_is_not_fetched(
    settings: Settings, config_dir: Path, fetches: list[str]
) -> None:
    _registry(config_dir, _git("acme"), _git("gone"))
    queue = JobQueue(str(config_dir))
    refresher = _refresher(settings, queue)
    await refresher.run_due(catalog_refresh.SCHEDULE)

    _registry(config_dir, _git("acme"))
    await _drain(queue)

    assert fetches == ["acme"]
    assert "gone" not in load_state(str(config_dir))


@pytest.mark.parametrize(
    "content", [b"\xff\xfe\x00", b"catalogs:\n  acme:\n    last_attempt: 2026-13-45\n"]
)
def test_a_record_that_cannot_be_decoded_reads_as_never_refreshed(
    config_dir: Path, content: bytes
) -> None:
    (config_dir / "manager" / "catalog-refresh.yaml").write_bytes(content)

    assert load_state(str(config_dir)) == {}


def test_credentials_in_an_error_message_are_masked() -> None:
    error = RuntimeError("fatal: unable to access 'https://user:s3cret@example.org/x.git/'")

    assert "s3cret" not in catalog_refresh.short_error(error)


def test_forgetting_a_catalog_drops_only_its_record(config_dir: Path) -> None:
    record_result(str(config_dir), "acme", trigger="schedule", at=NOW)
    record_result(str(config_dir), "other", trigger="schedule", at=NOW)

    catalog_refresh.forget(str(config_dir), "acme")

    assert list(load_state(str(config_dir))) == ["other"]


async def test_an_edited_url_is_what_gets_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _repo(name: str) -> Path:
        repo = tmp_path / name
        repo.mkdir()
        (repo / "marker").write_text(name, encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", name]):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                cwd=repo, check=True,
            )
        return repo

    monkeypatch.setattr(catalogs, "_scratch_clone_dir", lambda name: tmp_path / "scratch")
    workspace = tmp_path / "ws"
    marker = workspace / "addons" / "_catalogs" / "acme" / "marker"
    former, current = _repo("former"), _repo("current")

    for source in (former, current):
        catalog = Catalog(name="acme", type="git", url=source.as_uri())
        await catalogs.refresh_catalog_clone(catalog, str(workspace))
        assert marker.read_text(encoding="utf-8") == source.name


async def test_a_catalog_edited_after_the_pass_was_queued_is_fetched_as_it_is_now(
    settings: Settings, config_dir: Path, fetches: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []

    async def _refresh(catalog: Catalog, workspace_dir: str, **_: Any) -> list[str]:
        seen.append(catalog.url)
        return []

    monkeypatch.setattr(catalog_refresh, "refresh_catalog_clone", _refresh)
    _registry(config_dir, _git("acme"))
    queue = JobQueue(str(config_dir))
    await _refresher(settings, queue).run_due(catalog_refresh.SCHEDULE)

    _registry(config_dir, _git("acme", url="https://example.org/moved.git"))
    await _drain(queue)

    assert seen == ["https://example.org/moved.git"]
