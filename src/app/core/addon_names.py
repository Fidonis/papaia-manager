"""The names an add-on brings, as papaia-ctl describes them, and their confirmation.

`names` is the `names` document of `papaia-ctl addon install|upgrade --dry-run --json` (core
ADR 0049): source, content, roles, service accounts, audiences, images, the refusals of the
namespace checks and `hash`, what an operator accepts with `--accept-names=`. The manager only
compares a hash a person sent with the one of a fresh plan; it never passes on another one.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The composite role of the platform the core adds an add-on's admin roles to. The document
# says which role is added (`admin`), not to what; the dialog names it.
ADMIN_COMPOSITE = "papaia-admin"

# The parts of the document and the field that names an entry of each.
_PARTS: tuple[tuple[str, str], ...] = (
    ("roles", "name"),
    ("service_accounts", "id"),
    ("audiences", "audience"),
)


def is_confirmed(names: Mapping[str, Any], accept: str | None) -> bool:
    """Whether `accept` is what the core asks for; also when it asks for nothing."""
    return not names.get("confirmation_required") or (
        accept is not None and accept == names.get("hash")
    )


def for_display(names: Mapping[str, Any]) -> dict[str, Any]:
    """The document as a page shows it."""
    return {**names, "composite": ADMIN_COMPOSITE}


def name_changes(
    installed: Mapping[str, Any], candidate: Mapping[str, Any]
) -> list[dict[str, str]]:
    """What `candidate` adds, drops or changes compared with the installed version, as
    `{kind, name, change}`; `change` is `added`, `removed` or `changed`."""
    changes: list[dict[str, str]] = []

    def compare(kind: str, old: dict[str, Any], new: dict[str, Any]) -> None:
        for name in sorted(set(old) | set(new)):
            if name not in old:
                change = "added"
            elif name not in new:
                change = "removed"
            elif old[name] != new[name]:
                change = "changed"
            else:
                continue
            changes.append({"kind": kind, "name": name, "change": change})

    for part, field in _PARTS:
        compare(
            part,
            {str(e.get(field)): e for e in installed.get(part) or []},
            {str(e.get(field)): e for e in candidate.get(part) or []},
        )
    compare(
        "images",
        {str(i): i for i in installed.get("images") or []},
        {str(i): i for i in candidate.get("images") or []},
    )
    return changes
