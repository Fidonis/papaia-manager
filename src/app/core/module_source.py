"""Taking a module's add-on files from its repository, at the source the suite pins.

The suite's bill of materials names every module with a tag and a commit
(`module_catalog.BomModule`). Once the list is verified against the pinned release key, the
tag and the commit it names are what the vendor released, so this module takes exactly that
and nothing newer:

* the repository is cloned at the tag, shallow and into a directory of the container;
* the commit that was checked out must be the commit of the list, or the tag has been moved
  since and the module is refused;
* the module's add-on directory (`deploy/papaia-addon`, the one `papaia-ctl addon install
  --path` takes) must name the module and the version of the list;
* the files are published as `<workspace>/addons/_suite/<module>`, the directory of the local
  catalog `suite`. From there the module is an add-on like any other: the add-ons page shows it,
  asks for its settings, installs it, starts it and takes it down again.

Nothing is installed here. The files are no more than what a person could have downloaded
from the release; `papaia-ctl addon install` still checks the images against the signed list.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import tempfile
from pathlib import Path

import yaml

from app.core.catalogs import (
    Catalog,
    load_registry,
    materialize_local_addon,
    save_registry,
)
from app.core.module_catalog import BomModule
from app.core.snapshot_files import file_list_path
from app.i18n import gettext as _

SUITE_CATALOG = "suite"
ADDON_DIR = ("deploy", "papaia-addon")
DEFAULT_SOURCE_URL = "https://github.com/Fidonis/{name}.git"
CLONE_TIMEOUT_SECONDS = 180

_URL = re.compile(r"https://[A-Za-z0-9._~:/?#@!$&'()*+,;=%{}-]+")


class ModuleSourceError(Exception):
    """The module cannot be taken from its repository; `str(exc)` is for the operator."""


class ModuleFetchError(ModuleSourceError):
    """The repository could not be reached or has not what the list pins (the request is fine,
    the other side is not)."""


def suite_catalog_dir(workspace_dir: str) -> Path:
    return Path(workspace_dir) / "addons" / "_suite"


def source_url(template: str, name: str) -> str:
    """The repository address of `name`: `template` with `{name}` replaced. Only https, so a
    module is never taken over a channel that can be changed on the way, and only one place for
    the name, so a template cannot be read as anything else."""
    if template.count("{name}") != 1 or not _URL.fullmatch(template):
        raise ModuleSourceError(
            _("The address the modules are taken from must use https and hold {name} "
              "exactly once.")
        )
    return template.replace("{name}", name)


def ensure_suite_catalog(config_dir: str, workspace_dir: str) -> Catalog:
    """The local catalog `suite` in the registry, added or switched on when it is not there.

    The name belongs to this: a catalog of that name that is something else is not touched
    and not used."""
    registry = load_registry(config_dir)
    wanted = suite_catalog_dir(workspace_dir)
    existing = next((c for c in registry.catalogs if c.name == SUITE_CATALOG), None)
    if existing is None:
        existing = Catalog(name=SUITE_CATALOG, type="local", path=str(wanted), enabled=True)
        registry.catalogs.append(existing)
        save_registry(config_dir, registry)
    elif existing.type != "local" or Path(existing.path or "") != wanted:
        raise ModuleSourceError(
            _("A catalog called %(name)s exists and is not the one of the suite modules. "
              "Rename it first.") % {"name": SUITE_CATALOG}
        )
    elif not existing.enabled:
        existing.enabled = True
        save_registry(config_dir, registry)
    return existing


async def _git(*args: str, cwd: Path | None = None) -> str:
    """Runs git; its output on success, `ModuleSourceError` with the tail of it on failure.
    Never asks for a password, never reads the operator's git configuration."""
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _unused = await asyncio.wait_for(proc.communicate(), CLONE_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise ModuleFetchError(_("The repository did not answer in time.")) from exc
    text = out.decode(errors="replace").strip()
    if proc.returncode != 0:
        detail = " ".join(text.split())[-300:]
        raise ModuleFetchError(
            _("The module could not be taken from its repository: %(detail)s") % {"detail": detail}
        )
    return text


def _manifest(addon_dir: Path) -> dict[str, object]:
    try:
        raw = yaml.safe_load((addon_dir / "papaia-app.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return raw if isinstance(raw, dict) else {}


async def _publish(source: Path, workspace_dir: str, name: str) -> Path:
    """`source` as `<catalog>/<name>`, in two steps: the copy is made next to the catalog, then
    renamed into it. The catalog is scanned for add-ons by whatever directory it holds, so a
    half-written copy, or the previous version put aside, must never be inside it."""
    catalog_dir = suite_catalog_dir(workspace_dir)
    work = catalog_dir.parent / f"{catalog_dir.name}-work"
    staged = work / name
    # What an interrupted run left there. Nothing runs from this directory.
    await asyncio.to_thread(shutil.rmtree, staged, ignore_errors=True)
    await materialize_local_addon(source, staged)
    dest = catalog_dir / name
    old = work / f"{name}.old"
    dest.parent.mkdir(parents=True, exist_ok=True)

    def swap() -> None:
        shutil.rmtree(old, ignore_errors=True)
        if dest.exists():
            dest.rename(old)
        staged.rename(dest)
        shutil.rmtree(old, ignore_errors=True)
        file_list_path(staged).unlink(missing_ok=True)

    await asyncio.get_running_loop().run_in_executor(None, swap)
    return dest


# One staging per module at a time: the publish swaps a directory, and two clicks must not
# swap it under each other.
_locks: dict[str, asyncio.Lock] = {}


async def stage_module(
    *, workspace_dir: str, module: BomModule, url_template: str = DEFAULT_SOURCE_URL
) -> Path:
    """Takes `module` at its pinned tag from its repository and publishes the add-on directory
    to the catalog directory `suite`. Returns the directory that holds `papaia-app.yaml`."""
    if module.tag is None or module.commit is None:
        raise ModuleSourceError(
            _("The bill of materials names no source for %(name)s.") % {"name": module.name}
        )
    url = source_url(url_template, module.name)
    async with _locks.setdefault(module.name, asyncio.Lock()):
        scratch = Path(tempfile.mkdtemp(prefix="papaia-module-"))
        try:
            await _git(
                "-c", "advice.detachedHead=false",
                "clone", "--quiet", "--depth", "1", "--branch", module.tag, "--", url,
                str(scratch / "repo"),
            )
            head = await _git("rev-parse", "HEAD", cwd=scratch / "repo")
            if head != module.commit:
                raise ModuleFetchError(
                    _("The tag %(tag)s of %(name)s no longer points to the commit of the "
                      "bill of materials. Nothing was taken.")
                    % {"tag": module.tag, "name": module.name}
                )
            source = scratch / "repo" / Path(*ADDON_DIR)
            manifest = _manifest(source)
            if (
                manifest.get("name") != module.name
                or str(manifest.get("version")) != module.version
            ):
                raise ModuleFetchError(
                    _("The add-on directory of %(name)s does not name this module in version "
                      "%(version)s.") % {"name": module.name, "version": module.version}
                )
            try:
                return await _publish(source, workspace_dir, module.name)
            except (OSError, RuntimeError) as exc:
                raise ModuleSourceError(
                    _("The module could not be written: %(detail)s") % {"detail": str(exc)[:200]}
                ) from exc
        finally:
            await asyncio.get_running_loop().run_in_executor(
                None, lambda: shutil.rmtree(scratch, ignore_errors=True)
            )
