"""The window in which the edge serves Keycloak's admin console (core ADR 0038).

Behind the bundled proxy the edge answers Keycloak's admin console under `/admin` with 403.
The core opens it for a short window with an end time (`papaia-ctl keycloak-console`): it
records the window in its configuration directory, writes the end time into the proxy host,
which refuses `/admin` again by itself once it has passed, and writes a `papaia.audit/1` row
for every step. This module asks the core for the window and passes an identity
administrator's request on; it keeps nothing of its own.

Whether windows are allowed at all is a setting of the installation (`SETTING`) that only a
person with access to the host changes. The manager neither writes it nor has a route for it;
`setting_command` is the command it shows to that person.
"""
from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

from app.core import ctl

# The core release that has `keycloak-console`, and the file that tells it is there.
MIN_CORE_VERSION = "1.12.0"
_CORE_MODULE = Path("papaia") / "tools" / "lib" / "idp_console.py"

# The longest window in minutes, in the `.env` of the configuration directory: 0 allows none.
SETTING = "KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES"
# What the command to allow windows sets, as an example.
EXAMPLE_MINUTES = 60
# Shown where the manager cannot tell the directory's path on the host.
UNKNOWN_DIRECTORY = "/path/to/papaia-config"
# A folder of a Windows drive: as Windows writes it, as WSL mounts it, and as Docker Desktop does.
_DRIVE = re.compile(r"([A-Za-z]):[\\/](.*)")
_MOUNTED_DRIVE = re.compile(r"(?:/mnt|/host_mnt|/run/desktop/mnt/host)/([a-z])/(.*)")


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

    @property
    def off_by_setting(self) -> bool:
        """Whether only the setting stands in the way: it is 0, or no number the core takes. The
        core names the setting in no other refusal, and gives the others before it."""
        return not self.available and SETTING in (self.refusal or "")


@dataclass(frozen=True)
class SettingsFile:
    """The `.env` that holds the setting, as the host names it."""

    path: str
    known: bool  # False: the path is a placeholder
    wsl: bool  # a folder of a Windows drive, in the form WSL takes


def settings_file(config_dir: str) -> SettingsFile:
    """The file on the host. The core mounts the configuration directory under its host path, so
    the manager's own path is the host's; a Windows drive becomes the path WSL has for it."""
    text = config_dir.strip()
    drive = _DRIVE.fullmatch(text) or _MOUNTED_DRIVE.fullmatch(text)
    if drive is not None:
        text = f"/mnt/{drive[1].lower()}/" + drive[2].replace("\\", "/")
    known = text.startswith("/") and text.isprintable()
    directory = text.rstrip("/") if known else UNKNOWN_DIRECTORY
    return SettingsFile(f"{directory}/.env", known=known, wsl=known and drive is not None)


def setting_command(file: SettingsFile, minutes: int) -> str:
    """The command that sets the longest window, for a shell on the host.

    It changes the lines of the setting only, adds one where there is none, and prints it. The
    new text goes into the file that is there, so its owner and mode stay. The copy in between is
    readable for the caller only, since the file holds secrets, and is removed only once the file
    is written: a full disk loses nothing.
    """
    program = (
        r'''$0 ~ "^[ \t]*" n "[ \t]*=" {$0 = n "=" v; d = 1} {print} '''
        r'''END {if (!d) print n "=" v}'''
    )
    return (
        f"f={shlex.quote(file.path)}; t=$(mktemp) && "
        f"awk -v n={SETTING} -v v={minutes:d} '{program}' \"$f\" > \"$t\" && "
        f"cat \"$t\" > \"$f\" && rm -f \"$t\"; grep '^{SETTING}=' \"$f\""
    )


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
