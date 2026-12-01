"""The manager's Compose project of an add-on (`state.addon_project`) against the core's
`deployment.addon_project`: the status, the services page and the image list look for an
add-on's containers under the project papaia-ctl runs it under.

These tests need the core's checkout and are skipped without it: point `PAPAIA_SRC` at a
checkout of `Fidonis/papaia` that records the project (Fidonis/papaia#464). Repeat them when
either side's rule changes.
"""

from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

from app.core.state import addon_project

_SRC = os.environ.get("PAPAIA_SRC", "")


def _core_records_the_project() -> bool:
    source = Path(_SRC) / "tools" / "lib" / "deployment.py"
    if not (_SRC and source.is_file()):
        return False
    return "def addon_project" in source.read_text(encoding="utf-8")


pytestmark = pytest.mark.skipif(
    not _core_records_the_project(),
    reason="PAPAIA_SRC does not point at a checkout of the core that records add-on projects",
)


@pytest.fixture(scope="module")
def deployment() -> Iterator[ModuleType]:
    tools = str(Path(_SRC) / "tools")
    sys.path.insert(0, tools)
    try:
        yield importlib.import_module("lib.deployment")
    finally:
        sys.path.remove(tools)


_FLOW = "papaia-flow/deploy/papaia-addon"
_ENTRIES: list[dict[str, Any]] = [
    # Core 1.10.0: the project is recorded.
    {"name": "papaia-flow", "path": _FLOW, "project": "papaia-flow"},
    {"name": "papaia-studio", "path": "papaia-studio/deploy/papaia-addon",
     "project": "papaia-studio"},
    # An earlier core: the directory's name.
    {"name": "papaia-flow", "path": _FLOW},
    {"name": "papaia-flow", "path": _FLOW + "/"},
    # Catalog add-ons, both layouts of the manager's snapshots.
    {"name": "paperless", "path": "addons/_managed/fidonis/paperless"},
    {"name": "paperless", "path": "addons/_managed/fidonis/0123456789ab/paperless"},
    {"name": "paperless", "path": "addons/_managed/fidonis/0123456789ab/paperless",
     "project": "paperless"},
    # A recorded value that is no project name counts as none.
    {"name": "papaia-flow", "path": _FLOW, "project": ""},
    {"name": "papaia-flow", "path": _FLOW, "project": None},
    {"name": "papaia-flow", "path": _FLOW, "project": 7},
    {"name": "papaia-flow", "path": _FLOW, "project": "Papaia-Flow"},
    {"name": "papaia-flow", "path": _FLOW, "project": "-flow"},
    {"name": "papaia-flow", "path": _FLOW, "project": "flow/x"},
    {"name": "papaia-flow", "path": _FLOW, "project": "a" * 64},
    {"name": "papaia-flow", "path": _FLOW, "project": "a" * 63},
    {"name": "papaia-flow", "path": _FLOW, "project": "0_flow-2"},
]  # fmt: skip


@pytest.mark.parametrize("relative", [True, False])
@pytest.mark.parametrize("entry", _ENTRIES)
def test_the_project_matches_the_core(
    deployment: ModuleType, tmp_path: Path, entry: dict[str, Any], relative: bool
) -> None:
    # papaia-ctl writes absolute paths; a relative one is relative to the checkout.
    checkout = tmp_path / "papaia"
    checkout.mkdir()
    if not relative:
        entry = {**entry, "path": str(checkout / entry["path"])}
    assert addon_project(entry, entry["name"]) == deployment.addon_project(entry, checkout)


def test_an_add_on_without_a_path_has_the_name_the_core_answers(
    deployment: ModuleType, tmp_path: Path
) -> None:
    # The core's `addon-project` falls back to the add-on's name for an add-on it finds no
    # entry with a path for, which is what `addon.sh` then runs it under.
    (tmp_path / "deployment.yaml").write_text(
        yaml.safe_dump({"addons": [{"name": "paperless", "active": True}]}), encoding="utf-8"
    )
    core = deployment.addon_project_of(tmp_path, tmp_path, "paperless") or "paperless"
    assert addon_project({"name": "paperless", "active": True}, "paperless") == core
