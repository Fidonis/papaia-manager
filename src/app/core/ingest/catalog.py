"""The managed jobs in the ingester's job catalog, `ai/rag/catalog/jobs.yaml`.

The ingester can only run what `jobs.yaml` declares and has no API to create a job, so the
manager keeps two jobs per (connection, collection) there, one for each kind of source:

* `upload`: the staging folder of one upload. The job's path is changed for every run.
* `folder`: the documents folder itself, narrowed by `filters.include` to what was selected.

Their ids start with `MANAGED_PREFIX`, which belongs to the manager: every other job is left
exactly as the operator or the ingester's own interface wrote it, and an entry with a managed
id is replaced as a whole. The job is manual-only (no schedule) and its stored mode is
`append`, the one that cannot delete or update anything, so a run started from the ingester's
own interface can do no harm. The manager chooses the real mode for each run in the run
request.

Two things decide the rest of this module:

* **A document's identity is the job, the source label and the path inside the source.** The
  ingester derives every point id from them, so the job id and the label are stable for a
  collection, and a file that is uploaded again under the same relative path replaces its
  chunks instead of adding a second copy. That is the "update by file name" of the feature,
  with the directory part of the name included.
* **The ingester refuses a catalog with one invalid job as a whole**, and keeps serving the
  previous one. The manager therefore checks the rules the ingester checks across jobs
  (one connection and one embedding model per collection, distinct labels) before it writes,
  and the service rolls its write back if the ingester still does not take it.

Writing is compare-and-swap on the bytes, like `connections.yaml` (see
`app.core.vectordb.catalog_io`). The document is parsed and dumped again, so comments and
blank lines are lost on a write, as they are when the ingester's own form saves a job; the
previous content is kept as `jobs.yaml.bak`, and nothing is written when the entry is
already as it should be.
"""
from __future__ import annotations

import copy
import hashlib
import os
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.core.ingest.errors import CatalogConflict, CatalogRejected
from app.core.vectordb import catalog_io
from app.core.vectordb.ingest_file import entry_etag
from app.core.vectordb.jobs_usage import JOBS_RELPATH
from app.i18n import gettext

MANAGED_PREFIX = "mgr-"

KIND_UPLOAD = "upload"
KIND_FOLDER = "folder"
_KINDS = {KIND_UPLOAD: "u", KIND_FOLDER: "f"}

# The label is the authority of the `source` URI of every point (`local://<label>/<path>`),
# so it is what search results show. Prefixed so it cannot clash with a label an operator
# chose for a job of their own on the same collection.
LABELS = {KIND_UPLOAD: "manager-upload", KIND_FOLDER: "manager-folder"}

# Where the ingester sees the documents folder.
LOCAL_ROOT = "/data/local"

DESCRIPTION = (
    "Managed by the papaia manager (Embedding page). The next run overwrites changes."
)

# The ingester's rules, as far as the manager has to know them to refuse early.
COLLECTION_PATTERN = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}")
_ID_SLUG = re.compile(r"[^a-z0-9]+")

_TMP_NAME = ".jobs.yaml.manager.tmp"
_BACKUP_TMP_NAME = ".jobs.yaml.bak.manager.tmp"
_MAX_ATTEMPTS = 3

# Process-wide, for the manager's own writers. It says nothing about the ingester.
_LOCK = threading.Lock()


def managed_job_id(connection: str, collection: str, kind: str) -> str:
    """The id of the job for one (connection, collection, kind), within the ingester's id rule.

    A readable slug of the collection, a hash of the pair so two collections whose names
    differ only in case or punctuation do not meet, and the kind. At most 47 characters.
    """
    if kind not in _KINDS:
        raise ValueError(gettext("unknown source kind %(kind)r") % {"kind": kind})
    slug = _ID_SLUG.sub("-", collection.lower()).strip("-")[:32] or "c"
    digest = hashlib.sha256(f"{connection}|{collection}".encode()).hexdigest()[:8]
    return f"{MANAGED_PREFIX}{slug}-{digest}-{_KINDS[kind]}"


def is_managed(job_id: object) -> bool:
    return isinstance(job_id, str) and job_id.startswith(MANAGED_PREFIX)


def kind_of(job_id: str) -> str | None:
    """The kind of source a managed job reads (`upload` or `folder`), or None for any other.

    The kind is the last part of the id (see `managed_job_id`), which is how a run, which
    knows only its job, tells the page what it read.
    """
    if not is_managed(job_id):
        return None
    for kind, suffix in _KINDS.items():
        if job_id.endswith(f"-{suffix}"):
            return kind
    return None


def build_job(
    *,
    kind: str,
    connection: str,
    collection: str,
    model: str,
    source_path: str,
    include: list[str] | None,
    exclude: list[str] | None = None,
) -> dict[str, Any]:
    """The catalog entry for one run, in the key order the ingester's own writer produces."""
    job: dict[str, Any] = {
        "id": managed_job_id(connection, collection, kind),
        "description": DESCRIPTION,
        "source": {"type": "local", "label": LABELS[kind], "path": source_path},
    }
    filters: dict[str, Any] = {}
    if include:
        filters["include"] = list(include)
    if exclude:
        filters["exclude"] = list(exclude)
    if filters:
        job["filters"] = filters
    job["target"] = {"collection": collection, "connection": connection}
    job["mode"] = "append"
    job["embedding"] = {"model": model}
    return job


# ---------------------------------------------------------------------------
# Reading the catalog
# ---------------------------------------------------------------------------


def _enabled(job: dict[str, Any]) -> bool:
    return job.get("enabled", True) is not False


def _collection_of(job: dict[str, Any]) -> str | None:
    target = job.get("target")
    value = target.get("collection") if isinstance(target, dict) else None
    return value if isinstance(value, str) else None


def _connection_of(job: dict[str, Any]) -> str | None:
    target = job.get("target")
    value = target.get("connection") if isinstance(target, dict) else None
    return value if isinstance(value, str) else None


def _label_of(job: dict[str, Any]) -> str | None:
    source = job.get("source")
    value = source.get("label") if isinstance(source, dict) else None
    return value if isinstance(value, str) else None


def _model_of(document: dict[str, Any], job: dict[str, Any]) -> str | None:
    embedding = job.get("embedding")
    model = embedding.get("model") if isinstance(embedding, dict) else None
    if isinstance(model, str) and model:
        return model
    defaults = document.get("defaults")
    inherited = defaults.get("embedding") if isinstance(defaults, dict) else None
    fallback = inherited.get("model") if isinstance(inherited, dict) else None
    return fallback if isinstance(fallback, str) and fallback else None


def _jobs_of(document: dict[str, Any]) -> list[dict[str, Any]]:
    return [job for job in document.get("jobs") or [] if isinstance(job, dict)]


def other_jobs_for(document: dict[str, Any], collection: str, exclude: set[str]) -> list[str]:
    """Ids of the enabled jobs, other than `exclude`, that write to a collection of that name."""
    return [
        str(job.get("id"))
        for job in _jobs_of(document)
        if _enabled(job) and _collection_of(job) == collection and job.get("id") not in exclude
    ]


def catalog_problems(
    document: dict[str, Any], job_id: str, connections: set[str] | None
) -> list[str]:
    """What the ingester would refuse about `job_id` once the document is loaded.

    The cross-job rules of its loader: every job serving one collection uses one connection
    and one embedding model, and two enabled jobs on one collection need different labels.
    `connections` is the set of names in `connections.yaml`, or None when it cannot be read
    (then the connection is not checked here and the ingester has the last word).
    """
    mine = next((job for job in _jobs_of(document) if job.get("id") == job_id), None)
    if mine is None:
        return []
    collection = _collection_of(mine)
    connection = _connection_of(mine)
    problems: list[str] = []
    if connections is not None and connection not in connections:
        problems.append(gettext(
            "the connection %(connection)r is not in connections.yaml"
        ) % {"connection": connection})
    label = _label_of(mine)
    model = _model_of(document, mine)
    for other in _jobs_of(document):
        if other is mine or not _enabled(other) or _collection_of(other) != collection:
            continue
        job = other.get("id")
        if _connection_of(other) != connection:
            problems.append(
                gettext(
                    "the job %(job)r writes to the collection %(collection)r on the connection "
                    "%(connection)r; a collection lives in exactly one database"
                )
                % {"job": job, "collection": collection, "connection": _connection_of(other)}
            )
        other_model = _model_of(document, other)
        if model and other_model and other_model != model:
            problems.append(
                gettext(
                    "the job %(job)r embeds %(collection)r with %(other)r; a collection records "
                    "exactly one model, and this run uses %(model)r"
                )
                % {"job": job, "collection": collection, "other": other_model, "model": model}
            )
        if label is not None and _label_of(other) == label:
            problems.append(
                gettext(
                    "the job %(job)r already uses the source label %(label)r on %(collection)r"
                )
                % {"job": job, "label": label, "collection": collection}
            )
    return problems


# ---------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JobsSnapshot:
    """The file as read once."""

    path: Path
    exists: bool
    writable: bool
    raw: bytes
    revision: str
    document: dict[str, Any]
    structural_error: str | None = None


@dataclass(frozen=True)
class Written:
    """What a write changed, so the caller can undo it."""

    before: bytes
    existed: bool
    after: JobsSnapshot
    changed: bool


def _starter() -> dict[str, Any]:
    return {"version": 1, "jobs": []}


def _parse(raw: bytes) -> tuple[dict[str, Any], str | None]:
    """The document, or the reason it cannot be changed."""
    try:
        document = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        first = str(exc).strip().splitlines()[0] if str(exc).strip() else gettext("invalid YAML")
        return _starter(), gettext("invalid YAML: %(first)s") % {"first": first}
    if document is None:
        document = {}
    if not isinstance(document, dict):
        return _starter(), gettext("the top level must be a mapping")
    document.setdefault("version", 1)
    if document["version"] != 1:
        return _starter(), gettext(
            "unsupported jobs version %(value)r; expected 1"
        ) % {"value": document['version']}
    jobs = document.get("jobs")
    if jobs is None:
        document["jobs"] = []
    elif not isinstance(jobs, list):
        return _starter(), gettext("jobs must be a list")
    return document, None


def jobs_reading_with(document: dict[str, Any], engine: str) -> list[str]:
    """The ids of the jobs whose text extraction is `engine`, their own or the catalog default.

    Disabled jobs count: the ingester checks them as well when it loads the catalog."""

    def engine_of(section: Any) -> Any:
        extraction = section.get("extraction") if isinstance(section, dict) else None
        return extraction.get("engine") if isinstance(extraction, dict) else None

    default = engine_of(document.get("defaults"))
    return [
        str(job.get("id"))
        for job in document.get("jobs") or []
        if isinstance(job, dict) and (engine_of(job) or default) == engine
    ]


class JobsFileRepository:
    """`jobs.yaml` of the RAG module, read and changed on behalf of the manager."""

    def __init__(self, config_dir: str | Path) -> None:
        self._path = Path(config_dir) / JOBS_RELPATH

    @property
    def path(self) -> Path:
        return self._path

    def snapshot(self) -> JobsSnapshot:
        """The file as it is now. Never raises."""
        directory = self._path.parent
        writable = directory.is_dir() and os.access(directory, os.W_OK)
        try:
            raw = self._path.read_bytes()
        except FileNotFoundError:
            return JobsSnapshot(self._path, False, writable, b"", "", _starter())
        except OSError as exc:
            return JobsSnapshot(
                self._path,
                True,
                writable,
                b"",
                "",
                _starter(),
                gettext("the file cannot be read: %(value)s") % {"value": exc.strerror or exc},
            )
        document, problem = _parse(raw)
        return JobsSnapshot(
            self._path, True, writable, raw, catalog_io.revision(raw), document, problem
        )

    def update(
        self,
        mutate: Callable[[dict[str, Any]], None],
        rules: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> Written:
        """Change the parsed document with `mutate` and write the result, compare-and-swap.

        `mutate` changes a copy of the document in place. It runs again, on the then-current
        content, if the file changed while the write was prepared, so it has to be a function
        of the document alone, and it is where a change that no longer applies says so (it
        raises `CatalogConflict` for a stale entry, `CatalogRejected` for anything else).
        `rules` receives the document that would be written and returns what the ingester
        would refuse about it. Raises `CatalogRejected` for a file that cannot be changed, a
        change the rules refuse and a write that fails or keeps losing the race.
        """
        with _LOCK:
            for _ in range(_MAX_ATTEMPTS):
                snapshot = self.snapshot()
                if snapshot.structural_error is not None:
                    raise CatalogRejected(
                        gettext(
                            "jobs.yaml cannot be changed: %(structural_error)s"
                        ) % {"structural_error": snapshot.structural_error}
                    )
                document = copy.deepcopy(snapshot.document)
                mutate(document)

                if snapshot.exists and document == snapshot.document:
                    return Written(snapshot.raw, True, snapshot, changed=False)
                if rules is not None:
                    problems = rules(document)
                    if problems:
                        raise CatalogRejected(
                            gettext("jobs.yaml would not be valid for the ingester: %(problems)s")
                            % {"problems": "; ".join(problems)},
                            tuple(problems),
                        )
                data = catalog_io.dump_document(document).encode("utf-8")
                if self._swap(snapshot, data):
                    return Written(snapshot.raw, snapshot.exists, self.snapshot(), changed=True)
            raise CatalogRejected(
                gettext("jobs.yaml keeps changing while the manager writes it; try again")
            )

    def upsert(
        self,
        job: dict[str, Any],
        rules: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> Written:
        """Make `job` the entry with its id, leaving every other entry as it is."""
        job_id = str(job["id"])

        def mutate(document: dict[str, Any]) -> None:
            jobs = document["jobs"]
            for index, existing in enumerate(jobs):
                if isinstance(existing, dict) and existing.get("id") == job_id:
                    jobs[index] = copy.deepcopy(job)
                    return
            jobs.append(copy.deepcopy(job))

        return self.update(mutate, rules)

    def put_job(
        self,
        job: dict[str, Any],
        *,
        create: bool,
        etag: str | None = None,
        rules: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> Written:
        """Create a job, or replace one in place (its position in the file is kept).

        A create refuses an id that exists, so nobody overwrites a job by choosing its name.
        A replace refuses when the entry is no longer what the caller edited (`etag`), so an
        edit made meanwhile by another administrator, or by the ingester's own interface, is
        not silently overwritten.
        """
        job_id = str(job["id"])

        def mutate(document: dict[str, Any]) -> None:
            jobs = document["jobs"]
            index = _index_of(jobs, job_id)
            if create:
                if index is not None:
                    raise CatalogConflict(gettext(
                        "A job with the id %(job_id)r already exists."
                    ) % {"job_id": job_id})
                jobs.append(copy.deepcopy(job))
                return
            if index is None:
                raise CatalogConflict(gettext(
                    "The job %(job_id)r is no longer in jobs.yaml."
                ) % {"job_id": job_id})
            _check_etag(jobs[index], etag, job_id)
            jobs[index] = copy.deepcopy(job)

        return self.update(mutate, rules)

    def remove_job(self, job_id: str, *, etag: str | None = None) -> Written:
        def mutate(document: dict[str, Any]) -> None:
            jobs = document["jobs"]
            index = _index_of(jobs, job_id)
            if index is None:
                raise CatalogConflict(gettext(
                    "The job %(job_id)r is no longer in jobs.yaml."
                ) % {"job_id": job_id})
            _check_etag(jobs[index], etag, job_id)
            del jobs[index]

        return self.update(mutate)

    def set_enabled(
        self,
        job_id: str,
        enabled: bool,
        *,
        rules: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> Written:
        """`enabled: false` for a disabled job; the key is dropped again when it is enabled.

        The ingester's default is enabled, so a job the operator never touched stays as short
        as it was.
        """

        def mutate(document: dict[str, Any]) -> None:
            jobs = document["jobs"]
            index = _index_of(jobs, job_id)
            if index is None:
                raise CatalogConflict(gettext(
                    "The job %(job_id)r is no longer in jobs.yaml."
                ) % {"job_id": job_id})
            job = jobs[index]
            if enabled:
                job.pop("enabled", None)
            else:
                job["enabled"] = False

        return self.update(mutate, rules)

    def set_defaults(
        self,
        defaults: dict[str, Any],
        rules: Callable[[dict[str, Any]], list[str]] | None = None,
    ) -> Written:
        """Replace the `defaults:` section (an empty mapping removes it)."""

        def mutate(document: dict[str, Any]) -> None:
            if defaults:
                document["defaults"] = copy.deepcopy(defaults)
            else:
                document.pop("defaults", None)

        return self.update(mutate, rules)

    def replace_raw(self, raw: bytes, *, expected_revision: str) -> Written:
        """Replace the whole file with `raw`, byte for byte, if it is still the one that was edited.

        This is the raw editor: comments and blank lines stay as typed. The caller has
        validated the text. A file that changed since `expected_revision` is a conflict, not
        an overwrite, so the administrator sees what changed before deciding again.
        """
        with _LOCK:
            snapshot = self.snapshot()
            if snapshot.revision != expected_revision:
                raise CatalogConflict(
                    gettext(
                        "jobs.yaml changed since it was opened. Reload the page to see the "
                        "current content."
                    )
                )
            if snapshot.exists and snapshot.raw == raw:
                return Written(snapshot.raw, True, snapshot, changed=False)
            if not self._swap(snapshot, raw):
                raise CatalogConflict(
                    gettext(
                        "jobs.yaml changed while it was being saved. Reload the page and try "
                        "again."
                    )
                )
            return Written(snapshot.raw, snapshot.exists, self.snapshot(), changed=True)

    def restore(self, written: Written) -> bool:
        """Put the previous content back, if the file is still the one `written` produced.

        False when somebody else changed the file since (then it is left alone) or when it
        cannot be written.
        """
        if not written.changed:
            return True
        after = written.after
        with _LOCK:
            try:
                if not written.existed:
                    if catalog_io.revision(self._path.read_bytes()) != after.revision:
                        return False
                    self._path.unlink()
                    return True
                return catalog_io.swap(
                    self._path,
                    tmp_name=_TMP_NAME,
                    backup_tmp_name=_BACKUP_TMP_NAME,
                    expected_revision=after.revision,
                    existed=True,
                    previous=after.raw,
                    data=written.before,
                )
            except OSError:
                return False

    def _swap(self, snapshot: JobsSnapshot, data: bytes) -> bool:
        directory = self._path.parent
        if not directory.is_dir():
            raise CatalogRejected(gettext(
                "%(directory)s does not exist; the manager does not create it"
            ) % {"directory": directory})
        try:
            return catalog_io.swap(
                self._path,
                tmp_name=_TMP_NAME,
                backup_tmp_name=_BACKUP_TMP_NAME,
                expected_revision=snapshot.revision,
                existed=snapshot.exists,
                previous=snapshot.raw,
                data=data,
            )
        except OSError as exc:
            raise CatalogRejected(
                gettext(
                    "%(directory)s does not accept the change (%(value)s); the job catalog is "
                    "read-only here"
                ) % {"directory": directory, "value": exc.strerror or type(exc).__name__}
            ) from exc


def _index_of(jobs: list[Any], job_id: str) -> int | None:
    for index, job in enumerate(jobs):
        if isinstance(job, dict) and job.get("id") == job_id:
            return index
    return None


def entry_etag_of(job: dict[str, Any]) -> str:
    """The fingerprint a caller sends back to say which version of a job it edited."""
    return entry_etag(job)


def _check_etag(existing: dict[str, Any], etag: str | None, job_id: str) -> None:
    if etag is not None and entry_etag(existing) != etag:
        raise CatalogConflict(
            gettext(
                "The job %(job_id)r was changed by somebody else since it was opened. Reload it "
                "to see the current version."
            ) % {"job_id": job_id}
        )
