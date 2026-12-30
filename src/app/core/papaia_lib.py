"""Bootstrap the papaia lib import path and run the startup version handshake."""
from __future__ import annotations

import logging
import re
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

# Range of papaia core versions the manager is tested against.
# Outside this range the manager warns but does not refuse to start —
# the operator must not lose UI access just because the core is newer.
# 1.10.0 is the first core with papaia-docker-gate, the platform catalog and the
# installation settings, which 1.8.0 relies on (CHANGELOG.md, 1.8.0 Notes).
SUPPORTED_CORE_MIN = (1, 10, 0)
SUPPORTED_CORE_MAX = (2, 0, 0)  # exclusive


def bootstrap(workspace_dir: str) -> None:
    """Add papaia/tools to sys.path and verify core compatibility.

    Must be called once at application startup before any lib.* import.
    Raises RuntimeError if the workspace layout is missing; logs a warning
    if the core version falls outside the supported range.
    """
    tools_path = Path(workspace_dir) / "papaia" / "tools"
    if not tools_path.is_dir():
        raise RuntimeError(
            f"papaia tools directory not found: {tools_path}. "
            "Ensure PAPAIA_WORKSPACE_DIR points to the correct path."
        )

    str_path = str(tools_path)
    if str_path not in sys.path:
        sys.path.insert(0, str_path)
        logger.info("added %s to sys.path", str_path)

    _check_core_version(workspace_dir)


_PRE_RELEASE = re.compile(r"-[0-9A-Za-z.-]+\Z")


def _parse_version(raw: str) -> tuple[int, int, int] | None:
    """The three numbers of a version. A pre-release (`1.12.0-rc.2`) counts as the release it
    is a candidate of: it already has what that release brings."""
    try:
        parts = tuple(int(x) for x in _PRE_RELEASE.sub("", raw).lstrip("v").split(".")[:3])
        while len(parts) < 3:
            parts = (*parts, 0)
        return (parts[0], parts[1], parts[2])
    except (ValueError, IndexError):
        return None


def core_version(workspace_dir: str) -> tuple[int, int, int] | None:
    """The version of the papaia core in the workspace (`papaia/VERSION`), or None when the
    file is missing or unreadable."""
    try:
        raw = (Path(workspace_dir) / "papaia" / "VERSION").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return _parse_version(raw.strip())


def _check_core_version(workspace_dir: str) -> None:
    version_file = Path(workspace_dir) / "papaia" / "VERSION"
    if not version_file.exists():
        logger.warning("papaia/VERSION not found; skipping core version check")
        return

    raw = version_file.read_text(encoding="utf-8").strip()
    ver = _parse_version(raw)
    if ver is None:
        logger.warning("cannot parse papaia core version %r; skipping check", raw)
        return

    if ver < SUPPORTED_CORE_MIN or ver >= SUPPORTED_CORE_MAX:
        logger.warning(
            "papaia core version %s is outside supported range [%s, %s); "
            "the manager may behave incorrectly",
            raw,
            ".".join(str(x) for x in SUPPORTED_CORE_MIN),
            ".".join(str(x) for x in SUPPORTED_CORE_MAX),
        )
    else:
        logger.info("papaia core version %s is within supported range", raw)
