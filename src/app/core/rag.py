"""The optional RAG system of the core, as far as the manager shows it.

The core's `rag` Compose profile starts Qdrant, an MCP server in front of it and
the ingest service. The manager learns about it from the core `.env`: whether `rag`
is in `COMPOSE_PROFILES`, and the browser URL the core stores next to it for the Qdrant
dashboard. The pages of the RAG category additionally read the RAG module's own `.env`
(see `rag_backend`).

It deliberately does not test whether the URL key exists. The core derives and keeps
it while the profile is off, so its presence says nothing about whether the
system is installed. A core without the profile (1.4.0 and older) yields nothing,
which keeps the manager independent of the core release.

Three surfaces use this module:

* the dashboard, through `with_rag_tiles`, which adds a computed tile group at
  render time. Nothing is written to `tiles.yaml`: seeding would never reach an
  existing deployment, and a placeholder that cannot be resolved makes every save
  in the tile editor fail validation. The trade-off is that this tile cannot be
  reordered or removed in the editor. Only the Qdrant dashboard has a tile: the
  ingester's own interface is replaced by the manager's pages, so it has none.
* the sidebar, through `rag_active`, behind the `rag_enabled` template global: the
  RAG category holds pages of the manager and no link out.
* the pages of the category, through `rag_backend` (the two system collections and
  the operator role), `rag_secrets` (the stack's Qdrant api-key, the secret of the
  ingester's connection store and its REST token) and the helpers for the ingester's
  settings, read from the RAG module's own `.env`.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from app.core.envfile import load_env_file
from app.core.inventory import profiles_in
from app.core.tiles import Tile, TileGroup, WidgetTile, check_value, default_icon
from app.i18n import gettext

RAG_PROFILE = "rag"

# Where the integrated Qdrant is, seen from the other services of the stack. This is the
# address the ingester has to use, so it is what the default connection stores. The
# manager may reach the same Qdrant elsewhere (`Settings.qdrant_url`); that never goes
# into the connection store, which the ingester reads.
INTEGRATED_URL = "http://qdrant:6333"

# Heading of the dashboard group, and of the sidebar category, which the template
# spells out itself.
GROUP_NAME = "RAG"


@dataclass(frozen=True)
class RagTile:
    """A web interface of the RAG system that has a tile on the dashboard."""

    tile_name: str
    href: str
    description: str


@dataclass(frozen=True)
class _Spec:
    tile_name: str
    env_key: str
    path: str
    description: str


# The Qdrant dashboard bypasses the MCP server's role checks, which is why its tile is
# administrator-only. The ingester has no entry: its jobs, runs and credentials are
# pages of the manager, so there is no second interface to point at.
_SPECS: tuple[_Spec, ...] = (
    _Spec(
        "Qdrant",
        "QDRANT_PUBLIC_URL",
        "/dashboard",
        "Vector database: REST API and dashboard (needs the api-key)",
    ),
)


def _tiles(env: Mapping[str, str]) -> list[RagTile]:
    if RAG_PROFILE not in profiles_in(env):
        return []
    tiles: list[RagTile] = []
    for spec in _SPECS:
        base = env.get(spec.env_key, "").strip().rstrip("/")
        if not base:
            continue
        href, problem = check_value(base + spec.path, {})
        if problem is not None:
            # Same rule as every other tile link: http(s) or site-relative. A value
            # the core could not have derived is dropped rather than rendered.
            continue
        tiles.append(RagTile(spec.tile_name, href, spec.description))
    return tiles


def rag_active(config_dir: str) -> bool:
    """Whether the core runs the RAG system, by its profile and nothing else.

    The sidebar category and the pages in it hang off this rather than off the URL key
    of a tile: a profile that is on with that key missing must not hide the pages, which
    need no URL.
    """
    return RAG_PROFILE in profiles_in(load_env_file(Path(config_dir) / ".env"))


# The RAG module's env file, relative to the config directory. The core renders it
# and hands it to the ingester as its `env_file`, so it is where an operator who
# changes one of these names writes the change.
_MODULE_ENV = Path("ai") / "rag" / ".env"

# Defaults of the services themselves. Both the MCP server and the ingester fall back
# to these when nothing is set, and the core passes none of them on, so they are what
# is in force on a stock install.
DEFAULT_META_COLLECTION = "_collection_meta"
DEFAULT_ACL_COLLECTION = "_rbac_acl"
DEFAULT_OPERATOR_ROLE = "qdrant-ingest-operator"

# The same setting under two names, one per service: the MCP server reads the first
# key of each pair and the ingester the second. The manager reads the MCP server's
# name first, because that is the side that evaluates the access roles it writes.
_META_KEYS = ("EMBEDDING_META_COLLECTION", "QI_EMBED_META_COLLECTION")
_ACL_KEYS = ("RBAC_ACL_COLLECTION", "QI_RBAC_ACL_COLLECTION")
_OPERATOR_KEY = "QI_OIDC_OPERATOR_ROLE"
_IDENTITY_KEY = "RBAC_IDENTITY_COLLECTIONS"
_IDENTITY_USER_CLAIM_KEY = "RBAC_IDENTITY_USER_CLAIM"
_IDENTITY_USER_FIELD_KEY = "RBAC_IDENTITY_USER_FIELD"
_API_KEY = "QDRANT_JWT_SECRET"
_CONNECTIONS_SECRET_KEY = "QI_CONNECTIONS_SECRET"
_INGEST_TOKEN_KEY = "QI_API_TOKEN"
_LOCAL_MOUNT_KEY = "QI_LOCAL_MOUNT"


@dataclass(frozen=True)
class RagBackend:
    """The names the RAG system's services agree on, whichever Qdrant they are applied to.

    The meta and ACL collections and the operator role are the same on every connection:
    the ingester writes its meta collection into each Qdrant it targets, and it names
    them from one setting.
    """

    meta_collection: str
    acl_collection: str
    operator_role: str
    # Findings the page shows as a banner, for example two names for one collection
    # that disagree. Never a secret.
    warnings: tuple[str, ...] = ()
    # The MCP server's identity collections (`RBAC_IDENTITY_COLLECTIONS`): names or glob
    # patterns of the collections it filters by the caller's persons and groups.
    identity_collections: tuple[str, ...] = ()
    # The token claim the MCP server matches against the payload field that lists a point's
    # persons (`RBAC_IDENTITY_USER_CLAIM`, `RBAC_IDENTITY_USER_FIELD`).
    identity_user_claim: str = "preferred_username"
    identity_user_field: str = "acl_users"

    @property
    def system_collections(self) -> frozenset[str]:
        return frozenset({self.meta_collection, self.acl_collection})

    def identity_configured(self, collection: str) -> bool:
        """Whether the MCP server's configuration filters `collection` by identity."""
        return any(fnmatchcase(collection, pattern) for pattern in self.identity_collections)


def _first_set(
    env: Mapping[str, str], keys: tuple[str, ...], default: str
) -> tuple[str, str | None]:
    """The first non-empty value among `keys`, and a warning if a later one differs."""
    values = [(key, env.get(key, "").strip()) for key in keys]
    set_values = [(key, value) for key, value in values if value]
    if not set_values:
        return default, None
    chosen_key, chosen = set_values[0]
    clash = next(((key, value) for key, value in set_values[1:] if value != chosen), None)
    if clash is None:
        return chosen, None
    return chosen, gettext(
        "%(first_key)s is %(first)r but %(second_key)s is %(second)r. The MCP server and the "
        "ingester must use the same name; the manager follows the first."
    ) % {
        "first_key": chosen_key,
        "first": chosen,
        "second_key": clash[0],
        "second": clash[1],
    }


def rag_backend(config_dir: str) -> RagBackend:
    """The RAG module's shared names, read from its `.env` at request time.

    A missing file or key is a normal state: every name has the services' own default.
    """
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    meta, meta_warning = _first_set(env, _META_KEYS, DEFAULT_META_COLLECTION)
    acl, acl_warning = _first_set(env, _ACL_KEYS, DEFAULT_ACL_COLLECTION)
    operator, _ = _first_set(env, (_OPERATOR_KEY,), DEFAULT_OPERATOR_ROLE)
    identity = tuple(
        part.strip()
        for part in env.get(_IDENTITY_KEY, "").split(",")
        if part.strip()
    )
    user_claim, _ = _first_set(env, (_IDENTITY_USER_CLAIM_KEY,), "preferred_username")
    user_field, _ = _first_set(env, (_IDENTITY_USER_FIELD_KEY,), "acl_users")
    return RagBackend(
        meta_collection=meta,
        acl_collection=acl,
        operator_role=operator,
        warnings=tuple(w for w in (meta_warning, acl_warning) if w),
        identity_collections=identity,
        identity_user_claim=user_claim,
        identity_user_field=user_field,
    )


@dataclass(frozen=True)
class RagSecrets:
    """The two secrets of the RAG module that the connections depend on.

    `api_key` is the integrated Qdrant's api-key; `connections_secret` derives the key
    that encrypts the api-keys in the ingester's connection store. Either may be empty,
    which the callers report instead of failing: a stack set up before the module
    existed has neither.
    """

    api_key: str = field(default="", repr=False)
    connections_secret: str = field(default="", repr=False)
    # The static bearer token of the ingester's REST control plane. The Embedding page
    # starts and watches runs with it.
    ingest_api_token: str = field(default="", repr=False)


def rag_secrets(config_dir: str) -> RagSecrets:
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    return RagSecrets(
        api_key=env.get(_API_KEY, "").strip(),
        connections_secret=env.get(_CONNECTIONS_SECRET_KEY, "").strip(),
        ingest_api_token=env.get(_INGEST_TOKEN_KEY, "").strip(),
    )


def ingest_timezone(config_dir: str) -> str:
    """The zone the ingester schedules in when a job and the catalog name none: `QI_TIMEZONE`.

    It is the ingester's setting and not the manager container's `TZ`: a schedule without a
    zone of its own fires by the ingester's clock, whatever this machine's is.
    """
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    return env.get("QI_TIMEZONE", "").strip() or "UTC"


def connect_service_account(config_dir: str) -> str:
    """The service account the ingester reads its registry accounts with: `QI_CONNECT_CLIENT_ID`
    of the RAG module's `.env`, else the ingester's default `svc-rag-ingest`."""
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    return env.get("QI_CONNECT_CLIENT_ID", "").strip() or "svc-rag-ingest"


def docling_configured(config_dir: str) -> bool | None:
    """Whether the ingester has a Docling service: `QI_DOCLING_URL` of the RAG module's `.env`,
    which the core writes with its profile `rag-docling` and an operator can point elsewhere.

    None while the core's RAG system is off: an ingester installed another way (the add-on)
    has settings this file does not hold, so nothing is known about it."""
    if not rag_active(config_dir):
        return None
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    return bool(env.get("QI_DOCLING_URL", "").strip())


CREDENTIAL_PREFIX = "QI_SECRET_"


def environment_credentials(config_dir: str) -> frozenset[str]:
    """The credentials defined in the RAG module's `.env`: `QI_SECRET_*` with a value.

    The ingester gets that file as its environment (`env_file`), so these names resolve for
    its jobs. They are read-only from here: the manager lists them and never writes them.
    """
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    return frozenset(
        name for name, value in env.items() if name.startswith(CREDENTIAL_PREFIX) and value.strip()
    )


@dataclass(frozen=True)
class DocumentsDir:
    """The folder the ingester reads its `local` sources from, as the manager can use it.

    `path` is None when the manager cannot use it, and `reason` says why. A folder the
    manager can see but not write still lets files be picked (`writable` is False): only
    the upload area needs to write.
    """

    path: Path | None
    reason: str = ""
    writable: bool = False


def _inside(path: Path, base: Path) -> bool:
    try:
        return path.resolve().is_relative_to(base.resolve())
    except OSError:
        return False


def documents_dir(config_dir: str, workspace_dir: str = "") -> DocumentsDir:
    """The ingester's documents folder (`/data/local` in its container), seen from here.

    The core mounts `${QI_LOCAL_MOUNT:-$PAPAIA_CONFIG_DIR/ai/rag/documents}` into the
    ingester, and `QI_LOCAL_MOUNT` is a host path. The manager sees the host only through
    the config and workspace directories it mounts at their own paths, so a value outside
    them is a folder it has no way to reach: that is reported, not guessed at.
    """
    env = load_env_file(Path(config_dir) / _MODULE_ENV)
    default = Path(config_dir) / "ai" / "rag" / "documents"
    mount = env.get(_LOCAL_MOUNT_KEY, "").strip()
    chosen = default
    if mount:
        if "$" in mount:
            return DocumentsDir(
                None,
                gettext(
                    "%(key)s in ai/rag/.env contains a variable, which the manager does "
                    "not expand. Write the folder out in full."
                )
                % {"key": _LOCAL_MOUNT_KEY},
            )
        chosen = Path(mount)
        visible = [Path(config_dir), *([Path(workspace_dir)] if workspace_dir else [])]
        if not any(_inside(chosen, base) for base in visible):
            return DocumentsDir(
                None,
                gettext(
                    "%(key)s points to %(mount)s, which the manager cannot see: it "
                    "mounts only its configuration and workspace directories. Embedding from the "
                    "manager needs the documents folder inside one of them."
                )
                % {"key": _LOCAL_MOUNT_KEY, "mount": mount},
            )
    if not chosen.is_dir():
        return DocumentsDir(
            None,
            gettext(
                "The documents folder %(chosen)s does not exist. Create it (the stack's setup "
                "does when the RAG system is chosen) and start the RAG services again."
            ) % {"chosen": chosen},
        )
    return DocumentsDir(chosen, writable=os.access(chosen, os.W_OK))


def _same_target(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def with_rag_tiles(groups: list[TileGroup], env: Mapping[str, str]) -> list[TileGroup]:
    """`groups` plus the computed RAG tiles, when the `rag` profile is active.

    A tile the operator already created for the same service wins, matched by name
    or by link, so nothing is shown twice. Tiles go into a group the operator named
    "RAG" if there is one, otherwise into a group of their own at the end. The input
    is not modified.
    """
    offered = _tiles(env)
    if not offered:
        return groups

    # Links only: a widget is not another way to reach Qdrant, so it never stands in for the tile.
    shown = [tile for group in groups for tile in group.tiles if isinstance(tile, Tile)]
    names = {tile.name.casefold() for tile in shown}
    tiles: list[Tile | WidgetTile] = [
        Tile(
            name=item.tile_name,
            href=item.href,
            description=item.description,
            icon=default_icon(item.tile_name),
            visibility="admin",
        )
        for item in offered
        if item.tile_name.casefold() not in names
        and not any(_same_target(item.href, tile.href) for tile in shown)
    ]
    if not tiles:
        return groups

    for index, group in enumerate(groups):
        if group.name.casefold() == GROUP_NAME.casefold():
            merged = TileGroup(name=group.name, tiles=[*group.tiles, *tiles])
            return [*groups[:index], merged, *groups[index + 1 :]]
    return [*groups, TileGroup(name=GROUP_NAME, tiles=tiles)]
