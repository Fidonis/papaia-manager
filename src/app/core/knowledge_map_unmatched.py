"""The map server's list of questions it could not answer, as a CSV for a period of 14 or 30 days.

The map server aggregates the list itself (`summarize` in its admin API): a question text,
already masked, is listed only when it was asked at least `AGGREGATION_FLOOR` times by at
least its configured number of different role profiles, and only the top `LIST_LIMIT` come
back. It sends no role set and no day per question, only the text, a count, the number of
profiles and one abstention code. This module adds nothing to that; it reads the
answer defensively and writes it out. The server masks e-mail addresses, IBANs, phone numbers
and long digit runs in a question text, but not names, so the export is confirmed by the
administrator before it is made (see the router).
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.audit import csv_safe

# Fixed in the map server (0.4); its answer does not repeat them, so they are stated here
# for the reader of the list.
AGGREGATION_FLOOR = 3
LIST_LIMIT = 20
PERIODS = (14, 30)

COLUMNS = (
    "question",
    "occurrences",
    "role_profiles",
    "abstention_code",
    "floor",
    "min_role_profiles",
    "list_limit",
    "covered_days",
    "note",
    "period_start",
    "period_end",
    "exported_at",
)

# Why the list may cover less than asked, as the `note` column says it.
NOTE_RECORDING_OFF = "recording_off"
NOTE_LEARNING_OFF = "learning_mode_off"
NOTE_RETENTION_SHORTER = "retention_shorter"
NOTE_RETENTION_UNKNOWN = "retention_unknown"


class UnexpectedAnswerError(ValueError):
    """The map server answered, but not with a list of unmatched needs."""


def count(value: object) -> int | None:
    """A count or a setting that is plausible: a whole number above zero. `bool` is an `int`
    in Python, and a flag is no count."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _telemetry(stats: dict[str, Any]) -> dict[str, Any]:
    telemetry = stats.get("telemetry")
    return telemetry if isinstance(telemetry, dict) else {}


def retention_days(stats: dict[str, Any]) -> int | None:
    """How long the map server keeps records, when its answer says so."""
    return count(_telemetry(stats).get("retention_days"))


def covered_days(stats: dict[str, Any], days: int) -> int:
    """The days the list can cover: the server never reads past its retention."""
    kept = retention_days(stats)
    return min(days, kept) if kept is not None else days


def min_profiles(stats: dict[str, Any]) -> int | None:
    return count(_telemetry(stats).get("min_profiles"))


def note(stats: dict[str, Any], days: int) -> str:
    """The reason the list is empty or covers less than asked, or an empty string."""
    telemetry = _telemetry(stats)
    # Retention 0 and `enabled: false` both mean the server writes no records at all.
    if telemetry.get("enabled") is False or telemetry.get("retention_days") == 0:
        return NOTE_RECORDING_OFF
    if telemetry.get("learning_mode") == "off":
        return NOTE_LEARNING_OFF
    kept = retention_days(stats)
    if kept is None:
        return NOTE_RETENTION_UNKNOWN if days > 14 else ""
    return NOTE_RETENTION_SHORTER if kept < days else ""


def rows(stats: dict[str, Any]) -> list[dict[str, Any]]:
    """The listed needs. A row of another shape is dropped; a list that is no list is an error."""
    listed = stats.get("unmatched")
    if not isinstance(listed, list):
        raise UnexpectedAnswerError("unmatched is not a list")
    out: list[dict[str, Any]] = []
    for item in listed:
        if not isinstance(item, dict) or not isinstance(item.get("need"), str):
            continue
        code = item.get("code")
        out.append(
            {
                "question": item["need"],
                "occurrences": count(item.get("count")) or "",
                "role_profiles": count(item.get("profiles")) or "",
                "abstention_code": code if isinstance(code, str) else "",
            }
        )
    return out


def to_csv(stats: dict[str, Any], days: int, now: datetime | None = None) -> str:
    """The list as CSV: a header row and one row per question.

    What the list is and is not (the floor, the profile minimum, the limit, the days it
    covers and why it may cover less) is in columns, not in a comment row, so every CSV reader
    takes the file as it is. Period start and end are dates in UTC, as the server cuts its day
    files; all of it repeats on every row so a row stays meaningful when the file is split or
    merged.
    """
    now = now or datetime.now(tz=UTC)
    covered = covered_days(stats, days)
    meta = {
        "floor": AGGREGATION_FLOOR,
        "min_role_profiles": min_profiles(stats) or "",
        "list_limit": LIST_LIMIT,
        "covered_days": covered,
        "note": note(stats, days),
        "period_start": (now - timedelta(days=covered)).date().isoformat(),
        "period_end": now.date().isoformat(),
        "exported_at": now.isoformat(timespec="seconds"),
    }
    # An empty list still gets one row, with no question: the note and the period are what
    # the reader needs most when nothing is listed (recording off, or nothing asked often enough).
    data = rows(stats) or [{"question": "", "occurrences": "", "role_profiles": "",
                            "abstention_code": ""}]
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(COLUMNS)
    for row in data:
        merged = {**row, **meta}
        writer.writerow([csv_safe(str(merged[c])) for c in COLUMNS])
    return out.getvalue()
