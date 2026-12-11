"""The window in which the edge serves Keycloak's admin console (core ADR 0038).

Behind the bundled proxy the edge answers Keycloak's admin console under `/admin` with 403.
The core opens it for a short window with an end time (`papaia-ctl keycloak-console`): it
records the window in its configuration directory, writes the end time into the proxy host,
which refuses `/admin` again by itself once it has passed, and writes a `papaia.audit/1` row
for every step. This module asks the core for the window and passes an identity
administrator's request on; it keeps nothing of its own.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from app.core import ctl

# The core release that has `keycloak-console`, and the file that tells it is there.
MIN_CORE_VERSION = "1.12.0"
_CORE_MODULE = Path("papaia") / "tools" / "lib" / "idp_console.py"


class ConsoleError(Exception):
    """The core refused a request or could not carry it out; the text says why."""

    def __init__(self, message: str, *, refused: bool) -> None:
        super().__init__(message)
        self.refused = refused


@dataclass(frozen=True)
class Window:
    until: str
    opened: str
    by: str
    reason: str


@dataclass(frozen=True)
class ConsoleState:
    """What the core says about the window: whether this installation allows one, its
    longest length, and the window that is open, if any."""

    available: bool
    refusal: str | None
    max_minutes: int
    open: bool
    window: Window | None
    note: str | None = None


def core_supports(workspace_dir: str) -> bool:
    """Whether the core in the workspace has `keycloak-console`."""
    return (Path(workspace_dir) / _CORE_MODULE).is_file()


def _message(stdout: str, stderr: str) -> str:
    """The core's own sentence: its last line on stderr without the "Refused:" or "ERROR:"
    prefix, else stdout's."""
    for text in (stderr, stdout):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            last = lines[-1]
            for prefix in ("Refused:", "ERROR:"):
                if last.startswith(prefix):
                    return last[len(prefix):].strip()
            return last
    return ""


def _state(document: object) -> ConsoleState:
    if not isinstance(document, dict):
        raise ValueError("not an object")
    window = document.get("window")
    found: Window | None = None
    if window is not None:
        if not isinstance(window, dict):
            raise ValueError("window is not an object")
        found = Window(
            until=str(window["until"]),
            opened=str(window["opened"]),
            by=str(window["by"]),
            reason=str(window["reason"]),
        )
    available = document["available"]
    max_minutes = document["max_minutes"]
    is_open = document["open"]
    if not (isinstance(available, bool) and isinstance(is_open, bool)):
        raise ValueError("available and open are true or false")
    if isinstance(max_minutes, bool) or not isinstance(max_minutes, int):
        raise ValueError("max_minutes is a number")
    refusal = document.get("refusal")
    note = document.get("note")
    return ConsoleState(
        available=available,
        refusal=str(refusal) if refusal is not None else None,
        max_minutes=max_minutes,
        open=is_open,
        window=found,
        note=str(note) if note is not None else None,
    )


async def read_state(*, workspace_dir: str, config_dir: str) -> ConsoleState:
    """The window as the core records it. ConsoleError when the core cannot say."""
    try:
        code, out, err = await ctl.run_idp_console(
            action="status", workspace_dir=workspace_dir, config_dir=config_dir, limit=30.0
        )
    except ctl.CtlError as exc:
        raise ConsoleError(str(exc), refused=False) from exc
    if code != 0:
        raise ConsoleError(_message(out, err) or f"exit code {code}", refused=False)
    try:
        return _state(json.loads(out))
    except (ValueError, KeyError, TypeError) as exc:
        raise ConsoleError(f"the core's answer cannot be read: {exc}", refused=False) from exc


async def open_window(
    *, workspace_dir: str, config_dir: str, minutes: int, reason: str, person: str
) -> str:
    """Open the window for `minutes`; the core's confirmation. ConsoleError with `refused`
    for a refusal of the core (exit 2), without it for a proxy it could not correct."""
    return await _change("open", workspace_dir, config_dir, person, minutes, reason)


async def close_window(*, workspace_dir: str, config_dir: str, person: str) -> str:
    """End the window now; the core's confirmation. ConsoleError as for `open_window`."""
    return await _change("close", workspace_dir, config_dir, person, None, None)


async def _change(
    action: str,
    workspace_dir: str,
    config_dir: str,
    person: str,
    minutes: int | None,
    reason: str | None,
) -> str:
    try:
        code, out, err = await ctl.run_idp_console(
            action=action,
            workspace_dir=workspace_dir,
            config_dir=config_dir,
            minutes=minutes,
            reason=reason,
            requested_by=person,
        )
    except ctl.CtlError as exc:
        raise ConsoleError(str(exc), refused=False) from exc
    if code == 0:
        return _message(out, "")
    raise ConsoleError(_message(out, err) or f"exit code {code}", refused=code == 2)
