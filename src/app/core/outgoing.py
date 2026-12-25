"""Which services of this installation can reach the outside, and where to.

Two sources, both read only:

- **The exit.** papaia-egress lets a service reach exactly what its allow list names. The core
  renders the lists into `infra/egress/egress.json` (`papaia.egress/1`, core docs/egress.md);
  the proxy reads the same file, so what stands here is what it enforces.
- **The networks.** A service leaves the stack past the exit when one of its networks has a way
  out, which every Compose network has unless it is `internal: true`. That is read from the
  Compose files of the core and of the active add-ons and from the generated overrides. No list
  limits such a service, and nothing here knows what it connects to.

The second half errs on the side of naming a service: a network that no file declares as internal
counts as open, and so does a network mode other than `none`. A file that cannot be read is
reported, since the services in it are missing from the answer.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.envfile import load_env_file
from app.core.inventory import (
    ExpectedService,
    active_profiles,
    core_inventory,
    include_paths,
    load_compose,
)
from app.core.services import active_addons, addon_services

logger = logging.getLogger(__name__)

CONFIG_FILE = Path("infra") / "egress" / "egress.json"
CONFIG_FORMAT = "papaia.egress/1"
# The proxy itself: its way out is the exit.
EXIT_SERVICE = "papaia-egress"
_MAX_BYTES = 4 * 1024 * 1024
# ${NAME}, ${NAME:-default}, ${NAME-default}, ${NAME:?message}
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])([^}]*))?\}")


# ── the exit ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Source:
    """One allow list: what `name` may reach through the exit."""

    name: str
    targets: tuple[str, ...]
    # Addresses of the company network the operator opened for it.
    internal: tuple[str, ...]


@dataclass(frozen=True)
class Protected:
    name: str
    hosts: tuple[str, ...]


@dataclass(frozen=True)
class Exit:
    # ok | absent (no file: a core without the exit, or never rendered) | unreadable
    state: str
    sources: tuple[Source, ...] = ()
    protected: tuple[Protected, ...] = ()
    # host:port of the company's proxy, without its user name.
    upstream: str | None = None


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError("a list of strings is expected")
    return tuple(value)


def _host_port(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _targets(rules: object) -> tuple[str, ...]:
    if not isinstance(rules, list):
        raise ValueError("a list of targets is expected")
    found = []
    for rule in rules:
        host, ports = rule["host"], rule["ports"]
        if not isinstance(host, str) or not isinstance(ports, list):
            raise ValueError("a target has a host and ports")
        found += [_host_port(host, int(port)) for port in ports]
    return tuple(found)


def read_exit(config_dir: str) -> Exit:
    """The allow lists as the proxy has them. A file it could not use is `unreadable` as a
    whole: half a list would look like a complete one."""
    path = Path(config_dir) / CONFIG_FILE
    try:
        if path.stat().st_size > _MAX_BYTES:
            raise ValueError("too large")
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["format"] != CONFIG_FORMAT:
            raise ValueError(f"format {data['format']!r}")
        upstream = data.get("upstream")
        return Exit(
            "ok",
            sources=tuple(
                sorted(
                    (
                        Source(str(s["name"]), _targets(s["allow"]), _strings(s["internal"]))
                        for s in data["sources"]
                    ),
                    key=lambda source: source.name,
                )
            ),
            protected=tuple(
                Protected(str(p["name"]), _strings(p["hosts"])) for p in data["protected"]
            ),
            upstream=_host_port(str(upstream["host"]), int(upstream["port"])) if upstream else None,
        )
    except FileNotFoundError:
        return Exit("absent")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        logger.warning("%s cannot be read: %s", CONFIG_FILE, type(exc).__name__)
        return Exit("unreadable")


# ── the networks ────────────────────────────────────────────────────────────


@dataclass
class _Project:
    """One Compose project: its files in the order Compose merges them."""

    name: str
    expected: list[ExpectedService]
    env: Mapping[str, str]
    documents: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class Direct:
    """The services of one module that can leave past the exit."""

    module: str
    services: tuple[str, ...]


@dataclass(frozen=True)
class DirectView:
    modules: tuple[Direct, ...]
    # Files that could not be read; the services in them are missing.
    unread: tuple[str, ...]


def _resolved(value: str, env: Mapping[str, str]) -> str:
    def one(match: re.Match[str]) -> str:
        found = env.get(match[1])
        operator = match[2] or ""
        if found is None or (not found and operator.startswith(":")):
            return match[3] or "" if operator.endswith("-") else ""
        return found

    return _VARIABLE.sub(one, value)


def _networks(document: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    declared = document.get("networks")
    if not isinstance(declared, dict):
        return {}
    return {str(k): v if isinstance(v, dict) else {} for k, v in declared.items()}


def _real_name(project: _Project, key: str, body: Mapping[str, Any]) -> str:
    """The Docker network behind a key of a Compose file."""
    name = body.get("name")
    if isinstance(name, str):
        return _resolved(name, project.env)
    return key if body.get("external") else f"{project.name}_{key}"


def _is_true(value: object) -> bool:
    """Only what Compose certainly reads as true; a variable is not resolved here."""
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _closed_networks(projects: Iterable[_Project]) -> set[str]:
    """The networks the project that creates them declares as internal, everywhere it does."""
    closed: set[str] = set()
    opened: set[str] = set()
    for project in projects:
        for document in project.documents:
            for key, body in _networks(document).items():
                if not body.get("external"):
                    name = _real_name(project, key, body)
                    (closed if _is_true(body.get("internal")) else opened).add(name)
    return closed - opened


def _attached(project: _Project, service: str) -> set[str] | None:
    """The Docker networks of a service over all files; None where it is not known to be on
    networks of its own (`network_mode`)."""
    names: set[str] = set()
    keys: dict[str, str] = {}
    for document in project.documents:
        for key, body in _networks(document).items():
            keys[key] = _real_name(project, key, body)
    for document in project.documents:
        services = document.get("services")
        declared = services.get(service) if isinstance(services, dict) else None
        if not isinstance(declared, dict):
            continue
        mode = declared.get("network_mode")
        if mode == "none":
            return set()
        if mode is not None:
            return None
        listed = declared.get("networks")
        if isinstance(listed, dict | list):
            names |= {keys.get(str(key), f"{project.name}_{key}") for key in listed}
    return names or {f"{project.name}_default"}


def _read(paths: Iterable[Path], unread: list[str]) -> list[dict[str, Any]]:
    documents = []
    for path in paths:
        document = load_compose(path)
        if document is None:
            unread.append(path.name if path.parent.name == "overrides" else str(path))
        else:
            documents.append(document)
    return documents


def _overrides(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.iterdir() if p.suffix in (".yml", ".yaml") and p.is_file())
    except OSError:
        return []


def _projects(config_dir: str, workspace_dir: str, unread: list[str]) -> list[_Project]:
    env = load_env_file(Path(config_dir) / ".env")
    overrides = Path(config_dir) / "overrides"
    root = Path(workspace_dir) / "papaia" / "src" / "docker-compose.yml"
    documents = _read([root], unread)
    fragments = include_paths(documents[0], root.parent) if documents else []
    core = _Project(
        env.get("COMPOSE_PROJECT_NAME") or env.get("PAPAIA_PROJECT") or "papaia",
        core_inventory(workspace_dir, active_profiles(config_dir)),
        env,
        documents + _read([*fragments, *_overrides(overrides)], unread),
    )
    projects = [core]
    for addon in active_addons(config_dir, workspace_dir):
        try:
            own = load_env_file(addon.path / ".env")
        except (OSError, UnicodeDecodeError):
            own = {}
        # The files the core generates for an add-on are named after it.
        generated = [
            p for p in _overrides(overrides / "addons")
            if p.name.startswith(f"docker-compose.{addon.name}-")
        ]  # fmt: skip
        projects.append(
            _Project(
                addon.project,
                addon_services(addon, active_profiles(config_dir)),
                {**env, **own},
                _read([addon.path / "docker-compose.yml", *generated], unread),
            )
        )
    return projects


def read_direct(config_dir: str, workspace_dir: str) -> DirectView:
    """The services that can leave the stack past the exit, by module."""
    unread: list[str] = []
    projects = _projects(config_dir, workspace_dir, unread)
    closed = _closed_networks(projects)
    modules: dict[str, set[str]] = {}
    for project in projects:
        for item in project.expected:
            if item.service == EXIT_SERVICE:
                continue
            networks = _attached(project, item.service)
            if networks is None or networks - closed:
                modules.setdefault(item.module, set()).add(item.service)
    return DirectView(
        tuple(Direct(name, tuple(sorted(found))) for name, found in sorted(modules.items())),
        tuple(unread),
    )
