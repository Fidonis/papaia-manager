"""The ingester's job schema, as far as the manager's pages need to know it.

The ingester validates `jobs.yaml` and is the last word on it. This module is a mirror of its
schema (`catalog/schema.py`, `catalog/loader.py`) that exists so a page can say *which field*
is wrong before anything is written, and so the editor knows what to render. It never decides
alone: after a write the manager still asks the ingester whether it took the job, and a
difference between the two is shown as the ingester's answer.

Everything here works on the *authored* mapping, the way the file holds a job: a secret is a
`${env:QI_SECRET_X}` reference, the webdav/sftp/smb/ftp password is the key `pass`, and a job
that keeps a default does not mention it. That is deliberate. The ingester's own models hold
the *resolved* job (a secret becomes the variable name, the catalog `defaults:` are merged
in), and writing that back would produce a file that no longer loads.

Two ideas carry the rest:

* **Effective versus authored.** A job inherits sections from the catalog's `defaults:`. The
  editor shows the effective values (so an administrator sees what will actually happen),
  and `minimise` writes back only what differs from what the job would inherit anyway. A
  value equal to the *catalog* default is left out, so changing that default later moves the
  job with it; a value equal only to the *schema* default but different from the catalog
  default is kept, because it is an override. The identity of a job (`source`, `target`,
  `mode`) and its embedding model are never left out: a job that merely inherited its model
  would silently switch it when somebody edits the defaults.
* **The mirror is checked against the real thing.** `tests/test_ingester_contract.py` loads
  jobs written by this module with the ingester's own loader when its source is available.
"""
from __future__ import annotations

import copy
import posixpath
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.functional_validators import AfterValidator

from app.core.ingest import schedules
from app.core.schedule import ScheduleError, zone
from app.i18n import N_, gettext

SLUG_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
COLLECTION_PATTERN = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$"
_SLUG_RE = re.compile(SLUG_PATTERN)

SECRET_PREFIX = "QI_SECRET_"
_REF_RE = re.compile(r"^\$\{env:(QI_SECRET_[A-Z0-9_]+)\}$")
_NAME_RE = re.compile(r"^QI_SECRET_[A-Z0-9_]+$")
# An account of the connection registry (qdrant-ingest 1.3, `catalog/connect.py`): the
# ingester fetches it at every run with its own service identity. The editor holds it as
# `connect:<account>`, the file as `${connect:<account>}`.
CONNECT_PREFIX = "connect:"
ACCOUNT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}"
_CONNECT_REF_RE = re.compile(rf"^\$\{{connect:({ACCOUNT_PATTERN})\}}$")
_CONNECT_BARE_RE = re.compile(rf"^connect:({ACCOUNT_PATTERN})$")

# Payload keys owned by the ingestion contract.
RESERVED_PAYLOAD_KEYS = frozenset(
    {"text", "source", "ingest_job", "ingest_run", "acl_tags", "acl_users", "acl_groups"}
)

# Payload fields a job writes itself when it reads tables or document properties.
TABLE_PAYLOAD_KEYS = frozenset({"table_sheet", "table_row", "table_group"})
METADATA_PAYLOAD_KEYS: dict[str, str] = {"date": "document_date", "author": "document_author"}

# Sections of `defaults:` that are mixed under every job.
DEFAULT_SECTIONS: tuple[str, ...] = (
    "embedding",
    "chunking",
    "extraction",
    "filters",
    "schedule",
    "safety",
)

LOCAL_ROOT = "/data/local"

# Ids that would be taken for a page of the manager or for the managed jobs.
RESERVED_IDS = frozenset({"new"})
MANAGED_PREFIX = "mgr-"

MODES: tuple[str, ...] = ("append", "upsert", "full")
CHUNK_STRATEGIES: tuple[str, ...] = ("auto", "markdown", "paragraph", "sheet_rows", "slide")
EXTRACTION_ENGINES: tuple[str, ...] = ("tika", "docling")
# The smallest hard cap per chunk the ingester accepts (`chunking.max_chars`).
MIN_MAX_CHARS = 200


def secret_ref(name: str) -> str:
    """The authored form of a reference to a credential."""
    return f"${{env:{name}}}"


def secret_name(value: Any) -> str | None:
    """The credential name inside a `${env:NAME}` reference, or None for anything else."""
    if not isinstance(value, str):
        return None
    match = _REF_RE.match(value.strip())
    return match.group(1) if match else None


def connect_ref(account: str) -> str:
    """The authored form of a reference to an account of the connection registry."""
    return f"${{connect:{account}}}"


def connect_account(value: Any) -> str | None:
    """The registry account inside a `${connect:<account>}` reference, or None."""
    if not isinstance(value, str):
        return None
    match = _CONNECT_REF_RE.match(value.strip())
    return match.group(1) if match else None


def credential_origin(value: Any) -> str | None:
    """`local` for a `${env:...}` reference, `connect` for a registry account, else None."""
    if secret_name(value) is not None:
        return "local"
    if connect_account(value) is not None:
        return "connect"
    return None


def _check_secret(value: str) -> str:
    if _REF_RE.match(value.strip()) is None and _CONNECT_REF_RE.match(value.strip()) is None:
        raise ValueError(
            gettext(
                "choose a stored credential; a value typed here would end up in jobs.yaml "
                "(references look like ${env:QI_SECRET_NAME})"
            )
        )
    return value.strip()


SecretRef = Annotated[str, AfterValidator(_check_secret)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# A person or group as the consumer compares it: exactly, so stray blanks would silently
# match nobody. The ingester strips them and refuses an empty name.
AclName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# A key of a group map: the Nextcloud group, which may contain blanks but is never empty.
AclKey = Annotated[str, StringConstraints(min_length=1)]


# ---------------------------------------------------------------------------
# Sources
# ---------------------------------------------------------------------------


class _Source(_Strict):
    # Authored keys of the secret fields, in the form the file uses (`pass`, not `password`).
    secret_keys: ClassVar[frozenset[str]] = frozenset()

    label: str = Field(pattern=SLUG_PATTERN)
    rclone_flags: list[str] = Field(default_factory=list)


class LocalSource(_Source):
    type: Literal["local"]
    path: str = Field(min_length=1)


class S3Source(_Source):
    secret_keys = frozenset({"access_key_id", "secret_access_key"})

    type: Literal["s3"]
    bucket: str = Field(min_length=1)
    prefix: str = ""
    provider: str = "AWS"
    region: str = ""
    endpoint: str = ""
    access_key_id: SecretRef | None = None
    secret_access_key: SecretRef | None = None


def nextcloud_problem(url: str, user: str) -> str | None:
    """Why a WebDAV URL cannot carry a Nextcloud rights provider, or None.

    The ingester splits the URL into server, user and folder (`nextcloud_location`): it has to
    be `.../remote.php/dav/files/<user>/...`, or the older `.../remote.php/webdav/...` with a
    user name set.
    """
    path = urlsplit(url).path
    if "/remote.php/dav/files/" in path:
        dav_user = path.split("/remote.php/dav/files/", 1)[1].partition("/")[0]
        if dav_user:
            return None
    elif "/remote.php/webdav" in path and user:
        return None
    return gettext(
        "rights from Nextcloud need the WebDAV address of a user's files on the Nextcloud server"
    )


class NextcloudRights(_Strict):
    """Rights derived from Nextcloud at every run (qdrant-ingest 1.3, `rights.nextcloud`)."""

    provider: Literal["nextcloud"]
    # Nextcloud group -> group of the identity provider. A group that grants reading and is
    # missing here makes its folders readable by nobody.
    group_map: dict[AclKey, AclName] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=30.0, gt=0)


class WebdavSource(_Source):
    secret_keys = frozenset({"pass"})

    type: Literal["webdav"]
    url: str = Field(min_length=1)
    vendor: str = "other"
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    # A folder below the URL; a job that references a named source appends its own path.
    path: str = ""
    rights: NextcloudRights | None = None

    @model_validator(mode="after")
    def _rights_need_nextcloud(self) -> WebdavSource:
        if self.rights is not None:
            if self.vendor != "nextcloud":
                raise ValueError(gettext("rights from Nextcloud need the server type nextcloud"))
            problem = nextcloud_problem(self.url, self.user)
            if problem:
                raise ValueError(problem)
        return self


class SftpSource(_Source):
    secret_keys = frozenset({"pass", "key_file"})

    type: Literal["sftp"]
    host: str = Field(min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    key_file: SecretRef | None = None
    path: str = "/"


class SmbSource(_Source):
    secret_keys = frozenset({"pass"})

    type: Literal["smb"]
    host: str = Field(min_length=1)
    share: str = Field(min_length=1)
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    path: str = ""


class FtpSource(_Source):
    secret_keys = frozenset({"pass"})

    type: Literal["ftp"]
    host: str = Field(min_length=1)
    port: int = Field(default=21, ge=1, le=65535)
    user: str = ""
    password: SecretRef | None = Field(default=None, alias="pass")
    path: str = ""
    tls: bool = False


class GdriveSource(_Source):
    secret_keys = frozenset({"service_account_json", "token"})

    type: Literal["gdrive"]
    service_account_json: SecretRef | None = None
    token: SecretRef | None = None
    root_folder_id: str = ""


class AzureBlobSource(_Source):
    secret_keys = frozenset({"key", "sas_url"})

    type: Literal["azureblob"]
    account: str = Field(min_length=1)
    container: str = Field(min_length=1)
    key: SecretRef | None = None
    sas_url: SecretRef | None = None
    prefix: str = ""


class HttpSource(_Source):
    type: Literal["http"]
    url: str = Field(min_length=1)


SourceSpec = Annotated[
    LocalSource
    | S3Source
    | WebdavSource
    | SftpSource
    | SmbSource
    | FtpSource
    | GdriveSource
    | AzureBlobSource
    | HttpSource,
    Field(discriminator="type"),
]

_SOURCE_MODELS: dict[str, type[_Source]] = {
    "local": LocalSource,
    "s3": S3Source,
    "webdav": WebdavSource,
    "sftp": SftpSource,
    "smb": SmbSource,
    "ftp": FtpSource,
    "gdrive": GdriveSource,
    "azureblob": AzureBlobSource,
    "http": HttpSource,
}
SOURCE_TYPES: tuple[str, ...] = tuple(_SOURCE_MODELS)


def secret_keys_of(source_type: str) -> frozenset[str]:
    model = _SOURCE_MODELS.get(source_type)
    return model.secret_keys if model is not None else frozenset()


def _source_defaults(source_type: str) -> dict[str, Any]:
    """The value of every optional key of a source type, by its authored key."""
    model = _SOURCE_MODELS[source_type]
    out: dict[str, Any] = {}
    for name, info in model.model_fields.items():
        if name in ("type", "label") or info.is_required():
            continue
        key = info.alias or name
        out[key] = info.get_default(call_default_factory=True)
    return out


# ---------------------------------------------------------------------------
# The rest of a job
# ---------------------------------------------------------------------------


class FiltersSpec(_Strict):
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    max_file_bytes: int | None = Field(default=None, ge=1)


class AclRule(_Strict):
    """Who may read the files below one folder of the source (`target.acl_rules`)."""

    prefix: str = Field(min_length=1)
    users: list[AclName] = Field(default_factory=list)
    groups: list[AclName] = Field(default_factory=list)

    @field_validator("prefix")
    @classmethod
    def _normalized_prefix(cls, value: str) -> str:
        # The ingester's own normalisation: no slashes at either end, composed form (an
        # umlaut stored as letter plus accent still matches), plain segments only.
        prefix = unicodedata.normalize("NFC", value.strip("/"))
        if not prefix:
            raise ValueError(gettext("name a folder or file below the source root"))
        if any(part in ("", ".", "..") for part in prefix.split("/")):
            raise ValueError(gettext("use a plain relative path without '.' or '..'"))
        return prefix


class TargetSpec(_Strict):
    collection: str = Field(pattern=COLLECTION_PATTERN)
    connection: str = Field(pattern=SLUG_PATTERN)
    acl_tags: list[str] = Field(default_factory=list)
    # Persons and groups that may read every file of the job, unless a rule in acl_rules
    # names the file's folder: the rule with the longest matching prefix replaces them.
    acl_users: list[AclName] = Field(default_factory=list)
    acl_groups: list[AclName] = Field(default_factory=list)
    acl_rules: list[AclRule] = Field(default_factory=list)
    extra_payload: dict[str, Any] = Field(default_factory=dict)
    # A second, sparse vector per chunk for keyword search (qdrant-ingest 1.3). A property
    # of the collection: every enabled job of a collection sets the same value.
    hybrid: bool = False
    # Adds the full-text index to a collection that exists without one (qdrant-ingest 1.5).
    text_index: bool = False

    @field_validator("acl_rules")
    @classmethod
    def _unique_prefixes(cls, value: list[AclRule]) -> list[AclRule]:
        seen: set[str] = set()
        for rule in value:
            if rule.prefix in seen:
                raise ValueError(
                    gettext("the folder '%(prefix)s' has two rules; give each folder one")
                    % {"prefix": rule.prefix}
                )
            seen.add(rule.prefix)
        return value

    @field_validator("extra_payload")
    @classmethod
    def _no_reserved_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        clashes = RESERVED_PAYLOAD_KEYS.intersection(value)
        if clashes:
            raise ValueError(
                gettext("extra payload may not use the keys the ingester owns: %(keys)s")
                % {"keys": ", ".join(sorted(clashes))}
            )
        return value


class ScheduleSpec(_Strict):
    cron: str | None = None
    every: str | None = None
    timezone: str | None = None
    jitter_seconds: int = Field(default=30, ge=0)
    misfire_grace_seconds: int = Field(default=300, ge=0)
    run_on_startup: Literal["never", "if_missed", "always"] = "if_missed"

    @model_validator(mode="after")
    def _cron_xor_every(self) -> ScheduleSpec:
        if self.cron is not None and self.every is not None:
            raise ValueError(gettext(
                "a schedule takes either a cron expression or an interval, not both"
            ))
        if self.every is not None:
            problem = schedules.every_error(self.every)
            if problem:
                raise ValueError(problem)
        return self


class TableSpec(_Strict):
    # How rows of a spreadsheet or CSV become chunks (qdrant-ingest 1.3). Absent, tables are
    # chunked as before: fixed row groups under the first line.
    header: Literal["auto", "first_row", "none"] = "auto"
    unit: Literal["row", "group", "sheet"] = "row"
    group_by: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _group_needs_key(self) -> TableSpec:
        if self.unit == "group" and self.group_by is None:
            raise ValueError(gettext("a table grouped by rows needs the key column"))
        if self.unit != "group" and self.group_by is not None:
            raise ValueError(gettext("the key column applies to a table grouped by rows only"))
        return self


class ChunkingSpec(_Strict):
    strategy: Literal["auto", "markdown", "paragraph", "sheet_rows", "slide"] = "auto"
    words: int = Field(default=400, ge=1)
    overlap: int = Field(default=50, ge=0)
    # Hard upper bound per chunk in characters; None keeps the chunks as the words make them.
    max_chars: int | None = Field(default=None, ge=MIN_MAX_CHARS)
    table: TableSpec | None = None

    @model_validator(mode="after")
    def _overlap_below_words(self) -> ChunkingSpec:
        if self.overlap >= self.words:
            raise ValueError(gettext("the overlap must be smaller than the chunk size"))
        return self


class ExtractionSpec(_Strict):
    # tika reads every binary format; docling (docling-serve, `QI_DOCLING_URL` in the
    # ingester) reads documents, spreadsheets, presentations, HTML and images and keeps
    # headings and tables. Mail and the formats read directly are unaffected.
    engine: Literal["tika", "docling"] = "tika"
    # On a docling failure, extract the same file with Tika instead of failing it.
    fallback: bool = True


class EmbeddingSpec(_Strict):
    model: str | None = None
    batch_size: int | None = Field(default=None, ge=1)


class SafetySpec(_Strict):
    max_delete_ratio: float = Field(default=0.25, ge=0.0, le=1.0)
    empty_source_guard: bool = True


class JobSpec(_Strict):
    id: str = Field(pattern=SLUG_PATTERN)
    enabled: bool = True
    description: str = ""
    source: SourceSpec
    filters: FiltersSpec = Field(default_factory=FiltersSpec)
    target: TargetSpec
    mode: Literal["full", "append", "upsert"]
    full_scope: Literal["job", "collection"] = "job"
    append_probe: Literal["auto", "state", "qdrant"] = "auto"
    schedule: ScheduleSpec = Field(default_factory=ScheduleSpec)
    chunking: ChunkingSpec = Field(default_factory=ChunkingSpec)
    extraction: ExtractionSpec = Field(default_factory=ExtractionSpec)
    embedding: EmbeddingSpec = Field(default_factory=EmbeddingSpec)
    safety: SafetySpec = Field(default_factory=SafetySpec)
    mcp_allow_full: bool = False
    expand_embedded: bool = False
    # The files inside a ZIP archive as documents of their own (qdrant-ingest 1.5).
    expand_archives: bool = False
    source_template: str = "{scheme}://{label}/{rel_path}"
    # Document properties written as payload fields (`document_date`, `document_author`).
    document_metadata: list[Literal["date", "author"]] = Field(default_factory=list)
    # off: index what is extracted. new: a document never indexed waits for approval.
    # flagged: only such a document with a quality flag waits.
    review: Literal["off", "new", "flagged"] = "off"

    @field_validator("document_metadata")
    @classmethod
    def _unique_metadata(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError(gettext("a document property is named twice"))
        return value

    @model_validator(mode="after")
    def _optional_fields_free(self) -> JobSpec:
        taken = set(self.target.extra_payload)
        clashes = {METADATA_PAYLOAD_KEYS[name] for name in self.document_metadata} & taken
        if self.chunking.table is not None:
            clashes |= TABLE_PAYLOAD_KEYS & taken
        if clashes:
            raise ValueError(
                gettext("extra payload may not set fields this job writes itself: %(keys)s")
                % {"keys": ", ".join(sorted(clashes))}
            )
        return self

    @field_validator("source_template")
    @classmethod
    def _placeholders(cls, value: str) -> str:
        if "{rel_path}" not in value or "{label}" not in value:
            raise ValueError(gettext("the source template must contain {label} and {rel_path}"))
        return value


# ---------------------------------------------------------------------------
# Named sources (qdrant-ingest 1.3, `catalog/named_sources.py`)
# ---------------------------------------------------------------------------

# The field of each source type that a job's `path` is appended to; the others take none.
PATH_FIELDS: dict[str, str] = {
    "s3": "prefix",
    "azureblob": "prefix",
    "webdav": "path",
    "sftp": "path",
    "smb": "path",
    "ftp": "path",
    "local": "path",
}


class SourceRef(_Strict):
    """A job's reference to a named source: `source: {ref, path?, label?}`."""

    ref: str = Field(pattern=SLUG_PATTERN)
    # Below the named source's own folder.
    path: str = ""
    # Defaults to the job id: the label names the job's cache directory and is never shared.
    label: str | None = Field(default=None, pattern=SLUG_PATTERN)

    @field_validator("path")
    @classmethod
    def _plain_relative(cls, value: str) -> str:
        path = value.strip("/")
        if path and any(part in ("", ".", "..") for part in path.split("/")):
            raise ValueError(gettext("use a plain relative path without '.' or '..'"))
        return path


_SOURCE_ADAPTER: TypeAdapter[Any] = TypeAdapter(SourceSpec)


@dataclass(frozen=True)
class NamedSource:
    """A named source as the catalog declares it: its name and its definition as written."""

    name: str
    # Everything but `name`, with the secret references unresolved.
    definition: dict[str, Any]

    @property
    def type(self) -> str:
        return str(self.definition.get("type") or "")


def is_source_ref(source: Any) -> bool:
    """Whether a job's `source` is a reference to a named source rather than a definition."""
    return isinstance(source, Mapping) and "ref" in source


def parse_sources(document: Mapping[str, Any]) -> tuple[dict[str, NamedSource], list[Issue]]:
    """The valid named sources of a catalog, and the problems of the others.

    A source that fails is left out, so every job that references it fails as well, as in the
    ingester. Problems carry no job and a field below `sources.<name>`.
    """
    raw = document.get("sources")
    sources: dict[str, NamedSource] = {}
    issues: list[Issue] = []
    if raw is None:
        return sources, issues
    if not isinstance(raw, list):
        return sources, [Issue(None, "sources", gettext("sources must be a list"))]
    for index, entry in enumerate(raw):
        where = f"sources[{index}]"
        if not isinstance(entry, Mapping):
            issues.append(Issue(None, where, gettext("a named source must be a mapping")))
            continue
        name = entry.get("name")
        if isinstance(name, str):
            where = f"sources.{name}"
        if not isinstance(name, str) or not _SLUG_RE.fullmatch(name):
            issues.append(
                Issue(
                    None,
                    f"{where}.name",
                    gettext(
                        "use lowercase letters, digits, '-' and '_' (up to 64, starting with a "
                        "letter or a digit)"
                    ),
                )
            )
            continue
        if name in sources or any(issue.field.startswith(where + ".") for issue in issues):
            issues.append(
                Issue(None, f"{where}.name", gettext("the source '%(name)s' is declared twice")
                      % {"name": name})
            )
            continue
        if "label" in entry:
            issues.append(
                Issue(
                    None,
                    f"{where}.label",
                    gettext("a named source has no label; each job that uses it sets its own"),
                )
            )
            continue
        definition = {str(key): value for key, value in entry.items() if key != "name"}
        try:
            _SOURCE_ADAPTER.validate_python({**definition, "label": name})
        except ValidationError as exc:
            for error in exc.errors():
                issue = _issue_from(None, {**error, "loc": ("source", *error["loc"])})
                field_name = issue.field.removeprefix("source").lstrip(".")
                issues.append(
                    Issue(None, f"{where}.{field_name}" if field_name else where, issue.message)
                )
            continue
        sources[name] = NamedSource(name=name, definition=copy.deepcopy(definition))
    return sources, issues


def _join(base: Any, sub: str) -> str:
    base_text = base if isinstance(base, str) else ""
    if not sub:
        return base_text
    if not base_text:
        return sub
    return base_text.rstrip("/") + "/" + sub


def resolve_source(
    raw_job: Mapping[str, Any], sources: Mapping[str, NamedSource] | None
) -> tuple[dict[str, Any], list[Issue]]:
    """The job with a `source: {ref: ...}` replaced by the definition it stands for.

    A job with an inline source is returned unchanged. The label defaults to the job id and
    the path is appended to the type's folder field, exactly as the ingester's loader does.
    """
    source = raw_job.get("source")
    if not is_source_ref(source):
        return dict(raw_job), []
    raw_id = raw_job.get("id")
    job_id = raw_id if isinstance(raw_id, str) and raw_id else None
    try:
        ref = SourceRef.model_validate(source)
    except ValidationError as exc:
        return dict(raw_job), [
            _issue_from(job_id, {**error, "loc": ("source", *error["loc"])})
            for error in exc.errors()
        ]
    named = (sources or {}).get(ref.ref)
    if named is None:
        return dict(raw_job), [
            Issue(
                job_id,
                "source.ref",
                gettext("unknown or invalid source '%(name)s'; declare it under Sources")
                % {"name": ref.ref},
            )
        ]
    definition = copy.deepcopy(named.definition)
    if ref.path:
        path_field = PATH_FIELDS.get(named.type)
        if path_field is None:
            return dict(raw_job), [
                Issue(
                    job_id,
                    "source.path",
                    gettext("a %(type)s source takes no path") % {"type": named.type},
                )
            ]
        definition[path_field] = _join(definition.get(path_field), ref.path)
    resolved = dict(raw_job)
    resolved["source"] = {**definition, "label": ref.label or job_id}
    return resolved, []


def named_source_problems(
    name: str, definition: Mapping[str, Any]
) -> list[Issue]:
    """What is wrong with one named source on its own (for the Sources page)."""
    _, issues = parse_sources({"sources": [{"name": name, **definition}]})
    return issues


_SECTION_MODELS: dict[str, type[_Strict]] = {
    "filters": FiltersSpec,
    "schedule": ScheduleSpec,
    "chunking": ChunkingSpec,
    "extraction": ExtractionSpec,
    "embedding": EmbeddingSpec,
    "safety": SafetySpec,
}

# Top-level keys of a job with a default of their own, and what it is.
TOP_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "description": "",
    "full_scope": "job",
    "append_probe": "auto",
    "mcp_allow_full": False,
    "expand_embedded": False,
    "expand_archives": False,
    "source_template": "{scheme}://{label}/{rel_path}",
    "document_metadata": [],
    "review": "off",
}


def section_defaults(section: str) -> dict[str, Any]:
    """What the ingester assumes for a section when neither the job nor the catalog says."""
    return _SECTION_MODELS[section]().model_dump()


# ---------------------------------------------------------------------------
# Problems
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Issue:
    """One problem, attributable to a job and a field, in the ingester's dotted form."""

    job_id: str | None
    field: str
    message: str

    def __str__(self) -> str:
        scope = f"{self.job_id}: " if self.job_id else ""
        return f"{scope}{self.field}: {self.message}"

    def as_dict(self) -> dict[str, Any]:
        return {"job_id": self.job_id, "field": self.field, "message": self.message}


_FRIENDLY: dict[str, str] = {
    "missing": N_("this is required"),
    "extra_forbidden": N_("is not a setting this version of the manager knows"),
    "string_too_short": N_("this is required"),
    "string_pattern_mismatch": N_("has a format the ingester does not accept"),
    "int_parsing": N_("must be a whole number"),
    "float_parsing": N_("must be a number"),
    "bool_parsing": N_("must be true or false"),
    "greater_than_equal": N_("is too small"),
    "less_than_equal": N_("is too large"),
}


def _issue_from(job_id: str | None, error: Mapping[str, Any]) -> Issue:
    loc = [str(part) for part in error["loc"]]
    # The union of sources names the chosen type inside the location (`source.s3.bucket`);
    # the ingester's own report does not, and the editor addresses fields without it.
    if len(loc) >= 2 and loc[0] == "source" and loc[1] in _SOURCE_MODELS:
        loc = [loc[0], *loc[2:]]
    path = ".".join(loc) or "<root>"
    kind = str(error.get("type"))
    text = str(error.get("msg", "is invalid"))
    if kind == "string_pattern_mismatch":
        tail = path.rsplit(".", 1)[-1]
        if tail in ("id", "label", "connection"):
            text = (
                gettext(
                    "use lowercase letters, digits, '-' and '_' (up to 64, starting with a "
                    "letter or a digit)"
                )
            )
        elif tail == "collection":
            text = (
                gettext(
                    "use letters, digits, '.', '_' and '-' (up to 128, starting with a letter or "
                    "a digit)"
                )
            )
        else:
            text = gettext(_FRIENDLY[kind])
    elif kind in _FRIENDLY:
        text = gettext(_FRIENDLY[kind])
    elif kind == "value_error":
        text = text.removeprefix("Value error, ")
    elif kind == "literal_error" and loc and loc[-1] == "type":
        text = gettext("choose one of the source types")
    return Issue(job_id, path, text)


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """The ingester's merge: dictionaries merge, everything else is replaced by the job's value."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def known_defaults(defaults: Mapping[str, Any] | None) -> dict[str, Any]:
    """The part of a catalog's `defaults:` the ingester applies."""
    if not isinstance(defaults, Mapping):
        return {}
    return {key: copy.deepcopy(defaults[key]) for key in DEFAULT_SECTIONS if key in defaults}


def effective(raw: Mapping[str, Any], defaults: Mapping[str, Any] | None) -> dict[str, Any]:
    """The job as the ingester merges it: the catalog defaults under the authored keys."""
    return deep_merge(known_defaults(defaults), raw)


def parse_job(
    raw: Mapping[str, Any],
    defaults: Mapping[str, Any] | None = None,
    *,
    label: str | None = None,
    sources: Mapping[str, NamedSource] | None = None,
) -> tuple[JobSpec | None, list[Issue]]:
    """Validate an authored job against the schema, with the catalog defaults merged in.

    A reference to a named source is resolved against `sources` first, as the ingester's
    loader does; without them such a job is refused as naming an unknown source.
    """
    raw_id = raw.get("id")
    job_id = raw_id if isinstance(raw_id, str) and raw_id else label
    resolved, problems = resolve_source(raw, sources)
    if problems:
        return None, [replace(issue, job_id=issue.job_id or job_id) for issue in problems]
    try:
        spec = JobSpec.model_validate(effective(resolved, defaults))
    except ValidationError as exc:
        return None, [_issue_from(job_id, error) for error in exc.errors()]
    return spec, []


# ---------------------------------------------------------------------------
# Settings of a newer ingester
# ---------------------------------------------------------------------------

# A form holds only the settings it knows, so an entry written from it would lose the others.
# Such an entry is refused before it is written, with every setting named.


def _would_be_lost(job_id: str | None, field: str) -> Issue:
    return Issue(
        job_id,
        field,
        gettext(
            "this version of the manager does not know this setting and would remove it on "
            "saving; change the entry in the job file on the server instead"
        ),
    )


def _extra_fields(exc: ValidationError) -> list[str]:
    """The dotted fields a validation error reports as unknown, as `_issue_from` names them."""
    return [
        _issue_from(None, error).field
        for error in exc.errors()
        if error["type"] == "extra_forbidden"
    ]


def unknown_job_fields(raw: Mapping[str, Any]) -> list[str]:
    """The settings of an authored job this mirror of the schema does not have."""
    source = raw.get("source")
    found: list[str] = []
    probe = dict(raw)
    if is_source_ref(source):
        # The union of definitions cannot read a reference: check it by its own model and put
        # a definition without unknown fields in its place.
        assert isinstance(source, Mapping)
        found += [f"source.{key}" for key in source if str(key) not in SourceRef.model_fields]
        probe["source"] = {"type": "local", "label": "x", "path": "x"}
    try:
        JobSpec.model_validate(probe)
    except ValidationError as exc:
        found += _extra_fields(exc)
    return sorted(found)


def unknown_source_fields(definition: Mapping[str, Any]) -> list[str]:
    """The settings of a named source (without its name) the mirror does not have."""
    try:
        _SOURCE_ADAPTER.validate_python({**definition, "label": "x"})
    except ValidationError as exc:
        return sorted(
            _issue_from(None, {**error, "loc": ("source", *error["loc"])}).field.removeprefix(
                "source."
            )
            for error in exc.errors()
            if error["type"] == "extra_forbidden"
        )
    return []


def unknown_defaults(defaults: Mapping[str, Any]) -> list[str]:
    """The sections and settings of a catalog's `defaults:` the mirror does not have."""
    found = [str(section) for section in defaults if section not in _SECTION_MODELS]
    for section, model in _SECTION_MODELS.items():
        value = defaults.get(section)
        if not isinstance(value, Mapping):
            continue
        try:
            model.model_validate(value)
        except ValidationError as exc:
            found += [f"{section}.{field}" for field in _extra_fields(exc)]
    return sorted(found)


def lost_job_fields(job_id: str | None, fields: Iterable[str]) -> list[Issue]:
    """The problems that keep an entry with unknown settings from being written from a form."""
    return [_would_be_lost(job_id, field) for field in fields]


# ---------------------------------------------------------------------------
# Writing a job back: only what differs from what it would inherit
# ---------------------------------------------------------------------------


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def inherited_sections(defaults: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Per section, what a job gets for a key it does not set: catalog default, else schema."""
    chosen = known_defaults(defaults)
    return {
        section: deep_merge(section_defaults(section), chosen.get(section) or {})
        for section in DEFAULT_SECTIONS
    }


def minimise(job: Mapping[str, Any], defaults: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The mapping to write for an edited job: everything it needs, nothing it inherits.

    Secret fields given as a bare name are written as a `${env:NAME}` reference. Input that
    is not a valid job is returned as far as it goes; validation is the caller's job.
    """
    out: dict[str, Any] = {"id": job.get("id")}
    if job.get("enabled") is False:
        out["enabled"] = False
    description = str(job.get("description") or "").strip()
    if description:
        out["description"] = description

    source_in = job.get("source")
    if is_source_ref(source_in):
        assert isinstance(source_in, Mapping)
        out["source"] = _minimise_ref(source_in)
    else:
        out["source"] = _minimise_source(source_in if isinstance(source_in, Mapping) else {})

    target_in = job.get("target")
    target = target_in if isinstance(target_in, Mapping) else {}
    out_target: dict[str, Any] = {
        "collection": target.get("collection"),
        "connection": target.get("connection"),
    }
    if target.get("acl_tags"):
        tags = [str(tag).strip() for tag in target["acl_tags"] if str(tag).strip()]
        if tags:
            out_target["acl_tags"] = tags
    for key in ("acl_users", "acl_groups"):
        names = _names(target.get(key))
        if names:
            out_target[key] = names
    rules_in = target.get("acl_rules")
    if isinstance(rules_in, list) and rules_in:
        out_target["acl_rules"] = [_minimise_rule(rule) for rule in rules_in]
    if target.get("extra_payload"):
        out_target["extra_payload"] = copy.deepcopy(dict(target["extra_payload"]))
    for key in ("hybrid", "text_index"):
        if target.get(key) not in (None, False):
            out_target[key] = target.get(key)
    out["target"] = out_target

    out["mode"] = job.get("mode")
    for key in TOP_DEFAULTS:
        if key in ("enabled", "description"):
            continue
        value = job.get(key)
        if value is not None and value != TOP_DEFAULTS[key]:
            out[key] = value

    inherited = inherited_sections(defaults)
    for section in DEFAULT_SECTIONS:
        section_in = job.get(section)
        if not isinstance(section_in, Mapping):
            continue
        kept: dict[str, Any] = {}
        for key, value in section_in.items():
            if section == "embedding" and key == "model":
                if not _empty(value):
                    kept[key] = value
                continue
            if _empty(value) and inherited[section].get(key) in (None, "", [], {}):
                continue
            if key in inherited[section] and value == inherited[section][key]:
                continue
            kept[key] = value
        if kept:
            out[section] = kept
    return out


def _names(value: Any) -> list[str]:
    """A list of persons or groups as written: trimmed, without blank entries."""
    if not isinstance(value, list):
        return []
    return [str(name).strip() for name in value if str(name).strip()]


def _minimise_rule(rule: Any) -> Any:
    """One entry of `acl_rules`, with an empty list left out.

    A rule naming nobody makes its folder readable by no one, so it is never dropped and
    keeps both lists, empty, to say so. Anything that is not a mapping is passed on for the
    schema to refuse.
    """
    if not isinstance(rule, Mapping):
        return rule
    out: dict[str, Any] = {"prefix": rule.get("prefix")}
    users, groups = _names(rule.get("users")), _names(rule.get("groups"))
    if users:
        out["users"] = users
    if groups:
        out["groups"] = groups
    if not users and not groups:
        out["users"], out["groups"] = [], []
    return out


def _as_reference(value: str) -> str:
    """`QI_SECRET_X` becomes `${env:QI_SECRET_X}`, `connect:<account>` becomes
    `${connect:<account>}`; a reference stays one.

    Anything else is returned as typed, so the schema check can refuse it by name instead of
    the page silently rewriting it into something that looks valid.
    """
    if secret_name(value) is not None or connect_account(value) is not None:
        return value
    bare = _CONNECT_BARE_RE.match(value)
    if bare is not None:
        return connect_ref(bare.group(1))
    return secret_ref(value) if _NAME_RE.match(value) else value


def _minimise_ref(source: Mapping[str, Any]) -> dict[str, Any]:
    """A reference to a named source: the name, and path and label only when set."""
    out: dict[str, Any] = {"ref": source.get("ref")}
    path = source.get("path")
    if isinstance(path, str) and path.strip("/").strip():
        out["path"] = path.strip().strip("/")
    elif path not in (None, ""):
        out["path"] = path
    label = source.get("label")
    if isinstance(label, str) and label.strip():
        out["label"] = label.strip()
    elif label not in (None, ""):
        out["label"] = label
    return out


def minimise_named_source(source: Mapping[str, Any]) -> dict[str, Any]:
    """The definition of a named source to write: the type's fields that are set, no label."""
    minimal = _minimise_source({**source, "label": None})
    minimal.pop("label", None)
    return minimal


def _minimise_rights(rights: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"provider": rights.get("provider")}
    group_map = rights.get("group_map")
    if isinstance(group_map, Mapping) and group_map:
        out["group_map"] = {
            str(key): str(value).strip() if isinstance(value, str) else value
            for key, value in group_map.items()
        }
    elif group_map not in (None, {}):
        out["group_map"] = group_map
    timeout = rights.get("timeout_seconds")
    if timeout not in (None, "", 30, 30.0):
        out["timeout_seconds"] = timeout
    return out


def _minimise_source(source: Mapping[str, Any]) -> dict[str, Any]:
    source_type = str(source.get("type") or "")
    out: dict[str, Any] = {"type": source_type, "label": source.get("label")}
    if source_type not in _SOURCE_MODELS:
        return out
    defaults = _source_defaults(source_type)
    secrets = secret_keys_of(source_type)
    model = _SOURCE_MODELS[source_type]
    required = {
        (info.alias or name)
        for name, info in model.model_fields.items()
        if info.is_required() and name not in ("type", "label")
    }
    for key, value in source.items():
        if key in ("type", "label"):
            continue
        if key in secrets and isinstance(value, str) and value.strip():
            out[key] = _as_reference(value.strip())
            continue
        if key == "rights" and isinstance(value, Mapping):
            out[key] = _minimise_rights(value)
            continue
        if key in required:
            out[key] = value
            continue
        if _empty(value) or (key in defaults and value == defaults[key]):
            continue
        out[key] = value
    return out


# ---------------------------------------------------------------------------
# The rules of the loader that need more than the schema
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuleContext:
    """What the ingester knows when it loads a catalog and a page has to ask for.

    `connections` and `secrets` are None when they cannot be read; the rule is then not
    checked here, and the ingester has the last word.
    """

    connections: frozenset[str] | None = None
    secrets: frozenset[str] | None = None
    system_collections: frozenset[str] = frozenset({"_collection_meta", "_rbac_acl"})
    local_root: str = LOCAL_ROOT


def _local_path_problem(path: str, root: str) -> str | None:
    mount = posixpath.normpath(root.replace("\\", "/")).rstrip("/")
    normalised = posixpath.normpath(path.replace("\\", "/"))
    if normalised != mount and not normalised.startswith(mount + "/"):
        return gettext(
            "local source paths must live under '%(mount)s' (got '%(path)s')"
        ) % {"mount": mount, "path": path}
    return None


def check_job(job_id: str, spec: JobSpec, ctx: RuleContext) -> list[Issue]:
    """The per-job rules of the ingester's loader that the schema does not carry."""
    issues: list[Issue] = []
    schedule = spec.schedule
    if schedule.cron is not None:
        problem = schedules.cron_error(schedule.cron)
        if problem:
            issues.append(Issue(job_id, "schedule.cron", problem))
    if schedule.timezone:
        # The ingester does not check the zone when it loads a catalog; an unknown one fails
        # later, when the job is scheduled. Refusing it here keeps it out of the file.
        try:
            zone(schedule.timezone)
        except ScheduleError as exc:
            issues.append(Issue(job_id, "schedule.timezone", str(exc)))
    if ctx.secrets is not None:
        for key in sorted(spec.source.secret_keys):
            value = spec.source.model_dump(by_alias=True).get(key)
            name = secret_name(value)
            if name is not None and name not in ctx.secrets:
                issues.append(
                    Issue(
                        job_id,
                        f"source.{key}",
                        gettext(
                            "the credential '%(name)s' does not exist; add it on the Credentials "
                            "page or choose another"
                        ) % {"name": name},
                    )
                )
    if isinstance(spec.source, WebdavSource) and spec.source.rights is not None:
        # The ingester's `JobConfig._rights_provider_rules`.
        if spec.target.acl_rules:
            issues.append(
                Issue(
                    job_id,
                    "target.acl_rules",
                    gettext(
                        "folder rules and rights from Nextcloud exclude each other; Nextcloud "
                        "provides the rights per folder"
                    ),
                )
            )
        if spec.mode == "append":
            issues.append(
                Issue(
                    job_id,
                    "mode",
                    gettext(
                        "rights from Nextcloud need the mode Keep in sync or Rebuild: adding "
                        "new files only never refreshes the rights of indexed documents"
                    ),
                )
            )
    if isinstance(spec.source, LocalSource):
        problem = _local_path_problem(spec.source.path, ctx.local_root)
        if problem:
            issues.append(Issue(job_id, "source.path", problem))
    if spec.enabled and not spec.embedding.model:
        issues.append(
            Issue(
                job_id,
                "embedding.model",
                gettext("no embedding model: set one for this job or in the catalog defaults"),
            )
        )
    if ctx.connections is not None and spec.target.connection not in ctx.connections:
        issues.append(
            Issue(
                job_id,
                "target.connection",
                gettext(
                    "unknown connection '%(connection)s'; add it on the Connections page"
                ) % {"connection": spec.target.connection},
            )
        )
    return issues


def _cross_job(specs: Iterable[tuple[str, JobSpec]], ctx: RuleContext) -> list[Issue]:
    issues: list[Issue] = []
    ordered = list(specs)
    seen: set[str] = set()
    for job_id, _ in ordered:
        if job_id in seen:
            issues.append(Issue(job_id, "id", gettext("duplicate job id")))
        seen.add(job_id)
    for job_id, spec in ordered:
        if spec.target.collection in ctx.system_collections:
            issues.append(
                Issue(
                    job_id,
                    "target.collection",
                    gettext(
                        "'%(collection)s' is a system collection and cannot be a target"
                    ) % {"collection": spec.target.collection},
                )
            )
    enabled = [(job_id, spec) for job_id, spec in ordered if spec.enabled]

    labels: dict[str, dict[str, str]] = {}
    for job_id, spec in enabled:
        by_label = labels.setdefault(spec.target.collection, {})
        other = by_label.get(spec.source.label)
        if other is not None:
            issues.append(
                Issue(
                    job_id,
                    "source.label",
                    gettext(
                        "the label '%(label)s' already serves the collection '%(collection)s' in "
                        "the job '%(other)s'; labels have to differ per collection"
                    ) % {
                        "label": spec.source.label,
                        "collection": spec.target.collection,
                        "other": other,
                    },
                )
            )
        else:
            by_label[spec.source.label] = job_id

    models: dict[str, tuple[str, str]] = {}
    connections: dict[str, tuple[str, str]] = {}
    for job_id, spec in enabled:
        model = spec.embedding.model
        if model:
            seen_model = models.get(spec.target.collection)
            if seen_model is not None and seen_model[0] != model:
                issues.append(
                    Issue(
                        job_id,
                        "embedding.model",
                        gettext(
                            "the collection '%(collection)s' is already served with '%(value)s' "
                            "by the job '%(value2)s'; one model per collection"
                        ) % {
                            "collection": spec.target.collection,
                            "value": seen_model[0],
                            "value2": seen_model[1],
                        },
                    )
                )
            elif seen_model is None:
                models[spec.target.collection] = (model, job_id)
        connection = spec.target.connection
        seen_connection = connections.get(spec.target.collection)
        if seen_connection is not None and seen_connection[0] != connection:
            issues.append(
                Issue(
                    job_id,
                    "target.connection",
                    gettext(
                        "the collection '%(collection)s' is already served over '%(value)s' by "
                        "the job '%(value2)s'; one connection per collection"
                    ) % {
                        "collection": spec.target.collection,
                        "value": seen_connection[0],
                        "value2": seen_connection[1],
                    },
                )
            )
        elif seen_connection is None:
            connections[spec.target.collection] = (connection, job_id)

    # Hybrid retrieval is a property of the collection (its sparse vector is declared when
    # the collection is created), so its jobs must agree on it.
    hybrids: dict[str, tuple[bool, str]] = {}
    for job_id, spec in enabled:
        seen_hybrid = hybrids.get(spec.target.collection)
        if seen_hybrid is not None and seen_hybrid[0] != spec.target.hybrid:
            issues.append(
                Issue(
                    job_id,
                    "target.hybrid",
                    gettext(
                        "the collection '%(collection)s' is served with keyword search "
                        "%(value)s by the job '%(value2)s'; every job of a collection must "
                        "set the same"
                    ) % {
                        "collection": spec.target.collection,
                        "value": gettext("on") if seen_hybrid[0] else gettext("off"),
                        "value2": seen_hybrid[1],
                    },
                )
            )
        elif seen_hybrid is None:
            hybrids[spec.target.collection] = (spec.target.hybrid, job_id)
    return issues


def check_catalog(document: Mapping[str, Any], ctx: RuleContext) -> list[Issue]:
    """What the ingester would say about a whole catalog: schema, per-job and cross-job rules."""
    issues: list[Issue] = []
    version = document.get("version")
    if version != 1:
        return [Issue(None, "version", gettext(
            "unsupported catalog version %(version)r; expected 1"
        ) % {"version": version})]
    defaults = document.get("defaults") or {}
    if not isinstance(defaults, Mapping):
        return [Issue(None, "defaults", gettext("defaults must be a mapping"))]
    unknown = set(defaults) - set(DEFAULT_SECTIONS)
    if unknown:
        issues.append(
            Issue(
                None,
                "defaults",
                gettext("unsupported defaults sections: %(sections)s")
                % {"sections": ", ".join(sorted(unknown))},
            )
        )
    sources, source_issues = parse_sources(document)
    issues.extend(source_issues)
    jobs = document.get("jobs") or []
    if not isinstance(jobs, list):
        return [*issues, Issue(None, "jobs", gettext("jobs must be a list"))]
    valid: list[tuple[str, JobSpec]] = []
    for index, raw in enumerate(jobs):
        if not isinstance(raw, Mapping):
            issues.append(Issue(None, f"jobs[{index}]", gettext("job must be a mapping")))
            continue
        spec, problems = parse_job(raw, defaults, label=f"jobs[{index}]", sources=sources)
        issues.extend(problems)
        if spec is None:
            continue
        issues.extend(check_job(spec.id, spec, ctx))
        valid.append((spec.id, spec))
    issues.extend(_cross_job(valid, ctx))
    return issues


def check_one(document: Mapping[str, Any], job_id: str, ctx: RuleContext) -> list[Issue]:
    """The problems that concern one job: its own, and the ones it causes with its neighbours."""
    return [issue for issue in check_catalog(document, ctx) if issue.job_id == job_id]


# ---------------------------------------------------------------------------
# What the editor renders
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldForm:
    """One input of a source's form."""

    key: str
    label: str
    kind: Literal["text", "integer", "bool", "secret", "folder", "select", "url"] = "text"
    required: bool = False
    default: Any = ""
    help: str = ""
    placeholder: str = ""
    options: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": gettext(self.label),
            "kind": self.kind,
            "required": self.required,
            "default": self.default,
            "help": gettext(self.help) if self.help else "",
            "placeholder": self.placeholder,
            "options": list(self.options),
        }


@dataclass(frozen=True)
class SourceForm:
    type: str
    title: str
    blurb: str
    fields: tuple[FieldForm, ...] = field(default=())
    # Needs the ingester to fetch the files first; a local folder is read in place.
    remote: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "type": self.type,
            "title": gettext(self.title),
            "blurb": gettext(self.blurb),
            "remote": self.remote,
            "fields": [item.as_dict() for item in self.fields],
        }


_VENDORS = (
    "other",
    "nextcloud",
    "owncloud",
    "sharepoint",
    "sharepoint-ntlm",
    "fastmail",
    "rclone",
)

SOURCE_FORMS: dict[str, SourceForm] = {
    "local": SourceForm(
        "local",
        N_("Folder on the server"),
        N_("A folder in the documents area. Read in place, nothing is copied."),
        (
            FieldForm(
                "path",
                "Folder",
                "folder",
                True,
                help=N_("Below /data/local, which is the documents folder of the RAG module."),
                placeholder="/data/local/handbook",
            ),
        ),
        remote=False,
    ),
    "s3": SourceForm(
        "s3",
        N_("S3 bucket"),
        N_("Amazon S3 or any S3-compatible store (MinIO, Wasabi, Ceph ...)."),
        (
            FieldForm("bucket", N_("Bucket"), "text", True, placeholder="acme-reports"),
            FieldForm("prefix", N_("Folder inside the bucket"), "text", placeholder="published/"),
            FieldForm("provider", N_("Provider"), "text", default="AWS",
                      help=N_("AWS, Minio, Wasabi, Ceph, Other ...; the name rclone uses.")),
            FieldForm("region", N_("Region"), "text", placeholder="eu-central-1"),
            FieldForm("endpoint", N_("Endpoint"), "url",
                      help=N_("Only for a store that is not AWS."),
                      placeholder="https://s3.example.com"),
            FieldForm("access_key_id", N_("Access key ID"), "secret"),
            FieldForm("secret_access_key", N_("Secret access key"), "secret"),
        ),
    ),
    "webdav": SourceForm(
        "webdav",
        "WebDAV",
        N_("Nextcloud, ownCloud, SharePoint and other WebDAV servers."),
        (
            FieldForm("url", N_("URL"), "url", True,
                      placeholder="https://cloud.example.com/remote.php/dav/files/me/Docs"),
            FieldForm("vendor", N_("Server type"), "select", default="other", options=_VENDORS),
            FieldForm("user", N_("User name"), "text"),
            FieldForm("pass", N_("Password"), "secret"),
            FieldForm("path", N_("Folder below the URL"), "text",
                      help=N_("Optional. Needs qdrant-ingest 1.3 or later.")),
        ),
    ),
    "sftp": SourceForm(
        "sftp",
        "SFTP",
        N_("A directory on a server reached over SSH."),
        (
            FieldForm("host", N_("Host"), "text", True, placeholder="sftp.example.com"),
            FieldForm("port", N_("Port"), "integer", default=22),
            FieldForm("user", N_("User name"), "text"),
            FieldForm("pass", N_("Password"), "secret"),
            FieldForm("key_file", N_("Private key"), "secret",
                      help=N_("The key itself (PEM text) as a credential, not a path.")),
            FieldForm("path", N_("Directory"), "text", default="/", placeholder="/export/legal"),
        ),
    ),
    "smb": SourceForm(
        "smb",
        N_("SMB share"),
        N_("A Windows or Samba file share."),
        (
            FieldForm("host", N_("Host"), "text", True, placeholder="files.example.com"),
            FieldForm("share", N_("Share"), "text", True, placeholder="documents"),
            FieldForm("user", N_("User name"), "text"),
            FieldForm("pass", N_("Password"), "secret"),
            FieldForm("path", N_("Folder in the share"), "text"),
        ),
    ),
    "ftp": SourceForm(
        "ftp",
        "FTP",
        N_("A directory on an FTP server."),
        (
            FieldForm("host", N_("Host"), "text", True, placeholder="ftp.example.com"),
            FieldForm("port", N_("Port"), "integer", default=21),
            FieldForm("user", N_("User name"), "text"),
            FieldForm("pass", N_("Password"), "secret"),
            FieldForm("path", N_("Directory"), "text"),
            FieldForm("tls", N_("Use explicit TLS"), "bool", default=False),
        ),
    ),
    "gdrive": SourceForm(
        "gdrive",
        N_("Google Drive"),
        N_("A Google Drive, read with a service account or a token."),
        (
            FieldForm("service_account_json", N_("Service account (JSON)"), "secret",
                      help=N_("The JSON of the service account as a credential.")),
            FieldForm("token", N_("OAuth token"), "secret"),
            FieldForm("root_folder_id", N_("Root folder ID"), "text",
                      help=N_("Limits the job to one folder. Leave empty for the whole drive.")),
        ),
    ),
    "azureblob": SourceForm(
        "azureblob",
        N_("Azure Blob Storage"),
        N_("A container in an Azure storage account."),
        (
            FieldForm("account", N_("Storage account"), "text", True),
            FieldForm("container", N_("Container"), "text", True),
            FieldForm("key", N_("Account key"), "secret"),
            FieldForm("sas_url", N_("SAS URL"), "secret"),
            FieldForm("prefix", N_("Folder in the container"), "text"),
        ),
    ),
    "http": SourceForm(
        "http",
        N_("Web directory"),
        N_("A web server that lists its files (an Apache or nginx index)."),
        (FieldForm("url", N_("URL"), "url", True, placeholder="https://files.example.com/docs/"),),
    ),
}


def source_forms() -> list[dict[str, Any]]:
    return [form.as_dict() for form in SOURCE_FORMS.values()]


def form_keys(source_type: str) -> set[str]:
    return {item.key for item in SOURCE_FORMS[source_type].fields}


def model_keys(source_type: str) -> set[str]:
    """The authored keys of a source type, without `type` and `label`."""
    model = _SOURCE_MODELS[source_type]
    return {
        (info.alias or name)
        for name, info in model.model_fields.items()
        if name not in ("type", "label")
    }


def is_valid_id(value: str) -> bool:
    return _SLUG_RE.fullmatch(value) is not None


def id_problem(value: str) -> str | None:
    """Why an id cannot be used for a new job, or None."""
    if not is_valid_id(value):
        return (
            gettext(
                "use lowercase letters, digits, '-' and '_' (up to 64, starting with a letter or "
                "a digit)"
            )
        )
    if value in RESERVED_IDS:
        return gettext("'%(value)s' is reserved") % {"value": value}
    if value.startswith(MANAGED_PREFIX):
        return (
            gettext(
                "ids starting with '%(MANAGED_PREFIX)s' belong to the Embedding page; choose "
                "another"
            ) % {"MANAGED_PREFIX": MANAGED_PREFIX}
        )
    return None

