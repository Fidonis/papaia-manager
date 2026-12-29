"""Attached catalogs: the manager as a front end of `papaia-ctl catalog` (core ADR 0049).

From papAIa 1.15.0 a catalog is attached to the installation with `papaia-ctl catalog add`,
which shows who publishes it, which namespaces it claims and which key signs it, and stops with
exit status 4 until it is given the hash of exactly that. `confirm`, `refresh`, `detach` and
`list` follow. The manager runs these commands; its catalogs.yaml only keeps what it displays.

The confirmation is a security boundary. The hash a person accepted in the browser reaches
papaia-ctl unaltered as `--accept=`; nothing here computes, replaces or defaults one, `-y` is
never passed, and a refresh never passes a hash.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.catalogs import (
    Catalog,
    CoreCopy,
    load_registry,
    save_registry,
    stop_process_tree,
)
from app.core.ctl import papaia_ctl_path
from app.core.module_source import SUITE_CATALOG
from app.i18n import gettext as _

logger = logging.getLogger(__name__)

# What marks a core that has the commands: the shell function itself (see
# `addon_upgrades.core_supports_upgrades` for why not a version number).
_MARKER = "cmd_catalog_attached()"
MIN_CORE_VERSION = "1.15.0"

# `papaia-ctl catalog <verb>`: nothing else is dispatched from here.
_VERBS: frozenset[str] = frozenset({"add", "confirm", "refresh", "detach", "list"})
_EXIT_CONFIRMATION_REQUIRED = 4
# A catalog is fetched over the network; a source that does not answer is stopped.
_TIMEOUT_SECONDS = 300.0

_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
_MAX_KEY_CHARS = 4096


class CatalogCommandError(Exception):
    """papaia-ctl refused or failed; `str(exc)` is its reason, safe to show."""


@dataclass(frozen=True)
class Outcome:
    # added | updated | unchanged | confirmation_required
    status: str
    # What papaia-ctl printed with `--json`, with control characters replaced.
    document: dict[str, Any]


def core_supports_catalogs(workspace_dir: str) -> bool:
    """Whether the core in the workspace attaches catalogs and confirms add-on names."""
    script = Path(workspace_dir) / "papaia" / "tools" / "lib" / "sh" / "catalog.sh"
    try:
        return _MARKER in script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def is_confirmation_hash(value: str) -> bool:
    return _HASH_RE.fullmatch(value) is not None


def printable(value: Any) -> Any:
    """`value` with every control, format and direction character of its texts replaced.

    What a catalog or an add-on says about itself is foreign text that a person decides on; a
    direction override must not make it read as something else. Line breaks stay."""
    if isinstance(value, str):
        return "".join(c if c.isprintable() or c == "\n" else "?" for c in value)
    if isinstance(value, Mapping):
        return {printable(k): printable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [printable(v) for v in value]
    return value


def _positional(value: str) -> str:
    """A source or a name; one that starts like an option would be read as one."""
    if not value or value.startswith("-"):
        raise CatalogCommandError(_("A catalog address or name must not start with a hyphen."))
    return value


def _reason(lines: Sequence[str]) -> str:
    errors = [
        line.split(" ", 1)[-1] for line in lines if line.startswith(("ERROR:", "[error]"))
    ]
    return str(printable("\n".join(errors or [line for line in lines if line.strip()][-4:])))


async def _run(
    verb: str, args: Sequence[str], *, workspace_dir: str, config_dir: str
) -> tuple[int, dict[str, Any] | None, list[str]]:
    """`papaia-ctl catalog <verb>`: exit status, the JSON document of stdout and the lines of
    stderr (with stdout's for a command without a document)."""
    if verb not in _VERBS:
        raise ValueError(f"disallowed catalog verb: {verb!r}")
    ctl = papaia_ctl_path(workspace_dir)
    if not ctl.exists():
        raise CatalogCommandError(f"papaia-ctl not found at {ctl}")
    cmd = ["bash", str(ctl), "catalog", verb, *args, f"--config-dir={config_dir}"]
    # The arguments are not logged: an address a person typed can carry credentials.
    logger.info("executing: papaia-ctl catalog %s", verb)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), _TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        await stop_process_tree(proc)
        raise
    except TimeoutError:
        await stop_process_tree(proc)
        raise CatalogCommandError(
            _("papaia-ctl catalog %(verb)s did not finish within %(seconds)s seconds.")
            % {"verb": verb, "seconds": int(_TIMEOUT_SECONDS)}
        ) from None
    stdout = out.decode(errors="replace").splitlines()
    stderr = err.decode(errors="replace").splitlines()
    document = None
    for line in reversed(stdout):
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                document = json.loads(line)
            break
    return proc.returncode or 0, document, stderr if document else stdout + stderr


def _outcome(code: int, document: dict[str, Any] | None, lines: Sequence[str]) -> Outcome:
    if document is not None and document.get("status") == "refused":
        raise CatalogCommandError(printable(str(document.get("error", ""))))
    if document is None or code not in (0, _EXIT_CONFIRMATION_REQUIRED):
        raise CatalogCommandError(_reason(lines) or f"papaia-ctl exit {code}")
    status = (
        "confirmation_required"
        if code == _EXIT_CONFIRMATION_REQUIRED
        else str(document.get("status", ""))
    )
    return Outcome(status, printable(document))


@contextlib.contextmanager
def _key_file(key: str | None) -> Any:
    """The publisher key a person pasted, as the file `--key=` names."""
    if key is None or not key.strip():
        yield None
        return
    text = key.strip().replace("\r\n", "\n") + "\n"
    if len(text) > _MAX_KEY_CHARS or not text.startswith("-----BEGIN PUBLIC KEY-----"):
        raise CatalogCommandError(_("The publisher key is not a PEM public key."))
    fd, raw = tempfile.mkstemp(prefix="papaia-publisher-key-", suffix=".pem")
    path = Path(raw)
    try:
        with os.fdopen(fd, "w", encoding="ascii", errors="replace") as handle:
            handle.write(text)
        yield path
    finally:
        path.unlink(missing_ok=True)


def _options(
    ref: str | None, key_path: Path | None, token_env: str | None, accept: str | None
) -> list[str]:
    options = []
    if ref is not None:
        options.append(f"--ref={ref}")
    if key_path is not None:
        options.append(f"--key={key_path}")
    if token_env is not None:
        options.append(f"--token-env={token_env}")
    if accept is not None:
        if not is_confirmation_hash(accept):
            raise CatalogCommandError(_("The confirmation is not a hash of papaia-ctl."))
        options.append(f"--accept={accept}")
    return options


async def add(
    source: str,
    *,
    name: str,
    workspace_dir: str,
    config_dir: str,
    ref: str | None = None,
    key: str | None = None,
    token_env: str | None = None,
    accept: str | None = None,
) -> Outcome:
    """Without `accept` papaia-ctl attaches nothing and describes what it would attach."""
    with _key_file(key) as key_path:
        return _outcome(*await _run(
            "add",
            [_positional(source), f"--name={name}",
             *_options(ref, key_path, token_env, accept), "--json"],
            workspace_dir=workspace_dir, config_dir=config_dir,
        ))


async def confirm(
    name: str,
    *,
    workspace_dir: str,
    config_dir: str,
    ref: str | None = None,
    key: str | None = None,
    accept: str | None = None,
) -> Outcome:
    """Take over what changed. Without `accept`, a change that needs none is applied by the
    core at once, any other is only described."""
    with _key_file(key) as key_path:
        return _outcome(*await _run(
            "confirm",
            [_positional(name), *_options(ref, key_path, None, accept), "--json"],
            workspace_dir=workspace_dir, config_dir=config_dir,
        ))


async def refresh(name: str, *, workspace_dir: str, config_dir: str) -> Outcome:
    code, document, lines = await _run(
        "refresh", [_positional(name), "--json"],
        workspace_dir=workspace_dir, config_dir=config_dir,
    )
    if document is None or not isinstance(document.get("catalogs"), list):
        return _outcome(code, document, lines)
    rows = document["catalogs"]
    if not rows:
        raise CatalogCommandError(_reason(lines) or f"papaia-ctl exit {code}")
    return _outcome(code, rows[0], lines)


async def detach(name: str, *, workspace_dir: str, config_dir: str) -> None:
    code, document, lines = await _run(
        "detach", [_positional(name)], workspace_dir=workspace_dir, config_dir=config_dir
    )
    if code != 0:
        if document is not None and document.get("error"):
            raise CatalogCommandError(printable(str(document["error"])))
        raise CatalogCommandError(_reason(lines) or f"papaia-ctl exit {code}")


async def list_attached(*, workspace_dir: str, config_dir: str) -> list[dict[str, Any]]:
    code, document, lines = await _run(
        "list", ["--json"], workspace_dir=workspace_dir, config_dir=config_dir
    )
    if document is None or not isinstance(document.get("catalogs"), list):
        raise CatalogCommandError(_reason(lines) or f"papaia-ctl exit {code}")
    return [row for row in document["catalogs"] if isinstance(row, dict)]


def _core_copy(row: Mapping[str, Any]) -> CoreCopy | None:
    if "error" in row or not row.get("path") or not row.get("content"):
        return None
    publisher, key = row.get("publisher"), row.get("key")
    return CoreCopy(
        path=str(row["path"]),
        content=str(row["content"]),
        identity=str(row.get("identity", "")),
        publisher=None if publisher is None else printable(str(publisher)),
        key=None if key is None else str(key),
        namespaces=tuple(printable(str(n)) for n in row.get("namespaces") or ()),
        platform=row.get("platform") is True,
    )


async def sync_attached(config_dir: str, workspace_dir: str) -> None:
    """Make the manager's entries say what the core has attached, also what was attached,
    refreshed or detached on the host. Leaves them as they are when the core cannot say."""
    if not core_supports_catalogs(workspace_dir):
        return
    try:
        rows = await list_attached(workspace_dir=workspace_dir, config_dir=config_dir)
    except (CatalogCommandError, OSError) as exc:
        logger.warning("attached catalogs could not be listed: %s", exc)
        return

    # Read, changed and written without an await in between.
    registry = load_registry(config_dir)
    before = [(c.name, c.core, c.url, c.ref, c.path) for c in registry.catalogs]
    entries = {c.name: c for c in registry.catalogs}
    listed = set()
    for row in rows:
        name = str(row.get("catalog", ""))
        listed.add(name)
        copy = _core_copy(row)
        # The suite catalog holds the modules of the platform, which the manager writes itself;
        # it is never read from a copy of the core.
        if not name or name == SUITE_CATALOG or copy is None:
            continue
        entry = entries.get(name)
        if entry is None:
            entry = Catalog(name=name, type="local" if row.get("local") else "git")
            registry.catalogs.append(entry)
        entry.core = copy
        source = str(row.get("source", ""))
        if row.get("local"):
            entry.type, entry.path, entry.url = "local", source, None
        else:
            entry.type, entry.url, entry.path = "git", source, None
            entry.ref = str(row.get("ref") or entry.ref)
    for entry in registry.catalogs:
        if entry.core is not None and entry.name not in listed:
            entry.core = None
    if [(c.name, c.core, c.url, c.ref, c.path) for c in registry.catalogs] != before:
        save_registry(config_dir, registry)
