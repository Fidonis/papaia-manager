"""The reachability export: which role can reach which source of which data class, and which
model routes exist with which class and tier. One static file for the operator's data
protection and information security officers.

It is a documentation of configuration, not a proof that the configuration is effective. The
map hides entries and access paths from callers without the roles, the target systems decide on
use, and the gateway judges a request against the class of a route only for callers that do not
use its master key. So the file never says "enforced" or "compliant"; it says what the inputs
state, and `not determined` where they do not. A value is never guessed: an absent finding is
not evidence that a server uses the user's token or is hidden from free chat.

Inputs, all read from the platform's configuration directory like the governance view reads
its own:

* `overlay/knowledge-map/governance.yaml`: classes, personal data, record-of-processing
  references, model tiers, exceptions;
* `knowledge-map/manifests/` and `knowledge-map/lints.yaml` (the render's output): entries,
  roles, access paths, add-on proposals and the findings that name a server;
* `ai/litellm/model-routes.json` (written by the platform): the class of every model route.

Source classes use a four-step scale, route classes an eight-step one, and nothing maps one to
the other. The two tables are therefore shown side by side and never joined.

The report holds no data about individual people: no members of a role, no usage, no owner.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Collection
from datetime import date, datetime
from pathlib import Path
from typing import Any

from papaia_kit import data_classes

from app.core import knowledge_map as km
from app.core import knowledge_map_governance as gov
from app.core.knowledge_map_governance import _cell

KIND = "papaia-knowledge-map-reachability"
# Bump this when rows, routes or sections are built in a way that changes what a value means
# (not for added fields): a comparison refuses a previous file of another version, and a
# reader of an old file must not take its values in the new sense.
VERSION = 1
EXPORTS = ("reachability.json", "reachability.csv")

NOT_DETERMINED = "not determined"
NOT_APPLICABLE = "not applicable"
NO_ROLE_REQUIRED = "no role required"
# Entry roles and path roles share no role: a caller needs one of each list. That is
# determined; only the single role to name is missing.
ONE_OF_EACH = "one role of each list"
UNCLASSIFIED = "unclassified"
# Every input of the section was read; no statement that the content is right or complete.
INPUTS_READ = "inputs read"
PARTIAL = "partial"
GIVEN_NOT_SHOWN = "given (not shown)"

ROUTES_FILE = "ai/litellm/model-routes.json"
ROUTES_FORMAT = "papaia.model-routes/1"
# The platform's own limit for the file; a larger one is not read.
MAX_ROUTES_BYTES = 256 * 1024
# The shape the platform's reader demands of an alias and of the generation time.
_ALIAS_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
_STAMP_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# The platform's pattern of a role name; anything else in `accepted_by_role` may be a person.
_ROLE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

_PATH_VIAS = ("mcp", "rag")
_FINDING_CREDENTIALS = "mcp_static_credentials"
_FINDING_FREE_CHAT = "confidential_in_free_chat"

# The deepest nesting of a report this export wrote; a previous file nested deeper is not one.
_MAX_DEPTH = 12

# Callers that make their model requests with the gateway's master key. The gateway's class
# guard judges requests of every other key, but not these (ADR 0031 of the platform, amendment
# 1 "the remaining uses of the master key" and amendment 2, which took the RAG servers off that
# list). Stated as the platform's design: this export does not check it, and a later release of
# the platform may change it.
MASTER_KEY_CALLERS = (
    ("chat_frontend", "The chat front end's model calls."),
    ("chat_reranker", "The reranker of the chat's web search."),
    ("map_embedding",
     "The knowledge map's embeddings: of its entries, and of the requests of its callers "
     "that it routes."),
)

# Sentences the report carries about itself. They document; they promise nothing.
RULES = (
    ("map_visibility",
     "The knowledge map hides an entry from a caller who holds none of its roles, and an "
     "access path from a caller who holds none of the path's roles; a path is reached only "
     "when both checks pass. It does not restrict the use of a source: the source's own "
     "server and the target system decide on that."),
    ("chat_frontend",
     "The chat front end lists an MCP server in its menu unless chatMenu is false for it; a "
     "server listed there can be selected in free chat with any model the gateway offers."),
    ("workplace",
     "Per platform design the workplace calls models with a module key of its own, so the "
     "gateway's class guard compares the data class that module declares with the class of "
     "the route."),
)

LIMITS = (
    ("tools_that_write",
     "Tools that write or change data in a source are not covered; the rows do not state "
     "whether an access path can write."),
    ("servers_added_by_hand",
     "The map's inventory lists the servers of the merged chat configuration files. Servers "
     "created in the chat's own interface are not in it and not covered."),
    ("undeclared_servers",
     "For a server that no source declares, what it reaches is not known."),
    ("workplace_only_servers",
     "Servers configured only in the workplace are not covered."),
    ("agents",
     "Access through agents is not covered: the rows describe the access paths of sources, "
     "not what an agent reaches with them."),
    ("gateway_registered_models",
     "Models registered at run time in the gateway's database, and router settings and "
     "fallbacks kept there, are not in the routes file and so not in this export. The class "
     "guard judges every key except the master key: it refuses an alias that has no entry in "
     "the routes file, and a deployment registered under an alias that is in the file is "
     "judged by that alias's class. Callers with the master key are not judged and reach "
     "every model (ADR 0031, amendment 4)."),
    ("member_counts",
     "The number of members per role is not determined: the export reads no identity "
     "data."),
)

# What the report does not show, stated up front (first key of the JSON, first rows of the CSV).
# The two limits are the sentences of `LIMITS`, not a second wording of them. Not part of the
# content hash: a fixed text, so a report written before it was added keeps its hash.
_LIMIT_TEXT = dict(LIMITS)
NOT_SHOWN = (
    ("recorded_roles",
     "The rows show the roles recorded in the knowledge map, not the access rights in the "
     "target systems."),
    ("workplace_only_servers", _LIMIT_TEXT["workplace_only_servers"]),
    ("agents", _LIMIT_TEXT["agents"]),
    ("chat_not_bound",
     "The chat is not bound to the knowledge map, and what the workplace enforces is not "
     "compared."),
)

NOTES = (
    "Source classes (public, internal, confidential, strictly_confidential) and route "
    "classes use different scales and nothing maps one to the other. The export does not "
    "claim that a source's class is checked against a route's class.",
    "route_scale_class is the class of a RAG collection on the routes' scale, as the map's "
    "entry states it; `not determined` where the entry names none. The chat tells the search "
    "server the lowest class of all gateway routes and the server filters collections by it "
    "(ADR 0031, amendment 5). This export does not evaluate that.",
    "A route class is the operator's statement about a model and is not verified against the "
    "model. A model tier is the operator's statement in governance.yaml.",
    "The classification of a source comes from the operator, from an add-on's proposal "
    "(shown as it was proposed) or is missing. The render's checks count a proposal at "
    "internal or higher, and a source without either as confidential.",
    "personal_data holds one value. special and criminal are separate values; one does not "
    "imply the other.",
    "A tier of `not determined` means governance.yaml lists no tier for the alias; the "
    "render's checks treat an alias without a tier as third_country.",
    "A caller reaches an access path only when a role of the caller is in the entry's roles "
    "(or the entry names none) and a role is in the path's roles (or the path names none). "
    "A row names a role that satisfies both alone; a caller who holds one role of each list "
    "also reaches the path. Where the two lists share no role, the row says `one role of each "
    "list` and shows both lists.",
    "credential_type and free_chat are stated only where a finding of the last render names "
    "the server and the finding can be tied to the path. The absence of a finding is not "
    "evidence of the opposite.",
    "risk_ref, system and declared_by are free text taken from the operator's files and "
    "exported as written.",
    "accepted_by_role is shown only where it has the form of a role name. The reason text of "
    "an exception is left out. `expired` is judged on the day of the export, so the hash "
    "changes on the day an exception expires.",
    "The content hash covers the rows, the routes, the exceptions, the section statuses, the "
    "status of each input and the fixed sections. The export time, the generator, the "
    "timestamps and revisions of the inputs are provenance and are not hashed, so two "
    "exports of the same state carry the same hash.",
)

_ROW_KEY = ("role", "source_id", "via", "target")
_EXCEPTION_FIELDS = ("finding", "subject", "expires", "expired", "risk_ref", "accepted_by_role")
_STATUSES = frozenset({INPUTS_READ, PARTIAL, NOT_DETERMINED})


class ReachabilityError(Exception):
    """A request the export cannot act on (a previous report that is not one)."""


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    """A value as text; the files are the operator's and may hold any YAML."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


# ── the inputs ──────────────────────────────────────────────────────────────────────────────


def _read_routes(config_dir: str) -> tuple[dict[str, str], dict[str, str]]:
    """(alias -> class of the route file, its input record). Never raises: a file that is
    missing, too large, not JSON or not what the platform's reader accepts is named as such
    and gives no routes."""
    path = Path(config_dir) / ROUTES_FILE
    record = {"status": "missing", "format": "", "generated_at": ""}
    unreadable: tuple[dict[str, str], dict[str, str]] = (
        {}, {**record, "status": "unreadable"})
    if path.is_symlink():
        return unreadable
    try:
        raw = path.read_bytes()[: MAX_ROUTES_BYTES + 1]
    except FileNotFoundError:
        return {}, record
    except OSError:
        return unreadable
    if len(raw) > MAX_ROUTES_BYTES:
        return unreadable
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return unreadable
    # Exactly what the platform's reader demands, so a file it would refuse is not shown.
    if (not isinstance(document, dict)
            or set(document) != {"format", "generated_at", "routes"}
            or document["format"] != ROUTES_FORMAT
            or not isinstance(document["generated_at"], str)
            or not _STAMP_RE.fullmatch(document["generated_at"])
            or not isinstance(document["routes"], dict)):
        return unreadable
    scale = data_classes.ids()
    routes = document["routes"]
    if any(not _ALIAS_RE.fullmatch(alias) or not isinstance(route_class, str)
           or route_class not in scale for alias, route_class in routes.items()):
        return unreadable
    return dict(routes), {
        "status": "read", "format": ROUTES_FORMAT, "generated_at": document["generated_at"]}


def _read_lints(config_dir: str) -> tuple[dict[str, Any], dict[str, str]]:
    """(lints.yaml, its input record); read only when it has the shape the render writes."""
    path = Path(config_dir) / km.MAP_DIR / "lints.yaml"
    record = {"status": "missing", "generated_at": ""}
    if path.is_symlink():
        return {}, {**record, "status": "unreadable"}
    if not path.is_file():
        return {}, record
    data = km._load(path)  # noqa: SLF001 - the one reader of the render's files
    if (not isinstance(data, dict) or not isinstance(data.get("findings"), list)
            or not isinstance(data.get("proposals", {}), dict)):
        return {}, {**record, "status": "unreadable"}
    return data, {"status": "read", "generated_at": _text(data.get("generated_at"))}


def _manifest_ok(data: Any) -> bool:
    """Whether a manifest has the types the platform's render guarantees: an id of the id
    form, a list of access paths that are mappings with text `via` and `target`, and lists of
    role names."""
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) \
            or not km._ID_RE.match(data["id"]):  # noqa: SLF001
        return False
    if not isinstance(data.get("kind", "source"), str):
        return False
    if not isinstance(data.get("required_roles", []), list | str):
        return False
    access = data.get("access", [])
    if not isinstance(access, list):
        return False
    for path in access:
        if not isinstance(path, dict) or not isinstance(path.get("via"), str):
            return False
        if not isinstance(path.get("target", ""), str):
            return False
        if not isinstance(path.get("required_roles", []), list | str):
            return False
    return True


def _read_map(config_dir: str) -> tuple[list[dict[str, Any]], dict[str, int], bool]:
    """(entries, counts of what could not be used, whether the manifest directory exists).
    A manifest that is a symbolic link or cannot be parsed is counted, never read, and so is
    a manifest directory that is a symbolic link."""
    base = Path(config_dir) / km.MAP_DIR
    manifests = base / "manifests"
    counts = {"unreadable": 0, "symlink": 0, "symlink_dir": 0}
    entries: list[dict[str, Any]] = []
    if base.is_symlink() or manifests.is_symlink():
        counts["symlink_dir"] = 1
        return entries, counts, False
    if not manifests.is_dir():
        return entries, counts, False
    for path in sorted(manifests.glob("*.yaml")):
        if path.is_symlink():
            counts["symlink"] += 1
            continue
        data = km._load(path)  # noqa: SLF001 - the one reader of the render's files
        entry = None
        if _manifest_ok(data):
            try:
                entry = km._entry_view(data)  # noqa: SLF001
            except (TypeError, AttributeError, ValueError):
                entry = None
        if entry is None:
            counts["unreadable"] += 1
            continue
        entries.append(entry)
    return entries, counts, True


def _governance(config_dir: str) -> tuple[dict[str, Any], dict[str, str]]:
    """(governance.yaml, its input record); read only when it passes the shape check the
    render applies, so a value outside the schema is never shown as if it were stated."""
    try:
        document, state, problem = gov.read_document(config_dir)
    except km.KnowledgeMapError:
        return {}, {"status": "unreadable", "revision": ""}
    if state.raw is None:
        return {}, {"status": "missing", "revision": ""}
    if problem or gov.check_document(document):
        return {}, {"status": "unreadable", "revision": state.revision}
    return document, {"status": "read", "revision": state.revision}


# ── the rows ────────────────────────────────────────────────────────────────────────────────


def _roles(entry_roles: list[str], path_roles: list[str]) -> list[tuple[str, str]]:
    """(role, origin) of the rows of one access path. The map server lets a caller reach a
    path only if the entry check and the path check both pass: a role of the entry's list
    (or none required) and a role of the path's list (or none required)."""
    entry_set, path_set = set(entry_roles), set(path_roles)
    if not entry_set and not path_set:
        return [(NO_ROLE_REQUIRED, "none")]
    if not path_set:
        return [(r, "entry") for r in sorted(entry_set)]
    if not entry_set:
        return [(r, "path") for r in sorted(path_set)]
    both = sorted(entry_set & path_set)
    if both:
        return [(r, "entry and path") for r in both]
    return [(ONE_OF_EACH, "entry and path, one role of each")]


def _targets(
    findings: list[dict[str, Any]], code: str
) -> list[tuple[str, str, list[str]]]:
    """(target, server, entries) of each finding of that code that has the usual shape."""
    found = []
    for finding in findings:
        params = _dict(finding.get("params"))
        entries = params.get("entries")
        if (finding.get("code") == code and isinstance(params.get("server"), str)
                and isinstance(entries, list) and all(isinstance(e, str) for e in entries)):
            found.append((_text(finding.get("target")), params["server"], list(entries)))
    return found


def _link(
    source: dict[str, Any],
    paths: list[dict[str, Any]],
    findings: dict[str, list[tuple[str, str, list[str]]]],
    chat_names: set[str],
    manifest_ids: set[str],
    linked: set[tuple[str, str, str]],
) -> dict[int, dict[str, list[str] | str]]:
    """Which access path of this source each server-level finding is about.

    With a platform catalog the manifests name a server by its catalog id while a finding
    names it by its chat name, so the names do not meet. A finding is tied to a path of the
    source when the path's target is the finding's server, or, for a renamed path, when it is
    the source's only path whose target is no chat name and the findings name one server.
    Anything else stays untied and is counted by the caller."""
    candidates = [i for i, p in enumerate(paths)
                  if _text(p.get("via")) in _PATH_VIAS and p.get("target")]
    renamed = [i for i in candidates if _text(paths[i].get("target")) not in chat_names]
    result: dict[int, dict[str, list[str] | str]] = {}
    pending: list[tuple[str, str, str]] = []
    for code, items in findings.items():
        for target, server, entries in items:
            is_server_entry = source["kind"] == "mcp" and target == source["id"]
            if source["id"] not in entries and not is_server_entry:
                continue
            if target not in manifest_ids:
                # A finding about an entry the map no longer has is from another render.
                continue
            direct = [i for i in candidates if _text(paths[i].get("target")) == server]
            if direct:
                for i in direct:
                    slot = result.setdefault(i, {"server": server, "codes": [], "targets": []})
                    slot["codes"].append(code)  # type: ignore[union-attr]
                    slot["targets"].append(target)  # type: ignore[union-attr]
                linked.add((code, target, source["id"]))
            else:
                pending.append((code, target, server))
    servers = {server for _c, _t, server in pending}
    if pending and len(renamed) == 1 and len(servers) == 1:
        slot = result.setdefault(renamed[0], {"server": next(iter(servers)), "codes": [],
                                              "targets": []})
        for code, target, _server in pending:
            slot["codes"].append(code)  # type: ignore[union-attr]
            slot["targets"].append(target)  # type: ignore[union-attr]
            linked.add((code, target, source["id"]))
    return result


def _exception_view(item: dict[str, Any]) -> dict[str, Any]:
    role = item.get("accepted_by_role")
    return {
        "finding": _text(item.get("finding")),
        "subject": _text(item.get("subject")),
        "expires": _text(item.get("expires")),
        "expired": bool(item.get("expired")),
        "risk_ref": None if item.get("risk_ref") is None else _text(item.get("risk_ref")),
        "accepted_by_role": (None if role is None else
                             role if isinstance(role, str) and _ROLE_RE.fullmatch(role)
                             else GIVEN_NOT_SHOWN),
    }


def _class_of(
    row: dict[str, Any], proposal: dict[str, Any], lints_read: bool
) -> tuple[str, str]:
    if row["classification"] is not None:
        return str(row["classification"]), "operator"
    if proposal.get("classification") in gov.CLASSES:
        return str(proposal["classification"]), "addon_proposal"
    # Without the render's output there may be a proposal this cannot see.
    return (UNCLASSIFIED, "unclassified") if lints_read else (NOT_DETERMINED, NOT_DETERMINED)


def build_rows(
    entries: list[dict[str, Any]],
    findings_raw: list[Any],
    document: dict[str, Any],
    exceptions: list[dict[str, Any]],
    *,
    governance_read: bool,
    lints_read: bool,
    held_back: Collection[str] = (),
) -> tuple[list[dict[str, Any]], int]:
    """(one row per role, source and access path, the number of server-level findings that
    could not be tied to a path). A source with no access path gets one row whose path is
    `not determined`."""
    findings = {
        code: _targets([f for f in findings_raw if isinstance(f, dict)], code)
        for code in (_FINDING_CREDENTIALS, _FINDING_FREE_CHAT)
    }
    chat_names = {_text(p.get("target")) for e in entries if e.get("kind") == "mcp"
                  for p in e.get("access") or [] if isinstance(p, dict) and p.get("target")}
    manifest_ids = {e["id"] for e in entries}
    sources = gov.matrix(entries, document)
    by_id = {e["id"]: e for e in entries}
    linked: set[tuple[str, str, str]] = set()
    seen: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for source in sources:
        proposal = source["proposal"] if isinstance(source["proposal"], dict) else {}
        if governance_read:
            classification, origin = _class_of(
                source, proposal, lints_read and source["id"] not in held_back)
            personal, subjects, ropa = (source["personal_data"], source["data_subjects"],
                                        source["ropa_ref"])
        else:
            classification = origin = personal = ropa = NOT_DETERMINED
            subjects = []
        entry_roles = [str(r) for r in source["required_roles"]]
        paths = source["access"] or [{"via": NOT_DETERMINED}]
        ties = {} if source["id"] in held_back else _link(
            {**source, "kind": _text(source["kind"])}, paths, findings, chat_names,
            manifest_ids, linked)
        data_class = by_id.get(source["id"], {}).get("data_class")
        for index, path in enumerate(paths):
            via = _text(path.get("via")) or NOT_DETERMINED
            target = _text(path.get("target") or path.get("location"))
            path_roles = [str(r) for r in path.get("required_roles") or []]
            tie = ties.get(index, {})
            codes = tie.get("codes", [])
            named = {source["id"], target, *tie.get("targets", [])} - {""}
            applying = [_exception_view(x) for x in exceptions if x.get("subject") in named]
            for role, role_origin in _roles(entry_roles, path_roles):
                seen.setdefault((role, source["id"], via, target), {
                    "role": role,
                    "role_origin": role_origin,
                    "entry_roles": sorted(set(entry_roles)),
                    "path_roles": sorted(set(path_roles)),
                    "source_id": source["id"],
                    "held_back": source["id"] in held_back,
                    "system": _text(source["system"]),
                    "kind": _text(source["kind"]),
                    "declared_by": _text(source["declared_by"]),
                    "via": via,
                    "target": target,
                    "chat_server": (tie.get("server") if tie else
                                    (NOT_DETERMINED if via in _PATH_VIAS else NOT_APPLICABLE)),
                    "classification": classification,
                    "classification_origin": origin,
                    "route_scale_class": (
                        (data_class if data_class in data_classes.ids() else NOT_DETERMINED)
                        if via == "rag" else NOT_APPLICABLE),
                    "personal_data": personal,
                    "data_subjects": subjects,
                    "ropa_ref": ropa,
                    "exceptions": applying if governance_read else [],
                    "credential_type": ("shared credential" if _FINDING_CREDENTIALS in codes
                                        else NOT_DETERMINED),
                    "free_chat": "possible" if _FINDING_FREE_CHAT in codes else NOT_DETERMINED,
                })
    unlinked = 0
    for code, items in findings.items():
        for target, _server, ids in items:
            unlinked += sum(1 for entry_id in ids if (code, target, entry_id) not in linked)
    return [seen[key] for key in sorted(seen)], unlinked


def build_routes(
    routes: dict[str, str],
    document: dict[str, Any],
    exceptions: list[dict[str, Any]],
    *,
    governance_read: bool,
) -> list[dict[str, Any]]:
    declared = {str(k): v for k, v in _dict(document.get("models")).items()}
    rows = []
    for alias, route_class in sorted(routes.items()):
        tier = _dict(declared.get(alias)).get("tier")
        rows.append({
            "alias": alias,
            "route_class": route_class,
            "tier": tier if governance_read and tier in gov.TIERS else NOT_DETERMINED,
            "exceptions": [_exception_view(x) for x in exceptions if x.get("subject") == alias]
            if governance_read else [],
        })
    return rows


# ── the report ──────────────────────────────────────────────────────────────────────────────


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def content_hash(report: dict[str, Any]) -> str:
    """SHA-256 over the canonical JSON of what the report states about the configuration:
    rows, routes, exceptions, the section statuses, the status of each input and the fixed
    sections. Provenance (export time, generator, timestamps and revisions of the inputs) and
    `changes` are left out, so an identical state gives an identical hash."""
    body = {
        "kind": report.get("kind"),
        "version": report.get("version"),
        "status": report.get("status"),
        "inputs": {k: _dict(v).get("status") for k, v in _dict(report.get("inputs")).items()},
        "rows": report.get("rows"),
        "routes": _dict(report.get("routes")).get("rows"),
        "exceptions": report.get("exceptions"),
        "not_class_checked": report.get("not_class_checked"),
        "limits": report.get("limits"),
        "rules": report.get("rules"),
        "notes": report.get("notes"),
    }
    return hashlib.sha256(_canonical(body).encode("utf-8")).hexdigest()


def _limits(
    inputs: dict[str, dict[str, str]], extra: list[dict[str, str]]
) -> list[dict[str, str]]:
    names = {
        "governance": "overlay/knowledge-map/governance.yaml",
        "lints": "knowledge-map/lints.yaml",
        "model_routes": ROUTES_FILE,
    }
    found = [{"id": i, "status": "not covered" if i != "member_counts" else NOT_DETERMINED,
              "text": t} for i, t in LIMITS]
    for key, name in names.items():
        status = inputs[key]["status"]
        if status not in ("read", "stale"):
            found.append({"id": f"input_{status}_{key}", "status": "input " + status,
                          "text": f"{name} is {status}; what depends on it is {NOT_DETERMINED}."})
    return found + extra


_PROFILE_KEYS = ("PAPAIA_ACTIVE_MODULES", "COMPOSE_PROFILES")


def _active_profiles(config_dir: str) -> set[str] | None:
    """The profiles the installation has on, read as the platform reads them:
    PAPAIA_ACTIVE_MODULES when the file sets it, otherwise COMPOSE_PROFILES. None when the
    file cannot be read as text. Only those two keys are taken out of the file; no other
    value is kept."""
    path = Path(config_dir) / ".env"
    if not path.is_file():
        return set()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.strip().partition("=")
        key = key.strip()
        if sep and key in _PROFILE_KEYS:
            value = value.strip()
            if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found[key] = value
    del text
    raw = found.get(_PROFILE_KEYS[0])
    if raw is None:
        raw = found.get(_PROFILE_KEYS[1], "")
    return {p.strip() for p in raw.split(",") if p.strip()}


def _profile_limits(config_dir: str) -> list[dict[str, str]]:
    profiles = _active_profiles(config_dir)
    if profiles is None:
        return [{"id": "profiles_unreadable", "status": "input unreadable",
                 "text": "The installation's .env could not be read as text, so it is not "
                         "known whether the map and the gateway are running; the map "
                         "directory and the routes file may be stale."}]
    found = []
    if km.PROFILE not in profiles:
        found.append({"id": "map_profile_off", "status": "may be stale",
                      "text": "The knowledge-map profile is off: the map directory is what an "
                              "earlier render left and may no longer match the configuration."})
    if "litellm" not in profiles:
        found.append({"id": "gateway_profile_off", "status": "may be stale",
                      "text": "The gateway profile is off: the routes file is what an earlier "
                              "render left and may no longer match the configuration."})
    return found


def _all_held_back(config_dir: str, stamps: dict[str, str]) -> bool:
    """Whether the render's prune marker (`knowledge-map/.pending-prune`, one manifest file
    name per line, written when a render withholds a mass prune) names every manifest read.
    It tells that case from a render that stopped before writing the manifests."""
    marker = Path(config_dir) / km.MAP_DIR / ".pending-prune"
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        names = set(marker.read_text(encoding="utf-8").split())
    except (OSError, UnicodeDecodeError):
        return False
    return all(f"{entry_id}.yaml" in names for entry_id in stamps)


def build(config_dir: str, now: datetime, generator: str) -> dict[str, Any]:
    """The reachability report of the files in `config_dir`, as of `now`."""
    today: date = now.date()
    document, governance = _governance(config_dir)
    lints, lints_input = _read_lints(config_dir)
    entries, unusable, manifests_dir = _read_map(config_dir)
    routes_map, routes_input = _read_routes(config_dir)
    # The render writes one stamp into lints.yaml and into every manifest it writes. A
    # lints.yaml that does not carry the newest manifest stamp is from another render (an
    # aborted one, or from before a server was removed): its findings and proposals describe a
    # map that is not the one in the rows, so none is used. A manifest with an older stamp is
    # one a render held back from pruning (a mass prune is withheld once); the map server still
    # serves it, but the current lints.yaml says nothing about it.
    stamps = {e["id"]: _text(e.get("generated_at")) for e in entries}
    newest = max(stamps.values(), default="")
    lints_stamp = lints_input["generated_at"]
    held_back: list[str] = []
    if lints_input["status"] == "read" and entries and lints_stamp != newest:
        if lints_stamp > newest and _all_held_back(config_dir, stamps):
            # The render held back the removal of every entry: it wrote lints.yaml and no
            # manifest, and left its marker. Each manifest is one it kept.
            held_back = sorted(stamps)
        else:
            lints, lints_input = {}, {**lints_input, "status": "stale"}
    elif lints_input["status"] == "read":
        held_back = sorted(i for i, stamp in stamps.items() if stamp != newest)
    proposals = _dict(lints.get("proposals"))
    for entry in entries:
        if entry["id"] not in held_back and isinstance(proposals.get(entry["id"]), dict):
            entry["governance_proposal"] = dict(proposals[entry["id"]])
    governance_read = governance["status"] == "read"
    lints_read = lints_input["status"] == "read"
    rendered_ok = bool(manifests_dir and entries)
    exceptions = gov.exceptions_view(document, today) if governance_read else []

    rows: list[dict[str, Any]] = []
    unlinked = 0
    if rendered_ok:
        rows, unlinked = build_rows(
            entries, _list(lints.get("findings")), document, exceptions,
            governance_read=governance_read, lints_read=lints_read, held_back=set(held_back))
    routes = build_routes(routes_map, document, exceptions, governance_read=governance_read)
    routes_read = routes_input["status"] == "read"
    generated = newest
    inputs = {
        "governance": governance,
        "map": {"status": "read" if rendered_ok else "missing", "generated_at": generated},
        "lints": lints_input,
        "model_routes": routes_input,
    }
    extra: list[dict[str, str]] = []
    if not rendered_ok:
        extra.append({"id": "input_missing_map", "status": "input missing",
                      "text": "The rendered knowledge map (knowledge-map/manifests/) is "
                              f"missing or holds no entries; the access rows are "
                              f"{NOT_DETERMINED}."})
    if unusable["unreadable"]:
        extra.append({"id": "manifests_unreadable", "status": "input unreadable",
                      "text": f"{unusable['unreadable']} manifest file(s) of the rendered map "
                              "could not be read and are missing from the rows."})
    if unusable["symlink_dir"]:
        extra.append({"id": "manifests_symlink_directory", "status": "input refused",
                      "text": "The knowledge-map directory or its manifests directory is a "
                              "symbolic link and is not read."})
    if held_back:
        extra.append({"id": "manifests_held_back", "status": PARTIAL,
                      "text": f"{len(held_back)} manifest(s) carry an older stamp than the "
                              "current render: " + ", ".join(held_back) + ". A render held "
                              "back their removal; the map server still serves them. Their "
                              "rows are shown with `held_back`, without findings or add-on "
                              "proposals."})
    if lints_input["status"] == "stale":
        extra.append({"id": "lints_stale", "status": "input stale",
                      "text": "lints.yaml does not belong to the rendered manifests (its "
                              "generated_at differs from theirs, for example after an aborted "
                              "render); none of its findings or proposals is used."})
    if unusable["symlink"]:
        extra.append({"id": "manifests_symlink", "status": "input refused",
                      "text": f"{unusable['symlink']} manifest file(s) are symbolic links and "
                              "are not read; they are missing from the rows."})
    if unlinked:
        extra.append({"id": "findings_not_linked", "status": PARTIAL,
                      "text": f"{unlinked} server-level finding(s) of the last render could "
                              "not be tied to an access path (the manifests name the server "
                              "by catalog id, the finding by chat name); credential_type and "
                              f"free_chat stay {NOT_DETERMINED} where they are involved."})
    if governance["status"] == "unreadable":
        extra.append({"id": "governance_invalid", "status": "input unreadable",
                      "text": "governance.yaml could not be parsed or does not pass the "
                              "shape check of the render; nothing of it is shown."})
    extra += _profile_limits(config_dir)
    if not rendered_ok:
        rows_status = NOT_DETERMINED
    elif (governance_read and lints_read and not unlinked and not held_back
          and not unusable["unreadable"] and not unusable["symlink"]):
        rows_status = INPUTS_READ
    else:
        rows_status = PARTIAL
    report: dict[str, Any] = {
        "kind": KIND,
        "version": VERSION,
        "not_shown": [{"id": i, "text": t} for i, t in NOT_SHOWN],
        "generated_at": now.isoformat(timespec="seconds"),
        "generator": generator,
        "inputs": inputs,
        "status": {
            "rows": rows_status,
            "routes": NOT_DETERMINED if not routes_read
            else (INPUTS_READ if governance_read else PARTIAL),
            "exceptions": INPUTS_READ if governance_read else NOT_DETERMINED,
        },
        "rows": rows,
        "routes": {"generated_at": routes_input["generated_at"], "rows": routes},
        "exceptions": [_exception_view(x) for x in exceptions],
        "not_class_checked": {
            "basis": "per platform design (ADR 0031, amendments 1 and 2); stated, not "
                     "verified by this export",
            "callers": [{"id": i, "description": d} for i, d in MASTER_KEY_CALLERS],
        },
        "limits": _limits(inputs, extra),
        "rules": [{"id": i, "text": t} for i, t in RULES],
        "notes": list(NOTES),
    }
    report["content_sha256"] = content_hash(report)
    return report


def report_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


# ── the CSV ─────────────────────────────────────────────────────────────────────────────────

_COLUMNS = ("record", "role", "role_origin", "entry_roles", "path_roles", "source_id", "system",
            "kind", "declared_by", "via", "target", "chat_server", "classification",
            "classification_origin", "route_scale_class", "personal_data", "data_subjects",
            "ropa_ref", "exceptions", "credential_type", "free_chat", "alias", "route_class",
            "tier", "text")


def _exceptions_text(items: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"{x['finding']} for {x['subject']} until {x['expires']}"
        f"{' (expired)' if x['expired'] else ''}"
        f"{' risk ' + str(x['risk_ref']) if x['risk_ref'] else ''}" for x in items)


def report_csv(report: dict[str, Any]) -> str:
    """One flat table: the access rows and the routes, and below them the status of each
    section, the callers not checked by class, the limits, rules and notes, so the file does
    not read as complete without them. Column names are stable keys."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(_COLUMNS)

    def put(record: str, **cells: Any) -> None:
        writer.writerow([_cell(record if c == "record" else cells.get(c)) for c in _COLUMNS])

    put("header", text=f"{report['kind']} v{report['version']}; generated {report['generated_at']}"
        f"; {report['generator']}; content_sha256 {report['content_sha256']}")
    for item in report.get("not_shown", []):
        put("not_shown", text=f"{item['id']}: {item['text']}")
    for section, status in report["status"].items():
        put("status", text=f"{section}: {status}")
    for row in report["rows"]:
        put("access", **{**row, "exceptions": _exceptions_text(row["exceptions"])})
    for route in report["routes"]["rows"]:
        put("route", **{**route, "exceptions": _exceptions_text(route["exceptions"])})
    for caller in report["not_class_checked"]["callers"]:
        put("not_class_checked", text=f"{caller['id']}: {caller['description']} "
            f"({report['not_class_checked']['basis']})")
    for limit in report["limits"]:
        put("limit", text=f"{limit['id']} [{limit['status']}]: {limit['text']}")
    for rule in report["rules"]:
        put("rule", text=f"{rule['id']}: {rule['text']}")
    for note in report["notes"]:
        put("note", text=note)
    return out.getvalue()


# ── the comparison ──────────────────────────────────────────────────────────────────────────


def _depth(value: Any) -> int:
    """The nesting depth of a JSON value, without recursion."""
    deepest, stack = 0, [(value, 1)]
    while stack:
        item, level = stack.pop()
        if isinstance(item, dict | list):
            deepest = max(deepest, level)
            if deepest > _MAX_DEPTH:
                return deepest
            stack.extend((child, level + 1)
                         for child in (item.values() if isinstance(item, dict) else item))
    return deepest


def _previous(raw: Any) -> dict[str, Any]:
    """The previous report if it is one of this kind and version, else ReachabilityError."""
    if (not isinstance(raw, dict) or raw.get("kind") != KIND or raw.get("version") != VERSION
            or not isinstance(raw.get("rows"), list) or not isinstance(raw.get("routes"), dict)
            or not isinstance(raw["routes"].get("rows"), list)
            or not isinstance(raw.get("status"), dict) or _depth(raw) > _MAX_DEPTH):
        raise ReachabilityError("The previous file is not a reachability.json of this version.")
    return raw


def _diff(
    old: list[dict[str, Any]], new: list[dict[str, Any]], key: tuple[str, ...]
) -> dict[str, Any]:
    """Added, removed and changed items by their stable key, not by position."""
    def keyed(items: list[Any]) -> dict[tuple[Any, ...], dict[str, Any]]:
        return {tuple(i.get(k) for k in key): i for i in items if isinstance(i, dict)}

    before, after = keyed(old), keyed(new)

    def name(k: tuple[Any, ...]) -> dict[str, Any]:
        return dict(zip(key, k, strict=True))

    changed = []
    for k in sorted(set(before) & set(after), key=str):
        fields = {f: {"from": before[k].get(f), "to": after[k].get(f)}
                  for f in sorted({*before[k], *after[k]} - set(key))
                  if before[k].get(f) != after[k].get(f)}
        if fields:
            changed.append({"key": name(k), "fields": fields})
    return {
        "comparable": True,
        "added": [name(k) for k in sorted(set(after) - set(before), key=str)],
        "removed": [name(k) for k in sorted(set(before) - set(after), key=str)],
        "changed": changed,
    }


def compare(previous_raw: Any, current: dict[str, Any]) -> dict[str, Any]:
    """The `changes` section against an earlier `reachability.json`. A section that was
    `not determined` in either report is not compared: its absence of rows is not a change."""
    try:
        return _compare(_previous(previous_raw), current)
    except (TypeError, AttributeError, KeyError, ValueError, RecursionError) as exc:
        # a hand-edited file of the right kind
        raise ReachabilityError("The previous file is damaged.") from exc


def _compare(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    recomputed = content_hash(previous)

    def comparable(section: str) -> bool:
        return (previous["status"].get(section) in _STATUSES
                and previous["status"].get(section) != NOT_DETERMINED
                and current["status"][section] != NOT_DETERMINED)

    not_comparable = {"comparable": False, "added": [], "removed": [], "changed": []}
    rows = _diff(previous["rows"], current["rows"], _ROW_KEY) if comparable("rows") \
        else not_comparable
    routes = _diff(previous["routes"]["rows"], current["routes"]["rows"], ("alias",)) \
        if comparable("routes") else not_comparable
    expired_before = {(x.get("finding"), x.get("subject")): x.get("expired")
                      for x in _list(previous.get("exceptions")) if isinstance(x, dict)}
    newly = [
        {"finding": x["finding"], "subject": x["subject"], "expires": x["expires"]}
        for x in current["exceptions"]
        if x["expired"] and expired_before.get((x["finding"], x["subject"])) is False
    ] if comparable("exceptions") else []
    changes = {
        "previous": {
            "generated_at": previous.get("generated_at"),
            "content_sha256": previous.get("content_sha256"),
            # False when the file was edited after the export, or comes from a version that
            # built the content differently.
            "hash_matches_content": previous.get("content_sha256") == recomputed,
        },
        "rows": rows,
        "routes": routes,
        "exceptions": {"comparable": comparable("exceptions"), "newly_expired": newly},
    }
    # What is echoed of the previous file has to be writable: a number that is not finite or a
    # lone surrogate would only fail when the report is written.
    _canonical(changes).encode("utf-8")
    return changes
