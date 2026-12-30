"""The module catalog: the suite's modules with their versions and their state here.

Two sources, both read-only:

* The suite bill of materials of the core checkout, `papaia/compat/suite-<VERSION>.yaml`
  (schema `papaia.suite-bom/1`). A core that is a pre-release (`1.12.0-rc.2`) has the list of
  the suite it is a candidate of (`suite-1.12.0.yaml`), as the core itself reads it. Its repos
  with role `module` are the modules the suite ships, in the version shown (PLT-31-A1). When
  the core pins a release key
  (`compat/release-key.pub`) the file must carry a valid ECDSA P-256 signature
  (`suite-<VERSION>.yaml.sig`, as `cosign sign-blob` writes it) or it is refused; without a
  pinned key the versions are shown as not verified.
* The platform catalog `platform/services.json` of the config directory, read with the kit's
  catalog reader (schema check, entry hashes, last valid state on a broken file). A module
  with an entry is installed; its user interface entry says whether it runs and where its
  console is. A module of the suite without an entry is "available": it is installed from the
  catalog with `papaia-ctl addon install`, without copying anything out of a module repository.

A module the core ships as a profile of its own is no add-on: `papaia-me` is the core profile
`me`, `papaia-work` the core profile `work` (both mandatory since core 1.11.0; the bill of
materials lists the workplace from suite 1.12.0 on). The profile decides: on in
`COMPOSE_PROFILES` of the core's `.env` means installed, and nothing is offered to install. The
core lists such a profile in the platform catalog under the provider `core:<profile>` (the
workplace since core 1.11.0, Mein Bereich since 1.12.0); that entry then gives the title,
whether it runs and its links, like the entry of an add-on. Without one the row says
"installed" and links the address the core's `.env` gives (`ME_PUBLIC_URL`, `WORK_PUBLIC_URL`).
`surface_address` gives the rest of the manager the same address (`/me`, the rows "My area" and
"Workplace" of Settings → Modules).

A module that an earlier signed list of the core checkout names and the current list leaves
out (Data, Flow and the assistant are not part of suite 1.12.0, because they still vendor kit
0.1.0) is listed after the suite's modules, with the version of the newest earlier list that
names it and that suite (`Module.listed_in`). Its state comes from the catalog like any other;
it is never offered for install from here, since the core installs it only with its images
accepted explicitly (`papaia-ctl addon install --accept-unlisted-images`). Earlier lists count
only while the current list verifies against the pinned release key, and each must verify
against the same key.

Each installed module that runs offers "Open" (its address) and, when its catalog entry names
an administration overview (`ui[].admin_url`), "Manage" (PLT-77: the administration of a module
is reached from the manager in at most two clicks). Both addresses come from the catalog
through the kit's address resolver, never from a request. A stopped module keeps its row with
the kit's fixed sentence instead of links, a module that is not set up says so (PLT-73).

Nothing here grants a right. The link is the module's own address from the catalog; the
module checks every call itself.
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from papaia_kit.catalog import ADMIN_TARGET, Catalog, Entry, ServicesReader
from papaia_kit.ui.address import target_url
from papaia_kit.ui.messages import text as fixed_text

from app.core.envfile import load_env_file
from app.core.inventory import profiles_in
from app.i18n import current_locale

MAX_BOM_BYTES = 1024 * 1024
_MAX_SIGNATURE_BYTES = 4096
_MAX_KEY_BYTES = 16 * 1024
_MAX_REPOS = 64
# How many earlier lists are read, newest first: enough for the suites a core checkout keeps,
# and a bound on the work of one page.
_MAX_EARLIER_LISTS = 16
_EARLIER_LIST = re.compile(r"suite-([0-9]+)\.([0-9]+)\.([0-9]+)\.yaml")

_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]{1,64})?")
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_ROLES = frozenset({"core", "manager", "module", "addon", "mcp", "kit", "registry"})
_BOM_FIELDS = frozenset(
    {"schema", "suite", "scope", "created", "contract_generation", "signing_key", "repos",
     "pairings", "totals"}
)
_BOM_REQUIRED = frozenset(
    {"schema", "suite", "scope", "created", "contract_generation", "signing_key", "repos",
     "totals"}
)
# The repo fields of the core's schema (`tools/schemas/suite-bom.schema.json`, `$defs/repo`).
# The schema allows no other field, so neither does this reader; a field the core adds has to
# be added here too. `kit` (core 1.10.1 and newer) is the kit release a repo vendors.
_REPO_FIELDS = frozenset(
    {"name", "role", "version", "tag", "commit", "containers", "addon_api", "min_core",
     "schema_version", "snapshot_sha256", "kit", "images"}
)

# Modules of the suite that the core runs as a profile of its own instead of as an add-on:
# module name -> (core profile, key of its public address in the core's `.env`).
CORE_PROFILE_MODULES: Mapping[str, tuple[str, str]] = {
    "papaia-me": ("me", "ME_PUBLIC_URL"),
    "papaia-work": ("work", "WORK_PUBLIC_URL"),
}
# The same modules by their profile, which is also the name of their surface (the core's catalog
# lists Mein Bereich as the surface `me` and the workplace as `work`): profile -> key of the
# address.
_CORE_PROFILE_ADDRESSES: Mapping[str, str] = {
    profile: key for profile, key in CORE_PROFILE_MODULES.values()
}

_TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]{1,64})?")
_COMMIT = re.compile(r"[0-9a-f]{40}")

# Names of the modules when the catalog has no entry of theirs to take the title from.
_TITLES: Mapping[str, Mapping[str, str]] = {
    "papaia-me": {"de": "Mein Bereich", "en": "My area"},
    "papaia-work": {"de": "Arbeitsplatz", "en": "Workplace"},
    "papaia-studio": {"de": "Studio", "en": "Studio"},
    "papaia-data": {"de": "Data", "en": "Data"},
    "papaia-flow": {"de": "Flow", "en": "Flow"},
    "papaia-assist": {"de": "Assistant", "en": "Assistant"},
}

State = Literal["available", "installed", "running", "stopped"]
BomError = Literal["missing", "invalid", "signature"]


@dataclass(frozen=True)
class BomStatus:
    suite: str | None
    verified: bool
    error: BomError | None


@dataclass(frozen=True)
class BomModule:
    """A repo of role `module` of the bill of materials. `tag` and `commit` say which source
    the signed list pins; a repo that names none cannot be installed from here."""

    name: str
    version: str
    tag: str | None = None
    commit: str | None = None


@dataclass(frozen=True)
class Module:
    name: str
    title: Mapping[str, str]
    description: Mapping[str, str]
    version: str
    installed_version: str | None
    state: State
    url: str | None
    admin_url: str | None = None
    # The core runs the module as a profile of its own (`CORE_PROFILE_MODULES`): it is no
    # add-on, so it is neither installed nor removed from here.
    core_profile: bool = False
    # The module can be taken from its repository at the pinned tag and installed as an
    # add-on: it is available, the list is verified and names a tag and a commit.
    installable: bool = False
    # The suite of the newest earlier list that names the module, when the current list
    # leaves it out; None for a module of the current suite.
    listed_in: str | None = None


@dataclass(frozen=True)
class ModuleCatalog:
    bom: BomStatus
    modules: tuple[Module, ...] = field(default=())
    catalog_error: str | None = None


class _RefusedError(Exception):
    def __init__(self, reason: BomError) -> None:
        super().__init__(reason)
        self.reason: BomError = reason


def _read_file(path: Path, limit: int) -> bytes | None:
    """A regular file of at most `limit` bytes, or None when there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _RefusedError("invalid")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise _RefusedError("invalid")
    return data


def _verify(raw: bytes, signature_file: bytes | None, key_file: bytes) -> None:
    if signature_file is None:
        raise _RefusedError("signature")
    try:
        key = serialization.load_pem_public_key(key_file)
        signature = base64.b64decode(b"".join(signature_file.split()), validate=True)
    except (ValueError, binascii.Error, TypeError) as exc:
        raise _RefusedError("signature") from exc
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise _RefusedError("signature")
    try:
        key.verify(signature, raw, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise _RefusedError("signature") from exc


def _modules_of(raw: bytes, suite: str) -> tuple[BomModule, ...]:
    """Every repo with role `module`, after a structural check. A `tag` or `commit` that is no
    tag or no full commit id is left out rather than refused: the module is listed, but the
    list pins no source for it."""
    try:
        document = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise _RefusedError("invalid") from exc
    if (
        not isinstance(document, dict)
        or not _BOM_REQUIRED <= document.keys() <= _BOM_FIELDS
        or document["schema"] != "papaia.suite-bom/1"
        or document["suite"] != suite
        or not isinstance(document["repos"], list)
        or not 1 <= len(document["repos"]) <= _MAX_REPOS
    ):
        raise _RefusedError("invalid")
    modules: dict[str, BomModule] = {}
    for repo in document["repos"]:
        if not isinstance(repo, dict) or not {"name", "role", "version"} <= repo.keys():
            raise _RefusedError("invalid")
        name, role, version = repo["name"], repo["role"], repo["version"]
        if (
            not repo.keys() <= _REPO_FIELDS
            or not isinstance(name, str) or not _NAME.fullmatch(name)
            or role not in _ROLES
            or not isinstance(version, str) or not _VERSION.fullmatch(version)
        ):
            raise _RefusedError("invalid")
        if role == "module":
            if name in modules:
                raise _RefusedError("invalid")
            tag, commit = repo.get("tag"), repo.get("commit")
            modules[name] = BomModule(
                name,
                version,
                tag if isinstance(tag, str) and _TAG.fullmatch(tag) else None,
                commit if isinstance(commit, str) and _COMMIT.fullmatch(commit) else None,
            )
    return tuple(modules.values())


def suite_of(version: str) -> str | None:
    """The suite a core version belongs to, as the core maps it (`suite_version` in its
    `tools/lib/images.py`): the version itself, or for a pre-release the release it is a
    candidate of. None for what is no version."""
    return version.partition("-")[0] if _VERSION.fullmatch(version) else None


def read_bom(workspace_dir: str) -> tuple[BomStatus, tuple[BomModule, ...]]:
    compat = Path(workspace_dir) / "papaia" / "compat"
    suite: str | None = None
    try:
        version_file = _read_file(Path(workspace_dir) / "papaia" / "VERSION", 64)
        suite = suite_of(version_file.decode("ascii").strip()) if version_file else None
        if suite is None:
            return BomStatus(suite=None, verified=False, error="missing"), ()
        raw = _read_file(compat / f"suite-{suite}.yaml", MAX_BOM_BYTES)
        if raw is None:
            return BomStatus(suite=suite, verified=False, error="missing"), ()
        key = _read_file(compat / "release-key.pub", _MAX_KEY_BYTES)
        if key is not None:
            _verify(raw, _read_file(compat / f"suite-{suite}.yaml.sig", _MAX_SIGNATURE_BYTES), key)
        modules = _modules_of(raw, suite)
    except UnicodeDecodeError:
        return BomStatus(suite=None, verified=False, error="missing"), ()
    except _RefusedError as refused:
        return BomStatus(suite=suite, verified=False, error=refused.reason), ()
    return BomStatus(suite=suite, verified=key is not None, error=None), modules


def _release(version: str) -> tuple[int, int, int] | None:
    match = re.match(r"([0-9]+)\.([0-9]+)\.([0-9]+)", version)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def read_earlier_modules(
    workspace_dir: str, bom: BomStatus, current: tuple[BomModule, ...]
) -> tuple[tuple[BomModule, str], ...]:
    """The modules that an earlier list of the core checkout names and the current one leaves
    out, each with the newest earlier list that names it: (module, suite of that list).

    Only while the current list is verified, and only from earlier lists that verify against
    the same pinned key; a list that does not is skipped, as is one of a pre-release. Nothing
    of an earlier list's tag or commit is used to install."""
    release = _release(bom.suite or "")
    if bom.error is not None or not bom.verified or release is None:
        return ()
    compat = Path(workspace_dir) / "papaia" / "compat"
    try:
        key = _read_file(compat / "release-key.pub", _MAX_KEY_BYTES)
        names = os.listdir(compat)
    except (_RefusedError, OSError):
        return ()
    if key is None:
        return ()
    earlier: list[tuple[tuple[int, int, int], str]] = []
    for filename in names:
        match = _EARLIER_LIST.fullmatch(filename)
        if match is None:
            continue
        version = (int(match[1]), int(match[2]), int(match[3]))
        if version < release:
            earlier.append((version, f"{version[0]}.{version[1]}.{version[2]}"))
    earlier.sort(reverse=True)
    known = {m.name for m in current}
    found: dict[str, tuple[BomModule, str]] = {}
    for _version, suite in earlier[:_MAX_EARLIER_LISTS]:
        try:
            raw = _read_file(compat / f"suite-{suite}.yaml", MAX_BOM_BYTES)
            if raw is None:
                continue
            _verify(raw, _read_file(compat / f"suite-{suite}.yaml.sig", _MAX_SIGNATURE_BYTES), key)
            modules = _modules_of(raw, suite)
        except _RefusedError:
            continue
        for module in modules:
            if module.name not in known and module.name not in found:
                found[module.name] = (module, suite)
    return tuple(found.values())


# -- the platform catalog ----------------------------------------------------------------

_readers: dict[Path, ServicesReader] = {}
_readers_lock = threading.Lock()


def reset_readers() -> None:
    """Forget the cached readers (their last valid state); for tests."""
    with _readers_lock:
        _readers.clear()


def _reader(config_dir: str) -> ServicesReader:
    path = Path(config_dir) / "platform" / "services.json"
    with _readers_lock:
        reader = _readers.get(path)
        if reader is None:
            reader = ServicesReader(path)
            _readers[path] = reader
        return reader


def platform_catalog(config_dir: str) -> Catalog | None:
    """The last valid platform catalog, or None while there is none (no platform, or broken)."""
    return _reader(config_dir).get()


def _text(value: Any) -> Mapping[str, str]:
    if isinstance(value, Mapping):
        return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}
    return {}


def _public_address(value: str | None) -> str | None:
    """`value` when it is an http(s) address with a host and no credentials, else None."""
    if not value:
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or parts.username or parts.password:
        return None
    return value


def surface_address(catalog: Catalog | None, surface: str, config_dir: str) -> str | None:
    """The public address of the platform's surface `surface`, or None while there is none.

    The platform catalog names it. A module the core runs as a profile of its own
    (`CORE_PROFILE_MODULES`) may be missing from it (Mein Bereich before core 1.12.0): while
    the profile is on, its address is then the one the core's `.env` gives it (profile `me`,
    `ME_PUBLIC_URL`; profile `work`, `WORK_PUBLIC_URL`).
    """
    entry = catalog.surface(surface) if catalog is not None else None
    if entry is not None:
        return entry.public_url
    key = _CORE_PROFILE_ADDRESSES.get(surface)
    if key is None:
        return None
    env = load_env_file(Path(config_dir) / ".env")
    if surface not in profiles_in(env):
        return None
    return _public_address(env.get(key))


@dataclass(frozen=True)
class _Shown:
    """What the platform catalog says of one provider's entries: the entry that stands for
    them (the user interface, else the first), the state and the links of a running one."""

    entry: Entry | None
    state: State
    url: str | None
    admin_url: str | None


def _shown(catalog: Catalog | None, provider: str) -> _Shown:
    entries: list[Entry] = []
    if catalog is not None:
        entries = sorted(
            (e for e in catalog.entries.values() if e.provider == provider), key=lambda e: e.id
        )
    ui = next((e for e in entries if e.kind == "ui"), None)
    shown = ui or (entries[0] if entries else None)
    state: State = "available"
    url: str | None = None
    admin_url: str | None = None
    if shown is not None:
        state = "installed"
        if ui is not None and ui.state is not None:
            state = "running" if ui.state.value == "running" else "stopped"
        if state == "running" and catalog is not None and ui is not None:
            surfaces = sorted(
                (s for s in catalog.surfaces if s.entry_id == ui.id), key=lambda s: (s.order, s.id)
            )
            url = surfaces[0].public_url if surfaces else None
            if surfaces:
                admin_url = target_url(catalog, surfaces[0].id, ADMIN_TARGET)
    return _Shown(shown, state, url, admin_url)


def _core_module(
    module: BomModule, catalog: Catalog | None, env: Mapping[str, str], profiles: set[str]
) -> Module | None:
    """The module as the core runs it, when it is one of the core's own profiles and the profile
    is on. None for every other module, and for a core that does not run the profile (the
    module is then offered like any other, but never as an add-on to install).

    The core's catalog entry of the profile (provider `core:<profile>`) gives the title, the
    state and the links. Without one the module is "installed" and its link is the address of
    the core's `.env`."""
    profile = CORE_PROFILE_MODULES.get(module.name)
    if profile is None or profile[0] not in profiles:
        return None
    shown = _shown(catalog, f"core:{profile[0]}")
    title = _text(shown.entry.data.get("title")) if shown.entry is not None else {}
    if shown.entry is None:
        state: State = "installed"
        url = _public_address(env.get(profile[1]))
    else:
        state, url = shown.state, shown.url
    return Module(
        name=module.name,
        title=title or _TITLES.get(module.name, {"de": module.name, "en": module.name}),
        description=_text(shown.entry.data.get("description")) if shown.entry is not None else {},
        version=module.version,
        # The core pins the module's image by digest from this very list, so what runs is
        # the version the list names (the catalog entry carries the core's version instead).
        installed_version=module.version,
        state=state,
        url=url,
        admin_url=shown.admin_url,
        core_profile=True,
    )


def _module(
    bom_module: BomModule,
    catalog: Catalog | None,
    *,
    env: Mapping[str, str] | None = None,
    profiles: set[str] | None = None,
    source_pinned: bool = False,
) -> Module:
    core = _core_module(bom_module, catalog, env or {}, profiles or set())
    if core is not None:
        return core
    name, version = bom_module.name, bom_module.version
    shown = _shown(catalog, name)
    title = _text(shown.entry.data.get("title")) if shown.entry is not None else {}
    # A module the core runs as a profile of its own, with that profile off, has no add-on
    # to install: its source is the core's compose file, not a module repository.
    installable = (
        source_pinned
        and shown.state == "available"
        and bom_module.tag is not None
        and bom_module.commit is not None
        and bom_module.name not in CORE_PROFILE_MODULES
    )
    return Module(
        name=name,
        title=title or _TITLES.get(name, {"de": name, "en": name}),
        description=_text(shown.entry.data.get("description")) if shown.entry is not None else {},
        version=version,
        installed_version=shown.entry.version if shown.entry is not None else None,
        state=shown.state,
        url=shown.url,
        admin_url=shown.admin_url,
        installable=installable,
    )


# The workplace's surface in the catalog: its `admin_url` is the page "Enable integrations",
# where the MCP servers of the modules are approved.
WORKPLACE_SURFACE = "work"


@dataclass(frozen=True)
class WorkplaceIntegrations:
    """The MCP servers an add-on offers and where the workplace approves them."""

    url: str
    servers: tuple[str, ...]


def workplace_integrations(config_dir: str, provider: str) -> WorkplaceIntegrations | None:
    """The add-on's MCP servers and the workplace's page "Enable integrations", or None while
    the add-on offers none or the catalog names no such page. The address is the catalog's
    `admin_url` of the workplace; a server's own page there is not linked, since its id is
    the workplace's own. The servers' names are in the language of the request."""
    catalog = platform_catalog(config_dir)
    if catalog is None:
        return None
    servers = tuple(
        localized(_text(e.data.get("title"))) or e.id
        for e in sorted(catalog.entries.values(), key=lambda e: e.id)
        if e.provider == provider and e.kind == "mcp"
    )
    if not servers:
        return None
    url = target_url(catalog, WORKPLACE_SURFACE, ADMIN_TARGET)
    return WorkplaceIntegrations(url, servers) if url is not None else None


def read_catalog(workspace_dir: str, config_dir: str, *, refresh: bool = False) -> ModuleCatalog:
    bom, modules = read_bom(workspace_dir)
    reader = _reader(config_dir)
    catalog = reader.refresh() if refresh else reader.get()
    env = load_env_file(Path(config_dir) / ".env")
    profiles = profiles_in(env)
    # Only a list that verifies against the pinned release key says which source is meant:
    # without the key anyone could have written the tag and the commit.
    pinned = bom.error is None and bom.verified
    listed = [
        _module(m, catalog, env=env, profiles=profiles, source_pinned=pinned) for m in modules
    ]
    # A module the suite leaves out is never installed from here: its images are not in the
    # suite's list, so the core takes it only with them accepted on its command line.
    left_out = [
        replace(_module(m, catalog, env=env, profiles=profiles), listed_in=suite)
        for m, suite in read_earlier_modules(workspace_dir, bom, modules)
    ]
    return ModuleCatalog(
        bom=bom, modules=(*listed, *left_out), catalog_error=reader.status.error
    )


def localized(text: Mapping[str, str]) -> str:
    """The text in the language of the request, else English, else any."""
    language = current_locale().split("_")[0].split("-")[0]
    return text.get(language) or text.get("en") or next(iter(text.values()), "")


def state_sentence(module: Module) -> str | None:
    """The kit's fixed sentence for a module that is stopped or not set up (PLT-73), else None.

    The sentence is the same in every module (`contract/messages/states.<lang>.yaml`); the
    module's name is its display name in the language of the request.
    """
    key = {"stopped": "stopped.text", "available": "not_installed.text"}.get(module.state)
    if key is None:
        return None
    language = "de" if current_locale().split("_")[0].split("-")[0] == "de" else "en"
    return fixed_text("states", language, key, module=localized(module.title))


def module_json(module: Module) -> dict[str, Any]:
    return {
        "name": module.name,
        "title": localized(module.title),
        "description": localized(module.description),
        "version": module.version,
        "installed_version": module.installed_version,
        "state": module.state,
        "url": module.url,
        "admin_url": module.admin_url,
        "state_text": state_sentence(module),
        "core_profile": module.core_profile,
        "installable": module.installable,
        "listed_in": module.listed_in,
    }
