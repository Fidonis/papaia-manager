"""The last results of the checks the core runs for an add-on.

An add-on declares checks in its manifest (`checks:`, add-on API 25): commands that look at
whether its service still does its job, not only whether its container runs. The core runs
them with `papaia-ctl checks run`, started by a timer of the host every five minutes, mails
the operator when one fails and writes the last result of every check to
`$PAPAIA_CONFIG_DIR/platform/checks.json` (format `papaia.checks/1`, documented in the
core's docs/alerting.md). The add-on's page shows them from that file.

The manager only reads. It runs no check and sends no mail, so the page and the mail cannot
disagree about the same run. The file is written by the core and read as untrusted all the
same: a wrong format is no results, a row that is not one of the format is left out, and
what a check printed (`reason`) is plain text that the template escapes. Results older than
STALE_SECONDS say so: the timer may not run, and an old `ok` must not read as a current one.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

RESULTS_PATH = Path("platform") / "checks.json"
FORMAT = "papaia.checks/1"
# The core starts a run every five minutes; after half an hour without one the results are
# old enough to say so.
STALE_SECONDS = 30 * 60
MAX_BYTES = 2 * 1024 * 1024
REASON_LIMIT = 1024  # bytes of UTF-8, as the core cuts it

STATUSES = ("ok", "fail", "warn", "skip", "off", "pending")
PROBLEMS = ("fail", "warn")
SEVERITIES = ("high", "low")
_ADDON_RE = re.compile(r"\A[a-z0-9][a-z0-9-]{0,62}\Z")
_ID_RE = re.compile(r"\A[a-z][a-z0-9-]{0,47}\Z")
_STAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class CheckRow:
    id: str
    status: str
    reason: str
    last_run: str | None  # ISO 8601, UTC
    since: str | None
    severity: str
    every_seconds: int | None

    @property
    def problem(self) -> bool:
        return self.status in PROBLEMS


@dataclass(frozen=True)
class AddonChecks:
    """One add-on's checks as the last run left them."""

    generated_at: str
    stale: bool
    rows: tuple[CheckRow, ...]

    @property
    def failing(self) -> int:
        return sum(1 for row in self.rows if row.status == "fail")

    @property
    def warnings(self) -> int:
        """Checks of `severity: low` that fail: the core reports them as `warn`."""
        return sum(1 for row in self.rows if row.status == "warn")


def _stamp(value: object) -> str | None:
    """`value` when it is a stamp of the format (`2026-12-13T12:00:00Z`), else None."""
    if not isinstance(value, str):
        return None
    try:
        datetime.strptime(value, _STAMP)
    except ValueError:
        return None
    return value


def _reason(value: object) -> str:
    if not isinstance(value, str):
        return ""
    data = value.encode("utf-8", "replace")
    if len(data) > REASON_LIMIT:
        value = data[-REASON_LIMIT:].decode("utf-8", "ignore")
    # Line feeds stay; every other control character goes, as the core does it.
    return "".join(ch for ch in value if ch == "\n" or ch.isprintable())


def _row(raw: Any) -> CheckRow | None:
    if not isinstance(raw, dict):
        return None
    check_id, status = raw.get("id"), raw.get("status")
    if not isinstance(check_id, str) or not _ID_RE.match(check_id) or status not in STATUSES:
        return None
    every = raw.get("every_seconds")
    severity = raw.get("severity")
    return CheckRow(
        id=check_id,
        status=status,
        reason=_reason(raw.get("reason")),
        last_run=_stamp(raw.get("last_run")),
        since=_stamp(raw.get("since")),
        severity=severity if severity in SEVERITIES else "high",
        every_seconds=every if isinstance(every, int) and not isinstance(every, bool)
        and every > 0 else None,
    )


def read_results(config_dir: str | Path) -> dict[str, Any] | None:
    """The results document, or None while there is none or it is not one of the format."""
    path = Path(config_dir) / RESULTS_PATH
    try:
        if path.stat().st_size > MAX_BYTES:
            logger.warning("addon checks: %s is larger than %d bytes; not read", path, MAX_BYTES)
            return None
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("addon checks: %s cannot be read: %s", path, exc)
        return None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        logger.warning("addon checks: %s is not %s; not shown", path, FORMAT)
        return None
    if _stamp(doc.get("generated_at")) is None or not isinstance(doc.get("checks"), list):
        logger.warning("addon checks: %s has no generated_at or checks; not shown", path)
        return None
    return doc


def addon_checks(
    config_dir: str | Path, addon: str, *, now: datetime | None = None
) -> AddonChecks | None:
    """The checks of add-on `addon` from the last run, or None while it has none there."""
    if not _ADDON_RE.match(addon):
        return None
    doc = read_results(config_dir)
    if doc is None:
        return None
    rows = tuple(
        row
        for raw in doc["checks"]
        if isinstance(raw, dict) and raw.get("addon") == addon
        for row in [_row(raw)]
        if row is not None
    )
    if not rows:
        return None
    generated = datetime.strptime(doc["generated_at"], _STAMP).replace(tzinfo=UTC)
    age = ((now or datetime.now(UTC)) - generated).total_seconds()
    return AddonChecks(doc["generated_at"], age > STALE_SECONDS, rows)
