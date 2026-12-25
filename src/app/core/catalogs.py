"""Catalog registry: catalogs.yaml CRUD and git clone/fetch operations."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from app.core.snapshot_files import discard_staging, new_staging_dir, publish_staging
from app.i18n import gettext

logger = logging.getLogger(__name__)

_CATALOG_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_REF_RE = re.compile(r"^[A-Za-z0-9._/\-]{1,100}$")
_HTTPS_RE = re.compile(r"^https://")

# Default Fidonis catalog seeded on first startup when no catalogs.yaml exists.
_DEFAULT_CATALOG: dict[str, Any] = {
    "name": "fidonis",
    "type": "git",
    "url": "https://github.com/Fidonis/papaia-addons.git",
    "ref": "main",
    "enabled": True,
}


@dataclass
class CatalogAuth:
    token_env: str
    username: str = "x-access-token"


@dataclass(frozen=True)
class CoreCopy:
    """What the core holds of an attached catalog (ADR 0049), kept for display and to read
    the add-ons from the content it accepted. Written from `papaia-ctl catalog list` only."""

    path: str  # the core's own copy of the content
    content: str  # the commit, or `sha256:<hex>` of a directory
    identity: str
    publisher: str | None = None
    key: str | None = None  # fingerprint of the publisher key
    namespaces: tuple[str, ...] = ()
    platform: bool = False


@dataclass
class Catalog:
    name: str
    type: Literal["git", "local"]
    enabled: bool = True
    # git catalogs
    url: str | None = None
    ref: str = "main"
    auth: CatalogAuth | None = None
    # local catalogs
    path: str | None = None
    # Whether the background refresh fetches this catalog (app.core.catalog_refresh). Only
    # read for enabled git catalogs; the Refresh button works either way.
    auto_refresh: bool = True
    # Set while the catalog is attached through papaia-ctl (app.core.core_catalogs).
    core: CoreCopy | None = None


@dataclass
class CatalogRegistry:
    version: int = 1
    catalogs: list[Catalog] = field(default_factory=list)


def load_registry(config_dir: str) -> CatalogRegistry:
    """Load catalogs.yaml; seed the default Fidonis catalog on first run."""
    registry_path = _registry_path(config_dir)
    if not registry_path.exists():
        logger.info("catalogs.yaml not found; seeding default fidonis catalog")
        registry = CatalogRegistry(catalogs=[_catalog_from_dict(_DEFAULT_CATALOG)])
        save_registry(config_dir, registry)
        return registry

    raw = yaml.safe_load(registry_path.read_text(encoding="utf-8")) or {}
    catalogs = [_catalog_from_dict(c) for c in raw.get("catalogs", [])]
    return CatalogRegistry(version=int(raw.get("version", 1)), catalogs=catalogs)


def save_registry(config_dir: str, registry: CatalogRegistry) -> None:
    """Atomically write catalogs.yaml."""
    registry_path = _registry_path(config_dir)
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    data = _registry_to_dict(registry)
    text = yaml.dump(data, default_flow_style=False, sort_keys=False)
    # A temporary file of its own per write: two requests seeding the default catalog at once
    # (the Add-ons page and its gallery do on a first start) must not rename each other's file.
    fd, tmp_name = tempfile.mkstemp(dir=registry_path.parent, prefix=".catalogs.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)
        tmp.replace(registry_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def validate_catalog_name(name: str) -> None:
    if not _CATALOG_NAME_RE.match(name):
        raise ValueError(
            gettext("catalog name %(name)r must match ^[a-z0-9][a-z0-9-]{0,31}$") % {"name": name}
        )


def validate_catalog_url(url: str) -> None:
    if not _HTTPS_RE.match(url):
        raise ValueError(
            gettext("catalog URL must start with https://; got %(url)r") % {"url": url}
        )


def validate_ref(ref: str) -> None:
    if not _REF_RE.match(ref):
        raise ValueError(gettext("catalog ref %(ref)r contains invalid characters") % {"ref": ref})


def validate_local_path(path: str, workspace_dir: str) -> None:
    resolved = Path(path).resolve()
    workspace = Path(workspace_dir).resolve()
    if not str(resolved).startswith(str(workspace)):
        raise ValueError(
            gettext(
                "local catalog path must reside under PAPAIA_WORKSPACE_DIR (%(workspace)s); got "
                "%(resolved)s"
            ) % {"workspace": workspace, "resolved": resolved}
        )


def catalog_scan_path(catalog: Catalog, workspace_dir: str) -> Path:
    """Return the directory to scan for add-ons in *catalog*.

    Local catalogs live at the operator-supplied path; git catalogs are
    cloned into the workspace under addons/_catalogs/<name>. An attached catalog
    is read from the core's own copy of the content it accepted: an add-on installed
    from anywhere else would not count as that catalog's (ADR 0049).
    """
    from app.core.snapshots import catalog_clone_path  # noqa: PLC0415

    if catalog.core is not None:
        return Path(catalog.core.path)
    if catalog.type == "local" and catalog.path:
        return Path(catalog.path)
    return catalog_clone_path(workspace_dir, catalog.name)


def scan_catalog_addons(clone_path: Path) -> list[tuple[str, dict[str, Any]]]:
    """Return (addon_name, manifest) for every addon found in a catalog clone dir."""
    results: list[tuple[str, dict[str, Any]]] = []
    if not clone_path.exists() or not clone_path.is_dir():
        return results
    for entry in sorted(clone_path.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest_file = entry / "papaia-app.yaml"
        if not manifest_file.exists():
            continue
        try:
            manifest: dict[str, Any] = (
                yaml.safe_load(manifest_file.read_text(encoding="utf-8")) or {}
            )
            results.append((entry.name, manifest))
        except Exception as exc:  # noqa: BLE001
            logger.warning("skipping addon %r in %s: %s", entry.name, clone_path, exc)
    return results


def _scratch_clone_dir(catalog_name: str) -> Path:
    """Local (non-bind-mounted) working copy used for the actual git operations.

    Some workspace mounts (e.g. WSL2 DrvFs under /mnt/c without the
    'metadata' mount option) reject chmod() unconditionally, which breaks
    `git clone`/`fetch` since git always tries to chmod the lock file it
    creates while persisting config changes. Running git against a plain
    container-local directory sidesteps that entirely; the result is then
    mirrored onto the workspace mount with a chmod-free copy.
    """
    return Path(tempfile.gettempdir()) / "papaia-manager-catalogs" / catalog_name


def _copy_tree_no_chmod(src: Path, dst: Path) -> None:
    """Recursively copy src onto dst without ever calling chmod/copystat.

    `shutil.copytree` calls `copystat` (which calls `chmod`) on every
    directory and file it creates, which fails with EPERM on filesystems
    that don't support permission changes (e.g. WSL2 DrvFs). This copies
    raw bytes and recreates symlinks, relying only on the mode implied by
    `mkdir`/`open`, never an explicit chmod.
    """
    for root, _dirs, files in os.walk(src):
        rel = Path(root).relative_to(src)
        target_dir = dst / rel
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in files:
            s = Path(root) / name
            d = target_dir / name
            if s.is_symlink():
                os.symlink(os.readlink(s), d)
            else:
                with open(s, "rb") as fsrc, open(d, "wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst)


def _publish_to_workspace(scratch: Path, dest: Path) -> None:
    """Atomically replace dest with a chmod-free copy of scratch.

    Stages the copy in a sibling directory and swaps it in via rename
    (same filesystem as dest, no chmod involved). What dest held before is
    deleted with the next call, so this is for the clone of a catalog, which
    nothing runs from, and never for the directory of an installed add-on.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging = dest.parent / f"_{dest.name}.staging"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    _copy_tree_no_chmod(scratch, staging)

    prev = dest.parent / f"_{dest.name}.prev"
    if prev.exists():
        shutil.rmtree(prev, ignore_errors=True)
    if dest.exists():
        dest.rename(prev)
    staging.rename(dest)


def _publish_addon(source_dir: Path, dest: Path) -> None:
    staging = new_staging_dir(dest)
    try:
        _copy_tree_no_chmod(source_dir, staging)
    except BaseException:
        discard_staging(staging)
        raise
    publish_staging(staging, dest)


async def materialize_local_addon(source_dir: Path, dest: Path) -> str:
    """Publish one addon of a local catalog into the managed snapshot area.

    A local catalog is a working directory, not a clone: the operator expects
    the files exactly as they are on disk right now, including uncommitted
    edits, so the git-archive path used for git catalogs does not apply.
    Returns the revision marker recorded in installed.yaml. Raises
    SnapshotKeptError when dest exists and holds more than its own version.
    """
    # Without this guard a vanished source would produce an empty staging dir
    # and _publish_addon would put it in the place of a good snapshot.
    if not (source_dir / "papaia-app.yaml").exists():
        raise RuntimeError(f"no papaia-app.yaml under {source_dir}")
    await asyncio.to_thread(_publish_addon, source_dir, dest)
    return "local"


class GitTimeoutError(RuntimeError):
    """A git command of a catalog refresh did not finish in time and was stopped."""


# How long a stopped git gets to remove its lock files before it is killed.
_GIT_STOP_SECONDS = 5.0


async def stop_process_tree(proc: asyncio.subprocess.Process) -> None:
    """End `proc` and the helpers it started, and wait until they are gone.

    A fetch over https runs in a child of git (`git remote-https`) that holds the output pipe
    open: ending only git would leave the wait below as long as the transfer hangs. The command
    therefore runs in a process group of its own and the group is signalled, SIGTERM first so
    git can remove its lock files.
    """
    if sys.platform == "win32":
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(proc.wait(), _GIT_STOP_SECONDS)
    # Also after a clean exit of git: a helper that ignored SIGTERM goes now.
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    await proc.wait()


async def _run_git(cmd: list[str], limit: float | None) -> tuple[int, list[str]]:
    """Run one git command; its exit code and output lines.

    Git never prompts (a catalog without access fails instead of waiting for a terminal), and
    with a `limit` (seconds) a command that has not ended is killed and `GitTimeoutError` raised: a
    fetch behind a firewall that drops packets would otherwise hold the job queue, and every
    install and backup behind it, for as long as TCP keeps trying.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), limit)
    except asyncio.CancelledError:
        await stop_process_tree(proc)
        raise
    except TimeoutError:
        await stop_process_tree(proc)
        verb = cmd[3] if cmd[1] == "-C" else cmd[1]
        raise GitTimeoutError(f"git {verb} did not finish within {limit:.0f} s") from None
    return proc.returncode or 0, out.decode(errors="replace").splitlines()


async def _run_in_scratch(
    cmd: list[str], limit: float | None, scratch: Path
) -> tuple[int, list[str]]:
    """`_run_git` for a command that writes into `scratch`.

    A command that was stopped may leave half a clone or a lock file behind, which would fail
    every later refresh; the scratch copy is discarded, so the next one clones afresh.
    """
    try:
        return await _run_git(cmd, limit)
    except (GitTimeoutError, asyncio.CancelledError):
        shutil.rmtree(scratch, ignore_errors=True)
        raise


async def clone_catalog_clone(
    catalog: Catalog, workspace_dir: str, *, git_timeout: float | None = None
) -> list[str]:
    """Shallow-clone a git catalog, then publish it into the workspace browse area."""
    scratch = _scratch_clone_dir(catalog.name)
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    scratch.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "git", "clone", "--depth", "1",
        "--branch", catalog.ref,
        catalog.url or "",
        str(scratch),
    ]
    returncode, lines = await _run_in_scratch(cmd, git_timeout, scratch)
    if returncode != 0:
        raise RuntimeError(f"git clone failed ({returncode}): " + "\n".join(lines))

    dest = Path(workspace_dir) / "addons" / "_catalogs" / catalog.name
    _publish_to_workspace(scratch, dest)
    return lines


async def refresh_catalog_clone(
    catalog: Catalog, workspace_dir: str, *, git_timeout: float | None = None
) -> list[str]:
    """Fetch + reset the catalog clone; clones from scratch if not present.

    `git_timeout` bounds each git command (`GitTimeoutError`); the button leaves it open, the
    background refresh sets it.
    """
    scratch = _scratch_clone_dir(catalog.name)
    if not scratch.exists():
        return await clone_catalog_clone(catalog, workspace_dir, git_timeout=git_timeout)
    lines: list[str] = []
    # By URL, not by `origin`: the working copy is kept under the catalog's name, so its remote
    # is the former one after the URL was changed or the catalog deleted and created again.
    for cmd in (
        ["git", "-C", str(scratch), "fetch", "--depth", "1", catalog.url or "", catalog.ref],
        ["git", "-C", str(scratch), "reset", "--hard", "FETCH_HEAD"],
    ):
        returncode, output = await _run_in_scratch(cmd, git_timeout, scratch)
        lines.extend(output)
        if returncode != 0:
            raise RuntimeError(f"{cmd[3]} failed ({returncode}): " + "\n".join(lines))

    dest = Path(workspace_dir) / "addons" / "_catalogs" / catalog.name
    _publish_to_workspace(scratch, dest)
    return lines


def _registry_path(config_dir: str) -> Path:
    return Path(config_dir) / "manager" / "catalogs.yaml"


def _catalog_from_dict(d: dict[str, Any]) -> Catalog:
    auth_raw = d.get("auth")
    auth = (
        CatalogAuth(
            token_env=str(auth_raw["token_env"]),
            username=str(auth_raw.get("username", "x-access-token")),
        )
        if auth_raw
        else None
    )
    return Catalog(
        name=str(d["name"]),
        type=d.get("type", "git"),
        enabled=bool(d.get("enabled", True)),
        url=d.get("url"),
        ref=str(d.get("ref", "main")),
        auth=auth,
        path=d.get("path"),
        auto_refresh=d.get("auto_refresh", True) is not False,
        core=_core_copy_from_dict(d.get("core")),
    )


def _core_copy_from_dict(raw: object) -> CoreCopy | None:
    if not isinstance(raw, dict) or not raw.get("path") or not raw.get("content"):
        return None
    return CoreCopy(
        path=str(raw["path"]),
        content=str(raw["content"]),
        identity=str(raw.get("identity", "")),
        publisher=None if raw.get("publisher") is None else str(raw["publisher"]),
        key=None if raw.get("key") is None else str(raw["key"]),
        namespaces=tuple(str(n) for n in raw.get("namespaces") or ()),
        platform=raw.get("platform") is True,
    )


def _registry_to_dict(registry: CatalogRegistry) -> dict[str, Any]:
    catalogs = []
    for c in registry.catalogs:
        entry: dict[str, Any] = {"name": c.name, "type": c.type, "enabled": c.enabled}
        if c.type == "git":
            entry["url"] = c.url
            entry["ref"] = c.ref
            if c.auth:
                entry["auth"] = {"token_env": c.auth.token_env, "username": c.auth.username}
            # Written only when off, so a registry that never used the switch stays as it was.
            if not c.auto_refresh:
                entry["auto_refresh"] = False
        else:
            entry["path"] = c.path
        if c.core is not None:
            entry["core"] = {
                "path": c.core.path,
                "content": c.core.content,
                "identity": c.core.identity,
                "publisher": c.core.publisher,
                "key": c.core.key,
                "namespaces": list(c.core.namespaces),
                "platform": c.core.platform,
            }
        catalogs.append(entry)
    return {"version": registry.version, "catalogs": catalogs}
