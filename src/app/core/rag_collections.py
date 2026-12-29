"""Qdrant collections of the RAG system, and the Keycloak roles that may use them.

The storage is the one `qdrant-mcp-rbac` defines, so the MCP server enforces what the
manager writes without any change on its side. Two system collections are involved,
named by `RagBackend` (the defaults are the services' own):

* the ACL collection (`_rbac_acl`): one point per (role, collection). The id is
  `uuid5(ACL_NAMESPACE, "<role>|<collection>")`, the vector `[0.0]` and the payload
  `{role, collection, access, doc_policy}`, with `access` one of `r`, `rw` and `m`.
  `m` is global manage: the MCP server returns a manage token for any role that holds
  one, whatever the `collection` field says, and `*` is only the convention. The
  collection carries a keyword index on `role`.
* the meta collection (`_collection_meta`): one point per data collection that the
  ingester and the MCP server read to embed a text query with the right model. The id
  is `uuid5(META_NAMESPACE, "<collection>")`, the vector `[0.0]` and the payload
  `{collection, embedding_model, vector_dimension}`. It holds no roles. The manager adds
  `data_class`, the class of the platform's scale the content of the collection belongs
  to (qdrant-mcp-rbac refuses it to a caller whose route class is lower); a point without
  the field is a collection of class `internal`.

Both namespaces and both payload shapes are pinned by tests against literals taken
from `qdrant-mcp-rbac`, because nothing on that side pins them: a changed namespace
would silently orphan every point.

Things worth knowing when touching this:

* Nothing cascades in Qdrant. Deleting a collection leaves its meta point and its
  grants behind, and the ids are deterministic, so re-creating the name would revive
  the old grants. `delete` removes all three.
* A grant the MCP server cannot parse is skipped without a word, so a payload that
  does not match exactly is a grant that silently does not exist.
* `qdrant-ingest` writes the meta point of a collection at the end of its first run
  and refuses a run whose model differs from a recorded one. A collection created here
  without a model therefore stays open to any model until the ingester has run.
* The data class is written into the meta point together with every field the point
  already holds, so what the ingester and the MCP server recorded stays as it is. A
  collection without a model gets a meta point of its own only for a class other than
  `internal`. Lowering the class is refused unless the caller confirms it.
* The MCP server caches the ACL for `RBAC_ACL_COLLECTION`'s TTL (60 s by default), so
  a change reaches it within about a minute.
* The role of the ingest operator always has access to everything: it is not listed
  per collection and cannot be removed, and a global `m` grant is kept for it.
* The store works against one Qdrant, whichever connection that is. The names of the two
  system collections and the operator role are the same on every connection, and the
  MCP server of the stack enforces the roles on the integrated Qdrant only; on another
  connection they are stored all the same, and the page says so (`roles_enforced`).
"""
from __future__ import annotations

import asyncio
import re
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from app.core import data_classes
from app.core.qdrant import QdrantClient, QdrantError, QdrantUnavailable, collection_path
from app.core.rag import RagBackend
from app.i18n import gettext as _

META_NAMESPACE = uuid.UUID("9e3a5c2f-8b7d-4f1e-a6b3-2d8c9e4f1a02")
ACL_NAMESPACE = uuid.UUID("8c9f3b0e-4a5d-4d0a-9f1e-7d6c5b2a1f00")

# The collection field of a global grant. Only a convention on the MCP server's side.
GLOBAL_COLLECTION = "*"
GLOBAL_ACCESS = "m"
# What can be set per collection. `m` is global, so it is never offered here.
ACCESS_LEVELS = ("r", "rw")

# The vector of a meta or ACL point is a placeholder that is never searched.
_PLACEHOLDER_VECTOR = [0.0]

# The payload indexes `qdrant-ingest` creates on every collection it writes
# (`store/indexes.py`): `list_documents` of the MCP server needs `source`.
PAYLOAD_INDEX_FIELDS = (
    "source",
    "ingest_job",
    "ingest_run",
    "acl_tags",
    "acl_users",
    "acl_groups",
)

SCROLL_PAGE_SIZE = 256
MAX_VECTOR_SIZE = 65_536
MAX_NAME_LENGTH = 255
DETAIL_CONCURRENCY = 8

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}")


def meta_point_id(collection: str) -> str:
    return str(uuid.uuid5(META_NAMESPACE, collection))


def acl_point_id(role: str, collection: str) -> str:
    return str(uuid.uuid5(ACL_NAMESPACE, f"{role}|{collection}"))


class InvalidInput(ValueError):  # noqa: N818 - reads as the answer it becomes: a 422
    """The request names something that cannot be stored."""


class CollectionExists(Exception):  # noqa: N818
    """A collection of that name already exists."""


class CollectionNotFound(Exception):  # noqa: N818
    """No collection of that name exists."""


class LoweringNotConfirmed(Exception):  # noqa: N818 - reads as the answer it becomes: a 409
    """The data class would go down, and the caller did not confirm it."""

    def __init__(self, current: str, wanted: str) -> None:
        super().__init__(f"{current} -> {wanted}")
        self.current = current
        self.wanted = wanted


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _has_control_character(value: str) -> bool:
    return any(unicodedata.category(char).startswith("C") for char in value)


def validate_collection_name(name: str, system: frozenset[str] = frozenset()) -> str:
    """A name for a new collection.

    No leading underscore (the services reserve it for their own collections), no
    path characters, and never one of the configured system collections.
    """
    if not _NAME_RE.fullmatch(name):
        raise InvalidInput(
            _(
                "A collection name starts with a letter or digit and contains only letters, "
                "digits, '.', '_' and '-' (at most %(MAX_NAME_LENGTH)s characters)."
            ) % {"MAX_NAME_LENGTH": MAX_NAME_LENGTH}
        )
    if name in system:
        raise InvalidInput(_("%(name)r is a system collection.") % {"name": name})
    return name


def _existing_name(name: str, system: frozenset[str]) -> str:
    """A name that refers to a collection that is already there.

    Looser than `validate_collection_name`: the ingester and other tools create names
    this page would not, and those still have to be manageable.
    """
    if not name or len(name) > MAX_NAME_LENGTH or _has_control_character(name):
        raise InvalidInput(_("Not a valid collection name."))
    if name in system:
        raise InvalidInput(_("%(name)r is a system collection.") % {"name": name})
    return name


def validate_vector_size(size: int) -> int:
    if not 1 <= size <= MAX_VECTOR_SIZE:
        raise InvalidInput(_(
            "The vector size must be between 1 and %(MAX_VECTOR_SIZE)s."
        ) % {"MAX_VECTOR_SIZE": MAX_VECTOR_SIZE})
    return size


def validate_embedding_model(model: str | None) -> str | None:
    """The model name, or None for "not known yet" (the ingester records it)."""
    value = (model or "").strip()
    if not value:
        return None
    if len(value) > MAX_NAME_LENGTH or _has_control_character(value):
        raise InvalidInput(_("Not a valid embedding model name."))
    return value


def validate_data_class(value: str) -> str:
    """A class of the platform's scale, exactly as the kit spells it; nothing is normalised."""
    if not data_classes.is_known(value):
        raise InvalidInput(
            _("%(value)r is not a data class; use one of %(classes)s.")
            % {"value": value, "classes": ", ".join(data_classes.scale())}
        )
    return value


def recorded_class(meta: dict[str, Any] | None) -> str:
    """The data class a meta payload records; `internal` when it records none.

    A value that is not on the scale is returned as it is, so the page can show it instead
    of quietly treating it as a lower class.
    """
    value = meta.get("data_class") if meta else None
    if value is None or value == "":
        return data_classes.DEFAULT
    return str(value)


# Grant holders of qdrant-mcp-rbac 0.7.0 (`auth/holders.py`): a plain name is a role,
# `group:<path>` a group of the groups claim, `user:<sub>` one person by the token's `sub`.
GROUP_PREFIX = "group:"
USER_PREFIX = "user:"
HOLDER_TYPES = ("role", "group", "user")
_HOLDER_PREFIXES = {GROUP_PREFIX: "group", USER_PREFIX: "user"}
# The marker the MCP server keeps in the `doc_policy` of every grant on a collection filtered
# by identity (`auth/identity.py`), and the policy it stores when a grant brings none.
IDENTITY_MARKER = "v1"
_DEFAULT_POLICY: dict[str, Any] = {"default": "allow", "conditions": []}


def holder_type(holder: str) -> str:
    """`group`, `user` or `role`, by the prefix of `holder`."""
    for prefix, kind in _HOLDER_PREFIXES.items():
        if holder.startswith(prefix):
            return kind
    return "role"


def _holder_problem(holder: str) -> str | None:
    """The MCP server's `holder_error`: a prefix in another case, an empty or padded name."""
    for prefix in _HOLDER_PREFIXES:
        head = holder[: len(prefix)]
        if head.lower() == prefix and head != prefix:
            return _("Write the prefix as %(prefix)r.") % {"prefix": prefix}
        if head == prefix:
            name = holder[len(prefix):]
            if not name.strip():
                return _("%(prefix)r needs a name after it.") % {"prefix": prefix}
            if name != name.strip():
                return _("A name after %(prefix)r has no blanks around it.") % {"prefix": prefix}
    return None


def validate_role(role: str) -> str:
    """A grant holder as the MCP server will match it: exactly, and case-sensitively.

    A role name, `group:<path>` or `user:<sub>`. Not checked against Keycloak here (the
    API checks groups and persons when it can). `|` is refused because it separates holder
    and collection in the point id, so two different pairs could share one.
    """
    value = role.strip()
    if not value:
        raise InvalidInput(_("A role name must not be empty."))
    problem = _holder_problem(value)
    if problem:
        raise InvalidInput(problem)
    if len(value) > MAX_NAME_LENGTH:
        raise InvalidInput(_(
            "A role name is at most %(MAX_NAME_LENGTH)s characters."
        ) % {"MAX_NAME_LENGTH": MAX_NAME_LENGTH})
    if "|" in value or _has_control_character(value):
        raise InvalidInput(_("%(value)r is not a valid role name.") % {"value": value})
    return value


@dataclass(frozen=True)
class RoleGrant:
    role: str
    access: str  # "r" or "rw"

    @property
    def holder_type(self) -> str:
        return holder_type(self.role)


def normalise_grants(grants: Iterable[RoleGrant], operator_role: str) -> tuple[RoleGrant, ...]:
    """The grants of one collection, validated, without duplicates, in role order."""
    seen: set[str] = set()
    result: list[RoleGrant] = []
    for grant in grants:
        role = validate_role(grant.role)
        if grant.access not in ACCESS_LEVELS:
            raise InvalidInput(_(
                "The access level must be one of %(value)s."
            ) % {"value": ', '.join(ACCESS_LEVELS)})
        if role == operator_role:
            raise InvalidInput(
                _(
                    "%(role)r always has access to every collection and is not listed per "
                    "collection."
                ) % {"role": role}
            )
        if role in seen:
            raise InvalidInput(_("%(role)r is listed twice.") % {"role": role})
        seen.add(role)
        result.append(RoleGrant(role, grant.access))
    return tuple(sorted(result, key=lambda grant: grant.role))


# ---------------------------------------------------------------------------
# What the page shows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectionInfo:
    name: str
    points: int | None
    vector_size: int | None
    distance: str | None
    status: str | None
    embedding_model: str | None
    has_meta: bool
    grants: tuple[RoleGrant, ...]
    data_class: str = data_classes.DEFAULT
    # The identity filter: `configured` by RBAC_IDENTITY_COLLECTIONS of the MCP server, or
    # `marked` on the grants of the collection (the server filters a marked grant whatever its
    # configuration says).
    identity_configured: bool = False
    identity_marked: bool = False

    @property
    def identity_filtered(self) -> bool:
        return self.identity_configured or self.identity_marked

    @property
    def data_class_known(self) -> bool:
        return data_classes.is_known(self.data_class)

    @property
    def data_class_title(self) -> str:
        return data_classes.title(self.data_class)

    @property
    def class_payload(self) -> dict[str, str]:
        """What the data class dialog starts from (a template cannot build this)."""
        return {"name": self.name, "data_class": self.data_class}

    @property
    def roles_payload(self) -> list[dict[str, str]]:
        """The grants as the roles dialog edits them (a template cannot build this)."""
        return [
            {"role": grant.role, "access": grant.access, "type": grant.holder_type}
            for grant in self.grants
        ]

    @property
    def identity_payload(self) -> dict[str, Any]:
        """What the identity filter dialog starts from."""
        return {
            "name": self.name,
            "configured": self.identity_configured,
            "marked": self.identity_marked,
        }


@dataclass(frozen=True)
class CollectionsView:
    """Everything the Collections page renders, or why there is nothing to render."""

    available: bool
    reason: str = ""
    collections: tuple[CollectionInfo, ...] = ()
    # Roles other than the operator that hold a global `m` grant.
    global_roles: tuple[str, ...] = ()
    operator_role: str = ""
    operator_granted: bool = False
    warnings: tuple[str, ...] = ()
    # The connection this is the view of.
    connection: str = ""
    # False on a Qdrant the stack's MCP server does not read: the roles are written
    # there, but nothing in the stack enforces them.
    roles_enforced: bool = True


@dataclass(frozen=True)
class _AclPoint:
    id: str
    role: str
    collection: str
    access: str
    doc_policy: Any

    @property
    def identity_marked(self) -> bool:
        return isinstance(self.doc_policy, dict) and (
            self.doc_policy.get("identity_filter") == IDENTITY_MARKER
        )


@dataclass(frozen=True)
class _Details:
    points: int | None
    vector_size: int | None
    distance: str | None
    status: str | None


_NO_DETAILS = _Details(None, None, None, None)


def _parse_details(result: Any) -> _Details:
    if not isinstance(result, dict):
        return _NO_DETAILS
    vectors = result.get("config", {}).get("params", {}).get("vectors")
    # Named vectors are a dict of dicts; the ingester and the MCP server only create
    # the unnamed default one, which is the shape worth showing.
    unnamed = isinstance(vectors, dict) and "size" in vectors
    points = result.get("points_count")
    return _Details(
        points=points if isinstance(points, int) else None,
        vector_size=vectors["size"] if unnamed and isinstance(vectors["size"], int) else None,
        distance=str(vectors.get("distance")) if unnamed and vectors.get("distance") else None,
        status=str(result["status"]) if result.get("status") else None,
    )


def _parse_acl(points: Iterable[Any]) -> list[_AclPoint]:
    """The valid grants among raw points; the rest is skipped, as the MCP server does."""
    parsed: list[_AclPoint] = []
    for point in points:
        payload = point.get("payload") if isinstance(point, dict) else None
        if not isinstance(payload, dict):
            continue
        role = payload.get("role")
        collection = payload.get("collection")
        access = payload.get("access")
        if not (isinstance(role, str) and role and isinstance(collection, str) and collection):
            continue
        if access not in (*ACCESS_LEVELS, GLOBAL_ACCESS):
            continue
        kind = holder_type(role)
        policy = payload.get("doc_policy")
        marker = policy.get("holder") if isinstance(policy, dict) else None
        if (kind == "role" and marker is not None) or (kind != "role" and marker != kind):
            # The MCP server skips a holder whose marker does not fit its prefix.
            continue
        parsed.append(
            _AclPoint(str(point.get("id")), role, collection, access, payload.get("doc_policy"))
        )
    return parsed


def grant_policy(role: str, policy: Any, *, identity: bool) -> Any:
    """The `doc_policy` to store for a grant, with the markers the MCP server expects.

    A group or person grant carries `holder`; every grant on a collection filtered by identity
    carries `identity_filter`. A grant that needs a marker but has no policy gets the
    default-allow policy, which admits what no policy admits. A role grant without either
    keeps its exact stored shape (no policy at all), as the server's own writes do.
    """
    kind = holder_type(role)
    out: dict[str, Any] | None = dict(policy) if isinstance(policy, dict) else None
    if out is not None:
        out.pop("holder", None)
        out.pop("identity_filter", None)
    if kind != "role":
        out = {**(out if out is not None else _DEFAULT_POLICY), "holder": kind}
    if identity:
        out = {**(out if out is not None else _DEFAULT_POLICY), "identity_filter": IDENTITY_MARKER}
    return out if out is not None else policy


class CollectionStore:
    """The Collections page's reads and writes against one Qdrant.

    `blocked` is the reason the store cannot be used at all, known before any request
    (the stack's api-key is missing, a stored key cannot be decrypted). A connection
    without an api-key is not blocked: Qdrant may not ask for one, and if it does, it
    answers with a refusal that the page reports.
    """

    def __init__(
        self,
        client: QdrantClient,
        backend: RagBackend,
        *,
        connection: str = "default",
        roles_enforced: bool = True,
        blocked: str | None = None,
    ) -> None:
        self._client = client
        self._backend = backend
        self.connection = connection
        self._roles_enforced = roles_enforced
        self._blocked = blocked

    @property
    def roles_enforced(self) -> bool:
        """Whether this is the integrated Qdrant, the one the stack's MCP server reads."""
        return self._roles_enforced

    # ── reading ─────────────────────────────────────────────────────────────

    async def snapshot(self) -> CollectionsView:
        """The list, or the reason there is none. Never raises for a Qdrant problem."""
        backend = self._backend
        unavailable = CollectionsView(
            available=False,
            operator_role=backend.operator_role,
            warnings=backend.warnings,
            connection=self.connection,
            roles_enforced=self._roles_enforced,
        )
        if self._blocked:
            return _with_reason(unavailable, self._blocked)
        try:
            return await self._snapshot()
        except QdrantUnavailable as exc:
            return _with_reason(unavailable, exc.detail)
        except QdrantError as exc:
            return _with_reason(unavailable, _(
                "Qdrant answered with an error: %(detail)s"
            ) % {"detail": exc.detail})

    async def _snapshot(self) -> CollectionsView:
        backend = self._backend
        result = await self._client.request("GET", "/collections")
        listed = result.get("collections", []) if isinstance(result, dict) else []
        names = sorted(
            (
                str(item["name"])
                for item in listed
                if isinstance(item, dict)
                and item.get("name")
                and item["name"] not in backend.system_collections
            ),
            key=str.casefold,
        )

        acl, meta, details = await asyncio.gather(
            self._read_acl(), self._read_meta(names), self._read_details(names)
        )

        grants: dict[str, list[RoleGrant]] = {}
        marked: set[str] = set()
        global_roles: set[str] = set()
        operator_granted = False
        for point in acl:
            if point.access in ACCESS_LEVELS and point.identity_marked:
                marked.add(point.collection)
            if point.access == GLOBAL_ACCESS:
                if point.role == backend.operator_role:
                    operator_granted = True
                else:
                    global_roles.add(point.role)
            elif point.role != backend.operator_role:
                grants.setdefault(point.collection, []).append(RoleGrant(point.role, point.access))

        collections = []
        for name in names:
            recorded = meta.get(meta_point_id(name))
            model = recorded.get("embedding_model") if recorded else None
            detail = details[name]
            collections.append(
                CollectionInfo(
                    name=name,
                    points=detail.points,
                    vector_size=detail.vector_size,
                    distance=detail.distance,
                    status=detail.status,
                    embedding_model=model if isinstance(model, str) and model else None,
                    has_meta=recorded is not None,
                    grants=tuple(sorted(grants.get(name, []), key=lambda g: g.role)),
                    data_class=recorded_class(recorded),
                    identity_configured=backend.identity_configured(name),
                    identity_marked=name in marked,
                )
            )
        return CollectionsView(
            available=True,
            collections=tuple(collections),
            global_roles=tuple(sorted(global_roles)),
            operator_role=backend.operator_role,
            operator_granted=operator_granted,
            warnings=backend.warnings,
            connection=self.connection,
            roles_enforced=self._roles_enforced,
        )

    async def describe(self, name: str) -> CollectionInfo | None:
        """One collection as the list shows it, without its roles; None if it does not exist.

        Raises `QdrantUnavailable` if the store cannot be used and `InvalidInput` for a
        system collection, like the other calls that name a collection.
        """
        self._require_usable()
        name = _existing_name(name, self._backend.system_collections)
        if not await self._exists(name):
            return None
        details, meta = await asyncio.gather(self._read_details([name]), self._read_meta([name]))
        recorded = meta.get(meta_point_id(name))
        model = recorded.get("embedding_model") if recorded else None
        detail = details[name]
        return CollectionInfo(
            name=name,
            points=detail.points,
            vector_size=detail.vector_size,
            distance=detail.distance,
            status=detail.status,
            embedding_model=model if isinstance(model, str) and model else None,
            has_meta=recorded is not None,
            grants=(),
            data_class=recorded_class(recorded),
            identity_configured=self._backend.identity_configured(name),
        )

    async def count_run_points(self, collection: str, run_id: str) -> int | None:
        """How many points the ingester run `run_id` has written to a collection so far.

        Every point carries the id of the run that last wrote it in `ingest_run`, which
        the ingester indexes, so this is a cheap way to show progress while the ingester
        itself reports its counters only when a run ends. None when it cannot be told: this
        is a hint for the page, never a reason to fail.
        """
        try:
            result = await self._client.request(
                "POST",
                f"{collection_path(collection)}/points/count",
                json={
                    "filter": {"must": [{"key": "ingest_run", "match": {"value": run_id}}]},
                    "exact": True,
                },
            )
        except QdrantError:
            return None
        count = result.get("count") if isinstance(result, dict) else None
        return count if isinstance(count, int) else None

    async def _read_details(self, names: list[str]) -> dict[str, _Details]:
        limit = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def one(name: str) -> tuple[str, _Details]:
            async with limit:
                try:
                    result = await self._client.request("GET", collection_path(name))
                except QdrantUnavailable:
                    raise
                except QdrantError:
                    # Gone between the listing and now, or unreadable: show the name.
                    return name, _NO_DETAILS
            return name, _parse_details(result)

        return dict(await asyncio.gather(*(one(name) for name in names)))

    async def _read_meta(self, names: list[str]) -> dict[str, dict[str, Any]]:
        """Meta payloads by point id; empty when the meta collection does not exist."""
        if not names:
            return {}
        path = f"{collection_path(self._backend.meta_collection)}/points"
        try:
            result = await self._client.request(
                "POST",
                path,
                json={
                    "ids": [meta_point_id(name) for name in names],
                    "with_payload": True,
                    "with_vector": False,
                },
            )
        except QdrantUnavailable:
            raise
        except QdrantError as exc:
            if exc.status == 404:
                return {}
            raise
        return {
            str(point["id"]): point["payload"]
            for point in result or []
            if isinstance(point, dict) and isinstance(point.get("payload"), dict)
        }

    async def _read_acl(self) -> list[_AclPoint]:
        """Every grant, paged as the MCP server pages it; empty before the first write."""
        path = f"{collection_path(self._backend.acl_collection)}/points/scroll"
        points: list[_AclPoint] = []
        offset: Any = None
        while True:
            body: dict[str, Any] = {
                "limit": SCROLL_PAGE_SIZE,
                "with_payload": True,
                "with_vector": False,
            }
            if offset is not None:
                body["offset"] = offset
            try:
                result = await self._client.request("POST", path, json=body)
            except QdrantUnavailable:
                raise
            except QdrantError as exc:
                if exc.status == 404:
                    return points
                raise
            page = result if isinstance(result, dict) else {}
            points.extend(_parse_acl(page.get("points", [])))
            offset = page.get("next_page_offset")
            if offset is None:
                return points

    # ── writing ─────────────────────────────────────────────────────────────

    async def create(
        self,
        name: str,
        vector_size: int,
        embedding_model: str | None,
        grants: Iterable[RoleGrant],
        data_class: str = data_classes.DEFAULT,
    ) -> None:
        """Create a collection the way the ingester would, then record who may use it.

        A failure after the collection exists removes it again, with what was written
        for it, so a retry starts clean. Raises `CollectionExists` for a taken name.
        """
        self._require_usable()
        backend = self._backend
        name = validate_collection_name(name, backend.system_collections)
        size = validate_vector_size(vector_size)
        model = validate_embedding_model(embedding_model)
        roles = normalise_grants(grants, backend.operator_role)
        level = validate_data_class(data_class)

        if await self._exists(name):
            raise CollectionExists(name)
        try:
            await self._client.request(
                "PUT",
                collection_path(name),
                json={"vectors": {"size": size, "distance": "Cosine"}},
            )
        except QdrantUnavailable:
            raise
        except QdrantError as exc:
            if exc.status == 409:
                raise CollectionExists(name) from exc
            raise

        try:
            for field in PAYLOAD_INDEX_FIELDS:
                await self._client.request(
                    "PUT",
                    f"{collection_path(name)}/index",
                    params={"wait": "true"},
                    json={"field_name": field, "field_schema": "keyword"},
                )
            if model is not None:
                await self._write_meta(name, model, size, level)
            elif level != data_classes.DEFAULT:
                await self._merge_meta(name, {"data_class": level})
            await self._ensure_acl_collection()
            acl = await self._read_acl()
            await self._apply_grants(name, roles, acl)
            await self._ensure_operator(acl)
        except Exception:
            await self._discard(name)
            raise

    async def delete(self, name: str) -> None:
        """Delete a collection together with its meta point and its grants.

        Idempotent: a collection that is already gone still has its leftovers removed,
        which is how a delete that stopped half-way is finished.
        """
        self._require_usable()
        name = _existing_name(name, self._backend.system_collections)
        try:
            await self._client.request("DELETE", collection_path(name))
        except QdrantUnavailable:
            raise
        except QdrantError as exc:
            if exc.status != 404:
                raise
        await self._purge(name)

    async def set_roles(self, name: str, grants: Iterable[RoleGrant]) -> None:
        """Make `grants` the complete list of roles of a collection."""
        self._require_usable()
        backend = self._backend
        name = _existing_name(name, backend.system_collections)
        roles = normalise_grants(grants, backend.operator_role)
        if not await self._exists(name):
            raise CollectionNotFound(name)
        await self._ensure_acl_collection()
        acl = await self._read_acl()
        await self._apply_grants(name, roles, acl)
        await self._ensure_operator(acl)

    async def granted_collections(self, prefix: str) -> set[str]:
        """The collections starting with `prefix` that hold a per-collection grant.

        Read from the ACL alone, so a grant whose collection is already gone is found too.
        """
        self._require_usable()
        return {
            point.collection
            for point in await self._read_acl()
            if point.access in ACCESS_LEVELS and point.collection.startswith(prefix)
        }

    async def revoke_grants(self, name: str) -> None:
        """Remove every per-collection grant of a collection and leave the collection alone."""
        self._require_usable()
        name = _existing_name(name, self._backend.system_collections)
        stale = [
            point.id
            for point in await self._read_acl()
            if point.collection == name and point.access in ACCESS_LEVELS
        ]
        if stale:
            await self._delete_points(self._backend.acl_collection, stale)

    async def set_data_class(
        self, name: str, data_class: str, *, confirm_lower: bool = False
    ) -> str:
        """Record the data class of a collection; returns the class it had before.

        Raises `LoweringNotConfirmed` for a class lower than the recorded one (an unknown
        recorded value counts as higher than every class) unless `confirm_lower` is set.
        """
        self._require_usable()
        backend = self._backend
        name = _existing_name(name, backend.system_collections)
        level = validate_data_class(data_class)
        if not await self._exists(name):
            raise CollectionNotFound(name)
        meta = await self._read_meta([name])
        current = recorded_class(meta.get(meta_point_id(name)))
        if current == level:
            return current
        if data_classes.rank(level) < data_classes.rank(current) and not confirm_lower:
            raise LoweringNotConfirmed(current, level)
        await self._merge_meta(name, {"data_class": level}, meta.get(meta_point_id(name)))
        return current

    async def set_identity_filter(self, name: str, on: bool) -> bool:
        """Mark or unmark every grant of a collection for the MCP server's identity filter.

        The server filters a marked grant whatever its configuration says, so marking switches
        the filter on for the collection. Unmarking switches it off only where the server's
        configuration (`RBAC_IDENTITY_COLLECTIONS`) does not name the collection; that is
        refused here, as it would change nothing. Returns whether the filter was on before.
        """
        self._require_usable()
        backend = self._backend
        name = _existing_name(name, backend.system_collections)
        if not await self._exists(name):
            raise CollectionNotFound(name)
        if not on and backend.identity_configured(name):
            raise InvalidInput(
                _(
                    "The MCP server filters %(name)r because its own configuration names it. "
                    "Switch it off there."
                )
                % {"name": name}
            )
        await self._ensure_acl_collection()
        acl = await self._read_acl()
        mine = [
            point for point in acl if point.collection == name and point.access in ACCESS_LEVELS
        ]
        before = backend.identity_configured(name) or any(p.identity_marked for p in mine)
        if on and not mine and not before:
            # The mark lives on grants: with none there is nothing to switch on.
            raise InvalidInput(
                _(
                    "%(name)r has no grants of its own to mark. Grant access to the collection "
                    "first, then switch the identity filter on."
                )
                % {"name": name}
            )
        upserts = [
            self._acl_point(
                point.role,
                name,
                point.access,
                grant_policy(point.role, point.doc_policy, identity=on),
                point.id,
            )
            for point in mine
            if point.identity_marked != on
        ]
        if upserts:
            await self._write_points(backend.acl_collection, upserts)
        return before

    async def ensure_operator_grant(self) -> bool:
        """Write the operator's global grant if it is missing; True if it was written."""
        self._require_usable()
        await self._ensure_acl_collection()
        return await self._ensure_operator(await self._read_acl())

    # ── internals ───────────────────────────────────────────────────────────

    def _require_usable(self) -> None:
        if self._blocked:
            raise QdrantUnavailable(0, self._blocked)

    async def _exists(self, name: str) -> bool:
        try:
            await self._client.request("GET", collection_path(name))
        except QdrantUnavailable:
            raise
        except QdrantError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def _ensure_system_collection(self, name: str, index_field: str | None) -> None:
        """Create a meta or ACL collection exactly as the MCP server does, if missing."""
        if await self._exists(name):
            return
        try:
            await self._client.request(
                "PUT",
                collection_path(name),
                json={"vectors": {"size": 1, "distance": "Cosine"}},
            )
        except QdrantUnavailable:
            raise
        except QdrantError as exc:
            # Someone else created it between the check and now.
            if exc.status not in (400, 409):
                raise
        if index_field is not None:
            await self._client.request(
                "PUT",
                f"{collection_path(name)}/index",
                params={"wait": "true"},
                json={"field_name": index_field, "field_schema": "keyword"},
            )

    async def _ensure_acl_collection(self) -> None:
        await self._ensure_system_collection(self._backend.acl_collection, "role")

    async def _write_points(self, collection: str, points: list[dict[str, Any]]) -> None:
        await self._client.request(
            "PUT",
            f"{collection_path(collection)}/points",
            params={"wait": "true"},
            json={"points": points},
        )

    async def _delete_points(self, collection: str, ids: list[str]) -> None:
        await self._client.request(
            "POST",
            f"{collection_path(collection)}/points/delete",
            params={"wait": "true"},
            json={"points": ids},
        )

    async def _write_meta(self, name: str, model: str, size: int, data_class: str) -> None:
        meta = self._backend.meta_collection
        await self._ensure_system_collection(meta, None)
        await self._write_points(
            meta,
            [
                {
                    "id": meta_point_id(name),
                    "vector": _PLACEHOLDER_VECTOR,
                    "payload": {
                        "collection": name,
                        "embedding_model": model,
                        "vector_dimension": size,
                        "data_class": data_class,
                    },
                }
            ],
        )

    async def _merge_meta(
        self, name: str, fields: dict[str, Any], recorded: dict[str, Any] | None = None
    ) -> None:
        """Set `fields` in the meta point of `name` and keep everything else it holds.

        A point that does not exist yet is written with the collection's name and `fields`
        only: model and dimension are the ingester's to record on its first run.
        """
        meta = self._backend.meta_collection
        await self._ensure_system_collection(meta, None)
        payload = dict(recorded) if recorded else {"collection": name}
        payload.update(fields)
        await self._write_points(
            meta,
            [{"id": meta_point_id(name), "vector": _PLACEHOLDER_VECTOR, "payload": payload}],
        )

    @staticmethod
    def _acl_point(
        role: str, collection: str, access: str, doc_policy: Any, point_id: str | None = None
    ) -> dict[str, Any]:
        return {
            "id": point_id or acl_point_id(role, collection),
            "vector": _PLACEHOLDER_VECTOR,
            # `doc_policy` is stored as an explicit null when absent, as `model_dump()`
            # of the MCP server's entry does.
            "payload": {
                "role": role,
                "collection": collection,
                "access": access,
                "doc_policy": doc_policy,
            },
        }

    async def _apply_grants(
        self, name: str, desired: tuple[RoleGrant, ...], acl: list[_AclPoint]
    ) -> None:
        """Change the grants of `name` to `desired`, writing only what differs.

        An existing point keeps its id and its `doc_policy`: the policy is not edited
        here, and an access change must not throw it away.
        """
        operator = self._backend.operator_role
        current = {
            point.role: point
            for point in acl
            if point.collection == name and point.access in ACCESS_LEVELS and point.role != operator
        }
        wanted = {grant.role for grant in desired}
        # A new grant on a filtered collection is marked like the ones already there, so the
        # filter cannot be lifted by adding a grant.
        identity = self._backend.identity_configured(name) or any(
            point.identity_marked for point in acl if point.collection == name
        )

        upserts = []
        for grant in desired:
            existing = current.get(grant.role)
            if existing is not None and existing.access == grant.access:
                continue
            upserts.append(
                self._acl_point(
                    grant.role,
                    name,
                    grant.access,
                    grant_policy(
                        grant.role,
                        existing.doc_policy if existing else None,
                        identity=identity or bool(existing and existing.identity_marked),
                    ),
                    existing.id if existing else None,
                )
            )
        stale = [point.id for role, point in current.items() if role not in wanted]

        acl_collection = self._backend.acl_collection
        if upserts:
            await self._write_points(acl_collection, upserts)
        if stale:
            await self._delete_points(acl_collection, stale)

    async def _ensure_operator(self, acl: list[_AclPoint]) -> bool:
        operator = self._backend.operator_role
        if any(point.role == operator and point.access == GLOBAL_ACCESS for point in acl):
            return False
        await self._write_points(
            self._backend.acl_collection,
            [self._acl_point(operator, GLOBAL_COLLECTION, GLOBAL_ACCESS, None)],
        )
        return True

    async def _purge(self, name: str) -> None:
        """Remove a collection's meta point and its per-collection grants."""
        try:
            await self._delete_points(self._backend.meta_collection, [meta_point_id(name)])
        except QdrantUnavailable:
            raise
        except QdrantError as exc:
            if exc.status != 404:
                raise

        # A global `m` grant is left alone even if its collection field names this
        # collection: the MCP server treats it as global, so it is not this one's.
        stale = [
            point.id
            for point in await self._read_acl()
            if point.collection == name and point.access in ACCESS_LEVELS
        ]
        if stale:
            await self._delete_points(self._backend.acl_collection, stale)

    async def _discard(self, name: str) -> None:
        """Best-effort removal of a half-created collection; the caller re-raises."""
        try:
            await self._client.request("DELETE", collection_path(name))
            await self._purge(name)
        except QdrantError:
            return


def _with_reason(view: CollectionsView, reason: str) -> CollectionsView:
    return CollectionsView(
        available=False,
        reason=reason,
        operator_role=view.operator_role,
        warnings=view.warnings,
        connection=view.connection,
        roles_enforced=view.roles_enforced,
    )
