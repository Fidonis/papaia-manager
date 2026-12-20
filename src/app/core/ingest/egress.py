"""The ingester's way out through the core's papaia-egress (core ADR 0048 decisions 20 and 23).

From papAIa core 1.15 the ingester has no route of its own: it reaches its sources only
through papaia-egress, which lets it reach the hosts the job catalog names. The list follows
the catalog when the core renders it again (`papaia-ctl rag egress`, or the next `start`).

- **After a write.** :func:`follow_catalog` asks the core to render the list again right
  after this manager changed the catalog (a source or job saved or deleted), through the
  allowlisted `rag-egress` command (no argument, nothing restarts). When that cannot run,
  the answer names the command for the operator: after a delete the list stays wider than
  the catalog until then. A core before 1.15 does not know the command and needs nothing.
- **A refused run.** The ingester (from 1.4.0) fails a run the proxy refused with
  ``egress_refused: <reason> <host>:<port>: ...``. :func:`refusal` reads it, so the run page
  can say what the operator does: render the list again, or open an internal address.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings
from app.core import ctl
from app.i18n import gettext

log = logging.getLogger(__name__)

COMMAND = "papaia-ctl rag egress"
INTERNAL_TARGETS_FILE = "security/egress-internal-targets.yaml"
_REFUSAL_RE = re.compile(r"^egress_refused: ([a-z_]+) (\S+?):(\d{1,5}): ")
# The core's own answers (lib/cli.py cmd_rag_egress).
_WARNING = "WARNING: "


@dataclass(frozen=True)
class Refusal:
    """papaia-egress refused a connection of a run to `host:port` for `reason`."""

    reason: str
    host: str
    port: int

    @property
    def target(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def internal(self) -> bool:
        return self.reason == "blocked_address"

    @property
    def address(self) -> bool:
        """The ingester named an address, not a host name (a range can be written for it)."""
        try:
            ipaddress.ip_address(self.host)
        except ValueError:
            return False
        return True

    @property
    def single_range(self) -> str:
        """The one address to open, as a range of the internal targets file."""
        return f"{self.host}/{128 if ':' in self.host else 32}"


def entry_name(job_id: str) -> str:
    """A name the core accepts for an entry of the internal targets file."""
    slug = re.sub(r"[^a-z0-9_.-]+", "-", job_id.lower()).strip("-._")[:56]
    return f"rag-{slug}" if slug else "rag-source"


def refusal(error: str | None) -> Refusal | None:
    """The refusal a run's error describes, or None for any other error."""
    match = _REFUSAL_RE.match(error or "")
    if match is None:
        return None
    return Refusal(match.group(1), match.group(2).strip("[]"), int(match.group(3)))


@dataclass(frozen=True)
class Followed:
    """What became of the allow list after a write.

    `done`: the core rendered it (True), could not (False), or has no such list (None).
    `note`: for the person who saved, empty when there is nothing to say.
    """

    done: bool | None
    note: str = ""


def _manual(removed: bool) -> str:
    if removed:
        return gettext(
            "The allow list of papaia-egress still lets the ingester reach the removed source "
            "until it is rendered again: run '%(command)s' on the host."
        ) % {"command": COMMAND}
    return gettext(
        "The ingester may reach a new source only after the allow list of papaia-egress is "
        "rendered again: run '%(command)s' on the host."
    ) % {"command": COMMAND}


def core_seals(settings: Settings) -> bool:
    """Whether the core checkout has the RAG networks behind papaia-egress (1.15 and later)."""
    lib = Path(settings.papaia_workspace_dir) / "papaia" / "tools" / "lib"
    return (lib / "rag_network.py").is_file()


async def follow_catalog(settings: Settings, *, removed: bool = False) -> Followed:
    """Render the ingester's allow list again after the catalog changed.

    `removed`: a source or job was deleted, so the hint for the operator says that the list
    still names it, not that a new source waits for it.
    """
    if not core_seals(settings):
        return Followed(None)
    try:
        code, _out, err = await ctl.run_rag_egress(
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        )
    except ctl.CtlError as exc:
        log.warning("rag egress could not run: %s", exc)
        return Followed(False, _manual(removed))
    if code == 2 and "invalid choice" in err:
        return Followed(None)  # a core without sealed RAG networks
    if code != 0:
        log.warning("rag egress refused (exit %s): %s", code, err.strip()[:500])
        return Followed(False, _manual(removed))
    warnings = [
        line[len(_WARNING):].strip()
        for line in err.splitlines()
        if line.startswith(_WARNING) and line[len(_WARNING):].strip()
    ]
    if not warnings:
        return Followed(True)
    return Followed(
        True,
        gettext("papaia-egress cannot let the ingester reach: %(sources)s")
        % {"sources": "; ".join(warnings)},
    )
