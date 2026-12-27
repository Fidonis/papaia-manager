"""A change of the active model gateway that has not reached the stack yet.

Consumers follow the setting in the root `.env` only once the whole stack has been started
again. Until then they may still run on the other gateway, so the manager records the change
and does not let LiteLLM be switched off meanwhile.

A change counts as arrived when a stack action that starts everything (`start`, `restart`)
has succeeded and began after the change was stored. Without that proof it stays open,
including when Docker cannot be asked."""
from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.core import gateway, runner

_MARKER = Path("manager") / "gateway-switch.json"
_STARTING_ACTIONS = ("start", "restart")


@dataclass(frozen=True)
class Switch:
    source: str
    target: str
    # A stack start proves the change only when it began after this.
    at: datetime


def marker_path(config_dir: str) -> Path:
    return Path(config_dir) / _MARKER


def recorded(config_dir: str) -> Switch | None:
    """The open change, or None. A record that cannot be read is still an open change."""
    path = marker_path(config_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(data["at"])
        if at.tzinfo is None:
            raise ValueError("no time zone")
        return Switch(str(data["from"]), str(data["to"]), at)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        try:
            at = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
        except OSError:
            at = datetime.now(UTC)
        return Switch("", "", at)


def record(config_dir: str, switch: Switch) -> None:
    """Write the record. Raises OSError, and a change must not be made then."""
    path = marker_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    body = {"from": switch.source, "to": switch.target, "at": switch.at.isoformat()}
    tmp.write_text(json.dumps(body) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def remove(config_dir: str) -> None:
    with contextlib.suppress(OSError):
        marker_path(config_dir).unlink(missing_ok=True)


def pending(config_dir: str) -> bool:
    """Whether consumers may still run on another gateway than the root `.env` names.

    Besides the record, the manager's own environment tells: a container created before the
    setting changed (also with `papaia-ctl` on the host) still carries the old value."""
    if recorded(config_dir) is not None:
        return True
    own = os.environ.get(gateway.SETTING, "").strip()
    if not own:
        return False
    own_gateway = gateway.AGENTGATEWAY if own.lower() == gateway.AGENTGATEWAY else gateway.LITELLM
    return own_gateway != gateway.active_gateway(config_dir, own)


async def settle(config_dir: str) -> None:
    """Close the record once a stack action shows that the stack was started after it.

    To be called before a finished stack runner is removed: it is the only proof there is."""
    switch = recorded(config_dir)
    if switch is None:
        return
    try:
        run = await runner.find_runner(runner.STACK_KIND)
        if run is None or run.target not in _STARTING_ACTIONS or not run.succeeded:
            return
        started = datetime.fromisoformat(run.started_at)
        # Read again: a change stored while Docker was asked is not the one the start proves.
        if started >= switch.at and recorded(config_dir) == switch:
            remove(config_dir)
    except (runner.RunnerError, ValueError, TypeError):
        return
