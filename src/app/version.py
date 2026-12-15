"""The manager's own release, for the version line of the frame and the exports.

`pyproject.toml` is the only place of the version; the project is no installed package
(`tool.uv.package = false`), so the image carries the file next to the package `app`.
"""

from __future__ import annotations

import tomllib
from functools import cache
from pathlib import Path

PROJECT = "papaia-manager"
# /app/pyproject.toml in the image, src/pyproject.toml in a checkout.
PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def read_version(path: Path = PYPROJECT) -> str | None:
    """`project.version` of the file; None when it does not name this project, and the frame
    then shows the release of the platform alone."""
    try:
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("project")
    except (OSError, ValueError):
        return None
    if not isinstance(project, dict) or project.get("name") != PROJECT:
        return None
    version = project.get("version")
    return version if isinstance(version, str) and version else None


@cache
def own_version() -> str | None:
    return read_version()
