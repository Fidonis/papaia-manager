"""The files of a collection as the folders of their source.

The ingester lists what a job tracks as flat paths, and what is blocked in a list of its own.
This module joins the two into one level of a tree at a time, and blocks a whole folder.

A blocked folder is two things. The job gets the folder as an exclude pattern, so nothing that
is added to it later is read, and every document below it that is in the index now goes on the
block list, which removes it at once instead of at the next run (where the ingester's guard
against large deletions might stop it). Allowing the folder again takes both back, but leaves a
document that was blocked on its own blocked: the blocks of a folder carry its path in their
reason.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from app.core.ingest import catalog, jobspec
from app.core.ingest.curation import MAX_REASON, MAX_SOURCES, Curation, offered
from app.core.ingest.documents import clean_rel
from app.core.ingest.errors import Conflict, IngestTooOld, InvalidRequest, NotFound
from app.core.ingest.jobs_service import JobRow, JobsService
from app.i18n import gettext

PAGE = 500  # the largest page of the ingester's document list
MAX_DOCUMENTS = 20_000
MAX_ROWS = 1_000
MAX_MATCHES = 100
_MAX_QUERY = 200  # the ingester's limit for `q`

# Stored with the block, not shown as a sentence of the interface, so it is not translated.
FOLDER_REASON = "folder: "

# Characters a pattern of the ingester, or of the program that fetches a remote source, reads as
# more than themselves. Neither has an escape, so such a folder cannot be excluded by its name.
_PATTERN_CHARS = "*?[]{}\\"


@dataclass(frozen=True)
class File:
    name: str
    rel: str
    source: str
    status: str
    chunks: int
    error: str = ""
    blocked: bool = False
    blocked_by: str = ""
    blocked_at: str = ""
    reason: str = ""
    # A folder above is excluded, so only allowing that folder brings the file back.
    covered: bool = False


@dataclass
class Folder:
    name: str
    rel: str
    files: int = 0
    blocked: int = 0
    # The folder's own exclude pattern is in the job, so it can be allowed again here.
    excluded: bool = False
    # A folder above is excluded; only that one can be allowed again.
    covered: bool = False


@dataclass(frozen=True)
class Level:
    path: str
    folders: tuple[Folder, ...] = ()
    files: tuple[File, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class _Listing:
    files: tuple[File, ...]
    truncated: bool


@dataclass(frozen=True)
class FolderResult:
    documents: int
    applied: bool
    note: str = ""


def folder_pattern(rel: str) -> str:
    return f"{rel}/**"


def _ancestors(rel: str) -> list[str]:
    """The folder itself and every folder above it, without the root."""
    parts = rel.split("/") if rel else []
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def _folder_reason(rel: str, reason: str | None = None) -> str:
    said = (reason or "").strip()
    return FOLDER_REASON + rel + (f" · {said}" if said else "")


def _is_folder_block(reason: str, rel: str) -> bool:
    own = _folder_reason(rel)[:MAX_REASON]
    return reason == own or reason.startswith(own + " · ")


def _covered(rel: str, excluded: set[str]) -> bool:
    return any(above in excluded for above in _ancestors(rel))


def _affixes(job: Mapping[str, Any]) -> tuple[str, str]:
    """What the job's `source_template` puts before and after the path of a file."""
    source = job.get("source")
    source = source if isinstance(source, Mapping) else {}
    template = str(job.get("source_template") or jobspec.TOP_DEFAULTS["source_template"])
    head, _, tail = (
        template.replace("{scheme}", str(source.get("type") or ""))
        .replace("{label}", str(source.get("label") or ""))
        .partition("{rel_path}")
    )
    return head, tail


def _rel_of(source: str, head: str, tail: str) -> str:
    """The path of a file from its address, which the job builds as head, path, tail."""
    if source.startswith(head) and source.endswith(tail):
        return source[len(head) : len(source) - len(tail)] or source
    # An address from before the pattern was changed: taken as `type://label/path`.
    _, _, rest = source.partition("://")
    _, _, rel = rest.partition("/")
    return rel or source


class FileTree:
    def __init__(self, jobs: JobsService) -> None:
        self._jobs = jobs
        self._curation = Curation(jobs)

    # ── reading ─────────────────────────────────────────────────────────────

    async def _documents(self, job_id: str, query: str = "") -> tuple[list[dict[str, Any]], bool]:
        rows: list[dict[str, Any]] = []
        while True:
            page = await self._jobs.documents(
                job_id, q=query or None, limit=PAGE, offset=len(rows)
            )
            if page is None:
                raise IngestTooOld(
                    gettext("This ingester does not report what happened to each file.")
                )
            items = [item for item in page.get("items") or [] if isinstance(item, dict)]
            rows.extend(items)
            total = page.get("total")
            if not items or not isinstance(total, int) or len(rows) >= total:
                return rows, False
            if len(rows) >= MAX_DOCUMENTS:
                return rows, True

    async def _files(self, job_id: str, *, folder: str = "", query: str = "") -> _Listing:
        """Every tracked and every blocked file, narrowed by the ingester where it can."""
        needle = query or (f"{folder}/" if folder else "")
        rows, truncated = await self._documents(
            job_id, needle if len(needle) <= _MAX_QUERY else ""
        )
        state, _ = await self._jobs.ingester()
        blocks = await self._curation.blocked(job_id) if offered(state) else []
        # A blocked file has only its address, not its path.
        head, tail = _affixes(self._jobs.effective_job(job_id) or {})
        files: dict[str, File] = {}
        for row in rows:
            source = str(row.get("source") or "")
            rel = str(row.get("rel_path") or _rel_of(source, head, tail))
            chunks = row.get("chunk_count")
            files[source] = File(
                name=rel.rsplit("/", 1)[-1],
                rel=rel,
                source=source,
                status=str(row.get("status") or ""),
                chunks=chunks if isinstance(chunks, int) else 0,
                error=str(row.get("last_error") or ""),
            )
        for row in blocks:
            source = str(row.get("source") or "")
            rel = _rel_of(source, head, tail)
            files[source] = File(
                name=rel.rsplit("/", 1)[-1],
                rel=rel,
                source=source,
                status="blocked",
                chunks=0,
                blocked=True,
                blocked_by=str(row.get("blocked_by") or ""),
                blocked_at=str(row.get("blocked_at") or ""),
                reason=str(row.get("reason") or ""),
            )
        return _Listing(tuple(files.values()), truncated)

    def _excluded(self, job_id: str) -> set[str]:
        """The folders the job excludes as a whole, as this module writes them."""
        job = self._jobs.effective_job(job_id) or {}
        filters = job.get("filters")
        patterns = filters.get("exclude") if isinstance(filters, Mapping) else None
        return {
            pattern[: -len("/**")].strip("/")
            for pattern in patterns or []
            if isinstance(pattern, str)
            and pattern.endswith("/**")
            and not any(char in pattern[: -len("/**")] for char in _PATTERN_CHARS)
        }

    async def level(self, job_id: str, path: str = "") -> Level:
        """What is directly in one folder: its folders with their counts, then its files."""
        folder = clean_rel(path)
        listing = await self._files(job_id, folder=folder)
        excluded = self._excluded(job_id)
        covered = _covered(folder, excluded)
        prefix = f"{folder}/" if folder else ""
        tracked = {item.rel for item in listing.files}
        folders: dict[str, Folder] = {}
        files: list[File] = []
        for item in listing.files:
            if not item.rel.startswith(prefix):
                continue
            rest = item.rel[len(prefix) :]
            # A document inside a mail or an archive is `container!inner/path`: it is shown
            # beside its container, not as a folder of that name.
            container, bang, _ = item.rel.partition("!")
            inside = bool(bang) and container in tracked and container.startswith(prefix)
            outer = container[len(prefix) :] if inside else rest
            name, slash, _ = outer.partition("/")
            if not slash:
                files.append(replace(item, name=rest, covered=covered))
                continue
            entry = folders.setdefault(name, Folder(name, prefix + name))
            entry.files += 1
            entry.blocked += item.blocked
        for rel in excluded:
            # An excluded folder stays visible although the job tracks nothing in it.
            if rel.startswith(prefix) and rel != folder:
                name = rel[len(prefix) :].split("/", 1)[0]
                folders.setdefault(name, Folder(name, prefix + name))
        for entry in folders.values():
            entry.excluded = entry.rel in excluded
            entry.covered = covered
        ordered = sorted(folders.values(), key=lambda entry: entry.name.casefold())
        files.sort(key=lambda item: item.name.casefold())
        return Level(
            path=folder,
            folders=tuple(ordered[:MAX_ROWS]),
            files=tuple(files[:MAX_ROWS]),
            truncated=listing.truncated or len(ordered) > MAX_ROWS or len(files) > MAX_ROWS,
        )

    async def search(self, job_id: str, query: str) -> Level:
        """The files whose path contains the words, as one flat list with their paths."""
        needle = query.strip()
        listing = await self._files(job_id, query=needle)
        found = sorted(
            (item for item in listing.files if needle.casefold() in item.rel.casefold()),
            key=lambda item: item.rel.casefold(),
        )
        excluded = self._excluded(job_id)
        return Level(
            path="",
            files=tuple(
                replace(item, name=item.rel, covered=_covered(item.rel, excluded))
                for item in found[:MAX_MATCHES]
            ),
            truncated=listing.truncated or len(found) > MAX_MATCHES,
        )

    # ── folders ─────────────────────────────────────────────────────────────

    def folder_problem(self, row: JobRow) -> str:
        """Why the folders of a job cannot be blocked, or an empty string."""
        if row.managed:
            return gettext(
                "This job belongs to the Embedding page, so only single files can be blocked."
            )
        if not row.in_file:
            return gettext("The job is not in the job file, so only single files can be blocked.")
        return ""

    async def _checked(self, job_id: str, path: str) -> str:
        folder = clean_rel(path)
        if not folder:
            raise InvalidRequest(
                gettext("Choose a folder. To stop the whole job, disable or delete it.")
            )
        state, _ = await self._jobs.ingester()
        if not offered(state):
            raise IngestTooOld(
                gettext(
                    "This ingester knows neither quality flags nor approvals of documents. "
                    "Use a newer release."
                )
            )
        problem = self.folder_problem(await self._jobs.job_row(job_id))
        if problem:
            raise Conflict(problem)
        return folder

    async def block_folder(
        self, job_id: str, path: str, *, reason: str | None = None, user: str
    ) -> FolderResult:
        """Exclude a folder from the job and take what is indexed of it out of the index now."""
        folder = await self._checked(job_id, path)
        if any(char in folder for char in _PATTERN_CHARS):
            raise InvalidRequest(
                gettext(
                    "The name of this folder contains a character that patterns use "
                    "(%(chars)s). Rename the folder or remove its files from the index one by "
                    "one."
                )
                % {"chars": " ".join(_PATTERN_CHARS)}
            )
        listing = await self._files(job_id, folder=folder)
        if listing.truncated:
            raise InvalidRequest(
                gettext(
                    "This folder holds too many files to remove at once. Choose its subfolders."
                )
            )
        saved = await self._jobs.set_folder_excluded(
            job_id, folder_pattern(folder), True, user=user
        )
        sources = [
            item.source
            for item in listing.files
            if item.rel.startswith(folder + "/") and not item.blocked
        ]
        said = _folder_reason(folder, reason)[:MAX_REASON]
        for start in range(0, len(sources), MAX_SOURCES):
            await self._curation.block(
                job_id, sources[start : start + MAX_SOURCES], reason=said, user=user
            )
        return FolderResult(len(sources), saved.applied, saved.note)

    async def allow_folder(self, job_id: str, path: str, *, user: str) -> FolderResult:
        """Take a folder's exclusion back, and the blocks that came with it."""
        folder = await self._checked(job_id, path)
        if folder not in self._excluded(job_id):
            raise NotFound(folder)
        # The blocks go first, one request each: when one fails, the folder is still excluded
        # and can be allowed again.
        released = 0
        for row in await self._curation.blocked(job_id):
            source = str(row.get("source") or "")
            if _is_folder_block(str(row.get("reason") or ""), folder):
                await self._curation.unblock(job_id, source, user=user)
                released += 1
        saved = await self._jobs.set_folder_excluded(
            job_id, folder_pattern(folder), False, user=user
        )
        return FolderResult(released, saved.applied, saved.note)


def writers(document: Mapping[str, Any], connection: str) -> dict[str, list[dict[str, Any]]]:
    """The jobs of `jobs.yaml` that write to each collection of a connection.

    `managed` marks the Embedding page's own jobs: a collection only they write to is one the
    page may fill; any other belongs to the jobs that keep it in step with their source.
    """
    found: dict[str, list[dict[str, Any]]] = {}
    jobs = document.get("jobs")
    for job in jobs if isinstance(jobs, list) else []:
        target = job.get("target") if isinstance(job, Mapping) else None
        if not isinstance(target, Mapping):
            continue
        collection = target.get("collection")
        if not isinstance(collection, str) or target.get("connection", "default") != connection:
            continue
        job_id = str(job.get("id") or "")
        found.setdefault(collection, []).append(
            {
                "id": job_id,
                "managed": catalog.is_managed(job_id),
                "enabled": job.get("enabled", True) is not False,
            }
        )
    return found
