"""Unit tests for deployment.yaml addon-entry indexing, an add-on's Compose project and the
status merged from both."""
from __future__ import annotations

from typing import Any

import pytest

from app.core.state import AddonStatus, addon_project, compute_status, deployment_addons_by_name


def test_empty_addons_list() -> None:
    assert deployment_addons_by_name({"addons": []}) == {}


def test_missing_addons_key() -> None:
    assert deployment_addons_by_name({}) == {}


def test_indexes_entries_by_name() -> None:
    entries = [
        {"name": "docrag", "path": "addons/_managed/docrag", "active": True},
        {"name": "n8n", "path": "addons/_managed/n8n", "active": False},
    ]
    result = deployment_addons_by_name({"addons": entries})
    assert result == {"docrag": entries[0], "n8n": entries[1]}


def test_skips_entries_without_name() -> None:
    entries = [{"path": "addons/_managed/broken", "active": True}]
    assert deployment_addons_by_name({"addons": entries}) == {}


# ---------------------------------------------------------------------------
# The Compose project of an add-on (the core's deployment.addon_project)
# ---------------------------------------------------------------------------

# The suite modules all ship their bundle as `deploy/papaia-addon`.
_FLOW_DIR = "/srv/workspace/papaia-flow/deploy/papaia-addon"
_STUDIO_DIR = "/srv/workspace/papaia-studio/deploy/papaia-addon"


def test_a_recorded_project_wins_over_the_directory_name() -> None:
    entry = {"name": "papaia-flow", "path": _FLOW_DIR, "project": "papaia-flow", "active": True}
    assert addon_project(entry, "papaia-flow") == "papaia-flow"


def test_module_bundles_in_directories_of_one_name_keep_projects_of_their_own() -> None:
    flow = {"name": "papaia-flow", "path": _FLOW_DIR, "project": "papaia-flow"}
    studio = {"name": "papaia-studio", "path": _STUDIO_DIR, "project": "papaia-studio"}
    assert addon_project(flow, "papaia-flow") != addon_project(studio, "papaia-studio")


def test_an_entry_an_earlier_core_wrote_keeps_its_directory_name() -> None:
    # No `project`: installed by a core before 1.10.0, which ran it under the directory's name.
    # Its containers and volumes carry that name, so it stays the project.
    entry = {"name": "papaia-flow", "path": _FLOW_DIR, "active": True}
    assert addon_project(entry, "papaia-flow") == "papaia-addon"


@pytest.mark.parametrize(
    "path",
    [
        "/srv/workspace/addons/_managed/fidonis/paperless",
        "/srv/workspace/addons/_managed/fidonis/0123456789ab/paperless",
        "addons/_managed/fidonis/0123456789ab/paperless",
        "/srv/workspace/addons/_managed/fidonis/paperless/",
    ],
)
def test_a_catalog_add_on_without_a_recorded_project_is_unchanged(path: str) -> None:
    # A catalog snapshot ends in the add-on's own name, so its project stays that name.
    assert addon_project({"name": "paperless", "path": path}, "paperless") == "paperless"


@pytest.mark.parametrize(
    "recorded",
    ["", "Papaia-Flow", "papaia flow", "-flow", "_flow", "flow/x", "../flow", "a" * 64, 42, None,
     ["papaia-flow"]],
)
def test_a_recorded_value_that_is_no_project_name_counts_as_none(recorded: Any) -> None:
    entry = {"name": "papaia-flow", "path": _FLOW_DIR, "project": recorded}
    assert addon_project(entry, "papaia-flow") == "papaia-addon"


@pytest.mark.parametrize("recorded", ["papaia-flow", "flow_2", "0flow", "a" * 63])
def test_every_compose_project_name_is_taken_as_recorded(recorded: str) -> None:
    entry = {"name": "papaia-flow", "path": _FLOW_DIR, "project": recorded}
    assert addon_project(entry, "papaia-flow") == recorded


def test_an_entry_without_a_path_has_the_add_ons_name() -> None:
    assert addon_project({"name": "paperless"}, "paperless") == "paperless"
    assert addon_project({"name": "flow", "project": "papaia-flow"}, "flow") == "papaia-flow"


def _status(entry: dict[str, Any], running: set[str]) -> AddonStatus:
    return compute_status(
        name=str(entry["name"]),
        deployment_entry=entry,
        installed=None,
        catalog_version=None,
        running_projects=running,
        workspace_dir="/srv/workspace",
    )


def test_a_module_runs_when_its_recorded_project_runs() -> None:
    flow = {"name": "papaia-flow", "path": _FLOW_DIR, "project": "papaia-flow", "active": True}
    studio = {"name": "papaia-studio", "path": _STUDIO_DIR, "project": "papaia-studio",
              "active": True}
    running = {"papaia", "papaia-flow"}

    assert _status(flow, running) is AddonStatus.RUNNING
    # Studio's bundle directory has the same name as Flow's; Flow running says nothing of it.
    assert _status(studio, running) is AddonStatus.INSTALLED
    # Nor does a project named after the shared directory.
    assert _status(studio, {"papaia-addon"}) is AddonStatus.INSTALLED


def test_a_module_an_earlier_core_installed_runs_under_its_directory_name() -> None:
    flow = {"name": "papaia-flow", "path": _FLOW_DIR, "active": True}
    assert _status(flow, {"papaia-addon"}) is AddonStatus.RUNNING
    assert _status(flow, {"papaia-flow"}) is AddonStatus.INSTALLED


def test_a_catalog_add_on_runs_under_its_directory_name_as_before() -> None:
    entry = {
        "name": "paperless",
        "path": "/srv/workspace/addons/_managed/fidonis/0123456789ab/paperless",
        "active": True,
    }
    assert _status(entry, {"paperless"}) is AddonStatus.RUNNING
    assert _status({**entry, "project": "paperless"}, {"paperless"}) is AddonStatus.RUNNING
    assert _status(entry, {"papaia"}) is AddonStatus.INSTALLED
