"""The operation `rag.uploads/put_document@1`: another module puts a document into a job's folder.

A workflow (Flow, with its service token or a person's delegated token) hands the manager one
document, a collection and a folder. The manager writes the document into the documents folder
of the ingester, where a job that reads that folder picks it up, and starts a run of the job.
The ingester itself has no way to take a file; this is the same documents folder the Embedding
page shows.

What has to hold, in this order:

* **The caller is released twice.** Its token passed the check chain for the audience
  `papaia-manager-api` (the azp allow list of the core, `app.auth.service_token`), and an
  administrator approved its client for the job on the job's overview. The approvals are the
  manager's own file, `$PAPAIA_CONFIG_DIR/manager/rag-uploads/approvals.json`.
* **The target is one job.** Among the jobs approved for the client, the one that writes into
  the collection and whose local folder holds the folder of the request; the deepest folder wins
  and a tie is refused. Only an enabled job with a folder of the documents folder as its source
  (`local`, below `/data/local`, never the staging area of the Embedding page) that adds or keeps
  in sync is a target: a rebuilding job would replace the collection on every upload, and the
  staging area is emptied after each run.
* **The document is one the job reads.** A name that the job's `filters` leave out would be
  accepted and never embedded, so it is refused. Its type is one of `RAG_SERVICE_UPLOAD_TYPES`
  and its content looks like that type; its size is at most `RAG_SERVICE_UPLOAD_MAX_MB`.
* **Writing is atomic.** The bytes go to a temporary name in the folder and are renamed into
  place; a document of the same name is replaced, which is the update.
* **The run follows.** A run of the job is started; while one is working (or a restore, an
  upgrade or a stack action blocks runs) the job is remembered in
  `$PAPAIA_CONFIG_DIR/manager/rag-uploads/pending.json` and the background watcher starts one
  run once the job is free, so many documents in a row cost one more run, not one each.

Every accepted and every refused call is written to the audit log with the client, the job and
the size, never the content.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import io
import json
import logging
import lzma
import os
import re
import secrets
import threading
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from papaia_kit.names import Kind, is_valid

from app.core.ingest.documents import clean_rel
from app.core.ingest.errors import (
    Conflict,
    IngestError,
    InvalidRequest,
    NotFound,
    TooLarge,
)
from app.core.ingest.jobs_service import JobsService, RunOptions
from app.core.ingest.jobspec import LOCAL_ROOT
from app.core.ingest.uploads import UPLOADS_DIR, clean_upload_path
from app.i18n import gettext as _

log = logging.getLogger(__name__)

CATALOG_ID = "rag.uploads"
OPERATION = "put_document"
VERSION = 1

STATE_DIR = Path("manager") / "rag-uploads"
APPROVALS_FILE = STATE_DIR / "approvals.json"
PENDING_FILE = STATE_DIR / "pending.json"
FILE_MODE = 0o640
DIR_MODE = 0o750
MAX_CLIENTS = 20
# A job that stays blocked this long is given up; the next upload remembers it again.
PENDING_TTL = timedelta(hours=24)
UPLOADABLE_MODES = frozenset({"append", "upsert"})

_LOCK = threading.RLock()

# What a type looks like: the first bytes, or a check of the whole content.
_ZIP = b"PK\x03\x04"
_OOXML = {"docx": "word/", "xlsx": "xl/", "pptx": "ppt/"}
_ODF = {
    "odt": "application/vnd.oasis.opendocument.text",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odp": "application/vnd.oasis.opendocument.presentation",
}
_TEXT_TYPES = frozenset({"txt", "md", "html", "htm", "csv"})
KNOWN_TYPES = frozenset({"pdf", "rtf", *_OOXML, *_ODF, *_TEXT_TYPES})


class NotApproved(Exception):  # noqa: N818 - reads as the answer: a 403
    """The client is not approved for a job that matches the request."""


# ── approvals ────────────────────────────────────────────────────────────────


def _atomic_write(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(document, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("%s cannot be read (%s); treated as empty", path, type(exc).__name__)
        return {}
    return data if isinstance(data, dict) else {}


def valid_client(name: str) -> bool:
    """A client or service account name of the platform's naming rules."""
    return isinstance(name, str) and (
        is_valid(name, Kind.CLIENT) or is_valid(name, Kind.SERVICE_ACCOUNT)
    )


def approvals(config_dir: str) -> dict[str, list[str]]:
    """Per job the clients approved to put documents into it."""
    with _LOCK:
        jobs = _read(Path(config_dir) / APPROVALS_FILE).get("jobs")
    result: dict[str, list[str]] = {}
    if isinstance(jobs, dict):
        for job_id, clients in jobs.items():
            if isinstance(job_id, str) and isinstance(clients, list):
                kept = sorted({c for c in clients if isinstance(c, str) and valid_client(c)})
                if kept:
                    result[job_id] = kept
    return result


def clients_of(config_dir: str, job_id: str) -> list[str]:
    return approvals(config_dir).get(job_id, [])


def set_clients(config_dir: str, job_id: str, clients: Iterable[str]) -> list[str]:
    """Replace the approved clients of a job; an empty list withdraws the approval."""
    wanted = sorted({c.strip() for c in clients if c.strip()})
    for client in wanted:
        if not valid_client(client):
            raise InvalidRequest(
                _("%(client)r is not a client name of the platform.") % {"client": client}
            )
    if len(wanted) > MAX_CLIENTS:
        raise InvalidRequest(
            _("At most %(count)s clients can be approved for a job.") % {"count": MAX_CLIENTS}
        )
    with _LOCK:
        path = Path(config_dir) / APPROVALS_FILE
        document = _read(path)
        jobs = document.get("jobs") if isinstance(document.get("jobs"), dict) else {}
        assert isinstance(jobs, dict)  # noqa: S101 - narrowed above
        if wanted:
            jobs[job_id] = wanted
        else:
            jobs.pop(job_id, None)
        _atomic_write(path, {"version": 1, "jobs": jobs})
    return wanted


# ── targets ──────────────────────────────────────────────────────────────────


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def job_folder(job: Mapping[str, Any]) -> str | None:
    """The folder of a `local` job, relative to the documents folder; None for other jobs."""
    source = _mapping(job.get("source"))
    if source.get("type") != "local":
        return None
    path = str(source.get("path") or "").rstrip("/")
    if path == LOCAL_ROOT:
        return ""
    if not path.startswith(LOCAL_ROOT + "/"):
        return None
    try:
        return clean_rel(path[len(LOCAL_ROOT) + 1 :])
    except InvalidRequest:
        return None


def target_problem(job: Mapping[str, Any] | None) -> str:
    """Why a job cannot take documents from other modules; empty when it can."""
    if job is None:
        return _("The job does not exist.")
    if job.get("enabled") is False:
        return _("The job is disabled.")
    folder = job_folder(job)
    if folder is None:
        return _("Only a job that reads a folder of the documents folder can take documents.")
    if folder.split("/")[0] == UPLOADS_DIR:
        return _("The staging area of the Embedding page is emptied after each run.")
    if str(job.get("mode") or "") not in UPLOADABLE_MODES:
        return _(
            "Only a job that adds or keeps in sync can take documents; a rebuild would replace "
            "the collection on every upload."
        )
    return ""


@dataclass(frozen=True)
class Target:
    job_id: str
    collection: str
    root: str  # the job's folder, relative to the documents folder
    folder: str  # where the document goes, relative to the documents folder
    include: tuple[str, ...]
    exclude: tuple[str, ...]

    def relative(self, name: str) -> str:
        """The document's path as the job's filters see it (relative to the job's folder)."""
        below = self.folder[len(self.root) :].strip("/") if self.root else self.folder
        return f"{below}/{name}" if below else name


def _inside(folder: str, root: str) -> bool:
    return root == "" or folder == root or folder.startswith(root + "/")


def resolve(
    service: JobsService, config_dir: str, *, client: str, collection: str, folder: str
) -> Target:
    """The one job the request goes to, or `NotApproved` / `Conflict`."""
    wanted = clean_rel(folder)
    if wanted.split("/")[0] == UPLOADS_DIR:
        raise InvalidRequest(_("The staging area of the Embedding page is not a target."))
    found: list[Target] = []
    for job_id, clients in approvals(config_dir).items():
        if client not in clients:
            continue
        job = service.effective_job(job_id)
        if job is None or target_problem(job):
            continue
        target = _mapping(job.get("target"))
        root = job_folder(job)
        if str(target.get("collection") or "") != collection or root is None:
            continue
        if not _inside(wanted, root):
            continue
        filters = _mapping(job.get("filters"))
        found.append(
            Target(
                job_id=job_id,
                collection=collection,
                root=root,
                folder=wanted,
                include=tuple(str(p) for p in filters.get("include") or []),
                exclude=tuple(str(p) for p in filters.get("exclude") or []),
            )
        )
    if not found:
        raise NotApproved(
            _("No job approved for this client writes into %(collection)s from that folder.")
            % {"collection": collection}
        )
    found.sort(key=lambda t: len(t.root), reverse=True)
    if len(found) > 1 and len(found[0].root) == len(found[1].root):
        raise Conflict(
            _("Several approved jobs read that folder: %(jobs)s.")
            % {"jobs": ", ".join(sorted(t.job_id for t in found))}
        )
    return found[0]


# ── the document ─────────────────────────────────────────────────────────────


@lru_cache(maxsize=256)
def _glob(pattern: str) -> re.Pattern[str]:
    """The ingester's glob dialect: `*` within a segment, `?` one character, `**` across
    segments, a leading `**/` also matching no segment."""
    text = pattern.replace("\\", "/").lstrip("/")
    parts: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif text.startswith("**", i):
            parts.append(".*")
            i += 2
        elif text[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif text[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(text[i]))
            i += 1
    return re.compile("^" + "".join(parts) + "$")


def read_by_job(target: Target, rel: str) -> bool:
    """Whether the job's filters let the document in (excludes win)."""
    if any(_glob(p).match(rel) for p in target.exclude):
        return False
    return not target.include or any(_glob(p).match(rel) for p in target.include)


def allowed_types(setting: str) -> frozenset[str]:
    """The configured types this module can recognise; others are left out."""
    named = {part.strip().lower().lstrip(".") for part in setting.split(",") if part.strip()}
    unknown = named - KNOWN_TYPES
    if unknown:
        log.warning("RAG_SERVICE_UPLOAD_TYPES names types without a check: %s", sorted(unknown))
    return frozenset(named & KNOWN_TYPES)


# What reading a damaged, encrypted or unsupported archive raises.
_BROKEN_ZIP = (
    zipfile.BadZipFile,
    ValueError,
    RuntimeError,
    NotImplementedError,
    OSError,
    EOFError,
    zlib.error,
    lzma.LZMAError,
)


def _zip_names(content: bytes) -> list[str] | None:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            return archive.namelist()
    except _BROKEN_ZIP:
        return None


def _odf_type(content: bytes) -> str | None:
    try:
        # Only the first bytes are unpacked: the member's size is the sender's choice.
        with zipfile.ZipFile(io.BytesIO(content)) as archive, archive.open("mimetype") as member:
            return member.read(100).decode("ascii", "replace").strip()
    except (*_BROKEN_ZIP, KeyError):
        return None


def looks_like(extension: str, content: bytes) -> bool:
    """Whether the content is of the type its name says."""
    if extension == "pdf":
        return content.startswith(b"%PDF-")
    if extension == "rtf":
        return content.startswith(b"{\\rtf")
    if extension in _OOXML:
        if not content.startswith(_ZIP):
            return False
        names = _zip_names(content)
        return names is not None and "[Content_Types].xml" in names and any(
            name.startswith(_OOXML[extension]) for name in names
        )
    if extension in _ODF:
        return content.startswith(_ZIP) and _odf_type(content) == _ODF[extension]
    if extension in _TEXT_TYPES:
        if b"\x00" in content:
            return False
        try:
            content.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        return True
    return False


def check_name(raw: str) -> tuple[str, str]:
    """A plain file name (no folder) and its lowercase extension."""
    name = clean_upload_path(raw)
    if "/" in name:
        raise InvalidRequest(_("The name is a file name; the folder is given separately."))
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem:
        raise InvalidRequest(_("The name needs an extension that says its type."))
    return name, extension.lower()


def decode_content(value: str, max_bytes: int) -> bytes:
    """The document's bytes from base64, refused above the size limit."""
    if len(value) > (max_bytes + 2) // 3 * 4 + 8:
        raise TooLarge(
            _("The document is larger than the limit of %(mb)s MiB.") % {"mb": max_bytes // 2**20}
        )
    try:
        content = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise InvalidRequest(_("The content of the document cannot be decoded.")) from None
    if len(content) > max_bytes:
        raise TooLarge(
            _("The document is larger than the limit of %(mb)s MiB.") % {"mb": max_bytes // 2**20}
        )
    if not content:
        raise InvalidRequest(_("The document is empty."))
    return content


@dataclass(frozen=True)
class Written:
    path: str  # relative to the documents folder
    bytes: int
    replaced: bool


def write(documents_root: Path, target: Target, name: str, content: bytes) -> Written:
    """Write the document into the target folder, creating missing folders below the job's.

    Every existing part of the path is looked at with `lstat`, so a symbolic link anywhere
    refuses the write instead of being followed out of the documents folder.
    """
    root = documents_root.resolve()
    current = root
    parts = target.folder.split("/") if target.folder else []
    root_depth = len(target.root.split("/")) if target.root else 0
    for index, part in enumerate(parts):
        current = current / part
        try:
            current.lstat()
        except FileNotFoundError:
            if index < root_depth:
                raise NotFound(target.root) from None
            current.mkdir(mode=DIR_MODE)
            continue
        if not current.is_dir() or current.is_symlink():
            raise InvalidRequest(_("%(part)r is not a folder.") % {"part": part})
    destination = current / name
    if destination.is_symlink() or destination.is_dir():
        raise InvalidRequest(_("%(name)r is a folder or a link, not a file.") % {"name": name})
    replaced = destination.is_file()
    # A dot name ending in `.part`: no include pattern of a document type matches it.
    tmp = current / f".{secrets.token_hex(6)}.part"
    try:
        descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, destination)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
    rel = f"{target.folder}/{name}" if target.folder else name
    return Written(rel, len(content), replaced)


# ── the run that follows ─────────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(UTC)


def _pending(config_dir: str) -> dict[str, dict[str, str]]:
    jobs = _read(Path(config_dir) / PENDING_FILE).get("jobs")
    if not isinstance(jobs, dict):
        return {}
    return {k: v for k, v in jobs.items() if isinstance(k, str) and isinstance(v, dict)}


def _save_pending(config_dir: str, jobs: Mapping[str, Mapping[str, str]]) -> None:
    _atomic_write(Path(config_dir) / PENDING_FILE, {"version": 1, "jobs": dict(jobs)})


def remember(config_dir: str, job_id: str, client: str) -> str:
    """Note that a job waits for a run; returns the mark of this request.

    The waiting time counts from the first request, the mark from the latest one.
    """
    mark = secrets.token_hex(8)
    with _LOCK:
        jobs = _pending(config_dir)
        since = jobs.get(job_id, {}).get("since") or _now().isoformat(timespec="seconds")
        jobs[job_id] = {"since": since, "by": client, "mark": mark}
        _save_pending(config_dir, jobs)
    return mark


def forget(config_dir: str, job_id: str, mark: str | None = None) -> None:
    """Drop the note of a job; with a `mark` only if no later request replaced it."""
    with _LOCK:
        jobs = _pending(config_dir)
        entry = jobs.get(job_id)
        if entry is None or (mark is not None and entry.get("mark") != mark):
            return
        del jobs[job_id]
        _save_pending(config_dir, jobs)


def pending_jobs(config_dir: str) -> dict[str, dict[str, str]]:
    with _LOCK:
        return _pending(config_dir)


async def start_run(service: JobsService, config_dir: str, job_id: str, client: str) -> str | None:
    """Start a run of the job; the run id, or None while the job is busy (then remembered)."""
    mark = remember(config_dir, job_id, client)
    try:
        run_id = await service.run_now(job_id, RunOptions(), user=f"service:{client}")
    except NotFound:
        forget(config_dir, job_id)
        raise
    except (Conflict, IngestError) as exc:
        log.info("run of %s after an upload waits: %s", job_id, exc)
        return None
    # A document that arrived while the run was being started may be missed by it; the note
    # of its request stays and gets a run of its own.
    forget(config_dir, job_id, mark)
    return run_id


async def follow_up(service: JobsService, config_dir: str) -> int:
    """Start the runs uploads are waiting for; returns how many jobs still wait."""
    now = _now()
    waiting = 0
    for job_id, entry in pending_jobs(config_dir).items():
        try:
            since = datetime.fromisoformat(str(entry.get("since")))
        except ValueError:
            since = now
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        if now - since > PENDING_TTL:
            log.warning("gave up the run of %s that uploads waited for since %s", job_id, since)
            forget(config_dir, job_id)
            continue
        try:
            started = await start_run(service, config_dir, job_id, str(entry.get("by") or ""))
        except NotFound:
            continue
        except Exception:  # noqa: BLE001 - one job must not stop the others
            log.exception("the run of %s after an upload could not be started", job_id)
            waiting += 1
            continue
        if started is None:
            waiting += 1
    return waiting
