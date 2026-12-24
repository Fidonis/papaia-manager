"""Merged addon status: catalog × deployment.yaml × live Docker containers."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml

from app.core.snapshots import InstalledAddon

# The Compose project of an add-on, recorded in its deployment entry by `papaia-ctl addon
# install` from papAIa core 1.10.0 on (lib/deployment.py, PROJECT_KEY).
PROJECT_KEY = "project"
# Docker Compose's rule for a project name, the one the core checks a recorded value against.
_PROJECT_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,62}\Z")


class AddonStatus(StrEnum):
    AVAILABLE = "available"
    INSTALLED = "installed"
    RUNNING = "running"
    INACTIVE = "inactive"
    UNMANAGED = "unmanaged"


@dataclass
class AddonInfo:
    name: str
    status: AddonStatus
    description: str = ""
    catalog: str | None = None
    installed_version: str | None = None
    catalog_version: str | None = None
    update_available: bool = False
    managed: bool = True
    deployment_path: str | None = None


def compute_status(
    *,
    name: str,
    deployment_entry: dict[str, Any] | None,
    installed: InstalledAddon | None,
    catalog_version: str | None,
    running_projects: set[str],
    workspace_dir: str,
    config_dir: str = "",
) -> AddonStatus:
    """Return the merged status for one addon.

    ``running_projects`` used to come from a second, independent ``docker ps``
    in this module. It now arrives as ``services.StackSnapshot.running_projects``
    -- one reading of the host, shared with the services page, which is what
    keeps the two surfaces from disagreeing about whether an addon is up. An
    add-on is running when its Compose project (`addon_project`) is among them.
    """
    if deployment_entry is None:
        return AddonStatus.AVAILABLE

    active = bool(deployment_entry.get("active", False))
    if not active:
        return AddonStatus.INACTIVE

    deploy_path = str(deployment_entry.get("path", ""))
    if installed and not _placed_by_manager(deploy_path, workspace_dir, config_dir):
        return AddonStatus.UNMANAGED

    if addon_project(deployment_entry, name) in running_projects:
        return AddonStatus.RUNNING

    return AddonStatus.INSTALLED


def _placed_by_manager(path: str, workspace_dir: str, config_dir: str) -> bool:
    """Whether an add-on runs from a directory the manager installs from: its own snapshots,
    or the core's copy of an attached catalog (ADR 0049), which is the only place an add-on of
    that catalog is installed from."""
    if path.startswith(str(Path(workspace_dir) / "addons" / "_managed")):
        return True
    return bool(config_dir) and Path(path).is_relative_to(Path(config_dir) / "catalogs")


def load_deployment_yaml(config_dir: str) -> dict[str, Any]:
    """Load deployment.yaml (read-only; owned by lib/deployment.py)."""
    path = Path(config_dir) / "deployment.yaml"
    if not path.exists():
        return {}
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return raw


def deployment_addons_by_name(deployment: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Deployment ``addons`` entries indexed by name.

    ``deployment["addons"]`` is a list of entry dicts (see
    ``lib/deployment.py``'s ``active_addons()``), not a mapping — index it
    here once so callers can do ``.get(name)`` / ``.items()`` as if it were.
    """
    return {
        entry["name"]: entry
        for entry in (deployment.get("addons") or [])
        if entry.get("name")
    }


def addon_project(entry: Mapping[str, Any], name: str = "") -> str:
    """The Compose project of an installed add-on: its containers, networks and volumes carry
    this name. The rule is the core's (lib/deployment.py, `addon_project`).

    papaia-ctl `addon install` of core 1.10.0 and newer records it in the entry (`project`):
    the add-on's own name. An entry without it was installed by an earlier core, which used the
    name of the add-on's directory; that name stays its project, so its containers and volumes
    are found where they are. The suite modules all ship their bundle as `deploy/papaia-addon`,
    which is why the directory name no longer serves a new add-on. A recorded value that is no
    project name counts as none, as in the core. An entry without a path has the add-on's
    name, which is also what the core answers for an add-on it has no usable entry for.
    """
    recorded = entry.get(PROJECT_KEY)
    if isinstance(recorded, str) and _PROJECT_RE.match(recorded):
        return recorded
    raw = str(entry.get("path") or "")
    return Path(raw).name if raw else name
