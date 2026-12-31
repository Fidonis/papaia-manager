"""The jobs behind the Modules and Overlay tabs.

Every change is a queued job, so it is single-flight with everything else the manager does to
the stack, streams a log and leaves an audit entry.

* **Module on:** the core's `setup` stores the choice, then `start --profiles=<profile>`
  brings the module up. LocalAI also recreates LiteLLM (its rendered `model_list` and its env
  file carry LocalAI's models and their key), the RAG system recreates LibreChat (its
  configuration lists the RAG system's MCP server and is read once, at start), voice recreates
  LiteLLM and LibreChat (their rendered files carry its routes, its key and the speech panel);
  the mail relay ends with the sync that puts its mail server into Keycloak's realm. A profile
  that is not switched on is not recreated. Then the job waits for the group to be healthy.
  Voice loads its models for longer than that wait (`slow_start`): still starting at the end
  of it is reported as loading, not as a failure.
* **Module off:** the module is stopped and its containers removed while its profile is still
  active (with `--volumes` when its data is to go), then `setup` takes the profile out, then
  the core deletes what was asked for (`module-purge`): nothing, the data, or the data and
  the settings, and for the knowledge map, on a separate choice, the operator files (this
  manager then drops its history of them). Before that deletion LocalAI recreates LiteLLM
  again, voice LiteLLM and LibreChat, the RAG system and the knowledge map LibreChat; the mail
  relay's mail server and the chat's sign-in addresses and relay are taken out of the realm.
  The chat takes the web search with it: both are stopped before `setup` drops both
  profiles.
* **Overlay apply, discard and roll back** share one sequence: check that the file is still
  the one the page showed, copy the old bytes into the history, write (or remove) the file,
  then recreate the containers that read the rendered target (`stop --clean-up` and `start`
  of its profile: render replaces the target file, and a running container keeps the old one).
  If the stop or the start fails, the previous file is put back and the group is started again.
  If the group starts but does not become healthy, the file stays and the job says so: the
  page then offers the roll back, because the previous version may be no better.
* **Nodes that only run hooks.** In a distributed installation a `start` also visits the
  nodes of every proxy and of Keycloak (`nodes.profile_runs`). A failure there does not undo
  the change, which is in place on the module's own node: the job goes on, and ends with
  the sentence that names the node and the `start` that catches it up.

Only the options of one optional module reach `setup` (`app.core.ctl.ModuleSetup`). Overlay
content is never written to the job log or the audit log.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from app.core import gateway, gateway_switch, model_config, nodes, runner, services
from app.core import knowledge_map as km
from app.core.audit import write_audit_entry
from app.core.config import history, modules, overlay
from app.core.ctl import (
    CtlError,
    GatewaySetup,
    ModuleSetup,
    SmtpSetup,
    run_core_verb,
    run_gateway_setup,
    run_module_purge,
    run_module_setup,
    run_smtp_setup,
)
from app.core.inventory import active_profiles
from app.core.jobs import JobCallback, JobContext
from app.core.mail import service as mail_service
from app.core.mail.settings import MailInput, MailSettings
from app.core.nodes import HookNodesFailedError as HookNodesFailedError
from app.core.nodes import hook_nodes_failed, with_retries
from app.i18n import gettext as _

ENABLE_ACTION = "config-module-enable"
DISABLE_ACTION = "config-module-disable"
APPLY_ACTION = "config-overlay-apply"
DISCARD_ACTION = "config-overlay-discard"
ROLLBACK_ACTION = "config-overlay-rollback"
CHAT_TOOLS_ACTION = "config-chat-tools-apply"
GATEWAY_ACTION = "config-gateway-select"
MODELS_ACTION = "config-models-change"

CONFIG_ACTIONS = (
    ENABLE_ACTION, DISABLE_ACTION, APPLY_ACTION, DISCARD_ACTION, ROLLBACK_ACTION,
    CHAT_TOOLS_ACTION, GATEWAY_ACTION, MODELS_ACTION,
)

# How long a recreated group gets to report healthy, and how often it is looked at.
HEALTH_TIMEOUT_SECONDS = 90.0
HEALTH_INTERVAL_SECONDS = 3.0

_GOOD = {services.ServiceHealth.HEALTHY, services.ServiceHealth.COMPLETED}


class SetupRefusedError(Exception):
    """The core's `setup` did not store the choice. The message is its own sentence."""


class ConflictError(Exception):
    """The overlay file changed after the page loaded it. Nothing was changed."""


class StepFailedError(Exception):
    """A papaia-ctl step exited non-zero. The message is the last thing it complained about."""


class RolledBackError(Exception):
    """The new overlay broke the start, and the previous one was put back."""


class NotHealthyError(Exception):
    """The change was made and the containers were recreated, but they are not all healthy."""


class PurgeFailedError(Exception):
    """The module is off, but the core could not delete what was asked for."""


# The core's refusals are whole sentences (the RAG one names the add-on and the commands that
# remove it); the job strip shows them as they are.
SENTENCE_LIMIT = 700


def refusal(code: int, out: str, err: str) -> str:
    """The sentence to show when `setup` exited with `code`: its `ERROR:` line, else the
    first line it wrote, else the status."""
    for text in (err, out):
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        errors = [line for line in lines if line.startswith("ERROR")]
        if errors:
            return errors[0].removeprefix("ERROR:").strip()[:SENTENCE_LIMIT]
    for text in (err, out):
        for line in text.splitlines():
            if line.strip():
                return line.strip()[:SENTENCE_LIMIT]
    return f"setup exited with status {code}"


def last_problem(lines: list[str]) -> str:
    """The line to blame for a failed step: the last `ERROR` line, else the last line."""
    cleaned = [ln.strip() for ln in lines if ln.strip()]
    errors = [ln for ln in cleaned if "ERROR" in ln]
    pick = errors[-1] if errors else (cleaned[-1] if cleaned else "the step failed")
    return pick.removeprefix("ERROR:").strip()[:SENTENCE_LIMIT]


async def _setup(
    ctx: JobContext, spec: ModuleSetup | SmtpSetup, *, workspace_dir: str, config_dir: str
) -> None:
    secret: str | None = None
    if isinstance(spec, SmtpSetup):
        secret = spec.password
        ctx.log("[ctl] papaia-ctl setup (options of mail only)")
        code, out, err = await run_smtp_setup(
            spec, workspace_dir=workspace_dir, config_dir=config_dir
        )
    else:
        ctx.log(f"[ctl] papaia-ctl setup (options of {spec.module} only)")
        code, out, err = await run_module_setup(
            spec, workspace_dir=workspace_dir, config_dir=config_dir
        )
    for line in (*out.splitlines(), *err.splitlines()):
        if line.strip():
            ctx.log(mail_service.scrub(line.rstrip(), secret))
    if code != 0:
        raise SetupRefusedError(mail_service.scrub(refusal(code, out, err), secret))


async def _verb(
    ctx: JobContext,
    verb: str,
    *flags: str,
    workspace_dir: str,
    config_dir: str,
    skipped: list[str] | None = None,
) -> None:
    """Run a verb and stream its output into the log. A failure becomes StepFailedError.

    In a distributed installation a profile's `start` and `stop` run once per node they
    concern (`nodes.profile_runs`), and the first that fails ends the step. With `skipped`,
    a failure on a node that only runs hooks (every run after the first) does not: the log
    says so, the command that catches the node up goes into `skipped`, and the next node
    follows."""
    for index, run in enumerate(
        nodes.profile_runs(verb, flags, config_dir=config_dir, workspace_dir=workspace_dir)
    ):
        command = f"papaia-ctl {verb} {' '.join(run)}".rstrip()
        ctx.log(f"[ctl] {command}")
        lines: list[str] = []
        try:
            gen = await run_core_verb(
                verb=verb,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                extra_flags=list(run),
            )
            async for line in gen:
                ctx.log(line)
                lines.append(line)
        except CtlError as exc:
            problem = last_problem(lines) or str(exc)
            if skipped is not None and index > 0:
                ctx.log(f"[warn] {command} failed ({problem}); the change stays")
                skipped.append(command)
                continue
            raise StepFailedError(_(
                "papaia-ctl %(verb)s: %(value)s"
            ) % {"verb": verb, "value": problem}) from exc


async def wait_healthy(
    ctx: JobContext,
    profile: str,
    *,
    config_dir: str,
    workspace_dir: str,
    limit: float | None = None,
    interval: float | None = None,
    slow_start: bool = False,
) -> str | None:
    """None once the profile's containers are healthy, else the sentence that says what isn't.

    An unreadable Docker (no groups reported at all) is not a verdict: the check is skipped
    and the log says so. With `slow_start` (see `ModuleDef.slow_start`), a group that is still
    starting when the time is up is not one either: the log says it is loading, and only a
    worse state (unhealthy, stopped, missing) is reported. With the native LocalAI runtime the
    `localai` group is the model download job alone: no container is expected for the
    process, and the process's own state is not waited for (`services.build_groups`), since
    nothing here starts it."""
    deadline = asyncio.get_running_loop().time() + (
        HEALTH_TIMEOUT_SECONDS if limit is None else limit
    )
    pause = HEALTH_INTERVAL_SECONDS if interval is None else interval
    while True:
        services.invalidate_snapshot()
        snapshot = await asyncio.get_running_loop().run_in_executor(
            None, services.load_snapshot, config_dir, workspace_dir
        )
        if not snapshot.groups:
            ctx.log("[info] health not checked: Docker did not report any containers")
            return None
        group = next((g for g in snapshot.groups if g.name == profile), None)
        if group is not None and group.health in _GOOD:
            ctx.log(f"[info] {profile}: healthy")
            return None
        state = group.health.value if group is not None else "not reported"
        if asyncio.get_running_loop().time() >= deadline:
            if slow_start and group is not None and group.health == services.ServiceHealth.STARTING:
                ctx.log(
                    f"[info] {profile}: still starting. Its containers load their models before "
                    "they report healthy, and the first start downloads them; the Services page "
                    "shows when they are ready."
                )
                return None
            return f"The {profile} containers are {state}."
        ctx.log(f"[info] {profile}: {state}, waiting")
        await asyncio.sleep(pause)


# ---------------------------------------------------------------------------
# Modules
# ---------------------------------------------------------------------------


def _setup_spec(
    module: str,
    *,
    enable: bool,
    variant: str | None = None,
    public_url: str | None = None,
    mail: MailInput | None = None,
) -> ModuleSetup | SmtpSetup:
    """The `setup` options that switch `module`. The mail relay's come with its own spec: it is
    switched on with the settings the core stored, or with the mail server the request carried
    (every value named, as the Mail page does)."""
    if module == "mail":
        return mail_service.setup_spec(mail) if mail is not None else SmtpSetup(enable=enable)
    return ModuleSetup(module=module, enable=enable, variant=variant, public_url=public_url)


async def _recreate(
    ctx: JobContext,
    profiles: tuple[str, ...],
    *,
    workspace_dir: str,
    config_dir: str,
    skipped: list[str],
) -> None:
    """Recreate the containers of those `profiles` that are switched on: render replaces the
    files they read, and a running container keeps the old one (see the overlay jobs). The
    others are left alone: `start --profiles` starts whatever it names, switched on or not."""
    active = modules.active(config_dir)
    for profile in profiles:
        if profile not in active:
            # agentgateway is mandatory where the core has it, so off means an older core,
            # which the job log should not name it on.
            if profile != gateway.AGENTGATEWAY:
                ctx.log(f"[info] {profile} is not switched on; not recreated")
            continue
        flag = f"--profiles={profile}"
        await _verb(
            ctx, "stop", "--clean-up", flag, workspace_dir=workspace_dir, config_dir=config_dir
        )
        await _verb(
            ctx,
            "start",
            flag,
            workspace_dir=workspace_dir,
            config_dir=config_dir,
            skipped=skipped,
        )


async def _start_parts(
    ctx: JobContext,
    definition: modules.ModuleDef,
    *,
    workspace_dir: str,
    config_dir: str,
    skipped: list[str],
) -> None:
    """In a distributed installation a part of the module can be placed away from it (the web
    search's server for the workplace runs on the controller), while the `start` of the module
    runs on the module's own node. Such a part gets a `start` of its own."""
    active = modules.active(config_dir)
    home = nodes.profile_node(config_dir, definition.profile)
    for part in definition.parts:
        if part in active and nodes.profile_node(config_dir, part) != home:
            await _verb(
                ctx,
                "start",
                f"--profiles={part}",
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                skipped=skipped,
            )


async def _start(
    ctx: JobContext,
    module: str,
    flag: str,
    *,
    workspace_dir: str,
    config_dir: str,
    skipped: list[str],
) -> str | None:
    """`start` of the module's profile. For the mail relay, the sentence that says Keycloak
    was not given its mail server (the last step of `start` only warns), else None. The
    relay's runs on its own node and on Keycloak's are the point of its start, so a failure
    there still ends the step; one on the proxy's node is skipped like the other jobs'."""
    if module != "mail":
        await _verb(
            ctx,
            "start",
            flag,
            workspace_dir=workspace_dir,
            config_dir=config_dir,
            skipped=skipped,
        )
        return None
    try:
        return await mail_service.run_verb(
            ctx,
            "start",
            flag,
            workspace_dir=workspace_dir,
            config_dir=config_dir,
            skipped=skipped,
        )
    except CtlError as exc:
        raise StepFailedError(_(
            "papaia-ctl %(verb)s: %(value)s"
        ) % {"verb": "start", "value": exc}) from exc


def enable_callback(
    *,
    module: str,
    variant: str | None,
    user: str,
    workspace_dir: str,
    config_dir: str,
    public_url: str | None = None,
    mail: MailInput | None = None,
    current_mail: MailSettings | None = None,
) -> JobCallback:
    """The job that switches a module on.

    `public_url` and `mail` are the answers to what `setup` asks for the module (its public
    URL, the mail server); they are only given when the settings were missing."""
    definition = modules.installed(modules.SWITCHABLE[module], workspace_dir)
    spec = _setup_spec(
        module, enable=True, variant=variant, public_url=public_url, mail=mail
    )
    flag = f"--profiles={definition.profile}"
    params: dict[str, Any] = {"module": module, "variant": variant}
    if public_url is not None:
        params["public_url"] = public_url
    if mail is not None:
        params.update(
            {
                "host": mail.host,
                "port": mail.port,
                "security": mail.security,
                "login": mail.login,
                "from_address": mail.from_address,
                # Not "password": the audit log masks a key that sounds like a credential.
                "login_change": mail.password_action(current_mail or MailSettings(False)),
            }
        )

    async def _callback(ctx: JobContext) -> None:
        skipped: list[str] = []
        await _setup(ctx, spec, workspace_dir=workspace_dir, config_dir=config_dir)
        try:
            realm = await _start(
                ctx,
                module,
                flag,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                skipped=skipped,
            )
            await _start_parts(
                ctx,
                definition,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                skipped=skipped,
            )
            await _recreate(
                ctx,
                definition.recreate,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                skipped=skipped,
            )
        except StepFailedError as exc:
            write_audit_entry(
                config_dir,
                user=user,
                action="config.module.enable",
                target=f"module:{module}",
                params=params,
                job_id=ctx.job.id,
                result="partial",
            )
            raise StepFailedError(with_retries(
                _(
                    "%(exc)s %(title)s is switched on in the configuration but did not start. "
                    "Fix the cause and start it from the Services page, or switch it off here."
                ) % {"exc": exc, "title": definition.title},
                skipped,
            )) from exc
        problem = await wait_healthy(
            ctx,
            definition.profile,
            config_dir=config_dir,
            workspace_dir=workspace_dir,
            slow_start=definition.slow_start,
        )
        for part in definition.parts:
            if problem is None and part in modules.active(config_dir):
                problem = await wait_healthy(
                    ctx, part, config_dir=config_dir, workspace_dir=workspace_dir
                )
        write_audit_entry(
            config_dir,
            user=user,
            action="config.module.enable",
            target=f"module:{module}",
            params=params,
            job_id=ctx.job.id,
            result="partial" if problem or realm or skipped else "ok",
        )
        if realm:
            raise mail_service.RealmNotUpdatedError(with_retries(
                _(
                    "The relay is running, but Keycloak was not given its mail server "
                    "(%(realm)s). Switch it off and on again once that is fixed."
                ) % {"realm": realm},
                skipped,
            ))
        if problem:
            raise NotHealthyError(with_retries(
                _(
                    "%(title)s is switched on, but %(value)s%(value2)s Check the service log, or "
                    "switch it off again."
                ) % {"title": definition.title, "value": problem[0].lower(), "value2": problem[1:]},
                skipped,
            ))
        if skipped:
            raise hook_nodes_failed(skipped)
        ctx.log("[info] done")

    return _callback


def disable_callback(
    *,
    module: str,
    scope: str,
    user: str,
    workspace_dir: str,
    config_dir: str,
    operator_files: bool = False,
) -> JobCallback:
    """The job that switches a module off: containers removed, then what `scope` says goes.

    `keep` leaves the data and the settings, `data` deletes the module's volumes, `all` the
    volumes and the settings too. `operator_files` also deletes the files an administrator
    wrote for the module, whatever the scope, and this manager's history of them."""
    definition = modules.installed(modules.SWITCHABLE[module], workspace_dir)
    delete_data = scope in (modules.SCOPE_DATA, modules.SCOPE_ALL)
    delete_config = scope == modules.SCOPE_ALL
    params: dict[str, Any] = {"module": module, "scope": scope}
    if operator_files:
        params["operator_files"] = True

    async def _callback(ctx: JobContext) -> None:
        skipped: list[str] = []
        # Before anything is stopped: the gateway may have been switched on the host since the
        # job was queued, and `setup` would only refuse after the containers are gone.
        await gateway_switch.settle(config_dir)
        try:
            modules.refuse_active_gateway(module, config_dir)
        except modules.ModuleError as exc:
            raise SetupRefusedError(str(exc)) from exc
        # Stopped while the profile is still active: once `setup` has removed it, Compose no
        # longer knows what to stop. `--volumes` takes the anonymous volumes of the containers
        # with them, which only the `down` that removes the containers can do.
        # The profiles `setup` takes out with this one (the chat's web search, the web search's
        # own parts) go the same way.
        on = modules.active(config_dir)
        if modules.is_on(definition, on):
            others = (*definition.takes_along, *definition.parts)
            profiles = [definition.profile, *(p for p in others if p in on)]
            flags = [
                "--clean-up",
                *(["--volumes"] if delete_data else []),
                f"--profiles={','.join(profiles)}",
            ]
            await _verb(ctx, "stop", *flags, workspace_dir=workspace_dir, config_dir=config_dir)
        await _setup(
            ctx,
            _setup_spec(module, enable=False),
            workspace_dir=workspace_dir,
            config_dir=config_dir,
        )
        if definition.sync_realm:
            await _sync_realm(
                ctx, definition, workspace_dir=workspace_dir, config_dir=config_dir
            )
        try:
            await _recreate(
                ctx,
                definition.recreate,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                skipped=skipped,
            )
        except StepFailedError as exc:
            # A later profile's failure ends the recreate after an earlier one skipped a node
            # (voice: LiteLLM, then LibreChat). The purge never follows a skipped node: data is
            # only deleted on a single host (`modules.validate_scope`).
            raise StepFailedError(with_retries(str(exc), skipped)) from exc
        if delete_data or operator_files:
            await _purge(
                ctx,
                module,
                data=delete_data,
                config=delete_config,
                operator_files=operator_files,
                user=user,
                params=params,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
            )
        if operator_files and km.purge_history(config_dir):
            # After the core deleted the files: a failed purge keeps the history as the copy
            # to restore from.
            ctx.log("[info] removed the edit history of the operator files")
        write_audit_entry(
            config_dir,
            user=user,
            action="config.module.disable",
            target=f"module:{module}",
            params=params,
            job_id=ctx.job.id,
            result="partial" if skipped else "ok",
        )
        if skipped:
            raise hook_nodes_failed(skipped)
        ctx.log("[info] done")

    return _callback


# ---------------------------------------------------------------------------
# The active model gateway
# ---------------------------------------------------------------------------


async def _start_stack(*, workspace_dir: str, config_dir: str) -> None:
    """`papaia-ctl start` of the whole stack, detached: it can recreate this container."""
    existing = await runner.find_runner(runner.STACK_KIND)
    if existing is not None:
        if existing.is_running:
            raise runner.RunnerError(
                _("a stack %(target)s is still running") % {"target": existing.target}
            )
        await gateway_switch.settle(config_dir)
        await runner.clear_runner(existing.name, runner.STACK_KIND)
    await runner.start_stack_action(
        action="start", workspace_dir=workspace_dir, config_dir=config_dir
    )


def gateway_callback(
    *,
    name: str,
    user: str,
    workspace_dir: str,
    config_dir: str,
    others_waiting: Callable[[], bool] = lambda: False,
    forwards_removed: bool = False,
) -> JobCallback:
    """The job that makes `name` the active model gateway.

    `setup` stores the choice (or refuses it, and nothing has changed). Every consumer picks it
    up with a `start` of the whole stack: the gateway's network name moves, module keys are
    issued for it and add-ons with a new key are started again. That start runs as a detached
    stack action, because it may recreate the manager; the job ends once it is under way, and
    the Services page shows how it goes. It is not started while `others_waiting`: a job queued
    behind this one would run next to it.

    `forwards_removed` is the operator's confirmation about their own reverse proxy. `setup`
    gets it only where the installation needs it (`modules.forwards_confirmation_needed`), and
    without it nothing is changed there."""
    title = gateway.title(name)
    params: dict[str, Any] = {"gateway": name}

    async def _callback(ctx: JobContext) -> None:
        # Recorded before anything changes: once `setup` has stored the choice, LiteLLM must
        # not be switched off until the stack has been started with it.
        source = gateway.active_gateway(config_dir)
        # Asked again: the installation may have changed since the job was queued.
        needed = name == gateway.AGENTGATEWAY and modules.forwards_confirmation_needed(
            config_dir, workspace_dir
        )
        if needed and not forwards_removed:
            raise SetupRefusedError(modules.forwards_refusal())
        if needed:
            params["forwards_removed"] = True
        previous = gateway_switch.recorded(config_dir)
        try:
            gateway_switch.record(
                config_dir, gateway_switch.Switch(source, name, datetime.now(UTC))
            )
        except OSError as exc:
            raise StepFailedError(
                _("The change could not be recorded, so nothing was changed: %(error)s")
                % {"error": exc.strerror or type(exc).__name__}
            ) from exc
        ctx.log("[ctl] papaia-ctl setup (the model gateway only)")
        code, out, err = await run_gateway_setup(
            GatewaySetup(name, forwards_removed=needed),
            workspace_dir=workspace_dir,
            config_dir=config_dir,
        )
        for line in (*out.splitlines(), *err.splitlines()):
            if line.strip():
                ctx.log(line.rstrip())
        if code != 0:
            if gateway.active_gateway(config_dir) == source:
                # Refused: nothing changed, so what was open before is still what is open.
                if previous is None:
                    gateway_switch.remove(config_dir)
                else:
                    with contextlib.suppress(OSError):
                        gateway_switch.record(config_dir, previous)
            raise SetupRefusedError(refusal(code, out, err))
        # Only a start from now on reads the new choice.
        with contextlib.suppress(OSError):
            gateway_switch.record(
                config_dir, gateway_switch.Switch(source, name, datetime.now(UTC))
            )
        problem = ""
        if others_waiting():
            problem = _("a job is running; wait for it to finish")
        else:
            ctx.log("[ctl] papaia-ctl start (detached)")
            try:
                await _start_stack(workspace_dir=workspace_dir, config_dir=config_dir)
            except runner.RunnerError as exc:
                problem = str(exc)
        write_audit_entry(
            config_dir,
            user=user,
            action="config.gateway.select",
            target=f"gateway:{name}",
            params=params,
            job_id=ctx.job.id,
            result="partial" if problem else "ok",
        )
        if problem:
            raise StepFailedError(
                _(
                    "%(title)s is stored as the active model gateway, but the stack was not "
                    "started: %(error)s. Start the stack on the Services page."
                )
                % {"title": title, "error": problem}
            )
        ctx.log("[info] the stack is starting; the Services page shows its progress")

    return _callback


async def _sync_realm(
    ctx: JobContext, definition: modules.ModuleDef, *, workspace_dir: str, config_dir: str
) -> None:
    """Bring the realm in line with the module that was just switched off: the mail relay's
    mail server, the chat's sign-in addresses and relay.

    In a distributed installation `keycloak-role-sync` runs on Keycloak's node with the bundle
    that node already has, which still names the module, so the realm would keep it. A `start`
    of Keycloak's profile on its node hands the node its new bundle first and runs the sync
    after it; Keycloak itself keeps running. The start only warns when the sync fails, so its
    output is read for that, and the job fails rather than report the module as gone."""
    node = nodes.profile_node(config_dir, nodes.KEYCLOAK_PROFILE)
    if not node or nodes.KEYCLOAK_PROFILE not in active_profiles(config_dir):
        await _verb(
            ctx, "keycloak-role-sync", workspace_dir=workspace_dir, config_dir=config_dir
        )
        return
    try:
        problem = await mail_service.run_verb(
            ctx,
            "start",
            f"--profiles={nodes.KEYCLOAK_PROFILE}",
            f"--node={node}",
            workspace_dir=workspace_dir,
            config_dir=config_dir,
        )
    except CtlError as exc:
        raise StepFailedError(_(
            "papaia-ctl %(verb)s: %(value)s"
        ) % {"verb": "start", "value": exc}) from exc
    if problem is not None:
        raise StepFailedError(_(
            "%(title)s is off, but the realm still names it: %(value)s"
        ) % {"title": _(definition.title), "value": problem})


async def _purge(
    ctx: JobContext,
    module: str,
    *,
    data: bool,
    config: bool,
    user: str,
    params: dict[str, Any],
    workspace_dir: str,
    config_dir: str,
    operator_files: bool = False,
) -> None:
    """Delete what the operator asked for, now that the module is off. A failure leaves the
    module off with whatever was not deleted still there, and says so."""
    what = _purge_what(data=data, config=config, operator_files=operator_files)
    ctx.log(f"[ctl] module-purge {module}: deleting its {what}")
    code, out, err = await run_module_purge(
        module,
        data=data,
        config=config,
        operator_files=operator_files,
        workspace_dir=workspace_dir,
        config_dir=config_dir,
    )
    for line in (*out.splitlines(), *err.splitlines()):
        if line.strip():
            ctx.log(line.rstrip())
    if code != 0:
        write_audit_entry(
            config_dir,
            user=user,
            action="config.module.disable",
            target=f"module:{module}",
            params=params,
            job_id=ctx.job.id,
            result="partial",
        )
        raise PurgeFailedError(
            _(
                "%(title)s is off, but its %(what)s could not be deleted: %(value)s"
            ) % {
                "title": modules.SWITCHABLE[module].title,
                "what": what,
                "value": refusal(code, out, err),
            }
        )


def _purge_what(*, data: bool, config: bool, operator_files: bool) -> str:
    """`data`, `data and settings`, `operator files`, `data, settings and operator files`, …"""
    parts = [
        *(["data"] if data else []),
        *(["settings"] if config else []),
        *(["operator files"] if operator_files else []),
    ]
    if len(parts) < 3:
        return " and ".join(parts)
    return f"{', '.join(parts[:-1])} and {parts[-1]}"


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------

_EVENT_ACTION = {
    "apply": "config.overlay.apply",
    "discard": "config.overlay.discard",
    "rollback": "config.overlay.rollback",
}


def overlay_callback(
    *,
    key: str,
    content: bytes | None,
    expected_revision: str,
    event: str,
    user: str,
    workspace_dir: str,
    config_dir: str,
    version: str | None = None,
) -> JobCallback:
    """The job that replaces (`content`) or removes (`None`) an overlay file and recreates the
    containers that read it. `event` is `apply`, `discard` or `rollback`; `version` is the id a
    roll back restores, for the audit entry."""
    target = overlay.target(key)
    profile, _on = modules.installed_group(target.profile, config_dir, workspace_dir)
    flag = f"--profiles={profile}"
    action = _EVENT_ACTION[event]
    subject = f"overlay:{key}"

    async def _callback(ctx: JobContext) -> None:
        current = overlay.read(config_dir, key)
        if current.revision != expected_revision:
            raise ConflictError(
                _("The overlay file changed after the page loaded it. Nothing was changed.")
            )
        saved: str | None = None
        if current.raw is not None:
            saved = history.save(config_dir, key, current.raw, event)
            ctx.log(f"[backup] previous version saved as {saved}")
        else:
            ctx.log("[backup] there was no overlay file; nothing to save")

        if content is None:
            written_ok = overlay.delete(config_dir, key, expected_revision=current.revision)
            new_revision = ""
        else:
            written = overlay.write(config_dir, key, content, expected_revision=current.revision)
            written_ok = written is not None
            new_revision = written.revision if written is not None else ""
        if not written_ok:
            raise ConflictError(_(
                "The overlay file changed while the job ran. Nothing was changed."
            ))
        ctx.log("[info] overlay file removed" if content is None else "[info] overlay file written")

        params: dict[str, Any] = {
            "bytes": 0 if content is None else len(content),
            "revision_before": current.revision[:7],
            "revision_after": new_revision[:7],
            "version_saved": saved,
        }
        if version is not None:
            params["version_restored"] = version

        if not modules.installed_group(target.profile, config_dir, workspace_dir)[1]:
            ctx.log(
                f"[info] {target.label} is not switched on; "
                "the file applies the next time it starts"
            )
            params["restarted"] = False
            write_audit_entry(
                config_dir,
                user=user,
                action=action,
                target=subject,
                params=params,
                job_id=ctx.job.id,
            )
            return

        params["restarted"] = True
        skipped: list[str] = []
        try:
            await _verb(
                ctx, "stop", "--clean-up", flag, workspace_dir=workspace_dir, config_dir=config_dir
            )
            await _verb(
                ctx,
                "start",
                flag,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                skipped=skipped,
            )
        except StepFailedError as exc:
            await _restore(
                ctx,
                key=key,
                previous=current.raw,
                written_revision=new_revision,
                flag=flag,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
            )
            write_audit_entry(
                config_dir,
                user=user,
                action="config.overlay.rollback.auto",
                target=subject,
                params={**params, "failed_event": event},
                job_id=ctx.job.id,
                result="error",
            )
            raise RolledBackError(
                _(
                    "%(label)s did not start with the new overlay, so the previous version was "
                    "put back. (%(exc)s)"
                ) % {"label": target.label, "exc": exc}
            ) from exc

        problem = await wait_healthy(
            ctx,
            profile,
            config_dir=config_dir,
            workspace_dir=workspace_dir,
            slow_start=target.slow_start,
        )
        write_audit_entry(
            config_dir,
            user=user,
            action=action,
            target=subject,
            params=params,
            job_id=ctx.job.id,
            result="partial" if problem or skipped else "ok",
        )
        if problem:
            raise NotHealthyError(with_retries(
                _(
                    "The overlay is in place, but %(value)s%(value2)s The previous version is in "
                    "Versions if you want to go back."
                ) % {"value": problem[0].lower(), "value2": problem[1:]},
                skipped,
            ))
        if skipped:
            raise hook_nodes_failed(skipped)
        ctx.log("[info] done")

    return _callback


# ---------------------------------------------------------------------------
# Tools of a new chat
# ---------------------------------------------------------------------------

CHAT_PROFILE = "librechat"


def chat_tools_callback(*, user: str, workspace_dir: str, config_dir: str) -> JobCallback:
    """The job that brings the installation setting `chat.default_tools` (stored by the core)
    into LibreChat: `start` renders librechat.yaml with the tools and recreates LibreChat when
    the rendered file changed. New chats start with the tools from then on."""
    flag = f"--profiles={CHAT_PROFILE}"
    subject = "setting:chat.default_tools"

    async def _callback(ctx: JobContext) -> None:
        # Asked again here: a job queued before this one may have switched the chat off, and
        # `start` for its profile would bring it up again.
        if CHAT_PROFILE not in modules.active(config_dir):
            ctx.log("[info] the chat is switched off; it takes the functions at its next start")
            return
        skipped: list[str] = []
        try:
            await _verb(
                ctx, "start", flag, workspace_dir=workspace_dir, config_dir=config_dir,
                skipped=skipped,
            )
        except StepFailedError:
            write_audit_entry(
                config_dir, user=user, action="config.chat_tools.apply", target=subject,
                params={}, job_id=ctx.job.id, result="error",
            )
            raise
        problem = await wait_healthy(
            ctx, CHAT_PROFILE, config_dir=config_dir, workspace_dir=workspace_dir
        )
        write_audit_entry(
            config_dir, user=user, action="config.chat_tools.apply", target=subject,
            params={}, job_id=ctx.job.id,
            result="partial" if problem or skipped else "ok",
        )
        if problem:
            raise NotHealthyError(with_retries(
                _("The functions are stored, but %(value)s%(value2)s")
                % {"value": problem[0].lower(), "value2": problem[1:]},
                skipped,
            ))
        if skipped:
            raise hook_nodes_failed(skipped)
        ctx.log("[info] done")

    return _callback


async def _restore(
    ctx: JobContext,
    *,
    key: str,
    previous: bytes | None,
    written_revision: str,
    flag: str,
    workspace_dir: str,
    config_dir: str,
) -> None:
    """Put the previous file back and start the group again, as far as that works.

    Never raises: it runs on the way out of a failure, and the failure is what gets reported.
    A file edited on the host since the job wrote it is left alone."""
    ctx.log("[rollback] putting the previous overlay back")
    try:
        if previous is None:
            restored = overlay.delete(config_dir, key, expected_revision=written_revision)
        else:
            restored = (
                overlay.write(config_dir, key, previous, expected_revision=written_revision)
                is not None
            )
    except overlay.OverlayError as exc:
        ctx.log(f"[rollback] the previous file could not be restored: {exc}")
        return
    if not restored:
        ctx.log("[rollback] the file changed meanwhile; left as it is")
        return
    skipped: list[str] = []
    try:
        await _verb(
            ctx,
            "start",
            flag,
            workspace_dir=workspace_dir,
            config_dir=config_dir,
            skipped=skipped,
        )
        ctx.log("[rollback] the group was started with the previous overlay")
        for command in skipped:
            ctx.log(f"[rollback] a node that only runs its hooks missed it; run: {command}")
    except StepFailedError as exc:
        ctx.log(f"[rollback] the group did not start again either: {exc}")


# ---------------------------------------------------------------------------
# The models of the gateway
# ---------------------------------------------------------------------------

# The audit action of an applied change, by how it came to be applied.
MODELS_APPLY = "config.models.apply"
MODELS_APPROVE = "config.models.approve"


def models_callback(
    *,
    change: Callable[[], Awaitable[dict[str, Any]]],
    audit_action: str,
    person: str,
    user: str,
    workspace_dir: str,
    config_dir: str,
) -> JobCallback:
    """The job that has the core write a change of the models (`change` is its `apply` or
    `approve`) and starts the model gateway with it.

    A gateway that does not come up healthy with the change gets the previous files back
    (`model-config-revert`) and is started again. The chat is started again when the models it
    offers changed, so that its list and the data class it hands to the search server follow.
    The audit entry names models and actions, never a value, an address or a key."""
    paths = model_config.Paths(workspace_dir, config_dir)

    async def _callback(ctx: JobContext) -> None:
        params: dict[str, Any] = {}

        def audit(result: str) -> None:
            write_audit_entry(
                config_dir, user=user, action=audit_action, target="models", params=params,
                job_id=ctx.job.id, result=result,
            )

        before = await _offered(paths)
        ctx.log("[ctl] papaia-ctl model-config (the models of the gateway)")
        try:
            done = await change()
        except model_config.RefusedError as exc:
            for issue in exc.errors:
                ctx.log(f"[error] {issue['entry'] or ''} {issue['field'] or ''}: "
                        f"{issue['message']}")
            audit("refused")
            raise SetupRefusedError(exc.errors[0]["text"] if exc.errors else str(exc)) from exc
        except model_config.ModelConfigError as exc:
            audit("error")
            raise StepFailedError(str(exc)) from exc

        params.update(
            models=done["changes"],
            defaults=done["defaults_changed"],
            trusted=done["trust_added"],
            status=done["status"],
        )
        for item in done["changes"]:
            ctx.log(f"[models] {item['action']}: {item['name']}")
        if done["status"] == "pending":
            ctx.log("[info] the change waits for a second person; nothing was changed yet")
            audit("ok")
            return
        if done["status"] == "unchanged":
            ctx.log("[info] nothing to change")
            audit("ok")
            return

        active = gateway.active_gateway(config_dir)
        profile, on = modules.installed_group(active, config_dir, workspace_dir)
        if not on:
            ctx.log(f"[info] {active} is not switched on; the models apply at its next start")
            audit("ok")
            return
        skipped: list[str] = []
        try:
            await _recreate(
                ctx, (profile,), workspace_dir=workspace_dir, config_dir=config_dir,
                skipped=skipped,
            )
            problem = await wait_healthy(
                ctx, profile, config_dir=config_dir, workspace_dir=workspace_dir
            )
        except StepFailedError as exc:
            problem = str(exc)
        if problem:
            reverted = await _take_back_models(
                ctx, paths, str(done["id"]), person, profile
            )
            params["reverted"] = reverted
            audit("error")
            if reverted:
                raise RolledBackError(
                    _(
                        "The model gateway did not start with the change, so the previous "
                        "models were put back. (%(exc)s)"
                    ) % {"exc": problem}
                )
            raise StepFailedError(
                _(
                    "The model gateway did not start with the change, and the change could not "
                    "be taken back. The job log says why. (%(exc)s)"
                ) % {"exc": problem}
            )

        chat_problem = None
        if before is None or before != await _offered(paths):
            try:
                await _recreate(
                    ctx, (CHAT_PROFILE,), workspace_dir=workspace_dir, config_dir=config_dir,
                    skipped=skipped,
                )
                if CHAT_PROFILE in modules.active(config_dir):
                    chat_problem = await wait_healthy(
                        ctx, CHAT_PROFILE, config_dir=config_dir, workspace_dir=workspace_dir
                    )
            except StepFailedError as exc:
                chat_problem = str(exc)
        audit("partial" if chat_problem or skipped else "ok")
        if chat_problem:
            raise NotHealthyError(with_retries(
                _("The models are in use, but %(value)s%(value2)s")
                % {"value": chat_problem[0].lower(), "value2": chat_problem[1:]},
                skipped,
            ))
        if skipped:
            raise hook_nodes_failed(skipped)
        ctx.log("[info] done")

    return _callback


async def _offered(paths: model_config.Paths) -> frozenset[tuple[str, str, str]] | None:
    """What decides whether the chat has to start again, None when the core cannot say."""
    try:
        shown = await model_config.show(paths)
    except model_config.ModelConfigError:
        return None
    return model_config.chat_models(shown["models"])


async def _take_back_models(
    ctx: JobContext, paths: model_config.Paths, change_id: str, person: str, profile: str
) -> bool:
    """Put the previous files back and start the gateway again. Never raises: it runs on the
    way out of a failure."""
    ctx.log("[rollback] taking the change back")
    try:
        await model_config.revert(paths, change_id, person)
    except model_config.ModelConfigError as exc:
        ctx.log(f"[rollback] the previous models could not be put back: {exc}")
        return False
    skipped: list[str] = []
    try:
        await _recreate(
            ctx, (profile,), workspace_dir=paths.workspace_dir, config_dir=paths.config_dir,
            skipped=skipped,
        )
        ctx.log("[rollback] the gateway was started with the previous models")
        for command in skipped:
            ctx.log(f"[rollback] a node that only runs its hooks missed it; run: {command}")
    except StepFailedError as exc:
        ctx.log(f"[rollback] the gateway did not start again either: {exc}")
    return True
