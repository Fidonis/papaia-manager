"""The optional core modules: which are on, which the Modules tab may switch.

The core owns the answer. `COMPOSE_PROFILES` in `$PAPAIA_CONFIG_DIR/.env` is what Compose
acts on and what `papaia-ctl setup --enable-...` edits (`deployment.yaml` only mirrors it),
so the state is read from there and a change is asked of `setup`
(`app.core.ctl.run_module_setup`, `run_smtp_setup`). The manager does not write the file.

The modules switched here, and this tab is the only place that switches them: the chat
(LibreChat, on by default), LocalAI, web search, the RAG system, voice, the mail relay, the
knowledge map (the AI map page), the memory (the Memory pages), the connection registry (off by
default) and, on a core that has agentgateway, LiteLLM. The RAG and Mail pages hold their
settings and work with the module off as well. The connection registry has no page. The rows
without a switch are the mandatory components of the core: My area and the workplace (1.11.0),
which are served outside this panel (each row links to the address the platform catalog names
for it), and agentgateway; and the manager, which runs this page and can't switch itself off.

A core with agentgateway has two model gateways, and `PAPAIA_MODEL_GATEWAY` in the root `.env`
names the one in use. The tab offers the choice (`gateway_selection`), which `setup` stores;
`start` then moves every consumer. LiteLLM is not switched off while it is the active one. A
core without agentgateway gets neither the two rows nor the choice.

Behind a reverse proxy of the operator's own (`REVERSE_PROXY_PROVIDER=external_proxy`) the
core moves to agentgateway only with the operator's word that no forward to the gateway inside
the installation is left (`forwards_confirmation_needed`). The tab asks for it, and the change
is refused without it.

The web search serves the chat and the workplace (core 1.16.0). It has a profile of its own,
`web-search`, and the core keeps further profiles on next to it (`parts`): its server for the
workplace and its part for the chat. Switching the chat off takes only the chat's part with it
(`takes_along`). Before 1.16.0 the web search was the chat's: it had the profile
`librechat-websearch` and the core refused it without the chat (`installed` gives that
definition for such a core). A configuration can still list an earlier name until the core's
`setup` renames it (`former_profiles`).

The chat's sign-in addresses and its relay are in the realm while it is on, so switching it off
ends with a realm sync, as the mail relay's does (`sync_realm`). Before 1.11.0 the chat was part
of every installation; a core that does not list it among its modules (`core_lists_module`) gets
the row without a switch.

Switching a module off can also delete what it leaves behind. The core knows what that is
(`module-info`): the named volumes the module owns and the settings it keeps. Three results
are offered (`SCOPES`), and no fourth: settings can't be deleted and the data kept for the
RAG system (its stored credentials are encrypted with a secret that belongs to the data), and
a module whose settings were deleted but whose data stayed would not be one anybody can use.
On a distributed installation only `keep` is offered: the core refuses `stop --volumes` there,
and `module-purge` would only see the controller's volumes.

The knowledge map also has operator files: the declarations, overrides, governance records and
gold set an administrator wrote for it (the AI map page edits them). They are neither data nor
settings, so no scope deletes them. A separate choice does, off by default and only on a single
host (`validate_operator_files`); the edit history this manager keeps of them goes with them.

LocalAI can also run as a process on an Apple Silicon Mac (`LOCALAI_RUNTIME=native`, see
`app.core.localai_runtime`). This panel cannot reach that process, and the core asks no
variant and no URL for it, so the row is read-only then: it names the command that changes
the runtime on the Mac, and a switch either way is refused. The runtime is not a variant (the
variants mirror the core's image table, see `tests/test_config_contract.py`).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from app.core import ctl, gateway, gateway_switch, localai_runtime, nodes
from app.core import knowledge_map as km
from app.core.ctl import (
    MODULE_URL_FLAGS,
    MODULE_VARIANTS,
    OPERATOR_FILE_MODULES,
    PURGE_MODULES,
    CtlError,
    run_module_info,
)
from app.core.envfile import load_env_file
from app.core.ingest.catalog import JobsFileRepository, jobs_reading_with
from app.core.inventory import core_inventory, profiles_in
from app.core.mail.settings import (
    load_mail_settings,
    sender_name,
    sender_name_settable,
    settings_json,
)
from app.core.module_catalog import platform_catalog, surface_address
from app.core.state import load_deployment_yaml
from app.i18n import N_, gettext

# The root-env key a module's stored accelerator variant lives under.
VARIANT_KEYS: dict[str, str] = {
    "localai": "LOCALAI_IMAGE_VARIANT",
    "voice": "VOICE_TTS_IMAGE_VARIANT",
}
DEFAULT_VARIANT = "cpu"

VARIANT_LABELS: dict[str, str] = {
    "cpu": N_("CPU (works everywhere)"),
    "nvidia-cuda-12": N_("NVIDIA CUDA 12"),
    "nvidia-cuda-13": N_("NVIDIA CUDA 13"),
    # The core's NVIDIA image of the speech synthesis requires CUDA 12.8, and the NVIDIA
    # runtime refuses it on an older driver; this container cannot look at the driver.
    "nvidia": N_("NVIDIA GPU (driver with CUDA 12.8 or newer)"),
    "intel": N_("Intel GPU"),
    "hipblas": N_("AMD ROCm"),
}

def variant_options(name: str = "localai") -> list[dict[str, str]]:
    """The variants of `name` the page offers, labelled in the language of the request."""
    return [{"id": v, "label": gettext(VARIANT_LABELS[v])} for v in MODULE_VARIANTS[name]]


# Offered by the core, not by this page: see `app.core.ctl.LOCALAI_VARIANTS`.
HOST_ONLY_VARIANTS = ("vulkan",)

# What a switch-off may delete. `keep` removes the containers only.
SCOPE_KEEP = "keep"
SCOPE_DATA = "data"
SCOPE_ALL = "all"
SCOPES = (SCOPE_KEEP, SCOPE_DATA, SCOPE_ALL)

# Add-ons whose services clash with the RAG system's (the core refuses to switch it on while
# one of them is active; asking first gives the operator the sentence before a job is queued).
RAG_CONFLICTING_ADDONS = ("qdrant", "qdrant-connect", "qdrant-ingest")

# Where the core keeps the operator's word that no forward of an own reverse proxy to the
# gateway inside the installation is left, and the core file that names the option for it.
FORWARDS_SETTING = "PAPAIA_GATEWAY_FORWARDS_REMOVED"
_CORE_GATEWAY_FILE = ("tools", "lib", "gateway_address.py")
# The names under which the gateway answers inside the installation, on port 4000.
FORWARDS_NAMES = "litellm, model-gateway, agentgateway"

# The core file that ships the module operations (`module-info`, `module-purge`, `stop
# --volumes` and mail settings that are kept while the relay is off). Asked as the existence
# of the file, like `host_health.is_supported` asks for `doctor`, not as a version.
_CORE_MODULES_FILE = ("tools", "lib", "modules.py")


@dataclass(frozen=True)
class ModuleDef:
    """One optional module the page lists."""

    name: str
    profile: str
    title: str
    description: str
    # Switchable here, or only shown.
    switchable: bool = False
    # A page of its own for the module's settings (and what it says about it).
    link: str = ""
    link_label: str = "Open"
    # Whether the link only works while the module is on (the RAG pages are not served
    # without the RAG system).
    link_needs_module: bool = False
    # A module served outside this panel: the link is the public address of this surface of
    # the platform (`module_catalog.surface_address`), offered only while the module is on.
    link_surface: str = ""
    note: str = ""
    # Other profiles whose containers read this module's rendered configuration: the active
    # ones are recreated after the module is switched on or off.
    recreate: tuple[str, ...] = ()
    # The module needs the core to ship the module operations, not only its own profile.
    needs_core_modules: bool = False
    # The containers take longer to come up than a job waits for them: the core's healthcheck
    # gives them a start period beyond `service.HEALTH_TIMEOUT_SECONDS`. A group that is
    # still starting when the wait ends is then loading, not failing, and the job finishes;
    # anything worse still fails it. The queue runs one job at a time, so waiting out the
    # core's budget would hold every other job back for as long.
    slow_start: bool = False
    # The switch-off dialog offers to delete the files an administrator wrote for the module
    # (`OPERATOR_FILE_MODULES`), as a separate choice next to the scope.
    operator_files: bool = False
    # Switched by the core only from a release on whose module table lists it: before, the
    # profile was always on, so its presence in the Compose files says nothing.
    needs_core_entry: bool = False
    # Profiles the core's `setup` takes out together with this one: stopped with it, while
    # Compose still knows them.
    takes_along: tuple[str, ...] = ()
    # Profiles that hold further containers of this module, which the core switches on by
    # itself next to `profile`: counted, waited for and stopped with it. `start` of `profile`
    # takes them along on a single host.
    parts: tuple[str, ...] = ()
    # Names an earlier core listed the module under in `COMPOSE_PROFILES`; it is on while one
    # of them is listed, until the core's `setup` renames it.
    former_profiles: tuple[str, ...] = ()
    # The profile of another module this one needs on (the core refuses it otherwise).
    needs_profile: str = ""
    # The realm names the module while it is on: switching it off ends with a realm sync.
    sync_realm: bool = False
    # A mandatory component of the core: always on, shown without a switch.
    mandatory: bool = False
    # Not shown at all unless the core's module table lists it: on an older core the module
    # does not exist, or is not a module of its own.
    only_with_core_entry: bool = False


MODULES: tuple[ModuleDef, ...] = (
    ModuleDef(
        name="librechat",
        profile="librechat",
        title=N_("Chat (LibreChat)"),
        description=N_(
            "Conversations with the models of the gateway and the functions of the modules, with "
            "the chat's stores and its relay. On by default; the chat's web search goes off with "
            "it."
        ),
        switchable=True,
        needs_core_modules=True,
        needs_core_entry=True,
        takes_along=("librechat-websearch",),
        # The client `librechat` keeps its sign-in addresses only while the chat is on, and
        # the relay's policy and mappers go with it (core 1.11.0).
        sync_realm=True,
    ),
    ModuleDef(
        name="litellm",
        profile="litellm",
        title="LiteLLM",
        description=N_(
            "The second model gateway, with its own database of keys, budgets and usage."
        ),
        switchable=True,
        needs_core_modules=True,
        needs_core_entry=True,
        only_with_core_entry=True,
        # agentgateway also answers under LiteLLM's name while LiteLLM is off.
        recreate=("agentgateway",),
    ),
    ModuleDef(
        name="localai",
        profile="localai",
        title="LocalAI",
        description=(
            N_(
                "Runs language models on this host behind an OpenAI-compatible API. Sign-in goes "
                "through Keycloak."
            )
        ),
        switchable=True,
        # The core (1.9.0 and newer) renders LocalAI's models into the gateway's model list
        # while the profile is on and copies their key into its env file. A start of the
        # localai profile does not touch the gateways, which read both once at start. Those
        # that are not switched on are left alone.
        recreate=("litellm", "agentgateway"),
    ),
    ModuleDef(
        name="web-search",
        profile="web-search",
        title=N_("Web Search"),
        description=N_("Lets the chat and the workplace search the web, and the chat read pages."),
        switchable=True,
        note=N_(
            "Switching it recreates the workplace and its database container, so the workplace "
            "is briefly unavailable. The workplace offers it once the pairing of papaia-work "
            "with mcp-websearch is approved on the host (papaia-ctl pairing approve, then "
            "papaia-ctl start) and a workplace administrator has approved its server."
        ),
        parts=("web-search-mcp", "librechat-websearch"),
        former_profiles=("librechat-websearch", "searxng", "firecrawl", "jinaai"),
        # The workplace reads once at start whether the search is on in a new conversation.
        recreate=("work",),
    ),
    ModuleDef(
        name="rag",
        profile="rag",
        title=N_("RAG System"),
        description=N_("Vector database, its MCP server and the ingest service."),
        switchable=True,
        link="/connections",
        link_label=N_("Open the RAG pages"),
        link_needs_module=True,
        # LibreChat's configuration lists the RAG system's MCP server and the roles that may
        # use it; it reads the rendered file once, so it is recreated with the change.
        recreate=("librechat",),
        needs_core_modules=True,
        # `setup` takes the layout extractor out with the RAG system.
        takes_along=("rag-docling",),
    ),
    ModuleDef(
        name="rag-docling",
        profile="rag-docling",
        title=N_("Docling (layout extraction)"),
        description=N_(
            "Reads the layout, headings and tables of PDFs and office files for the RAG "
            "system. Needs up to 6 GB of memory while it runs; the first start downloads an "
            "image of several GB."
        ),
        switchable=True,
        needs_profile="rag",
        note=N_(
            "A job uses it once Docling is chosen in the job or in the defaults of all jobs. "
            "Switching it on or off restarts the RAG system, so search is briefly interrupted "
            "and a running job stops."
        ),
        # The ingester reads the address of the service from its env file, once at start.
        recreate=("rag",),
    ),
    ModuleDef(
        name="voice",
        profile="voice",
        title=N_("Voice"),
        description=(
            N_(
                "Local speech-to-text and text-to-speech behind LiteLLM, wired into LibreChat's "
                "speech panel."
            )
        ),
        switchable=True,
        # The gateways read the routes of the engines from their rendered configuration and
        # the engines' key from their env files; LibreChat reads the speech panel from
        # librechat.yaml. The files change with the switch, and the containers read them once
        # at start.
        recreate=("litellm", "agentgateway", "librechat"),
        needs_core_modules=True,
        # The first start downloads several GB of models inside the containers; the core's
        # healthcheck gives the speech synthesis a start period of 5 minutes and a budget of
        # about 25.
        slow_start=True,
    ),
    ModuleDef(
        name="mail",
        profile="smtp",
        title=N_("Mail Relay"),
        description=(
            N_(
                "One internal relay that holds the credentials of the real mail server. The "
                "server is set up on the Mail page, with the relay on or off."
            )
        ),
        switchable=True,
        link="/mail/server",
        link_label=N_("Mail server settings"),
        needs_core_modules=True,
        # The relay is the realm's mail server while it is on.
        sync_realm=True,
    ),
    ModuleDef(
        name="knowledge-map",
        profile="knowledge-map",
        title=N_("AI Map"),
        description=(
            N_(
                "A directory of the installation's knowledge sources for the chat: where "
                "knowledge lives, trimmed to the roles of each user, with governance checks."
            )
        ),
        switchable=True,
        link="/knowledge-map",
        link_label=N_("Open the AI map"),
        link_needs_module=True,
        # LibreChat's configuration lists the map's MCP server only while the module is on,
        # and LibreChat reads the rendered file once.
        recreate=("librechat",),
        needs_core_modules=True,
        operator_files=True,
    ),
    ModuleDef(
        name="memory",
        profile="memory",
        title=N_("Memory"),
        description=N_(
            "Rules and facts of the company and of teams that every model of the installation "
            "knows, and a memory of their own for persons. Off by default."
        ),
        switchable=True,
        link="/settings/installation#installation-memory",
        link_label=N_("Memory settings"),
        link_needs_module=True,
        note=N_("Persons with the role memory-editor write the entries under “Memory”."),
        # The chat reads once at start whether it uses the memory.
        recreate=("librechat",),
        needs_core_modules=True,
        # The realm holds the chat's token mappers for the memory only while it is on.
        sync_realm=True,
    ),
    ModuleDef(
        name="me",
        profile="me",
        title=N_("My area"),
        description=N_(
            "Every person's own settings, data and delegations in one place, with the "
            "preference service that every module follows."
        ),
        link_surface="me",
        link_label=N_("Open My area"),
        note=N_("A mandatory component: always on, and nothing of it is deleted from here."),
        mandatory=True,
    ),
    ModuleDef(
        name="work",
        profile="work",
        title=N_("Workplace"),
        description=N_(
            "Conversations with the models, analyses, mail and the functions of the installed "
            "modules in one place."
        ),
        link_surface="work",
        link_label=N_("Open the workplace"),
        note=N_("A mandatory component: always on, and nothing of it is deleted from here."),
        mandatory=True,
    ),
    ModuleDef(
        name="agentgateway",
        profile="agentgateway",
        title="agentgateway",
        description=N_("The model gateway of the core, with its own keys and request log."),
        note=N_("A mandatory component: always on, and nothing of it is deleted from here."),
        needs_core_entry=True,
        only_with_core_entry=True,
        mandatory=True,
    ),
    ModuleDef(
        name="connect",
        profile="connect",
        title=N_("Connection registry"),
        description=N_(
            "The one store of saved credentials: modules use them for a person without anyone "
            "seeing them. Off by default; it has no page of its own."
        ),
        switchable=True,
        # My area shows the person's accounts only while both are on, and me-web reads the
        # registry's client certificate once at start.
        recreate=("me",),
        needs_core_modules=True,
    ),
    ModuleDef(
        name="manager",
        profile="manager",
        title="papaia-manager",
        description=N_("This panel."),
        note=N_("Can't switch itself off. Use the CLI on the host."),
    ),
)

SWITCHABLE: dict[str, ModuleDef] = {m.name: m for m in MODULES if m.switchable}

# The web search as a core before 1.16.0 ships it: the chat's, under the chat's name.
_CHAT_WEB_SEARCH = replace(
    SWITCHABLE["web-search"],
    profile="librechat-websearch",
    description=N_("Lets LibreChat search the web and read pages."),
    note="",
    needs_profile="librechat",
    parts=(),
    former_profiles=("searxng", "firecrawl", "jinaai"),
    recreate=(),
)

# Switched with an option of its own, but not in the core's module table: it holds no data and
# no settings, so there is nothing to delete. The name is the Compose profile as well.
WITHOUT_PURGE = frozenset({"rag-docling"})

# Every module the core can purge is switchable here, and the other way round.
assert set(SWITCHABLE) - WITHOUT_PURGE == set(  # noqa: S101 - a constant, checked at import
    PURGE_MODULES
)
# The same for the modules with operator files.
assert {  # noqa: S101 - a constant, checked at import
    m.name for m in SWITCHABLE.values() if m.operator_files
} == set(OPERATOR_FILE_MODULES)


class ModuleError(Exception):
    """A request the page cannot act on. The message is shown as it is."""


def active(config_dir: str) -> set[str]:
    """The Compose profiles that are switched on."""
    return profiles_in(load_env_file(Path(config_dir) / ".env"))


def installed(module: ModuleDef, workspace_dir: str) -> ModuleDef:
    """`module` as the core of this installation ships it."""
    if (
        module.name != _CHAT_WEB_SEARCH.name
        or service_count(workspace_dir, module.profile)[0]
        or not service_count(workspace_dir, _CHAT_WEB_SEARCH.profile)[0]
    ):
        return module
    return _CHAT_WEB_SEARCH


def is_on(module: ModuleDef, on: set[str]) -> bool:
    """Whether `module` is among the profiles `on`, under its own name or an earlier one."""
    return module.profile in on or not on.isdisjoint(module.former_profiles)


def installed_group(profile: str, config_dir: str, workspace_dir: str) -> tuple[str, bool]:
    """(profile, on) for `profile` as this list names it: the profile the installed core holds
    those services under, and whether they are switched on."""
    on = active(config_dir)
    module = next((m for m in SWITCHABLE.values() if m.profile == profile), None)
    if module is None:
        return profile, profile in on
    module = installed(module, workspace_dir)
    return module.profile, is_on(module, on)


def stored_variant(config_dir: str, name: str = "localai") -> str:
    """The image variant the core stored for `name`, `cpu` when none."""
    value = load_env_file(Path(config_dir) / ".env").get(VARIANT_KEYS[name], "").strip()
    return value or DEFAULT_VARIANT


def stored_runtime(config_dir: str) -> str:
    """Where LocalAI runs as the core stored it: `container` (the default) or `native`."""
    return localai_runtime.stored_runtime(config_dir)


def revision(config_dir: str) -> str:
    """A fingerprint of what the tab shows: the profile set, the stored variants and the
    LocalAI runtime.

    The form carries it back, so a switch made from an older page (or on the host
    meanwhile) is refused instead of overwriting the newer state."""
    env = load_env_file(Path(config_dir) / ".env")
    profiles = ",".join(sorted(profiles_in(env)))
    variants = "\n".join(env.get(VARIANT_KEYS[name], "") for name in sorted(VARIANT_KEYS))
    material = f"{profiles}\n{variants}"
    # Appended only when the core wrote it, so the revision of an installation without the
    # choice stays what it was.
    chosen = env.get(gateway.SETTING, "").strip()
    if chosen:
        material += f"\n{chosen}"
    # Appended only for `native`, so the revision of a container installation stays what it
    # was and a page loaded before an upgrade of the manager is not called stale.
    if localai_runtime.runtime(env) == localai_runtime.NATIVE:
        material += f"\n{localai_runtime.NATIVE}"
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def service_count(
    workspace_dir: str,
    profile: str,
    skip: frozenset[str] = frozenset(),
    parts: tuple[str, ...] = (),
) -> tuple[int, int]:
    """(services, modules) the profile brings up, read from the shipped Compose fragments,
    together with those of the profiles in `parts`. `skip` names services that run no container
    here (see `inventory.core_inventory`)."""
    wanted = {profile, *parts}
    items = [
        i for i in core_inventory(workspace_dir, wanted, skip) if not wanted.isdisjoint(i.profiles)
    ]
    return len(items), len({i.module for i in items})


def core_manages_modules(workspace_dir: str) -> bool:
    """Whether the core ships the module operations (delete a module's data or settings)."""
    return Path(workspace_dir).joinpath("papaia", *_CORE_MODULES_FILE).is_file()


def core_lists_module(workspace_dir: str, name: str) -> bool:
    """Whether the core's module table names `name` (`"<name>": ModuleSpec(`): the modules it
    switches with `setup` and deletes with `module-purge`."""
    path = Path(workspace_dir).joinpath("papaia", *_CORE_MODULES_FILE)
    try:
        return f'"{name}": ModuleSpec(' in path.read_text(encoding="utf-8")
    except OSError:
        return False


def _core_switches(module: ModuleDef, workspace_dir: str) -> bool:
    """Whether the core can switch `module` at all (see `ModuleDef.needs_core_entry`)."""
    return not module.needs_core_entry or core_lists_module(workspace_dir, module.name)


def _no_switch(module: ModuleDef) -> str:
    """Why a module the core's table does not list can't be switched."""
    if module.only_with_core_entry:
        return gettext("This papAIa core has no switch for %(title)s.") % {
            "title": gettext(module.title)
        }
    return gettext("This papAIa core is too old to switch it from here (it needs 1.11.0).")


def conflicting_addons(config_dir: str) -> list[str]:
    """The active add-ons that would clash with the RAG system, by name."""
    try:
        deployment = load_deployment_yaml(config_dir)
    except (OSError, ValueError):
        return []
    found = {
        str(entry.get("name"))
        for entry in (deployment.get("addons") or [])
        if isinstance(entry, dict) and entry.get("active")
    }
    return sorted(found & set(RAG_CONFLICTING_ADDONS))


def mail_configured(config_dir: str) -> bool:
    """Whether the core holds a mail server and a sender address to switch the relay on with."""
    return load_mail_settings(config_dir).configured


def mail_defaults(config_dir: str, workspace_dir: str) -> dict[str, object]:
    """What the mail dialog starts from: whatever the core has stored of the mail server, with
    only whether a password is stored (never the password), and the name every mail goes out
    under, which the dialog asks for where the core lets it be set."""
    current = load_mail_settings(config_dir)
    stored = settings_json(current)
    defaults: dict[str, object] = {
        key: stored[key]
        for key in ("host", "port", "security", "user", "login", "has_password", "from_address")
    }
    defaults["from_name"] = sender_name(config_dir, current)
    defaults["from_name_settable"] = sender_name_settable(workspace_dir)
    return defaults


def state(config_dir: str, workspace_dir: str) -> list[dict[str, object]]:
    """What the tab renders: one row per module, in the order of `MODULES`."""
    on = active(config_dir)
    native = stored_runtime(config_dir) == localai_runtime.NATIVE
    manages = core_manages_modules(workspace_dir)
    distributed = nodes.is_distributed(config_dir)
    rows: list[dict[str, object]] = []
    for listed in MODULES:
        if listed.only_with_core_entry and not core_lists_module(workspace_dir, listed.name):
            continue
        module = installed(listed, workspace_dir)
        # The switch-off dialog names what stops, so the parts that are on count too.
        services, modules = service_count(
            workspace_dir, module.profile, parts=tuple(p for p in module.parts if p in on)
        )
        enabled = is_on(module, on)
        if native and module.name == "localai":
            containers, _ = service_count(
                workspace_dir, module.profile, localai_runtime.NATIVE_SKIPPED_SERVICES
            )
            rows.append(_native_row(module, enabled=enabled, services=containers))
            continue
        # A profile the core's Compose files don't have (a core older than the module): the
        # switch could only fail. The manager's own profile is always there.
        shipped = services > 0 or not module.switchable
        supported = (
            shipped
            and (manages or not module.needs_core_modules)
            and _core_switches(module, workspace_dir)
        )
        problem = (
            gettext("This papAIa core is too old to switch it from here.")
            if module.switchable and not supported
            else ""
        )
        # LiteLLM stays on while consumers are, or may still be, pointed at it.
        held = _held_note(module.name, config_dir) if enabled else ""
        rows.append(
            {
                "name": module.name,
                "profile": module.profile,
                "title": gettext(module.title),
                "description": gettext(module.description),
                "enabled": enabled,
                # A module that is on can always be switched off, unless the core has no
                # switch for it at all (the chat before 1.11.0).
                "switchable": module.switchable
                and not held
                and (supported or (enabled and _core_switches(module, workspace_dir))),
                "supported": supported,
                "problem": problem,
                "link": _link(module, config_dir, enabled=enabled),
                "link_label": gettext(module.link_label) if module.link_label else "",
                "note": held or (gettext(module.note) if module.note else ""),
                "mandatory": module.mandatory,
                "services": services,
                "modules": modules,
                # The node the module's services are placed on; empty on a single host.
                "node": nodes.profile_node(config_dir, module.profile),
                "variant": (
                    stored_variant(config_dir, module.name)
                    if module.name in VARIANT_KEYS
                    else None
                ),
                "runtime": localai_runtime.CONTAINER if module.name == "localai" else None,
                "configured": mail_configured(config_dir) if module.name == "mail" else None,
                "mail_defaults": (
                    mail_defaults(config_dir, workspace_dir) if module.name == "mail" else None
                ),
                "can_delete": manages and module.name in PURGE_MODULES,
                # Set when switching off can only keep everything (see the module docstring).
                "keep_only": (
                    gettext(DISTRIBUTED_KEEP_ONLY)
                    if distributed and module.name in PURGE_MODULES
                    else ""
                ),
                # What each operator file is, by the path the core's `module-info` names it.
                "operator_files": operator_file_labels() if module.operator_files else None,
            }
        )
    return rows


def _link(module: ModuleDef, config_dir: str, *, enabled: bool) -> str:
    """The link of a row: a page of this panel, or the platform's address of a module served
    outside it (empty while that module is off or has no address). The address of My area
    comes from the core's `.env` when the catalog does not name it (`surface_address`)."""
    if module.link_surface:
        if not enabled:
            return ""
        address = surface_address(platform_catalog(config_dir), module.link_surface, config_dir)
        return address or ""
    return module.link if (enabled or not module.link_needs_module) else ""


# The note of a module's row while it is the active gateway, and the refusal to switch it off.
ACTIVE_GATEWAY_NOTE = N_(
    "%(title)s is the active model gateway. Select the other one as the active gateway before "
    "switching it off."
)


# The same, while a change away from it has not reached the stack.
PENDING_SWITCH_NOTE = N_(
    "%(title)s stays on until the change of the model gateway is complete. Start the stack on "
    "the Services page."
)
# Only the record can be removed by hand.
PENDING_SWITCH_HINT = N_("If it was started on the host with papaia-ctl, delete %(path)s.")


def _held_note(name: str, config_dir: str) -> str:
    """Why LiteLLM cannot be switched off now, or nothing."""
    if name != gateway.LITELLM:
        return ""
    title = gateway.title(name)
    if gateway.active_gateway(config_dir) == gateway.LITELLM:
        return gettext(ACTIVE_GATEWAY_NOTE) % {"title": title}
    if not gateway_switch.pending(config_dir):
        return ""
    note = gettext(PENDING_SWITCH_NOTE) % {"title": title}
    if gateway_switch.recorded(config_dir) is not None:
        path = gateway_switch.marker_path(config_dir).as_posix()
        note = f"{note} {gettext(PENDING_SWITCH_HINT) % {'path': path}}"
    return note


def refuse_active_gateway(name: str, config_dir: str) -> None:
    """Raises ModuleError for switching off a module consumers are or may be pointed at."""
    note = _held_note(name, config_dir)
    if note:
        raise ModuleError(note)


def _unquoted(value: str) -> str:
    """`value` without the quotes the core's parser of `.env` files takes off."""
    if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def forwards_confirmation_needed(config_dir: str, workspace_dir: str) -> bool:
    """Whether a change to agentgateway needs the operator's word that their own reverse proxy
    no longer forwards to the gateway inside the installation.

    So it is behind an own reverse proxy while the core has no such word stored. A core that
    has no option for it asks nothing."""
    if gateway.active_gateway(config_dir) == gateway.AGENTGATEWAY:
        return False
    source = Path(workspace_dir).joinpath("papaia", *_CORE_GATEWAY_FILE)
    try:
        if f'"{ctl.GATEWAY_FORWARDS_FLAG}"' not in source.read_text(encoding="utf-8"):
            return False
    except OSError:
        return False
    env = load_env_file(Path(config_dir) / ".env")
    return (
        _unquoted(env.get("REVERSE_PROXY_PROVIDER", "")) == "external_proxy"
        and not _unquoted(env.get(FORWARDS_SETTING, ""))
    )


def forwards_refusal() -> str:
    """Why the change to agentgateway is not made without that confirmation."""
    return gettext(
        "The model gateway was not changed: your reverse proxy may still forward to the gateway "
        "inside the installation. Remove every forward to port 4000 under any of these names: "
        "%(names)s. Then confirm it under Active model gateway."
    ) % {"names": FORWARDS_NAMES}


def gateway_selection(config_dir: str, workspace_dir: str) -> dict[str, object] | None:
    """The choice of the active model gateway as the tab shows it, or None for a core without
    one (no agentgateway module)."""
    if not core_lists_module(workspace_dir, gateway.AGENTGATEWAY):
        return None
    on = active(config_dir)
    return {
        "current": gateway.active_gateway(config_dir),
        # Asked with the choice of agentgateway.
        "confirm_forwards": forwards_confirmation_needed(config_dir, workspace_dir),
        "options": [
            {
                "id": name,
                "title": gateway.title(name),
                # LiteLLM can be chosen only while its module is on.
                "available": name != gateway.LITELLM or gateway.LITELLM in on,
            }
            for name in (gateway.AGENTGATEWAY, gateway.LITELLM)
        ],
    }


def validate_gateway(name: str, config_dir: str, workspace_dir: str) -> None:
    """Raises ModuleError for a gateway that can't be made the active one. The core checks
    again and knows more (an installed add-on that still needs LiteLLM, for one)."""
    if not core_lists_module(workspace_dir, gateway.AGENTGATEWAY):
        raise ModuleError(gettext("This papAIa core has no choice of model gateway."))
    if name not in gateway.TITLES:
        raise ModuleError(gettext("Choose the model gateway."))
    if name == gateway.active_gateway(config_dir):
        raise ModuleError(
            gettext("%(title)s is the active model gateway already.")
            % {"title": gateway.title(name)}
        )
    if name == gateway.LITELLM and gateway.LITELLM not in active(config_dir):
        raise ModuleError(
            gettext("Switch %(title)s on first.") % {"title": gateway.title(name)}
        )


def operator_file_labels() -> dict[str, dict[str, str]]:
    """The knowledge map's operator files by their path in the configuration directory, with
    the label and description the AI map page gives them, in the language of the request."""
    return {
        f"{km.OPERATOR_DIR}/{f.filename}": {
            "label": gettext(f.label),
            "description": gettext(f.description),
        }
        for f in km.OPERATOR_FILES
    }


def validate_operator_files(
    name: str, wanted: bool, confirm: str | None, workspace_dir: str, *, config_dir: str
) -> bool:
    """Whether a switch-off request also deletes the module's operator files, or raises
    ModuleError.

    Like any deletion it needs the module's name typed back, a core that can do it and a single
    host; only a module with operator files has the choice."""
    if not wanted:
        return False
    module = SWITCHABLE.get(name)
    if module is None or not module.operator_files:
        raise ModuleError(gettext("This module keeps no files of its own to delete."))
    if nodes.is_distributed(config_dir):
        raise ModuleError(gettext(DISTRIBUTED_KEEP_ONLY))
    if not core_manages_modules(workspace_dir):
        raise ModuleError(
            gettext("This papAIa core can't delete a module's data (it needs 1.6.0).")
        )
    if (confirm or "").strip() != name:
        raise ModuleError(gettext(
            "Type the module name (%(name)s) to confirm the deletion."
        ) % {"name": name})
    return True


# The note of the read-only LocalAI row, and the refusal of a switch, while it runs natively.
NATIVE_NOTE = N_(
    "LocalAI runs natively on the Mac, outside Docker, and is switched and started there: run "
    "`papaia-ctl setup` on the Mac (`--localai-runtime=container` moves it back into its "
    "container)."
)


def _native_row(module: ModuleDef, *, enabled: bool, services: int) -> dict[str, object]:
    """The LocalAI row while it runs natively: shown, never switched from here. `services`
    counts the containers, which is the model download job alone."""
    return {
        "name": module.name,
        "profile": module.profile,
        "title": gettext(module.title),
        "description": gettext(module.description),
        "enabled": enabled,
        "switchable": False,
        "supported": True,
        "problem": "",
        "link": "",
        "link_label": "",
        "note": gettext(NATIVE_NOTE),
        "services": services,
        "modules": 1 if services else 0,
        "node": "",
        "variant": None,
        "runtime": localai_runtime.NATIVE,
        "configured": None,
        "mail_defaults": None,
        "can_delete": False,
        "keep_only": "",
        "operator_files": None,
    }


def refuse_native(name: str, runtime: str) -> None:
    """Raises ModuleError for a switch of LocalAI while it runs natively."""
    if name == "localai" and runtime == localai_runtime.NATIVE:
        raise ModuleError(gettext(NATIVE_NOTE))


def validate_enable(
    name: str, variant: str | None, *, runtime: str = localai_runtime.CONTAINER
) -> str | None:
    """The variant to store for an enable request, or raises ModuleError.

    Only the modules in `MODULE_VARIANTS` have one; it is required then and must be one of
    the variants this page offers. `runtime` is the stored LocalAI runtime (`stored_runtime`):
    a native LocalAI is not switched from here."""
    module = SWITCHABLE.get(name)
    if module is None:
        raise ModuleError(gettext("This module can't be switched from here."))
    refuse_native(name, runtime)
    variants = MODULE_VARIANTS.get(name)
    if variants is None:
        if variant is not None:
            raise ModuleError(gettext("This module takes no accelerator variant."))
        return None
    if variant is None:
        raise ModuleError(
            gettext(
                "Choose the accelerator variant for %(title)s."
            ) % {"title": gettext(module.title)}
        )
    if name == "localai" and variant in HOST_ONLY_VARIANTS:
        raise ModuleError(
            gettext(
                "The %(variant)s variant is set on the host: run `papaia-ctl setup "
                "--localai-variant=%(variant)s`."
            ) % {"variant": variant}
        )
    if variant not in variants:
        raise ModuleError(gettext("Unknown accelerator variant."))
    return variant


def validate_public_url(name: str, value: str | None) -> str | None:
    """The answer to the public-URL question of `name`, or None when none was given.

    Raises ModuleError for a module `setup` asks no URL for, or a URL it should not be given."""
    if value is None or not value.strip():
        return None
    if name not in MODULE_URL_FLAGS:
        raise ModuleError(gettext("This module takes no public URL."))
    try:
        return ctl.public_url(value)
    except ValueError as exc:
        raise ModuleError(gettext("The public URL is not valid: %(exc)s.") % {"exc": exc}) from exc


def check_enable(
    name: str, config_dir: str, workspace_dir: str, *, mail_given: bool = False
) -> None:
    """Raises ModuleError when the core would refuse to switch `name` on, or the module has
    nothing to start yet. The core checks again; this is the sentence before a job is queued.

    `mail_given` says the request carries the mail server (the dialog asks for it when none is
    stored), so the relay is not refused for lacking one."""
    module = installed(SWITCHABLE[name], workspace_dir)
    if module.needs_core_modules and not core_manages_modules(workspace_dir):
        raise ModuleError(gettext(
            "This papAIa core is too old to switch it from here (it needs 1.6.0)."
        ))
    if not _core_switches(module, workspace_dir):
        raise ModuleError(_no_switch(module))
    services, _ = service_count(workspace_dir, module.profile)
    if services == 0:
        raise ModuleError(gettext(
            "This papAIa core has no %(title)s (the %(profile)s profile)."
        ) % {"title": gettext(module.title), "profile": module.profile})
    if module.needs_profile and module.needs_profile not in active(config_dir):
        other = next(m for m in MODULES if m.profile == module.needs_profile)
        raise ModuleError(gettext(
            "%(title)s needs %(other)s: switch that on first."
        ) % {"title": gettext(module.title), "other": gettext(other.title)})
    if name == "rag":
        clash = conflicting_addons(config_dir)
        if clash:
            raise ModuleError(
                gettext(
                    "The RAG system can't run next to the add-on %(value)s: both start the same "
                    "services and publish the same ports. Stop and remove the add-on first "
                    "(Add-ons page); its volumes are kept."
                ) % {"value": ', '.join(clash)}
            )
    if name == "mail" and not mail_given and not mail_configured(config_dir):
        raise ModuleError(
            gettext(
                "No mail server is set up yet. Enter it when switching the relay on, or on the "
                "Mail page (settings there are saved with the relay off)."
            )
        )


# Why the switch-off dialog offers no deletion on a distributed installation.
DISTRIBUTED_KEEP_ONLY = N_(
    "On a distributed installation the data and the settings stay: deleting them is not "
    "supported across nodes yet."
)


def validate_scope(
    name: str, scope: str, confirm: str | None, workspace_dir: str, *, config_dir: str
) -> str:
    """The deletion scope of a switch-off request, or raises ModuleError.

    Anything that deletes needs the module's name typed back, a core that can do it, and a
    single host. A native LocalAI is not switched off from here at all, nor a module the core
    has no switch for (the chat before 1.11.0)."""
    refuse_native(name, stored_runtime(config_dir))
    module = SWITCHABLE.get(name)
    if module is not None and not _core_switches(module, workspace_dir):
        raise ModuleError(_no_switch(module))
    refuse_active_gateway(name, config_dir)
    if scope not in SCOPES:
        raise ModuleError(gettext("Choose what to do with the data and the settings."))
    if name == "rag-docling":
        refuse_docling_in_use(config_dir)
    if scope == SCOPE_KEEP:
        return scope
    if name in WITHOUT_PURGE:
        raise ModuleError(gettext("This module keeps no data or settings to delete."))
    if nodes.is_distributed(config_dir):
        raise ModuleError(gettext(DISTRIBUTED_KEEP_ONLY))
    if not core_manages_modules(workspace_dir):
        raise ModuleError(
            gettext("This papAIa core can't delete a module's data (it needs 1.6.0).")
        )
    if (confirm or "").strip() != name:
        raise ModuleError(gettext(
            "Type the module name (%(name)s) to confirm the deletion."
        ) % {"name": name})
    return scope


def refuse_docling_in_use(config_dir: str) -> None:
    """Raises ModuleError while jobs read with Docling: the ingester refuses such a job without
    the service, whatever the job says about falling back to Tika. A catalog that can't be read
    names no job and holds nothing back."""
    jobs = jobs_reading_with(JobsFileRepository(config_dir).snapshot().document, "docling")
    if jobs:
        raise ModuleError(gettext(
            "These jobs read their files with Docling and could not run without it: %(jobs)s. "
            "Change them to Tika first."
        ) % {"jobs": ", ".join(jobs)})


async def module_info(name: str, *, workspace_dir: str, config_dir: str) -> dict[str, Any]:
    """What switching `name` off could delete, as the core reports it.

    A core without the command (or one that fails) gives an `available: False` document: the
    dialog then offers the plain switch-off, and nothing is deleted."""
    if name not in SWITCHABLE:
        raise ModuleError(gettext("This module can't be switched from here."))
    if name in WITHOUT_PURGE:
        return {"available": False, "reason": gettext(
            "This module keeps no data or settings to delete."
        )}
    if not core_manages_modules(workspace_dir):
        return {"available": False, "reason": gettext(
            "This papAIa core can't delete a module's data."
        )}
    try:
        code, out, err = await run_module_info(
            name, workspace_dir=workspace_dir, config_dir=config_dir
        )
    except (CtlError, OSError) as exc:
        return {"available": False, "reason": gettext(
            "The core did not answer: %(exc)s"
        ) % {"exc": exc}}
    if code != 0:
        line = next((ln.strip() for ln in (err or out).splitlines() if ln.strip()), "")
        return {"available": False, "reason": line.removeprefix("ERROR:").strip()[:300]}
    try:
        document = json.loads(out)
    except ValueError:
        return {"available": False, "reason": gettext("The core's answer could not be read.")}
    if not isinstance(document, dict):
        return {"available": False, "reason": gettext("The core's answer could not be read.")}
    return {"available": True, **document}
