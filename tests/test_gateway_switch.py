"""A change of the model gateway stays open until a stack start shows that it arrived."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from app.core import ctl, gateway_switch, runner
from app.core.config import modules

STORED = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
AFTER = "2026-01-10T12:00:01.123456789Z"
BEFORE = "2026-01-10T11:59:59.000000000Z"


def _config(tmp_path: Path, active: str = "agentgateway") -> str:
    (tmp_path / ".env").write_text(f"PAPAIA_MODEL_GATEWAY={active}\n", encoding="utf-8")
    return str(tmp_path)


def _open(config: str) -> None:
    gateway_switch.record(config, gateway_switch.Switch("litellm", "agentgateway", STORED))


def _runner(monkeypatch: pytest.MonkeyPatch, found: Any) -> None:
    async def find_runner(kind: Any = None) -> Any:
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(runner, "find_runner", find_runner)


def _run(
    action: str = "start", status: str = "exited", code: int = 0, started: str = AFTER
) -> runner.RunnerStatus:
    return runner.RunnerStatus(
        name=f"stack-{action}",
        target=action,
        status=status,
        exit_code=code,
        started_at=started,
        finished_at="",
    )


@pytest.fixture(autouse=True)
def _no_manager_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAPAIA_MODEL_GATEWAY", raising=False)


def test_nothing_is_open_without_a_record(tmp_path: Path) -> None:
    assert gateway_switch.pending(_config(tmp_path)) is False


@pytest.mark.parametrize("action", ["start", "restart"])
def test_a_stack_start_after_the_change_closes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    config = _config(tmp_path)
    _open(config)
    _runner(monkeypatch, _run(action))
    asyncio.run(gateway_switch.settle(config))
    assert gateway_switch.pending(config) is False


@pytest.mark.parametrize(
    "found",
    [
        None,
        _run("stop"),
        _run(code=1),
        _run(status="running"),
        _run(started=BEFORE),
        _run(started=""),
        runner.RunnerError("docker is not available"),
    ],
    ids=["no-runner", "stop", "failed", "running", "older", "no-time", "no-docker"],
)
def test_anything_else_leaves_it_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: Any
) -> None:
    config = _config(tmp_path)
    _open(config)
    _runner(monkeypatch, found)
    asyncio.run(gateway_switch.settle(config))
    assert gateway_switch.pending(config) is True


@pytest.mark.parametrize("content", ["", "not json", "{}", '{"from": "a", "to": "b", "at": 1}'])
def test_a_record_that_cannot_be_read_is_still_open(tmp_path: Path, content: str) -> None:
    config = _config(tmp_path)
    path = gateway_switch.marker_path(config)
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert gateway_switch.pending(config) is True


@pytest.mark.parametrize(
    ("own", "stored", "open_"),
    [
        ("", "agentgateway", False),
        ("agentgateway", "agentgateway", False),
        ("litellm", "litellm", False),
        ("litellm", "agentgateway", True),
        ("agentgateway", "litellm", True),
    ],
)
def test_a_manager_created_before_the_change_tells_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, stored: str, open_: bool
) -> None:
    """The setting can also be changed with `papaia-ctl` on the host."""
    monkeypatch.setenv("PAPAIA_MODEL_GATEWAY", own)
    assert gateway_switch.pending(_config(tmp_path, stored)) is open_


def test_the_managers_old_values_are_not_handed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Compose would take them over `.env`, and recreate the manager with the old one."""
    monkeypatch.setenv("PAPAIA_MODEL_GATEWAY", "litellm")
    monkeypatch.setenv("PAPAIA_MODEL_GATEWAY_URL", "http://litellm:4000")
    monkeypatch.setenv("PATH_OF_SOMETHING", "kept")
    env = ctl._child_env()
    assert "PAPAIA_MODEL_GATEWAY" not in env and "PAPAIA_MODEL_GATEWAY_URL" not in env
    assert env["PATH_OF_SOMETHING"] == "kept"


@pytest.mark.parametrize(("recorded", "says_delete"), [(True, True), (False, False)])
def test_only_a_record_is_offered_for_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorded: bool, says_delete: bool
) -> None:
    config = _config(tmp_path)
    if recorded:
        _open(config)
    else:
        monkeypatch.setenv("PAPAIA_MODEL_GATEWAY", "litellm")
    with pytest.raises(modules.ModuleError, match="stays on until") as refused:
        modules.refuse_active_gateway("litellm", config)
    assert ("gateway-switch.json" in str(refused.value)) is says_delete


def test_a_change_stored_while_docker_is_asked_stays_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    _open(config)
    newer = gateway_switch.Switch("agentgateway", "litellm", datetime(2026, 1, 11, tzinfo=UTC))

    async def find_runner(kind: Any = None) -> Any:
        gateway_switch.record(config, newer)
        return _run()

    monkeypatch.setattr(runner, "find_runner", find_runner)
    asyncio.run(gateway_switch.settle(config))
    assert gateway_switch.recorded(config) == newer
