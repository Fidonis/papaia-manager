"""Clearing one account's chat history: LibreChat's, through the core's `librechat
clear-history`, and the workplace's, through `work clear-history`.

The core command (papAIa core 1.9.0) removes a LibreChat user's conversations with their
sub-threads, messages, files, shared links and tool call records, and keeps the account, its
agents and its prompts. It finds the user by e-mail address and runs inside the running
LibreChat container, so the manager only hands it the address of a Keycloak account.

The Users page asks twice: a dry run for the counts the confirmation shows, and after the
confirmation the deletion itself as a queued job. Both print the core's summary, a few lines
of `label  count`, which `parse_counts` reads; a failure is an `ERROR:` (Python) or `[error]`
(shell) line, which `core_error` picks out. Nothing is decided here that the core decides:
an unknown user or a stopped LibreChat is the core's message, shown as it is.

The workplace's command (core 1.16.0) is handled the same way. It removes the person's
conversations with messages, files and tool call records, and keeps one whose answer is being
written; its summary has the same labels, without shared links, and a line for those kept.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.core.ctl import CtlError, count_chat_history, count_work_history
from app.i18n import gettext as _

MIN_CORE_VERSION = "1.9.0"

# Where the core keeps the command, and what shows that it is there: the shell verb papaia-ctl
# dispatches the deletion to, and the Python sub-command the dry run calls. A version number
# would be wrong for a checkout that has the change before the release.
_SHELL_SCRIPT = Path("papaia") / "tools" / "lib" / "sh" / "librechat.sh"
_SHELL_MARKER = "cmd_librechat_clear_history()"
_PY_SCRIPT = Path("papaia") / "tools" / "lib" / "cli.py"
_PY_MARKER = '"librechat-clear-history"'
WORK_MIN_CORE_VERSION = "1.16.0"
_WORK_SHELL_SCRIPT = Path("papaia") / "tools" / "lib" / "sh" / "work.sh"
_WORK_SHELL_MARKER = "cmd_work_clear_history()"
_WORK_PY_MARKER = '"work-clear-history"'

# The job's action and the audit entry's, for success, partial success and failure alike.
AUDIT_ACTION = "user.chat-history.clear"
WORK_AUDIT_ACTION = "user.work-history.clear"

# The core's labels (`librechat_history.KINDS`) and the keys they are reported under here.
_LABELS: dict[str, str] = {
    "conversations": "conversations",
    "messages": "messages",
    "files": "files",
    "shared links": "shared_links",
    "tool call records": "tool_calls",
}
_COUNT_LINE = re.compile(
    r"^\s+(conversations|messages|files|shared links|tool call records)\s+(\d+)"
    r"(?:\s+\(including (\d+) sub-threads?\))?\s*$"
)
_FAILED_LINE = re.compile(r"^\s+(\d+) file\(s\) could not be removed from storage")
_SKIPPED_LINE = re.compile(r"^\s+(\d+) conversation\(s\) in use\b")
_ERROR_LINE = re.compile(r"^(?:ERROR:|\[error\])\s*(.+?)\s*$")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class ChatHistoryError(Exception):
    """The history could not be read or cleared; the message is the reason, for the page."""


@dataclass(frozen=True)
class HistoryCounts:
    """What a dry run would remove, or what a deletion removed."""

    conversations: int = 0
    sub_threads: int = 0
    messages: int = 0
    files: int = 0
    shared_links: int = 0
    tool_calls: int = 0
    # Files the deletion could not remove from storage; their records are kept.
    files_failed: int = 0
    # Conversations the workplace keeps because an answer is being written.
    skipped: int = 0

    @property
    def empty(self) -> bool:
        return not (
            self.conversations
            or self.messages
            or self.files
            or self.shared_links
            or self.tool_calls
        )

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "empty": self.empty}


def core_supports_clear_history(workspace_dir: str) -> bool:
    """Whether the papaia core in the workspace has `librechat clear-history`."""
    return _core_has(workspace_dir, _SHELL_SCRIPT, _SHELL_MARKER, _PY_MARKER)


def core_supports_clear_work_history(workspace_dir: str) -> bool:
    """Whether the papaia core in the workspace has `work clear-history`."""
    return _core_has(workspace_dir, _WORK_SHELL_SCRIPT, _WORK_SHELL_MARKER, _WORK_PY_MARKER)


def _core_has(workspace_dir: str, shell_script: Path, shell_marker: str, py_marker: str) -> bool:
    """Both files are read on every call (about half a millisecond): a core can be upgraded in
    place without a newer timestamp, so a result kept by timestamp could outlive it."""
    workspace = Path(workspace_dir)
    try:
        return (
            shell_marker
            in (workspace / shell_script).read_text(encoding="utf-8", errors="replace")
            and py_marker in (workspace / _PY_SCRIPT).read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return False


def core_requirement_message() -> str:
    return _("Clearing chats needs papAIa core %(version)s or newer.") % {
        "version": MIN_CORE_VERSION
    }


def work_requirement_message() -> str:
    return _("Clearing the workplace history needs papAIa core %(version)s or newer.") % {
        "version": WORK_MIN_CORE_VERSION
    }


def work_switched_off(config_dir: str) -> bool:
    """Whether the workplace (profile `work`) does not run here. The core switches it on with
    every installation; a configuration that has not been set up since has none."""
    from app.core.config import modules  # imports the core's job helpers, not needed above

    return "work" not in modules.active(config_dir)


def work_off_message() -> str:
    return _("The workplace is switched off.")


def chat_switched_off(workspace_dir: str, config_dir: str) -> bool:
    """Whether the chat is switched off, so its history can't be cleared: a core that switches
    it (1.11.0, its module table lists `librechat`) without the profile `librechat`. Before
    1.11.0 the chat was part of every installation."""
    from app.core.config import modules  # imports the core's job helpers, not needed above

    return modules.core_lists_module(workspace_dir, "librechat") and (
        "librechat" not in modules.active(config_dir)
    )


def chat_off_message() -> str:
    return _("The chat is switched off (Settings › Modules).")


def _clean(text: str) -> list[str]:
    return [_ANSI.sub("", line).rstrip() for line in text.splitlines()]


def parse_counts(text: str) -> HistoryCounts | None:
    """The counts in the core's summary, or None when the output has none.

    The summary is the last thing the command prints, so a later block wins over an earlier
    one (the shell wrapper prints a dry run's before its prompt, which `-y` skips)."""
    found: dict[str, int] = {}
    sub_threads = 0
    failed = 0
    skipped = 0
    for line in _clean(text):
        match = _COUNT_LINE.match(line)
        if match:
            key = _LABELS[match.group(1)]
            found[key] = int(match.group(2))
            if key == "conversations":
                sub_threads = int(match.group(3) or 0)
            continue
        failed_match = _FAILED_LINE.match(line)
        if failed_match:
            failed = int(failed_match.group(1))
            continue
        skipped_match = _SKIPPED_LINE.match(line)
        if skipped_match:
            skipped = int(skipped_match.group(1))
    if not found:
        return None
    return HistoryCounts(
        **found, sub_threads=sub_threads, files_failed=failed, skipped=skipped
    )


def core_error(text: str) -> str:
    """The core's own reason (its last `ERROR:` or `[error]` line), or an empty string."""
    reasons = [m.group(1) for m in map(_ERROR_LINE.match, _clean(text)) if m]
    return reasons[-1] if reasons else ""


async def preview(email: str, *, workspace_dir: str, config_dir: str) -> HistoryCounts:
    """What clearing the history of the LibreChat user with this address would remove.

    Raises ChatHistoryError with the reason the page shows: the core's own message for an
    unknown user or a LibreChat that is not running."""
    return await _preview(
        count_chat_history, email, workspace_dir=workspace_dir, config_dir=config_dir
    )


async def preview_work(email: str, *, workspace_dir: str, config_dir: str) -> HistoryCounts:
    """What clearing the workplace history of the account with this address would remove; as
    `preview`."""
    return await _preview(
        count_work_history, email, workspace_dir=workspace_dir, config_dir=config_dir
    )


async def _preview(
    count: Callable[..., Awaitable[tuple[int, str, str]]],
    email: str,
    *,
    workspace_dir: str,
    config_dir: str,
) -> HistoryCounts:
    try:
        code, out, err = await count(
            email=email, workspace_dir=workspace_dir, config_dir=config_dir
        )
    except ValueError as exc:
        raise ChatHistoryError(str(exc)) from exc
    except CtlError as exc:
        raise ChatHistoryError(
            _("The chat history could not be read: %(reason)s") % {"reason": str(exc)}
        ) from exc
    counts = parse_counts(out)
    if code == 0 and counts is not None:
        return counts
    reason = core_error(err) or core_error(out)
    if not reason:
        lines = [line for line in _clean(err) if line.strip()]
        reason = lines[-1].strip() if lines else _("exit status %(code)s") % {"code": code}
    raise ChatHistoryError(reason)
