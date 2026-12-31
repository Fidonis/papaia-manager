"""The platform's scale of data classes, as the kit defines it.

The order and the titles come from the kit's `schemas/data-classes.json`, the one list every
module reads. Classes are compared by rank, never by name: alphabetically `employee` sorts
before `internal`.
"""
from __future__ import annotations

import json
from functools import cache
from importlib import resources

from app.core.module_catalog import localized

# The value a collection without a recorded class is treated as (fail-closed default of the
# platform: without a decision of the operator the class stays low, not open).
DEFAULT = "internal"


@cache
def _classes() -> tuple[tuple[str, dict[str, str]], ...]:
    raw = (
        resources.files("papaia_kit")
        .joinpath("_data/schemas/data-classes.json")
        .read_text(encoding="utf-8")
    )
    return tuple((c["id"], dict(c["title"])) for c in json.loads(raw)["classes"])


def scale() -> tuple[str, ...]:
    """Every class, least sensitive first."""
    return tuple(name for name, _ in _classes())


def titles() -> dict[str, dict[str, str]]:
    """The title of every class per language, as the kit writes it."""
    return {name: title for name, title in _classes()}


@cache
def _definitions() -> dict[str, dict[str, str]]:
    raw = (
        resources.files("papaia_kit")
        .joinpath("_data/schemas/data-classes.json")
        .read_text(encoding="utf-8")
    )
    return {c["id"]: dict(c.get("definition") or {}) for c in json.loads(raw)["classes"]}


def definition(name: str) -> str:
    """What a class holds, in the language of the request; "" for an unknown one."""
    found = _definitions().get(name)
    return localized(found) if found else ""


def title(name: str) -> str:
    """The title of a class in the language of the request; an unknown class by its name."""
    found = titles().get(name)
    return localized(found) if found else name


def is_known(name: object) -> bool:
    return isinstance(name, str) and name in scale()


def rank(name: str) -> int:
    """The position on the scale. An unknown class ranks above every known one, so any
    change away from it counts as lowering and is confirmed."""
    order = scale()
    return order.index(name) if name in order else len(order)
