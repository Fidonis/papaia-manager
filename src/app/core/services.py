"""Live status of the stack's containers, grouped by `de.fidonis.module`.

The Compose files label every container with `de.fidonis.module` (which service
bundle it belongs to) and `de.fidonis.role` (what it does inside that bundle),
and most of them define a healthcheck. That is enough to reconstruct the shape
of the running stack from a single container list -- no papaia-ctl call.

The list comes from `papaia-docker-gate` (`app.core.docker_gate`), the manager's only way
to Docker: the manager mounts no socket. The gate shows the containers of the
installation's own compose project, cut to name, state, status text and labels; no
ports, no host configuration.

What the list cannot answer is what is *not* there: a service whose profile
was never enabled and one whose container `papaia-ctl down` removed both show up
as nothing at all. `inventory.py` supplies that half, and `merge_expected` folds
it in, so the page reports the target state against the live one.

Five decisions here are load-bearing:

* `all=1`. A stopped Keycloak has to read as *down*, and without it its container
  is simply absent, which is indistinguishable from a service that was never
  deployed.
* No filter at all, and partitioning by the `com.docker.compose.project` label in
  Python. Filtering on `label=de.fidonis.module` would drop every container that
  carries no module label, which is exactly the case the `other` bucket exists
  for, and several papAIa environments on one host stay separated because
  everything outside the known projects is discarded. Add-ons run in their own
  Compose project (one per add-on directory), which the gate shows only if it
  names it; an add-on project with no container in the list is *not visible*,
  not missing.
* A container with no healthcheck counts as healthy while it runs. Most of the
  stack defines one, but treating its absence as a problem would paint half a
  working deployment yellow. This weighs heavier for add-ons, which rarely
  define healthchecks at all.
* `Exited (0)` alone does not mean "finished one-shot job". A service shut down
  through `papaia-ctl down` terminates just as cleanly as `localai-model-init`
  finishing its work, so the exit code has to be read together with the
  container's restart policy: `unless-stopped` / `always` marks something that
  was meant to keep running, and its exit is an outage no matter how clean.
  The gate does not hand out host configuration, so the policy is the one the
  Compose file declares for the service.
* An unreachable gate yields an empty snapshot with the reason, never a stack
  full of missing services. Not knowing is not the same as knowing it is gone.

Reading is all this module does. Acting on what it reports happens elsewhere:
core services are started and stopped one Compose profile at a time through
`app.core.ctl`, stack-wide through `app.core.runner`, and add-ons through the
`/api/v1/addons` verbs. On a single host a group is started and stopped through the
gate, one container at a time (`app.routers.api_stack`). What this module
contributes to that is `ServiceGroup`
-- the profile, its modules and their aggregated health -- because a profile is
the only granularity `papaia-ctl` accepts.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from app.core import docker_gate, localai_runtime
from app.core.envfile import load_env_file
from app.core.inventory import (
    LINK_PROFILE,
    SELF_PROFILE,
    ExpectedService,
    active_profiles,
    addon_inventory,
    core_inventory,
    module_display_name,
)
from app.core.localai_runtime import NativeCheck
from app.core.state import addon_project, deployment_addons_by_name, load_deployment_yaml
from app.i18n import N_, gettext, ngettext

logger = logging.getLogger(__name__)

# One container per line, tab-separated, in this order: name, state, status text,
# compose project, compose service, module, role, published ports. The gate's list
# is rendered into it (`gate_ps_output`), so the parser below stays one code path.
_PS_FIELD_COUNT = 8
_PS_LABELS = (
    "com.docker.compose.project",
    "com.docker.compose.service",
    "de.fidonis.module",
    "de.fidonis.role",
)
_LINE_BREAKS_RE = re.compile(r"[\t\r\n]+")

# Restart policies of a container that was meant to keep running. Everything
# else -- `no`, `on-failure`, or no policy at all -- describes a job that is
# allowed to finish.
_SERVICE_RESTART_POLICIES = frozenset({"always", "unless-stopped"})

# How long a container list is reused. The sidebar status row renders on every page
# and polls, and `/addons` reads the same snapshot, so without this a single page
# load would fork several subprocesses; five seconds is short enough that the
# polled views still feel live.
_CACHE_TTL_SECONDS = 5.0
# The same for a distributed installation, where a reading asks every node over SSH.
_STATUS_TTL_SECONDS = 30.0
_STATUS_TIMEOUT_SECONDS = 120.0
# A failed reading is kept briefly, or everyone who waited for it would run their own.
_STATUS_FAILURE_TTL_SECONDS = 15.0
_STATUS_LOCK = threading.Lock()

# `Exited (0) 2 days ago` -- the exit code is what separates a completed
# one-shot container from a crashed service.
_EXIT_CODE_RE = re.compile(r"^Exited \((\d+)\)")

# Published host ports out of `0.0.0.0:8000->3080/tcp, :::8000->3080/tcp`.
_HOST_PORT_RE = re.compile(r":(\d+)->")

# What a declared-but-absent service reports instead of Docker's status text.
_MISSING_STATE = "missing"
_MISSING_STATUS_TEXT = N_("not deployed")
# What a declared service of a project the gate does not show reports.
_INVISIBLE_STATE = "invisible"
_INVISIBLE_STATUS_TEXT = N_("not visible through papaia-docker-gate")

# A service that runs as a process on the host rather than in a container: LocalAI with the
# native runtime of a Mac. Its state is the core's doctor check `localai_native`, read from
# the host reading (see `app.core.localai_runtime`).
NATIVE_STATE = "native"
_NATIVE_TITLE = N_("LocalAI (native)")
_NATIVE_NOT_CHECKED = N_("not checked yet")


class ServiceHealth(StrEnum):
    """Derived state of a container or of a whole module."""

    MISSING = "missing"
    STOPPED = "stopped"
    UNHEALTHY = "unhealthy"
    STARTING = "starting"
    UNKNOWN = "unknown"
    COMPLETED = "completed"
    HEALTHY = "healthy"


# Lower is worse. `worst()` walks this order, so it is the single place that
# decides what the header pill shows when several things are wrong at once.
# `MISSING` outranks `STOPPED`: a container that exited at least got as far as
# being created, and its logs are still there to look at.
_SEVERITY: dict[ServiceHealth, int] = {
    ServiceHealth.MISSING: 0,
    ServiceHealth.STOPPED: 1,
    ServiceHealth.UNHEALTHY: 2,
    ServiceHealth.STARTING: 3,
    ServiceHealth.UNKNOWN: 4,
    ServiceHealth.COMPLETED: 5,
    ServiceHealth.HEALTHY: 6,
}


@dataclass
class ServiceContainer:
    """One container of the stack.

    A declared service with no container is represented here too, with an empty
    `name` -- Docker never assigned one -- and `MISSING` health. Everything the
    page shows about it (`service`, `role`) comes from the Compose file.
    """

    name: str
    service: str
    role: str
    state: str
    status_text: str
    ports: list[str] = field(default_factory=list)
    health: ServiceHealth = ServiceHealth.UNKNOWN

    @property
    def sort_key(self) -> str:
        """Containers sort by name; missing ones fall back to the service name.

        Without the fallback every placeholder would sort to the front on its
        empty name, splitting a module's list at an arbitrary point.
        """
        return self.name or self.service

    @property
    def native(self) -> bool:
        """Whether this is a process on the host, which no Compose verb starts or stops."""
        return self.state == NATIVE_STATE

    @property
    def title(self) -> str:
        """What the row is called: the Compose service, or what runs in its place."""
        return gettext(_NATIVE_TITLE) if self.native else self.service

    @property
    def status_display(self) -> str:
        """What the page shows: Docker's own text, except for a container that does not exist,
        whose text is ours and so is translated, and one the gate does not show. A native
        process shows the core's sentence."""
        if self.state == _MISSING_STATE:
            return gettext(_MISSING_STATUS_TEXT)
        if self.state == _INVISIBLE_STATE:
            return gettext(_INVISIBLE_STATUS_TEXT)
        if self.native and not self.status_text:
            return gettext(_NATIVE_NOT_CHECKED)
        return self.status_text


@dataclass
class ServiceModule:
    """All containers sharing one `de.fidonis.module` label.

    `profiles` and `addon` are what the page needs to offer an action on this
    module, and both come from the target state: a container Docker reports that
    nothing declared has neither, and is therefore shown but not controllable.
    They are mutually exclusive in practice -- core modules carry profiles,
    add-on modules carry a project name.
    """

    name: str
    containers: list[ServiceContainer] = field(default_factory=list)
    profiles: tuple[str, ...] = ()
    addon: str = ""
    # The node it runs on; empty on a single host.
    node: str = ""

    @property
    def health(self) -> ServiceHealth:
        return worst(c.health for c in self.containers)

    @property
    def summary(self) -> str:
        """Short human-readable verdict for the module header row."""
        total = len(self.containers)
        missing = sum(1 for c in self.containers if c.health == ServiceHealth.MISSING)
        stopped = sum(1 for c in self.containers if c.health == ServiceHealth.STOPPED)
        if missing == total and total:
            return gettext("not deployed")
        if missing and stopped:
            return gettext("%(count)s of %(total)s containers missing or stopped") % {
                "count": missing + stopped,
                "total": total,
            }
        if missing:
            return gettext("%(count)s of %(total)s containers not deployed") % {
                "count": missing,
                "total": total,
            }
        if stopped:
            return gettext("%(count)s of %(total)s containers stopped") % {
                "count": stopped,
                "total": total,
            }
        if self.health == ServiceHealth.UNHEALTHY:
            return gettext("healthcheck failing")
        if self.health == ServiceHealth.STARTING:
            return gettext("starting")
        if self.health == ServiceHealth.COMPLETED:
            return gettext("completed")
        return ngettext("%(total)s container", "%(total)s containers", total) % {"total": total}


@dataclass
class ServiceGroup:
    """One Compose profile, as something the operator can act on.

    Health is aggregated over the whole group rather than per module, because
    that is the granularity `papaia-ctl start`/`stop` work at: a group is up
    only if everything it brings up is up.
    """

    name: str
    modules: tuple[str, ...]
    containers: int
    health: ServiceHealth
    selectable: bool = True


@dataclass(frozen=True)
class NodeHealth:
    """Whether a node answered the core's `status`, and with which release."""

    name: str
    reachable: bool
    reason: str = ""
    version: str = ""


@dataclass
class StackSnapshot:
    """One reading of the whole host, split into the parts this manager owns.

    `running_projects` covers *every* Compose project on the host, not just the
    two sections above: `/addons` uses it to tell an installed add-on from a
    running one, including add-ons that are not in the deployment manifest.
    """

    core: list[ServiceModule] = field(default_factory=list)
    addons: list[ServiceModule] = field(default_factory=list)
    running_projects: set[str] = field(default_factory=set)
    groups: list[ServiceGroup] = field(default_factory=list)
    # Every node of a distributed installation, in the core's order; empty on a single host.
    nodes: list[NodeHealth] = field(default_factory=list)
    # Why there is no reading, for the operator: the gate does not answer or refused.
    docker_problem: str = ""

    @property
    def unreachable_nodes(self) -> list[NodeHealth]:
        return [node for node in self.nodes if not node.reachable]


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------


def worst(values: Iterable[ServiceHealth]) -> ServiceHealth:
    """Return the most severe health value, ignoring completed one-shots.

    A finished `Exited (0)` container says nothing about whether its module is
    serving traffic, so it must not outrank the long-running container next to
    it -- `localai` is model-init plus the inference engine, and only the
    second one matters. When *everything* has completed there is nothing left
    to fall back on, and the group is reported as completed.

    An empty input is `UNKNOWN`: it means Docker told us nothing, not that
    everything is fine.
    """
    items = list(values)
    if not items:
        return ServiceHealth.UNKNOWN
    serving = [v for v in items if v != ServiceHealth.COMPLETED]
    if not serving:
        return ServiceHealth.COMPLETED
    return min(serving, key=lambda v: _SEVERITY[v])


def overall_health(modules: list[ServiceModule]) -> ServiceHealth:
    """Worst module status across a section -- what a header pill shows."""
    return worst(m.health for m in modules)


def count_by_health(modules: list[ServiceModule]) -> dict[ServiceHealth, int]:
    """Number of modules per health value, for the summary row."""
    counts = dict.fromkeys(ServiceHealth, 0)
    for module in modules:
        counts[module.health] += 1
    return counts


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def derive_health(state: str, status_text: str) -> ServiceHealth:
    """Map Docker's state plus status text onto a health value.

    `state` is the machine-readable field (`running`, `exited`, ...); the
    healthcheck result only appears in the human-readable `status_text`, as
    one of `(healthy)`, `(unhealthy)` or `(health: starting)`.
    """
    if state == "running":
        if "(unhealthy)" in status_text:
            return ServiceHealth.UNHEALTHY
        if "(health: starting)" in status_text:
            return ServiceHealth.STARTING
        # `(healthy)` or no healthcheck defined at all.
        return ServiceHealth.HEALTHY
    if state == "created":
        return ServiceHealth.STARTING
    if state == "restarting":
        # A crash loop keeps flipping back to `running`; reporting it as
        # starting would let a container that never stays up look fine.
        return ServiceHealth.UNHEALTHY
    if state == "exited":
        match = _EXIT_CODE_RE.match(status_text)
        if match and match.group(1) == "0":
            return ServiceHealth.COMPLETED
        return ServiceHealth.STOPPED
    if state in ("paused", "dead", "removing"):
        return ServiceHealth.STOPPED
    logger.debug("unrecognised container state %r", state)
    return ServiceHealth.UNKNOWN


def parse_ps_line(line: str) -> tuple[str, str, ServiceContainer] | None:
    """Parse one `docker ps` line into (project, module, container).

    Returns None for a line that does not carry all eight fields, which is
    what a truncated read or an unexpected format change looks like.
    """
    parts = line.split("\t")
    if len(parts) != _PS_FIELD_COUNT:
        logger.debug("skipping unparseable docker ps line %r", line)
        return None

    name, state, status_text, project, service, module, role, ports = (
        p.strip() for p in parts
    )
    if not name:
        return None

    return (
        project,
        module_display_name(module),
        ServiceContainer(
            name=name,
            service=service or name,
            role=role,
            state=state,
            status_text=status_text,
            ports=_parse_ports(ports),
            health=derive_health(state, status_text),
        ),
    )


def parse_ps_output(output: str) -> dict[str, list[ServiceModule]]:
    """Group `docker ps` output by Compose project, then by module.

    Containers with no project label are collected under the empty string, so
    a caller that only knows about named projects drops them without having to
    special-case anything.

    Each project's modules come back worst first, ties broken by name so the
    list does not reshuffle between polls when nothing has changed.
    """
    grouped: dict[str, dict[str, ServiceModule]] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        parsed = parse_ps_line(line)
        if parsed is None:
            continue
        project, module_name, container = parsed
        modules = grouped.setdefault(project, {})
        modules.setdefault(module_name, ServiceModule(name=module_name)).containers.append(
            container
        )

    return {
        project: _worst_first(modules.values()) for project, modules in grouped.items()
    }


def merge_expected(
    modules: list[ServiceModule],
    expected: Iterable[ExpectedService],
    *,
    addon: str = "",
    invisible: bool = False,
) -> list[ServiceModule]:
    """Add a placeholder for every declared service Docker did not report.

    `invisible` says the reading could not have shown the project at all: the gate names
    only the installation's own project. Its placeholders read as unknown, not missing.

    Matching is by Compose service name, which is unique inside a project --
    that is why this works per project and not across the host: `paperless` and
    `paperless-connect` both define a service called `paperless-mcp`.

    A module that exists only in the target state is created here, which is what
    makes an enabled-but-never-started profile visible at all. Containers Docker
    reported that are *not* in the target state are left alone: they are running,
    which is a fact the page has no business hiding just because the manifest
    disagrees.
    """
    by_name = {m.name: m for m in modules}
    seen = {c.service for m in modules for c in m.containers}
    profiles: dict[str, set[str]] = {}

    for item in expected:
        # Collected for every declared service, including the ones Docker did
        # report: a running module is exactly the one an operator is most likely
        # to want to stop, and it would otherwise come back uncontrollable.
        profiles.setdefault(item.module, set()).update(item.profiles)
        if item.service in seen:
            continue
        module = by_name.get(item.module)
        if module is None:
            module = ServiceModule(name=item.module)
            by_name[item.module] = module
        module.containers.append(
            ServiceContainer(
                name="",
                service=item.service,
                role=item.role,
                state=_INVISIBLE_STATE if invisible else _MISSING_STATE,
                status_text=_INVISIBLE_STATUS_TEXT if invisible else _MISSING_STATUS_TEXT,
                health=ServiceHealth.UNKNOWN if invisible else ServiceHealth.MISSING,
            )
        )

    for module in by_name.values():
        module.containers.sort(key=lambda c: c.sort_key)
        module.profiles = tuple(sorted(profiles.get(module.name, ())))
        module.addon = addon
    return _worst_first(by_name.values())


def build_groups(modules: Iterable[ServiceModule]) -> list[ServiceGroup]:
    """Invert the modules' profile lists into the groups the page acts on.

    Derived from the merged modules rather than from the inventory directly, so
    that it can be recomputed after `apply_restart_policies` has had its say --
    a group whose only container turns out to be stopped rather than completed
    has to read as stopped too.

    A profile with no module behind it cannot appear here at all, which is the
    intended behaviour: an operator offered a group with nothing in it would
    rightly distrust the page.

    A native process is left out of its group: `papaia-ctl start` and `stop` act on
    containers, and a group whose health waited for a process they never start
    could not become healthy through them (`config.service.wait_healthy`).
    """
    members: dict[str, list[ServiceModule]] = {}
    for module in modules:
        for profile in module.profiles:
            members.setdefault(profile, []).append(module)

    def containers(found: list[ServiceModule]) -> list[ServiceContainer]:
        return [c for m in found for c in m.containers if not c.native]

    groups = [
        ServiceGroup(
            name=profile,
            modules=tuple(sorted(m.name for m in found)),
            containers=len(containers(found)),
            health=worst(c.health for c in containers(found)),
            selectable=profile not in (SELF_PROFILE, LINK_PROFILE),
        )
        for profile, found in members.items()
    ]
    return sorted(groups, key=lambda g: (_SEVERITY[g.health], g.name))


def apply_restart_policies(
    modules: list[ServiceModule], policies: Mapping[str, str]
) -> list[ServiceModule]:
    """Re-read completed containers in the light of their restart policy.

    `Exited (0)` is where a finished one-shot job and a service someone shut
    down look exactly alike. The restart policy separates them: a container
    Docker was told to keep alive has no business being gone, so its exit is
    an outage regardless of the code it exited with.

    A container missing from `policies` keeps its parsed value. That is the
    conservative direction -- when Docker gives no answer, an unfounded outage
    on the header pill is worse than a stopped container reading as completed.

    Returns the list re-sorted, since a container turning stopped can change
    where its module belongs.
    """
    for module in modules:
        for container in module.containers:
            if (
                container.health is ServiceHealth.COMPLETED
                and policies.get(container.name) in _SERVICE_RESTART_POLICIES
            ):
                container.health = ServiceHealth.STOPPED
    return _worst_first(modules)


def _worst_first(modules: Iterable[ServiceModule]) -> list[ServiceModule]:
    """Modules ordered worst first, ties broken by name.

    The name tiebreak keeps the list from reshuffling between polls when
    nothing has changed.
    """
    return sorted(modules, key=lambda m: (_SEVERITY[m.health], m.name))


def _parse_ports(raw: str) -> list[str]:
    """Published host ports, deduplicated and in the order Docker listed them.

    Docker reports the IPv4 and IPv6 binding of the same publish separately;
    showing `8000` once is the useful part.
    """
    seen: list[str] = []
    for match in _HOST_PORT_RE.finditer(raw):
        port = match.group(1)
        if port not in seen:
            seen.append(port)
    return seen


# ---------------------------------------------------------------------------
# Docker query
# ---------------------------------------------------------------------------


def compose_project(config_dir: str) -> str:
    """Compose project name of this deployment, from the core `.env`.

    Several papAIa environments can share a host (`papaia-dev`, `papaia-demo`,
    ...), so the project name is what keeps one manager from reporting on
    another environment's containers.
    """
    env = load_env_file(Path(config_dir) / ".env")
    return env.get("COMPOSE_PROJECT_NAME") or "papaia"


def _field(value: str) -> str:
    """One field of a line: Docker's text with any tab or line break folded to a space, so a
    label value cannot shift the fields after it or start a line of its own."""
    return _LINE_BREAKS_RE.sub(" ", value).strip()


def gate_ps_output(containers: Iterable[docker_gate.GateContainer]) -> str:
    """The gate's list as the lines `parse_ps_output` reads. The gate does not hand out
    published ports, so that field is empty."""
    lines = []
    for container in containers:
        labels = [container.labels.get(key, "") for key in _PS_LABELS]
        fields = (container.name, container.state, container.status, *labels, "")
        lines.append("\t".join(_field(f) for f in fields))
    return "\n".join(lines)


def query_containers(node: str | None = None) -> str | None:
    """Every container the gate shows, as `parse_ps_output` lines.

    Raises `docker_gate.GateError` when the gate does not answer or refuses: the caller
    reports why, instead of a stack that looks empty for no reason. Blocking.

    A node's containers are in the core's merged `status`, not here: `node` has no gate
    to reach and reads as "unknown" (None).
    """
    if node is not None:
        logger.debug("no container list for node %s", node)
        return None
    return gate_ps_output(docker_gate.default_client().list_containers())


def declared_restart_policies(
    modules: Sequence[ServiceModule], expected: Iterable[ExpectedService]
) -> dict[str, str]:
    """Restart policy per container name, as the Compose file declares it for its service.

    The gate does not hand out a container's host configuration, so the declaration is the
    source. A service declaring none has none, which Compose reads as `no`.
    """
    by_service = {item.service: item.restart for item in expected}
    return {
        c.name: by_service[c.service]
        for m in modules
        for c in m.containers
        if c.name and c.service in by_service
    }


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActiveAddon:
    name: str
    project: str
    path: Path


def active_addons(config_dir: str, workspace_dir: str) -> list[ActiveAddon]:
    """Every active add-on with its Compose project and its directory.

    The project name is `state.addon_project`: the one the add-on's entry records,
    or the directory's basename for an entry an earlier core wrote. That is what
    `lib/sh/addon.sh` pins with `docker compose -p` -- and what
    `state.compute_status` matches against. Deriving it the same way in both
    places is what keeps `/addons` and `/services` from disagreeing.

    `path` is absolute for everything papaia-ctl writes; a relative one is
    resolved against the workspace, the root the manifest is relative to.
    """
    deployment = load_deployment_yaml(config_dir)
    addons: list[ActiveAddon] = []
    for name, entry in deployment_addons_by_name(deployment).items():
        if not entry.get("active", False):
            continue
        raw_path = str(entry.get("path", ""))
        if not raw_path:
            continue
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path(workspace_dir) / path
        addons.append(ActiveAddon(name, addon_project(entry, name), path))
    return addons


def addon_services(addon: ActiveAddon, core_profiles: set[str]) -> list[ExpectedService]:
    return addon_inventory(
        str(addon.path), fallback_module=addon.name, core_profiles=core_profiles
    )


def addon_projects(config_dir: str, workspace_dir: str) -> dict[str, list[ExpectedService]]:
    """Compose project name to declared services, for every active add-on."""
    core_profiles = active_profiles(config_dir)
    return {
        addon.project: addon_services(addon, core_profiles)
        for addon in active_addons(config_dir, workspace_dir)
    }


def native_health(check: NativeCheck | None) -> ServiceHealth:
    """A native process's health from the doctor check: running or stopped, and unknown
    while there is no reading (or the check itself failed)."""
    if check is None or check.status not in ("pass", "warn"):
        return ServiceHealth.UNKNOWN
    return ServiceHealth.HEALTHY if check.running else ServiceHealth.STOPPED


def add_native(
    modules: list[ServiceModule],
    skipped: Iterable[ExpectedService],
    check: NativeCheck | None,
) -> list[ServiceModule]:
    """A row for every declared service that runs as a host process instead of a container.

    It joins the module the service is labelled with, so LocalAI's model-init job and the
    process read as one module, and takes its state from the doctor check. Nothing is
    reported missing for it: Docker has no container to report."""
    by_name = {m.name: m for m in modules}
    for item in skipped:
        module = by_name.get(item.module)
        if module is None:
            module = ServiceModule(name=item.module, profiles=tuple(sorted(item.profiles)))
            by_name[item.module] = module
        module.containers.append(
            ServiceContainer(
                name="",
                service=item.service,
                role=item.role,
                state=NATIVE_STATE,
                status_text=check.summary if check is not None else "",
                health=native_health(check),
            )
        )
        module.containers.sort(key=lambda c: c.sort_key)
    return _worst_first(by_name.values())


def build_snapshot(
    config_dir: str,
    workspace_dir: str,
    output: str,
    native_check: NativeCheck | None = None,
) -> StackSnapshot:
    """Turn one container list plus the declared state into a snapshot.

    Split out from `load_snapshot` so the whole merge is testable without a
    gate -- which is also the state CI runs in.

    With the native LocalAI runtime no `localai` container is expected; the
    process is listed in its place with the state `native_check` gives it.
    """
    by_project = parse_ps_output(output)
    running = {
        project
        for project, modules in by_project.items()
        if project
        and any(c.state == "running" for m in modules for c in m.containers)
    }

    core_project = compose_project(config_dir)
    skip = localai_runtime.skipped_services(config_dir)
    expected_core = core_inventory(workspace_dir, active_profiles(config_dir), skip)
    core = merge_expected(by_project.get(core_project, []), expected_core)
    core = apply_restart_policies(core, declared_restart_policies(core, expected_core))
    if skip:
        declared = core_inventory(workspace_dir, active_profiles(config_dir))
        core = add_native(core, [i for i in declared if i.service in skip], native_check)

    addons: list[ServiceModule] = []
    for project, expected in sorted(addon_projects(config_dir, workspace_dir).items()):
        live = by_project.get(project, [])
        merged = merge_expected(live, expected, addon=project, invisible=not live)
        addons.extend(apply_restart_policies(merged, declared_restart_policies(merged, expected)))

    return StackSnapshot(
        core=core, addons=addons, running_projects=running, groups=build_groups(core)
    )


def _module_from_report(entry: dict[str, Any]) -> ServiceModule:
    containers = []
    for raw in entry.get("containers") or []:
        if not isinstance(raw, dict):
            continue
        try:
            health = ServiceHealth(str(raw.get("health")))
        except ValueError:
            health = ServiceHealth.UNKNOWN
        containers.append(
            ServiceContainer(
                name=str(raw.get("name") or ""),
                service=str(raw.get("service") or ""),
                role=str(raw.get("role") or ""),
                state=str(raw.get("state") or ""),
                status_text=str(raw.get("status_text") or ""),
                ports=[str(p) for p in raw.get("host_ports") or []],
                health=health,
            )
        )
    addon = str(entry.get("compose_project") or "") if entry.get("kind") == "addon" else ""
    return ServiceModule(
        name=str(entry.get("name") or ""),
        containers=sorted(containers, key=lambda c: c.sort_key),
        profiles=tuple(str(p) for p in entry.get("profiles") or []),
        addon=addon,
        node=str(entry.get("node") or ""),
    )


def parse_status_report(text: str) -> StackSnapshot:
    """A distributed installation's snapshot, from the core's merged `status --json`.

    The core has already asked every node and said which node each module runs on. It is
    the same picture `build_snapshot` draws from `docker ps`, which on this path could
    only see the controller. Raises ValueError on an answer that is not a report.
    """
    document = json.loads(text)
    if not isinstance(document, dict) or not isinstance(document.get("modules"), list):
        raise ValueError("not a status report")
    modules = [_module_from_report(m) for m in document["modules"] if isinstance(m, dict)]
    core = [m for m in modules if not m.addon]
    addons = [m for m in modules if m.addon]
    running = {
        str(entry.get("compose_project"))
        for entry in document["modules"]
        if isinstance(entry, dict)
        and entry.get("compose_project")
        and any(
            isinstance(c, dict) and c.get("state") == "running"
            for c in entry.get("containers") or []
        )
    }
    nodes = [
        NodeHealth(
            name=str(entry.get("name") or ""),
            reachable=bool(entry.get("reachable")),
            reason=str(entry.get("reason") or ""),
            version=str(entry.get("papaia_version") or ""),
        )
        for entry in document.get("nodes") or []
        if isinstance(entry, dict)
    ]
    return StackSnapshot(
        core=_worst_first(core),
        addons=_worst_first(addons),
        running_projects=running,
        groups=build_groups(core),
        nodes=nodes,
    )


def query_status(config_dir: str, workspace_dir: str) -> str | None:
    """The core's merged `status --json --addons`, or None when it gave none."""
    from app.core import ctl  # noqa: PLC0415 - ctl imports this module

    command = [
        "python3",
        "-m",
        "lib.cli",
        "--repo-root",
        str(Path(workspace_dir) / "papaia"),
        "--config-dir",
        config_dir,
        "status",
        "--json",
        "--addons",
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_STATUS_TIMEOUT_SECONDS,
            env=ctl._py_env(workspace_dir, config_dir),  # noqa: SLF001
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("the core's status did not answer: %s", exc)
        return None
    if result.returncode != 0:
        logger.warning("the core's status failed with exit %s", result.returncode)
        return None
    return result.stdout


def _load_distributed(config_dir: str, workspace_dir: str) -> StackSnapshot:
    """One reading of every node. Asking them is an SSH round trip each, so only one such
    reading runs at a time and whoever waited for it uses its result."""
    global _CACHE, _STATUS_FAILED_AT

    with _STATUS_LOCK:
        now = time.monotonic()
        if _CACHE is not None and now - _CACHE[0] < _STATUS_TTL_SECONDS:
            return _CACHE[1]
        failed_at = _STATUS_FAILED_AT
        if failed_at is not None and now - failed_at < _STATUS_FAILURE_TTL_SECONDS:
            return StackSnapshot()
        output = query_status(config_dir, workspace_dir)
        try:
            if output is None:
                raise ValueError("no answer")
            snapshot = parse_status_report(output)
        except ValueError as exc:
            logger.warning("the core's status is unreadable: %s", exc)
            _STATUS_FAILED_AT = time.monotonic()
            return StackSnapshot()
        _STATUS_FAILED_AT = None
        _CACHE = (time.monotonic(), snapshot)
        return snapshot


def _node_section(core: list[ServiceModule], addons: list[ServiceModule]) -> list[ServiceModule]:
    """The core first, then the add-ons a project at a time: the page puts one set of add-on
    buttons on the first module of a project, which only works with its modules together."""
    projects: dict[str, int] = {}
    ordered = _worst_first(addons)
    return [
        *_worst_first(core),
        *sorted(ordered, key=lambda m: projects.setdefault(m.addon, len(projects))),
    ]


def modules_by_node(snapshot: StackSnapshot) -> list[tuple[str, list[ServiceModule], int]]:
    """(node, its modules, its groups) for every node that runs any, in the order of the
    nodes."""
    modules = [*snapshot.core, *snapshot.addons]
    order = [node.name for node in snapshot.nodes]
    order += sorted({m.node for m in modules} - set(order))
    sections = []
    for name in order:
        core = [m for m in snapshot.core if m.node == name]
        addons = [m for m in snapshot.addons if m.node == name]
        if core or addons:
            sections.append((name, _node_section(core, addons), len(build_groups(core))))
    return sections


def group_owners(snapshot: StackSnapshot, groups: Iterable[str]) -> dict[str, list[str]]:
    """The groups per node that runs them. A group no module places, for instance on a node
    that does not answer, is listed under "": the core decides where it runs."""
    owners: dict[str, list[str]] = {}
    for group in sorted(set(groups)):
        nodes = sorted({m.node for m in snapshot.core if group in m.profiles and m.node})
        for node in nodes or [""]:
            owners.setdefault(node, []).append(group)
    return owners


# (monotonic timestamp, snapshot). One manager process serves one deployment,
# so a single entry is all this ever needs.
_CACHE: tuple[float, StackSnapshot] | None = None
_STATUS_FAILED_AT: float | None = None


def load_snapshot(config_dir: str, workspace_dir: str) -> StackSnapshot:
    """The whole stack as it is and as it should be, cached for the TTL.

    Blocking: call it from a thread, the way the routers do.
    """
    global _CACHE

    now = time.monotonic()
    if _CACHE is not None and now - _CACHE[0] < _CACHE_TTL_SECONDS:
        return _CACHE[1]

    from app.core import nodes  # noqa: PLC0415 - nodes imports ctl, which imports this module

    if nodes.is_distributed(config_dir):
        return _load_distributed(config_dir, workspace_dir)

    # A failed query keeps no cache entry: the next request should retry rather
    # than pin "unknown" in place for the TTL. It also returns *nothing* rather
    # than the declared state -- reporting every service as missing because the
    # gate was unreachable would invent an outage out of ignorance.
    try:
        output = query_containers()
    except docker_gate.GateError as exc:
        logger.info("no container list: %s", exc.message)
        return StackSnapshot(docker_problem=exc.message)
    except ValueError as exc:
        # DOCKER_GATE_URL is not an address the manager accepts.
        logger.warning("no container list: %s", exc)
        return StackSnapshot(docker_problem=str(exc))
    if output is None:
        return StackSnapshot()

    snapshot = build_snapshot(config_dir, workspace_dir, output, _native_check(config_dir))
    _CACHE = (now, snapshot)
    return snapshot


def _native_check(config_dir: str) -> NativeCheck | None:
    """The last doctor reading of the native LocalAI, without running one: the host reading
    is kept fresh by the pages that poll it (`host_health.ensure_fresh`). None for the
    container runtime, and while there is no reading to show."""
    if not localai_runtime.is_native(config_dir):
        return None
    from app.core import host_health  # noqa: PLC0415 - host_health imports this module

    health = host_health.cached_host_health()
    return health.localai if health is not None else None


def invalidate_snapshot() -> None:
    """Drop the cached reading because something just changed Docker state.

    The TTL exists to keep polled views from forking a subprocess per request,
    not to defer known-stale data. Every papaia-ctl run goes through
    `core.ctl`, which calls this when the subprocess exits -- so an add-on that
    was just started reads as running immediately instead of up to five seconds
    later, both on the services page and in `compute_status`.
    """
    global _CACHE, _STATUS_FAILED_AT

    _CACHE = None
    _STATUS_FAILED_AT = None
