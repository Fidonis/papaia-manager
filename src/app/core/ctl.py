"""Whitelisted subprocess wrapper for papaia-ctl.

Four kinds of entry point, separate allowlists: `run_addon_verb` for
`papaia-ctl addon <verb> <name>`, `run_core_verb` for the stack-level verbs that
take no target, `run_py_cli` for the core's own read-only Python
sub-commands, and the writers of the core's Python entry point: `run_smtp_setup` /
`run_module_setup` (the core's `setup`, restricted to the mail relay's or one optional
module's options) and `run_module_purge` (delete one switched-off module's data or settings).
`count_chat_history` and `clear_chat_history` run the core's `librechat clear-history` for one
e-mail address, the first always as a dry run. `run_model_config` runs the core's
`model-config-*` commands for the operator's models (`app.core.model_config`).
Keeping the sets apart is what makes it
impossible for an addon name to be dispatched as a stack operation, or the
other way round.
"""
from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
from collections.abc import AsyncGenerator, Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from app.core.actions import ACTION_NAME_RE
from app.core.inventory import LINK_PROFILE, SELF_PROFILE
from app.core.services import invalidate_snapshot
from app.i18n import gettext as _

logger = logging.getLogger(__name__)

# Only these verbs may be dispatched via papaia-ctl addon <verb>.
#
# `upgrade` and `rollback` repoint the registration at another directory and recreate the add-on's
# containers, nothing else: they take a restore point of the add-on first (`backup --only=`) and
# restore only with `restore-scoped`, which cannot replace the configuration directory, so
# neither can reach the core stack.
ALLOWED_VERBS: frozenset[str] = frozenset(
    {"install", "start", "stop", "remove", "uninstall", "check", "upgrade", "rollback"}
)

# Stack-level verbs that may run as a child of this process.
#
# `start` and `stop` are here only because the services page always scopes them
# with `--profiles=`, and never to the manager's own profile. An unscoped `stop`
# would take down the container running the request -- which is why the
# stack-wide actions go through a detached container instead; see
# app.core.runner. Nothing in this module enforces the scoping: `profiles_flag`
# is what the callers build their flag with, and it refuses `manager`.
#
# `restore` remains deliberately absent. It tears the core stack down via
# `docker compose down` unconditionally, so there is no scoping that would make
# it safe to run here.
#
# `restore-scoped` is a different verb, not the same one with flags. It requires
# `--only` and refuses `--restart-clean` in papaia-ctl itself, before it
# delegates, so it cannot replace $PAPAIA_CONFIG_DIR however it is called. That
# makes the property structural: allowing `restore` and passing the right flags
# would be safe only for as long as every call site keeps passing them.
#
# `backup-delete` is safe for the same reason `backup` is: it runs no
# `docker compose` command at all -- it only removes a snapshot directory and
# rewrites `backup.yaml` under $PAPAIA_BACKUP_DIR -- and papaia-ctl requires an
# explicit `--restore-point=ID` for every point it deletes (each a guarded
# timestamp id), so no call from here can widen it into a mass delete.
#
# `keycloak-role-sync` is the standalone form of the last step `start` runs. It
# applies what the realm template and the active profiles say (roles, composites,
# and the relay's mail server) to the running Keycloak, runs no `docker compose`
# command and is idempotent. The mail page needs it after switching the relay
# off, where there is no `start` to ride on.
ALLOWED_CORE_VERBS: frozenset[str] = frozenset(
    {"backup", "backup-delete", "start", "stop", "restore-scoped", "keycloak-role-sync"}
)

# `upgrade` is deliberately absent from the set above, for a stronger version of
# the reason `restore` is: it runs `stop --clean-up --addons`, which removes the
# container this process is running in, and it does so unconditionally. It goes
# through a detached runner instead; see app.core.runner.

# The core's Python entry point, `python3 -m lib.cli <command>`. Every command
# here is read-only -- they resolve a version, list pending migrations, evaluate
# the addon compatibility gate, and run the host diagnostics. None of them
# writes anything.
#
# `doctor` is allowed for its `disk_space` and `certs` checks only; the caller
# (`app.core.host_health`) skips the rest, because the others fork `docker`,
# resolve names and probe ports, which is not something to repeat on a poll.
#
# `upgrade-record` is the one that would belong here by shape and does not: it
# appends to the migration ledger, and only the upgrade's own second phase may
# do that. A ledger entry written by the manager would make a migration that
# never ran look applied.
# `render-preview` merges a draft overlay onto the rendered layers in memory and prints
# the result as JSON. It reads the draft from a file the caller names and writes
# nothing, so the overlay editor can show the effective configuration before anything
# is saved.
#
# `module-info` lists, as JSON, what switching one optional module off could delete: the
# named volumes it owns (and whether they exist) and what its settings consist of. The
# Modules tab asks it for the dialog that offers to delete them. It writes nothing.
#
# `node-list` and `node-keyscan` read the nodes of a distributed installation:
# what `deployment.yaml` says, what each node answers, and the host keys it offers. They
# change nothing on a node or here.
ALLOWED_PY_COMMANDS: frozenset[str] = frozenset(
    {
        "upgrade-resolve",
        "upgrade-plan",
        "addon-check",
        "doctor",
        "render-preview",
        "module-info",
        "node-list",
        "node-keyscan",
        "settings-show",
    }
)

# What a remote node may be asked through `node-exec`, from the verbs its forced command
# accepts. Reading only: everything else a node does goes through the core's own commands.
NODE_READ_VERBS: frozenset[str] = frozenset({"ping", "version", "status", "doctor", "links"})

# The stack verbs that have a node verb of their own. The rest of ALLOWED_CORE_VERBS is the
# controller's business: the backups live there, and so does the core's checkout.
NODE_CORE_VERBS: dict[str, str] = {"start": "compose-up", "stop": "compose-stop"}

# The commands that write, kept apart from the read-only set so that adding to either is a
# decision of its own. `setup` is the core's non-interactive configuration engine; it is
# reachable only through `run_smtp_setup` and `run_module_setup`, which build their
# arguments from a typed spec (`SmtpSetup`, `ModuleSetup`) and pass nothing but the options
# of the mail relay or of one optional module -- never `--force`, `--env`, a host name or any
# other part of the stack's configuration. The core is what validates and stores the values,
# so the rules (what is sticky, when the password revision rises, how `COMPOSE_PROFILES`
# changes) stay in one place.
#
# `module-purge` deletes the named volumes of one optional module and/or puts its settings
# back to what the release ships. It is reachable only through `run_module_purge`, takes
# nothing but a module name from `PURGE_MODULES` and the two switches, and the core refuses
# it while the module is still switched on and never touches another module's data.
#
# The installation settings of the core (contact point, brand, four-eyes rule; `papaia-ctl
# settings`) and the delegation lifetime (`papaia-ctl delegations lifetime`) are reachable only
# through `run_installation_set`, `run_installation_unset` and `run_delegation_lifetime`. They
# take a key of `INSTALLATION_KEYS` and nothing but its value, or two whole numbers of days. The
# core checks every value again, applies the security profile, renders the platform catalog and
# writes its own `papaia.audit/1` row. `catalog-render` writes the catalog from what the core
# already stores and takes no argument.
#
# `rag-egress` renders papaia-egress's configuration again, so the RAG ingester's allow list
# follows the job catalog this manager writes (core ADR 0048 decisions 20 and 23). It takes no
# argument, derives everything from what the core already stores (the catalog, the operator's
# internal targets, the add-ons' declarations), restarts nothing and refuses, writing nothing,
# when the result would be unusable. It cannot open an address range: that stays the
# operator's file. Reachable only through `run_rag_egress`.
ALLOWED_PY_WRITE_COMMANDS: frozenset[str] = frozenset(
    {
        "setup",
        "module-purge",
        "settings-set",
        "settings-unset",
        "delegation-lifetime",
        "catalog-render",
        "rag-egress",
    }
)

# The keys of `papaia-ctl settings set` and `unset`, as the core names them.
INSTALLATION_KEYS: frozenset[str] = frozenset(
    {
        "branding.name",
        "branding.suffix",
        "branding.logo",
        "contact.name",
        "contact.mail",
        "contact.phone",
        "approvals.four_eyes",
        "chat.default_tools",
        "chat.default_mcp_servers",
        "memory.company",
        "memory.teams",
        "memory.personal",
        "memory.learning",
        "memory.gather_company",
        "memory.gather_teams",
        "memory.gather_min_company",
        "memory.gather_min_team",
        "memory.gather_consent",
        "models.currency",
    }
)
INSTALLATION_UNSET_KEYS: frozenset[str] = frozenset(
    {"branding.name", "branding.suffix", "branding.logo", "contact", "contact.mail",
     "contact.phone", "chat.default_tools", "chat.default_mcp_servers", "models.currency"}
)
# The bounds of a delegation lifetime in days, in every profile; the profile narrows them.
LIFETIME_DAYS = (1, 365)

# `keycloak-console` opens or closes the window in which the edge serves Keycloak's admin
# console, or shows it (core ADR 0038). It is in no allowlist: `--action=open` makes the
# proxy forward /admin until the window ends, so it is reachable only through
# `run_idp_console`, which takes the action, a whole number of minutes, a reason and the
# signed-in account and nothing else. The core checks the installation's maximum, the
# security profile and the person again, corrects the proxy host and writes its own
# `papaia.audit/1` row.
IDP_CONSOLE_COMMAND = "keycloak-console"
IDP_CONSOLE_ACTIONS: frozenset[str] = frozenset({"open", "close", "status"})
# The core's upper bound; the installation's maximum is checked by the core.
IDP_CONSOLE_MAX_MINUTES = 120
IDP_CONSOLE_REASON_MAX = 200
_IDP_PERSON_RE = re.compile(r"^[A-Za-z0-9._@:+-]{1,128}$")

# The commands that change the set of nodes: reachable only through `run_node_command`,
# from the routes that demand a fresh sign-in. `node-register` and `node-unregister` edit the
# topology and the node's keys, `node-pin` trusts a host key the administrator confirmed,
# `node-join-bundle` writes the archive a new node is set up from, `node-push` hands a node
# its bundle.
ALLOWED_NODE_COMMANDS: frozenset[str] = frozenset(
    {"node-register", "node-unregister", "node-pin", "node-join-bundle", "node-push"}
)

# The optional modules the Modules tab may switch, and the `setup` option for each. A
# module is named by the profile the core adds to `COMPOSE_PROFILES`. The mail relay is
# switched with `SmtpSetup`: its option also carries the server settings. My area is a
# mandatory component of the core (1.11.0): it has no switch, and `setup` refuses one.
MODULE_SETUP_FLAGS: dict[str, str] = {
    "librechat": "--enable-librechat",
    "localai": "--enable-local-ai",
    "web-search": "--enable-web-search",
    "rag": "--enable-rag",
    "memory": "--enable-memory",
    "voice": "--enable-voice",
    "knowledge-map": "--enable-knowledge-map",
    "connect": "--enable-connect",
    "litellm": "--enable-litellm",
}

# The module whose `setup` asks for a public URL when it is switched on, and the option that
# takes the answer.
MODULE_URL_FLAGS: dict[str, str] = {
    "localai": "--localai-host",
    "rag": "--qdrant-host",
    "litellm": "--litellm-host",
}

MAX_URL_LENGTH = 253

# The values of `setup --model-gateway`.
MODEL_GATEWAYS: tuple[str, ...] = ("agentgateway", "litellm")

# `setup`'s option for the operator's word that no forward of an own reverse proxy to the
# gateway inside the installation is left. A core that does not know it refuses the whole
# command, so it is only passed where `app.core.config.modules` found that the core asks.
GATEWAY_FORWARDS_FLAG = "--gateway-forwards-removed"

# The modules `module-info` and `module-purge` know, by the core's names, without the
# mandatory components (My area), whose data and settings the core never deletes.
PURGE_MODULES: frozenset[str] = frozenset(
    {
        "librechat",
        "localai",
        "web-search",
        "rag",
        "mail",
        "voice",
        "knowledge-map",
        "memory",
        "connect",
        "litellm",
    }
)

# The modules whose operator files (what the administrator wrote by hand for them) the core
# deletes on their own request, `module-purge --operator-files`.
OPERATOR_FILE_MODULES: frozenset[str] = frozenset({"knowledge-map"})

# LocalAI image variants the manager offers. `vulkan` is left out on purpose: the core
# decides its device list by looking at /dev while it renders, and from inside this
# container that says nothing about the host.
LOCALAI_VARIANTS: tuple[str, ...] = (
    "cpu",
    "nvidia-cuda-12",
    "nvidia-cuda-13",
    "intel",
    "hipblas",
)

# Voice TTS image variants, the core's own catalogue (`--voice-variant`). `auto` is left
# out for the same reason as `vulkan` above: the probe looks at the host, which this
# container cannot see.
VOICE_VARIANTS: tuple[str, ...] = ("cpu", "nvidia", "hipblas")

# The modules whose `setup` takes an accelerator image variant, and the option for it.
MODULE_VARIANT_FLAGS: dict[str, str] = {
    "localai": "--localai-variant",
    "voice": "--voice-variant",
}
MODULE_VARIANTS: dict[str, tuple[str, ...]] = {
    "localai": LOCALAI_VARIANTS,
    "voice": VOICE_VARIANTS,
}

SMTP_SECURITY_MODES: tuple[str, ...] = ("starttls", "tls", "none")

# The environment variable the core reads the upstream password from. A password
# in an argument would show in `ps` and in the process table of the container.
SMTP_PASSWORD_ENV = "PAPAIA_SMTP_PASSWORD"

# Longer than the read-only commands: setup renders the configuration and writes the
# env tree, but it starts nothing.
SETUP_TIMEOUT_SECONDS = 120.0

# Exit status `run_py_cli` reports for a child it had to kill, the one the
# shell's `timeout` uses.
TIMEOUT_EXIT_CODE = 124

# The longest line `_stream_subprocess` hands on whole. A longer one is cut here and
# ends in the marker, because every yielded line goes verbatim into the job log; what
# the pipe still delivers up to the next newline is dropped.
MAX_LINE_BYTES = 1024 * 1024
TRUNCATION_MARKER = "... [truncated]"

# `librechat clear-history` (papAIa core 1.9.0) removes one LibreChat user's conversations,
# messages, files and shared links. It is neither a core verb nor a read-only command: the
# dry run goes through `count_chat_history`, which always passes `--dry-run`, and the deletion
# through `clear_chat_history`, which the Users page queues only after the dry run was
# confirmed. Each takes an e-mail address and nothing else.
#
# The dry run counts documents in LibreChat's database; it answers within seconds even for a
# long history, so a minute is ample and still ends a request that hangs on a paused container.
HISTORY_COUNT_TIMEOUT_SECONDS = 60.0
# `work clear-history` (papAIa core 1.16.0) is the same pair for a person's conversations in the
# workplace. Its dry run first asks Keycloak for the account of the address, on some
# installations from a one-off container that waits up to a minute for Keycloak, so it is
# given longer.
WORK_HISTORY_COUNT_TIMEOUT_SECONDS = 180.0
MAX_HISTORY_EMAIL_LENGTH = 254

ADDON_NAME_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
_ADDON_NAME_RE = re.compile(ADDON_NAME_PATTERN)

# The review of the realm roles an add-on leaves behind asks Keycloak and reads the
# configuration; it answers within seconds.
ROLE_REVIEW_TIMEOUT_SECONDS = 60.0

# Restore selectors, mirroring the grammar in the core's tools/lib/backup.py.
# The prefix is mandatory there because `librechat` is at once a module, a
# service, a profile and the prefix of six volume names.
_MODULE_SELECTOR_RE = re.compile(r"^(module|addon|node):[a-z0-9][a-z0-9-]{0,31}$")
_VOLUME_SELECTOR_RE = re.compile(r"^volume:[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

MAX_SELECTORS = 32

# Compose profile names, same shape as an add-on name. The pattern is the cheap
# half of the check -- `profiles_flag` also requires membership in the set read
# out of the shipped Compose fragments.
_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")


class CtlError(Exception):
    """Raised when papaia-ctl exits with a non-zero status."""

    def __init__(self, message: str, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# The variable the core reads a new provider key from. A key in an argument would show in `ps`.
MODEL_KEY_ENV = "PAPAIA_MODEL_PROVIDER_KEY"

# Compose takes the process environment over `--env-file`. A manager container created before
# a change of the model gateway must not hand its old values on to what it runs. A provider key
# the manager's own environment happens to carry is not the one an administrator typed.
_NOT_HANDED_ON = ("PAPAIA_MODEL_GATEWAY", "PAPAIA_MODEL_GATEWAY_URL", MODEL_KEY_ENV)

# The core's commands for the operator's models (`model-config-*`, lib/model_config.py), for the
# page "Models". `show` and `check` write nothing; the others write models.yaml, the default
# models, the declared servers and a provider key. Reachable only through `run_model_config`,
# which takes one of these actions and nothing but a request file the manager wrote, the id of a
# change, the person and, for `check` and `apply`, the new key in the environment. The core
# checks everything again and writes its own `papaia.audit/1` rows.
MODEL_CONFIG_ACTIONS: dict[str, str | None] = {
    "show": None,
    "check": None,
    "apply": "--requested-by",
    "approve": "--approved-by",
    "reject": "--rejected-by",
    "revert": "--requested-by",
}
# A person as the core takes one (a subject of papaia.audit/1).
MODEL_PERSON_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@|+-]{0,127}")
_CHANGE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


def _child_env() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key not in _NOT_HANDED_ON}


async def run_addon_action(
    *,
    name: str,
    action: str,
    workspace_dir: str,
    config_dir: str,
) -> AsyncGenerator[str, None]:
    """Yield output lines from ``papaia-ctl addon run <name> <action>``.

    Deliberately not a verb of ALLOWED_VERBS: `run` takes exactly one action name, which
    papaia-ctl looks up in the add-on's manifest, and no other argument -- so nothing a
    caller passes can turn into a command. CtlError carries the action's exit code.
    """
    if not _ADDON_NAME_RE.match(name):
        raise ValueError(
            _("addon name %(name)r does not match ^[a-z0-9][a-z0-9-]{0,31}$") % {"name": name}
        )
    if not ACTION_NAME_RE.match(action):
        raise ValueError(_("action name %(action)r is not valid") % {"action": action})

    cmd: list[str] = [
        "bash",
        str(papaia_ctl_path(workspace_dir)),
        "addon",
        "run",
        name,
        action,
        f"--config-dir={config_dir}",
    ]
    env = _child_env()
    env["PAPAIA_CONFIG_DIR"] = config_dir
    return _stream_subprocess(cmd, env)


def history_email(email: str) -> str:
    """The e-mail address `librechat clear-history` is given, or ValueError.

    The core checks it again; this keeps anything that would read as an option (a leading
    `-`) or as a second argument (whitespace) from ever reaching the command line."""
    value = email.strip()
    if (
        not value
        or len(value) > MAX_HISTORY_EMAIL_LENGTH
        or "@" not in value
        or value.startswith("-")
        or any(c.isspace() or not c.isprintable() for c in value)
    ):
        raise ValueError(_("%(email)r is not an e-mail address") % {"email": email})
    return value


async def count_chat_history(
    *,
    email: str,
    workspace_dir: str,
    config_dir: str,
    limit: float = HISTORY_COUNT_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """What `librechat clear-history --dry-run` would remove for one LibreChat user.

    The core's Python entry point with `--dry-run` always set, so this cannot delete anything,
    and kept out of ALLOWED_PY_COMMANDS: the same command without the flag is the deletion.
    Returns the exit code, stdout (the counts) and stderr (an `ERROR:` line); a child that
    outlives `limit` is killed (CtlError, exit code `TIMEOUT_EXIT_CODE`)."""
    return await _count_history(
        "librechat-clear-history", email, workspace_dir, config_dir, limit
    )


async def count_work_history(
    *,
    email: str,
    workspace_dir: str,
    config_dir: str,
    limit: float = WORK_HISTORY_COUNT_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """What `work clear-history --dry-run` would remove for one account; as
    `count_chat_history`, always with `--dry-run` and in no allowlist."""
    return await _count_history("work-clear-history", email, workspace_dir, config_dir, limit)


async def _count_history(
    command: str, email: str, workspace_dir: str, config_dir: str, limit: float
) -> tuple[int, str, str]:
    address = history_email(email)
    return await _run_py(
        command=command,
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=[f"--email={address}", "--dry-run"],
        limit=limit,
    )


async def clear_chat_history(
    *,
    email: str,
    workspace_dir: str,
    config_dir: str,
) -> AsyncGenerator[str, None]:
    """Yield output lines from ``papaia-ctl librechat clear-history <email> -y``.

    The deletion itself, without the core's own prompt: the caller has had the dry run
    confirmed. CtlError carries papaia-ctl's exit code (1 also when some files could not be
    removed from storage; the counts are printed all the same)."""
    return _clear_history("librechat", email, workspace_dir, config_dir)


async def clear_work_history(
    *,
    email: str,
    workspace_dir: str,
    config_dir: str,
) -> AsyncGenerator[str, None]:
    """Yield output lines from ``papaia-ctl work clear-history <email> -y``, the deletion in the
    workplace; as `clear_chat_history`, only after its dry run was confirmed."""
    return _clear_history("work", email, workspace_dir, config_dir)


def _clear_history(
    verb: str, email: str, workspace_dir: str, config_dir: str
) -> AsyncGenerator[str, None]:
    address = history_email(email)
    cmd: list[str] = [
        "bash",
        str(papaia_ctl_path(workspace_dir)),
        verb,
        "clear-history",
        address,
        "-y",
        f"--config-dir={config_dir}",
    ]
    env = _child_env()
    env["PAPAIA_CONFIG_DIR"] = config_dir
    return _stream_subprocess(cmd, env)


async def review_addon_roles(
    *,
    name: str,
    workspace_dir: str,
    config_dir: str,
    plan_file: str,
    new_path: str | None = None,
    limit: float = ROLE_REVIEW_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Ask the core which realm roles `addon uninstall --delete-roles` would delete, or with
    `new_path` which ones the version in that directory drops, so an upgrade or a rollback to it
    would delete them; the names are written to `plan_file` (core ADR 0049).

    The review steps papaia-ctl runs itself, never with `--delete-roles`, so nothing in the realm
    changes.
    Kept out of ALLOWED_PY_COMMANDS: the callers give no flags of their own, and the step that
    can delete (`addon-roles-step`) is not reachable. A child that outlives `limit` is killed
    (CtlError, exit code `TIMEOUT_EXIT_CODE`)."""
    if not _ADDON_NAME_RE.fullmatch(name):
        raise ValueError(
            _("addon name %(name)r does not match ^[a-z0-9][a-z0-9-]{0,31}$") % {"name": name}
        )
    command = "addon-roles-review"
    flags = [f"--name={name}", f"--plan-file={plan_file}"]
    if new_path is not None:
        command = "addon-dropped-roles-review"
        flags.append(f"--path={new_path}")
    return await _run_py(
        command=command,
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=flags,
        limit=limit,
    )


async def run_addon_verb(
    *,
    verb: str,
    name: str,
    workspace_dir: str,
    config_dir: str,
    extra_flags: list[str] | None = None,
    env_override: dict[str, str] | None = None,
) -> AsyncGenerator[str, None]:
    """Yield output lines from ``papaia-ctl addon <verb> <name>``.

    stdin is /dev/null so interactive CHANGE_ME prompts are skipped by design.
    Validation runs before the first line is yielded; CtlError is raised after
    the subprocess exits non-zero.
    """
    if verb not in ALLOWED_VERBS:
        raise ValueError(
            _(
                "verb %(verb)r is not in the allowed set %(value)s"
            ) % {"verb": verb, "value": sorted(ALLOWED_VERBS)}
        )
    if not _ADDON_NAME_RE.match(name):
        raise ValueError(
            _("addon name %(name)r does not match ^[a-z0-9][a-z0-9-]{0,31}$") % {"name": name}
        )

    cmd: list[str] = [
        "bash",
        str(papaia_ctl_path(workspace_dir)),
        "addon",
        verb,
        name,
        f"--config-dir={config_dir}",
        *(extra_flags or []),
    ]

    env = _child_env()
    env["PAPAIA_CONFIG_DIR"] = config_dir
    if env_override:
        env.update(env_override)

    return _stream_subprocess(cmd, env)


def is_addon_name(name: str) -> bool:
    """Whether `name` has the form papaia-ctl takes for an add-on."""
    return _ADDON_NAME_RE.fullmatch(name) is not None


def papaia_ctl_path(workspace_dir: str) -> Path:
    """Absolute path of the papaia-ctl entrypoint in the mounted workspace."""
    return Path(workspace_dir) / "papaia" / "tools" / "papaia-ctl"


def profiles_flag(names: Iterable[str], *, allowed: Collection[str]) -> str:
    """Build `--profiles=a,b` after checking every name against `allowed`.

    `allowed` is the mapping `inventory.core_groups` reads out of the shipped
    Compose fragments, so a caller cannot name a profile this deployment does
    not have -- and, since that function filters by the active profile set, not
    one whose env file setup never rendered either. `docker compose config`
    fails outright on the latter.

    `manager` is refused regardless of what `allowed` contains. It is the
    profile serving the request, and an operation that removes its own container
    can never report whether it worked.
    """
    ordered = sorted(set(names))
    if not ordered:
        raise ValueError(_("no service group given"))
    for name in ordered:
        if not _PROFILE_RE.match(name):
            raise ValueError(
                _("profile %(name)r does not match ^[a-z0-9][a-z0-9-]{0,31}$") % {"name": name}
            )
        if name == SELF_PROFILE:
            raise ValueError(
                _(
                    "profile %(name)r runs this panel and cannot be controlled from it"
                ) % {"name": name}
            )
        if name == LINK_PROFILE:
            raise ValueError(
                _(
                    "profile %(name)r connects the nodes and cannot be controlled from this panel"
                ) % {"name": name}
            )
        if name not in allowed:
            raise ValueError(_(
                "profile %(name)r is not a service group of this deployment"
            ) % {"name": name})
    return f"--profiles={','.join(ordered)}"


def selection_flag(selectors: Iterable[str], *, allowed: Collection[str]) -> str:
    """Build `--only=a,b` after checking every selector against `allowed`.

    Same two-stage shape as `profiles_flag`: the pattern is the cheap half, and
    `allowed` -- derived from the snapshot's own manifest, not from a pattern --
    is what stops a well-formed selector naming something this restore point
    does not contain.

    `module:manager` is refused regardless of what `allowed` holds, for the same
    reason `profiles_flag` refuses the profile: it runs this panel.
    """
    ordered = sorted(set(selectors))
    if not ordered:
        raise ValueError(_("no selection given"))
    if len(ordered) > MAX_SELECTORS:
        raise ValueError(_(
            "at most %(MAX_SELECTORS)s selectors, got %(value)s"
        ) % {"MAX_SELECTORS": MAX_SELECTORS, "value": len(ordered)})
    for selector in ordered:
        if not (
            _MODULE_SELECTOR_RE.match(selector) or _VOLUME_SELECTOR_RE.match(selector)
        ):
            raise ValueError(
                _(
                    "selector %(selector)r is not module:NAME, addon:NAME or volume:NAME"
                ) % {"selector": selector}
            )
        if selector == f"module:{SELF_PROFILE}":
            raise ValueError(
                _(
                    "selector %(selector)r runs this panel and cannot be restored from it"
                ) % {"selector": selector}
            )
        if selector not in allowed:
            raise ValueError(_(
                "selector %(selector)r is not part of this restore point"
            ) % {"selector": selector})
    return f"--only={','.join(ordered)}"


async def run_core_verb(
    *,
    verb: str,
    workspace_dir: str,
    config_dir: str,
    extra_flags: list[str] | None = None,
    node: str | None = None,
) -> AsyncGenerator[str, None]:
    """Yield output lines from ``papaia-ctl <verb>``.

    Same contract as run_addon_verb: stdin is /dev/null, validation happens
    before the first line is yielded, CtlError is raised after a non-zero exit.

    `node` names a remote node (see `app.core.nodes`); None is this machine and the path
    every single-host installation takes. On a node the verb runs as its node verb, and
    `extra_flags` are the service names that verb takes.
    """
    if verb not in ALLOWED_CORE_VERBS:
        raise ValueError(
            _(
                "verb %(verb)r is not in the allowed set %(value)s"
            ) % {"verb": verb, "value": sorted(ALLOWED_CORE_VERBS)}
        )
    if node is not None:
        if verb not in NODE_CORE_VERBS:
            raise ValueError(
                _("verb %(verb)r has no equivalent on a node") % {"verb": verb}
            )
        return _stream_subprocess(
            _node_exec_cmd(
                node,
                [NODE_CORE_VERBS[verb], *(extra_flags or [])],
                workspace_dir=workspace_dir,
                config_dir=config_dir,
            ),
            _py_env(workspace_dir, config_dir),
        )

    cmd: list[str] = [
        "bash",
        str(papaia_ctl_path(workspace_dir)),
        verb,
        f"--config-dir={config_dir}",
        *(extra_flags or []),
    ]

    env = _child_env()
    env["PAPAIA_CONFIG_DIR"] = config_dir

    return _stream_subprocess(cmd, env)


async def run_py_cli(
    *,
    command: str,
    workspace_dir: str,
    config_dir: str,
    repo_root: str | None = None,
    extra_flags: list[str] | None = None,
    limit: float | None = None,
    node: str | None = None,
) -> tuple[int, str, str]:
    """Run one of the core's read-only Python sub-commands and collect its output.

    The same invocation shape papaia-ctl uses for itself (`py_cli` in the
    entrypoint, `_py_cli_at` in upgrade.sh): `lib.cli` is imported off the
    mounted workspace via PYTHONPATH rather than executed as a file, so its
    relative imports resolve.

    `repo_root` defaults to the checkout and is a *worktree* of the target tag
    when the caller is evaluating an upgrade candidate. That is the entire
    reason this parameter exists: the target's ADDON_API window and its
    migration directory live only in the target's tree.

    Unlike the two streaming entry points this returns the exit code instead of
    raising on it, and keeps stderr separate. Both differences are `addon-check`:
    it exits 2 to *mean* "incompatible" and still prints its JSON, so a non-zero
    status here is a result to read, not a failure to report.

    `limit` bounds the whole run, in seconds. The default is no bound, which is what the
    upgrade check wants: it fetches from a remote and has its own budget. A
    caller that polls passes one, and a child that outlives it is killed and
    reaped before `CtlError` (exit code `TIMEOUT_EXIT_CODE`) is raised, so a
    hung probe cannot pile up one process per request.

    `node` asks a node instead (see `app.core.nodes`): `command` is then one of
    NODE_READ_VERBS, which goes through the core's `node-exec` and so through that
    node's forced command. None is this machine.
    """
    if node is not None:
        if command not in NODE_READ_VERBS:
            raise ValueError(
                _(
                    "command %(command)r is not in the allowed set %(value)s"
                ) % {"command": command, "value": sorted(NODE_READ_VERBS)}
            )
        return await _run_py(
            command="node-exec",
            workspace_dir=workspace_dir,
            config_dir=config_dir,
            extra_flags=[f"--name={node}", command],
            limit=limit,
        )
    if command not in ALLOWED_PY_COMMANDS:
        raise ValueError(
            _(
                "command %(command)r is not in the allowed set %(value)s"
            ) % {"command": command, "value": sorted(ALLOWED_PY_COMMANDS)}
        )
    return await _run_py(
        command=command,
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        repo_root=repo_root,
        extra_flags=extra_flags,
        limit=limit,
    )


@dataclass(frozen=True)
class SmtpSetup:
    """What the mail page asks the core's `setup` to do, and nothing else.

    `enable=False` switches the relay off and takes no other field: the core keeps
    the settings and the password for a later opt-in. `enable=True` with no value switches
    it on with the settings the core stored; with values the caller names every one it wants
    stored, so what ends up in the configuration does not depend on what happened to be
    sticky. `enable=None` stores the values and leaves the relay as it is (on or off): the
    settings can be prepared before the relay is switched on. `password` is the one field
    that travels in the environment; `None` keeps the stored one.

    There is no sender name: the core sends every mail under the name of the installation
    and stores that name itself on every `setup` run; it refuses an `--smtp-from-name` that
    is not the same (papAIa core 1.10.0).
    """

    enable: bool | None
    host: str | None = None
    port: int | None = None
    security: str | None = None
    user: str | None = None
    no_auth: bool = False
    sender: str | None = None
    password: str | None = field(default=None, repr=False)


def _plain(label: str, value: str) -> str:
    if not value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(_("%(label)s must be a non-empty single line") % {"label": label})
    return value


def smtp_setup_flags(spec: SmtpSetup) -> list[str]:
    """The `setup` options for `spec`. Raises ValueError for a spec that is not coherent.

    Each value is glued to its option (`--smtp-host=x`), so no value can become an
    option of its own. The core validates the values themselves; what is checked here
    is the shape the manager promises: coherent combinations, no control characters,
    no password anywhere in the result.
    """
    flags = [] if spec.enable is None else [f"--enable-smtp={'true' if spec.enable else 'false'}"]
    given = (
        spec.host,
        spec.port,
        spec.security,
        spec.user,
        spec.sender,
        spec.password,
    )
    if spec.enable is False:
        if spec.no_auth or any(value is not None for value in given):
            raise ValueError(_("switching the relay off takes no other setting"))
        return flags
    if not spec.no_auth and all(value is None for value in given):
        if spec.enable is None:
            raise ValueError(_("there is nothing to store"))
        return flags  # switch on with the settings the core stored
    if spec.no_auth and (spec.user or spec.password):
        raise ValueError(_("a mail server without login takes neither a login nor a password"))
    if spec.host is None or spec.security is None or spec.port is None or spec.sender is None:
        raise ValueError(_("host, security, port and sender address are required"))
    if spec.security not in SMTP_SECURITY_MODES:
        raise ValueError(_(
            "security must be one of %(value)s"
        ) % {"value": ', '.join(SMTP_SECURITY_MODES)})
    if not 1 <= spec.port <= 65535:
        raise ValueError(_("port must be between 1 and 65535"))
    flags.append(f"--smtp-host={_plain('host', spec.host)}")
    flags.append(f"--smtp-port={spec.port}")
    flags.append(f"--smtp-security={spec.security}")
    if spec.no_auth:
        flags.append("--smtp-no-auth")
    elif spec.user:
        flags.append(f"--smtp-user={_plain('login', spec.user)}")
    flags.append(f"--smtp-from={_plain('sender address', spec.sender)}")
    return flags


async def run_smtp_setup(
    spec: SmtpSetup,
    *,
    workspace_dir: str,
    config_dir: str,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run the core's `setup` for the mail relay's options only.

    Exit 3 with `ERROR: ...` on stderr is the core refusing a value; nothing is
    written then. The password goes in the environment of the child and only there.
    """
    if "setup" not in ALLOWED_PY_WRITE_COMMANDS:  # pragma: no cover - the set is a constant
        raise ValueError(_("setup is not an allowed write command"))
    return await _run_py(
        command="setup",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=smtp_setup_flags(spec),
        limit=limit,
        env_extra={SMTP_PASSWORD_ENV: spec.password or ""},
    )


@dataclass(frozen=True)
class GatewaySetup:
    """Which model gateway `setup` stores as the active one."""

    gateway: str
    # The operator's confirmation for `GATEWAY_FORWARDS_FLAG`; with agentgateway only.
    forwards_removed: bool = False


@dataclass(frozen=True)
class ModuleSetup:
    """What the Modules tab asks the core's `setup` to do for one optional module.

    `module` is a key of `MODULE_SETUP_FLAGS`. `variant` is the accelerator image variant of
    the modules in `MODULE_VARIANTS` and only makes sense when such a module is switched on;
    it is always named then, so what is stored does not depend on what happened to be sticky.
    """

    module: str
    enable: bool
    variant: str | None = None
    # The answer to the question `setup` asks for the module's public URL; only for the
    # modules in `MODULE_URL_FLAGS`, and only when the module is switched on. `None` leaves the
    # stored value (or the one `setup` derives from the stack's host).
    public_url: str | None = None


def public_url(value: str) -> str:
    """The URL as `setup` may be given it, or ValueError saying what is wrong.

    http or https, a host, no login, query or fragment, nothing the `.env` file would read as
    something else. `setup` takes the value as it is, so the check is here."""
    text = value.strip()
    if not text or len(text) > MAX_URL_LENGTH:
        raise ValueError(_(
            "the URL must have 1-%(MAX_URL_LENGTH)s characters"
        ) % {"MAX_URL_LENGTH": MAX_URL_LENGTH})
    if any(ord(ch) < 33 or ord(ch) == 127 or ch in "#$\"'\\`" for ch in text):
        raise ValueError(
            _("the URL may not contain spaces, control characters or any of # $ \" ' \\ `")
        )
    try:
        parts = urlsplit(text)
        host = parts.hostname
        parts.port  # noqa: B018 - raises ValueError for a port that is not a number
    except ValueError as exc:
        raise ValueError(_("this is not a valid URL (expected https://host:port)")) from exc
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(_("the URL must start with http:// or https:// and name a host"))
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ValueError(_("the URL may not contain a login, a query or a fragment"))
    return text.rstrip("/") if parts.path in ("", "/") else text


def module_setup_flags(spec: ModuleSetup) -> list[str]:
    """The `setup` options for `spec`. Raises ValueError for a spec that is not coherent."""
    flag = MODULE_SETUP_FLAGS.get(spec.module)
    if flag is None:
        raise ValueError(_(
            "module %(module)r cannot be switched from here"
        ) % {"module": spec.module})
    flags = [f"{flag}={'true' if spec.enable else 'false'}"]
    if spec.public_url is not None:
        url_flag = MODULE_URL_FLAGS.get(spec.module)
        if url_flag is None:
            raise ValueError(_("%(module)s takes no public URL") % {"module": spec.module})
        if not spec.enable:
            raise ValueError(_("switching a module off takes no public URL"))
        flags.append(f"{url_flag}={public_url(spec.public_url)}")
    variants = MODULE_VARIANTS.get(spec.module)
    if variants is None:
        if spec.variant is not None:
            raise ValueError(_(
                "%(module)s takes no image variant"
            ) % {"module": spec.module})
        return flags
    if not spec.enable:
        if spec.variant is not None:
            raise ValueError(_("switching a module off takes no variant"))
        return flags
    if spec.variant not in variants:
        raise ValueError(_(
            "variant must be one of %(value)s"
        ) % {"value": ', '.join(variants)})
    flags.append(f"{MODULE_VARIANT_FLAGS[spec.module]}={spec.variant}")
    return flags


def gateway_setup_flags(spec: GatewaySetup) -> list[str]:
    """The `setup` options for `spec`. Raises ValueError for a gateway the core does not know,
    or for a confirmation that goes with no change to agentgateway."""
    if spec.gateway not in MODEL_GATEWAYS:
        raise ValueError(_(
            "model gateway must be one of %(value)s"
        ) % {"value": ', '.join(MODEL_GATEWAYS)})
    flags = [f"--model-gateway={spec.gateway}"]
    if spec.forwards_removed:
        if spec.gateway != "agentgateway":
            raise ValueError(_("the confirmation goes with a change to agentgateway only"))
        flags.append(GATEWAY_FORWARDS_FLAG)
    return flags


async def run_gateway_setup(
    spec: GatewaySetup,
    *,
    workspace_dir: str,
    config_dir: str,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run the core's `setup` for the choice of the model gateway only. Exit 3 with `ERROR: ...`
    on stderr is the core refusing it; nothing is written then."""
    if "setup" not in ALLOWED_PY_WRITE_COMMANDS:  # pragma: no cover - the set is a constant
        raise ValueError(_("setup is not an allowed write command"))
    return await _run_py(
        command="setup",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=gateway_setup_flags(spec),
        limit=limit,
    )


async def run_module_setup(
    spec: ModuleSetup,
    *,
    workspace_dir: str,
    config_dir: str,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run the core's `setup` for one optional module's options only.

    Exit 3 with `ERROR: ...` on stderr is the core refusing a value; nothing is written then.
    """
    if "setup" not in ALLOWED_PY_WRITE_COMMANDS:  # pragma: no cover - the set is a constant
        raise ValueError(_("setup is not an allowed write command"))
    return await _run_py(
        command="setup",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=module_setup_flags(spec),
        limit=limit,
    )


def _purge_module(name: str) -> str:
    if name not in PURGE_MODULES:
        raise ValueError(_(
            "module %(name)r is not one of %(value)s"
        ) % {"name": name, "value": ', '.join(sorted(PURGE_MODULES))})
    return name


async def run_module_info(
    name: str, *, workspace_dir: str, config_dir: str, limit: float | None = SETUP_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    """Ask the core what switching `name` off could delete (JSON on stdout, nothing written)."""
    return await run_py_cli(
        command="module-info",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=[f"--module={_purge_module(name)}"],
        limit=limit,
    )


async def run_module_purge(
    name: str,
    *,
    data: bool,
    config: bool,
    workspace_dir: str,
    config_dir: str,
    operator_files: bool = False,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Delete the module's data, reset its settings and/or delete its operator files. At least
    one of them; operator files only for a module in `OPERATOR_FILE_MODULES`.

    Exit 3 with `ERROR: ...` on stderr is the core refusing (the module is still on, or its
    settings were asked for without its data); nothing is deleted then."""
    if "module-purge" not in ALLOWED_PY_WRITE_COMMANDS:  # pragma: no cover - the set is a constant
        raise ValueError(_("module-purge is not an allowed write command"))
    if not (data or config or operator_files):
        raise ValueError(_("name what to delete: the data, the settings or both"))
    flags = [f"--module={_purge_module(name)}"]
    if operator_files and name not in OPERATOR_FILE_MODULES:
        raise ValueError(_("module %(name)r keeps no operator files") % {"name": name})
    if data:
        flags.append("--data")
    if config:
        flags.append("--config")
    if operator_files:
        flags.append("--operator-files")
    return await _run_py(
        command="module-purge",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=flags,
        limit=limit,
    )


async def run_installation_set(
    key: str, value: str, *, workspace_dir: str, config_dir: str,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """`papaia-ctl settings set <key> <value>`: exit 0 done or unchanged, 1 refused by the
    security profile (audited by the core), 2 invalid, 3 stored but the catalog not rendered.
    For `branding.logo` the value is the path of the image file to take."""
    if key not in INSTALLATION_KEYS:
        raise ValueError(_("unknown installation setting %(key)r") % {"key": key})
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError(_("the value of %(key)s is not a text") % {"key": key})
    return await _run_py(
        command="settings-set",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=[f"--key={key}", f"--value={value}"],
        limit=limit,
    )


async def run_installation_unset(
    key: str, *, workspace_dir: str, config_dir: str, limit: float | None = SETUP_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    """`papaia-ctl settings unset <key>`, same exit codes as `run_installation_set`."""
    if key not in INSTALLATION_UNSET_KEYS:
        raise ValueError(_("installation setting %(key)r cannot be unset") % {"key": key})
    return await _run_py(
        command="settings-unset",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=[f"--key={key}"],
        limit=limit,
    )


async def run_delegation_lifetime(
    *,
    idle_days: int | None,
    max_days: int | None,
    workspace_dir: str,
    config_dir: str,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Show the delegation lifetime as JSON (both None) or set it. Exit 0 shown, set or
    unchanged; 1 the stored setting cannot be used; 2 refused (audited by the core)."""
    if idle_days is None and max_days is None:
        flags = ["--show", "--json"]
    else:
        low, high = LIFETIME_DAYS
        flags = []
        for name, days in (("idle-days", idle_days), ("max-days", max_days)):
            if days is None:
                continue
            if isinstance(days, bool) or not isinstance(days, int) or not low <= days <= high:
                raise ValueError(_("%(name)s must be %(low)s to %(high)s days") % {
                    "name": name, "low": low, "high": high})
            flags.append(f"--{name}={days}")
    return await _run_py(
        command="delegation-lifetime",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=flags,
        limit=limit,
    )


async def run_catalog_render(
    *, workspace_dir: str, config_dir: str, limit: float | None = SETUP_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    """Render the platform catalog from what the core stores: exit 0 written or unchanged,
    3 the installation has no catalog yet."""
    return await _run_py(
        command="catalog-render", workspace_dir=workspace_dir, config_dir=config_dir, limit=limit
    )


async def run_rag_egress(
    *, workspace_dir: str, config_dir: str, limit: float | None = SETUP_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    """`rag-egress`: the RAG ingester's allow list at papaia-egress follows the job catalog.
    Exit 0 written (warnings about sources that cannot pass the proxy on stderr), 3 refused
    by the core, 2 a core that does not know the command (before the sealed RAG networks)."""
    return await _run_py(
        command="rag-egress", workspace_dir=workspace_dir, config_dir=config_dir, limit=limit
    )


def idp_console_reason(value: str) -> str:
    """The reason of a window as the core takes it: one line of at most
    IDP_CONSOLE_REASON_MAX characters, without control characters. ValueError otherwise."""
    text = " ".join(value.split())
    if not text:
        raise ValueError(_("Say why the console is opened."))
    if len(text) > IDP_CONSOLE_REASON_MAX or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError(
            _("The reason is one line of at most %(max)s characters.")
            % {"max": IDP_CONSOLE_REASON_MAX}
        )
    return text


async def run_idp_console(
    *,
    action: str,
    workspace_dir: str,
    config_dir: str,
    minutes: int | None = None,
    reason: str | None = None,
    requested_by: str | None = None,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """`keycloak-console --action=open|close|status`: open the window for `minutes` with a
    reason, close it, or print it as JSON. Exit 0 done; 2 refused by the core (with the reason
    on stderr, audited by the core); 1 the proxy could not be corrected. The caller has
    checked the role, the CSRF token and, for `open`, the fresh sign-in."""
    if action not in IDP_CONSOLE_ACTIONS:
        raise ValueError(
            _("action %(action)r is not in the allowed set %(value)s")
            % {"action": action, "value": sorted(IDP_CONSOLE_ACTIONS)}
        )
    flags = [f"--action={action}"]
    if action == "open":
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int)
            or not 1 <= minutes <= IDP_CONSOLE_MAX_MINUTES
        ):
            raise ValueError(
                _("A window lasts 1 to %(max)s minutes.") % {"max": IDP_CONSOLE_MAX_MINUTES}
            )
        flags += [f"--minutes={minutes}", f"--reason={idp_console_reason(reason or '')}"]
    elif minutes is not None or reason is not None:
        raise ValueError(_("Only opening a window takes minutes and a reason."))
    if action != "status":
        if requested_by is None or not _IDP_PERSON_RE.fullmatch(requested_by):
            raise ValueError(_("The account that asks cannot be named to the core."))
        flags.append(f"--requested-by={requested_by}")
    elif requested_by is not None:
        raise ValueError(_("Showing the window takes no account."))
    return await _run_py(
        command=IDP_CONSOLE_COMMAND,
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=flags,
        limit=limit,
    )


async def run_model_config(
    action: str,
    *,
    workspace_dir: str,
    config_dir: str,
    request_file: str | None = None,
    change_id: str | None = None,
    person: str | None = None,
    provider_key: str | None = None,
    limit: float | None = SETUP_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run one `model-config-*` command (`MODEL_CONFIG_ACTIONS`). The caller has checked the
    role. Exit 0 done, 3 refused with nothing written (JSON on stdout), 2 wrong usage or a core
    without the command, 1 unexpected."""
    if action not in MODEL_CONFIG_ACTIONS:
        raise ValueError(
            _("action %(action)r is not in the allowed set %(value)s")
            % {"action": action, "value": sorted(MODEL_CONFIG_ACTIONS)}
        )
    person_flag = MODEL_CONFIG_ACTIONS[action]
    flags: list[str] = []
    if action in ("check", "apply"):
        if request_file is None or change_id is not None:
            raise ValueError(_("this command takes a request file"))
        flags.append(f"--request={request_file}")
    elif action in ("approve", "reject", "revert"):
        if change_id is None or request_file is not None or not _CHANGE_ID_RE.fullmatch(change_id):
            raise ValueError(_("this command takes the id of a change"))
        flags.append(f"--id={change_id}")
    elif request_file is not None or change_id is not None:
        raise ValueError(_("this command takes no argument"))
    if person_flag is not None:
        if person is None or not MODEL_PERSON_RE.fullmatch(person):
            raise ValueError(_("The account that asks cannot be named to the core."))
        flags.append(f"{person_flag}={person}")
    elif person is not None:
        raise ValueError(_("this command takes no account"))
    if provider_key is not None and action not in ("check", "apply"):
        raise ValueError(_("this command takes no key"))
    return await _run_py(
        command=f"model-config-{action}",
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=flags,
        limit=limit,
        env_extra={MODEL_KEY_ENV: provider_key} if provider_key else None,
    )


async def run_node_command(
    *,
    command: str,
    workspace_dir: str,
    config_dir: str,
    extra_flags: list[str] | None = None,
    limit: float | None = None,
) -> tuple[int, str, str]:
    """Run one of ALLOWED_NODE_COMMANDS. The caller has checked the fresh sign-in."""
    if command not in ALLOWED_NODE_COMMANDS:
        raise ValueError(
            _(
                "command %(command)r is not in the allowed set %(value)s"
            ) % {"command": command, "value": sorted(ALLOWED_NODE_COMMANDS)}
        )
    return await _run_py(
        command=command,
        workspace_dir=workspace_dir,
        config_dir=config_dir,
        extra_flags=extra_flags,
        limit=limit,
    )


def _node_exec_cmd(
    node: str, words: list[str], *, workspace_dir: str, config_dir: str
) -> list[str]:
    """`lib.cli node-exec`, which streams the node's output and passes on its exit code."""
    return [
        "python3",
        "-m",
        "lib.cli",
        "--repo-root",
        str(Path(workspace_dir) / "papaia"),
        "--config-dir",
        config_dir,
        "node-exec",
        f"--name={node}",
        *words,
    ]


def _py_env(workspace_dir: str, config_dir: str) -> dict[str, str]:
    """The environment `lib.cli` runs in: importable from the checkout, no stray secret."""
    tools = Path(workspace_dir) / "papaia" / "tools"
    env = _child_env()
    # Never inherited: a password the manager's own environment happens to carry is
    # not the one the operator typed.
    env.pop(SMTP_PASSWORD_ENV, None)
    env["PAPAIA_CONFIG_DIR"] = config_dir
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{tools}{os.pathsep}{existing}" if existing else str(tools)
    return env


async def _run_py(
    *,
    command: str,
    workspace_dir: str,
    config_dir: str,
    repo_root: str | None = None,
    extra_flags: list[str] | None = None,
    limit: float | None = None,
    env_extra: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """The process half of `run_py_cli` and `run_smtp_setup`; the callers check the allowlist."""
    cmd: list[str] = [
        "python3",
        "-m",
        "lib.cli",
        "--repo-root",
        repo_root or str(Path(workspace_dir) / "papaia"),
        "--config-dir",
        config_dir,
        command,
        *(extra_flags or []),
    ]

    env = _py_env(workspace_dir, config_dir)
    if env_extra:
        env.update(env_extra)

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            stdin=asyncio.subprocess.DEVNULL,
            env=env,
        )
    except (FileNotFoundError, OSError) as exc:
        raise CtlError(f"cannot invoke the core's python entry point: {exc}", exit_code=1) from exc
    try:
        async with asyncio.timeout(limit):
            raw_out, raw_err = await proc.communicate()
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise CtlError(
            f"python3 -m lib.cli {command} timed out after {limit:g}s",
            exit_code=TIMEOUT_EXIT_CODE,
        ) from exc
    return (
        proc.returncode if proc.returncode is not None else 1,
        raw_out.decode(errors="replace"),
        raw_err.decode(errors="replace"),
    )


def _clip_line(head: bytes) -> str:
    """The first `MAX_LINE_BYTES` of an over-long line, ending in the marker."""
    # `final=False` holds back a multi-byte character the cut split in two, so the
    # marker is not preceded by a replacement character.
    text = codecs.getincrementaldecoder("utf-8")(errors="replace").decode(
        head, final=False
    )
    return text + TRUNCATION_MARKER


async def _stream_subprocess(
    cmd: list[str],
    env: dict[str, str],
) -> AsyncGenerator[str, None]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
        env=env,
    )

    assert proc.stdout is not None
    # `asyncio` readers split on newlines with a 64 KiB limit and raise
    # LimitOverrunError ("Separator is not found, and chunk exceed the limit")
    # on anything longer -- the classic docker builder emits exactly such
    # lines as ANSI-escaped pull progress without a trailing newline. Read
    # fixed-size chunks instead and reassemble lines locally, so the line
    # length cannot break the job.
    #
    # The pending bytes live in a `bytearray` (amortised append) and the
    # newline search starts where the previous one stopped, so a very long
    # line costs one scan per chunk instead of re-scanning the whole buffer
    # and copying it on every `+=`. A single line is also capped: past
    # MAX_LINE_BYTES the head is emitted with TRUNCATION_MARKER and the rest of
    # that line is dropped, so an endless progress meter cannot grow the buffer
    # (or the job log) without bound (#154). The cap applies wherever the
    # newline arrives, not only to a line still unterminated after a chunk.
    pending = bytearray()
    search_from = 0
    dropping = False
    while True:
        raw = await proc.stdout.read(65536)
        if not raw:
            break
        pending += raw
        while True:
            newline = pending.find(b"\n", search_from)
            if dropping:
                if newline == -1:
                    # Still inside the discarded tail of an over-long line.
                    del pending[:]
                    search_from = 0
                    break
                del pending[: newline + 1]
                dropping = False
                search_from = 0
                continue
            if newline == -1:
                if len(pending) > MAX_LINE_BYTES:
                    yield _clip_line(bytes(pending[:MAX_LINE_BYTES]))
                    del pending[:]
                    dropping = True
                    search_from = 0
                else:
                    search_from = len(pending)
                break
            line = bytes(pending[:newline])
            del pending[: newline + 1]
            search_from = 0
            if len(line) > MAX_LINE_BYTES:
                yield _clip_line(line[:MAX_LINE_BYTES])
            else:
                yield line.decode(errors="replace").rstrip()
    if pending and not dropping:
        yield pending.decode(errors="replace").rstrip()

    await proc.wait()
    # Every verb reachable from here -- install, start, stop, remove, uninstall,
    # backup -- moves containers, so the cached `docker ps` reading behind the
    # services page and `compute_status` is stale the moment this returns.
    # Dropping it here rather than at each call site is what keeps a freshly
    # started addon from reading as stopped for the next five seconds.
    invalidate_snapshot()
    if proc.returncode != 0:
        code = proc.returncode if proc.returncode is not None else 1
        raise CtlError(
            f"papaia-ctl exited with code {code}",
            exit_code=code,
        )
