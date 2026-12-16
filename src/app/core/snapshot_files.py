"""What of an add-on's directory came with its version, and deleting no more than that.

An add-on runs from the directory its version was unpacked to, and it can write into it: a
Compose file with `./data/media` as a bind mount keeps the uploads there. Such a directory is
not a copy the catalog could give back. So the manager writes down what it unpacked (a list of
the files with their checksums, next to the directory) and deletes a directory only while
everything in it is on that list, unchanged. Anything else, and everything that cannot be
told, keeps the directory.

Two things may be there besides: directories without a file in them (Docker creates the source
of a bind mount), and the `.env` at the top, which papaia-ctl copies from the configuration of
the add-on at every start.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)

_LIST_VERSION = 1
# Written by papaia-ctl, not by the add-on: a copy of `addons/<name>/.env` of the configuration.
_CORE_COPY = ".env"
# How many of the things that keep a directory its reason names.
_NAMED = 5


class SnapshotKeptError(RuntimeError):
    """A directory would have to be replaced, and it holds something that did not come with
    the add-on; `str(exc)` names the directory and the reason."""


@dataclass(frozen=True)
class KeptSnapshot:
    """A directory that was due for deletion and stays, and why."""

    path: Path
    reason: str


@dataclass
class _Content:
    files: list[str] = field(default_factory=list)
    # Children before their parents, the order they can be removed in.
    directories: list[str] = field(default_factory=list)
    foreign: list[str] = field(default_factory=list)


def file_list_path(directory: Path) -> Path:
    """Where the list of the files that came with `directory` is."""
    return directory.parent / f"_{directory.name}.files.json"


def new_staging_dir(dest: Path) -> Path:
    """An empty directory next to `dest` to unpack into. Its name is new every time, so what an
    interrupted run left behind is not in the way and need not be deleted for it."""
    staging = dest.parent / f"_{dest.name}.staging-{secrets.token_hex(4)}"
    staging.mkdir(parents=True)
    return staging


def publish_staging(staging: Path, dest: Path) -> None:
    """Make `staging` the directory `dest` and write down its files.

    A `dest` that exists is deleted first, if nothing but its version is in it; otherwise this
    raises `SnapshotKeptError` and leaves it alone. Whatever goes wrong, `staging` is gone
    afterwards."""
    try:
        delivered = _fingerprints(staging)
        if os.path.lexists(dest):
            reason = delete_if_unchanged(dest)
            if reason is not None:
                raise SnapshotKeptError(f"{dest} is not replaced: {reason}")
        _write_list(file_list_path(dest), delivered)
        staging.rename(dest)
    except BaseException:
        discard_staging(staging)
        raise


def discard_staging(staging: Path) -> None:
    """Delete a directory of `new_staging_dir` that did not become a version. Nothing was ever
    started from it, so all of it is what this process unpacked."""
    shutil.rmtree(staging, ignore_errors=True)


def delete_if_unchanged(directory: Path) -> str | None:
    """Delete `directory` if everything in it came with the version. None when it is gone,
    otherwise the reason it stays.

    The files are deleted one by one and the directories only once they are empty, so a file
    that appears in between is not deleted with them."""
    if directory.is_symlink() or not os.path.isdir(directory):
        return "it is not a directory"
    listing = file_list_path(directory)
    try:
        delivered = _read_list(listing)
    except FileNotFoundError:
        delivered = None
    except (OSError, ValueError) as exc:
        logger.warning("%s: %s", listing, exc)
        return f"the list of the files that came with it cannot be read ({listing})"

    content = _Content()
    try:
        if delivered is None and _holds_a_file(directory):
            return (
                "there is no list of the files that came with it, so data of the add-on in it"
                " cannot be ruled out"
            )
        _collect(directory, "", delivered or {}, _directories_of(delivered or {}), content)
    except OSError as exc:
        return f"it cannot be read completely ({_error(exc, directory)})"
    if content.foreign:
        named = ", ".join(content.foreign[:_NAMED])
        more = len(content.foreign) - _NAMED
        return "it holds files that did not come with the add-on or were changed since: " + (
            f"{named} and {more} more" if more > 0 else named
        )
    # Asked before the first file goes, so that a directory that has to stay stays complete.
    for holder in sorted({(directory / r).parent for r in content.files + content.directories}):
        if not os.access(holder, os.W_OK | os.X_OK):
            return f"it cannot be deleted completely (no permission to change {holder})"

    try:
        for relative in content.files:
            (directory / relative).unlink()
        for relative in content.directories:
            (directory / relative).rmdir()
        directory.rmdir()
    except OSError as exc:
        return f"it could not be deleted completely ({_error(exc, directory)})"
    try:
        listing.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("%s stays: %s", listing, exc)
    return None


def _error(exc: OSError, directory: Path) -> str:
    what = exc.strerror or type(exc).__name__
    name = Path(str(exc.filename or directory))
    if name == directory or not name.is_relative_to(directory):
        return what
    return f"{name.relative_to(directory).as_posix()}: {what}"


def _write_list(path: Path, delivered: Mapping[str, str]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    document = {"version": _LIST_VERSION, "files": delivered}
    tmp.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="ascii")
    tmp.replace(path)


def _read_list(path: Path) -> dict[str, str]:
    raw = json.loads(path.read_text(encoding="ascii"))
    files = raw.get("files") if isinstance(raw, dict) else None
    if not isinstance(files, dict) or raw.get("version") != _LIST_VERSION:
        raise ValueError("not a list of files this release knows")
    return {str(name): str(value) for name, value in files.items()}


def _fingerprint(entry: os.DirEntry[str]) -> str | None:
    """What identifies the content of a file or a link; None for anything else."""
    if entry.is_symlink():
        return f"link:{os.readlink(entry.path)}"
    if not entry.is_file(follow_symlinks=False):
        return None
    with open(entry.path, "rb") as handle:
        return f"sha256:{hashlib.file_digest(handle, 'sha256').hexdigest()}"


def _entries(directory: Path) -> list[os.DirEntry[str]]:
    with os.scandir(directory) as found:
        return sorted(found, key=lambda entry: entry.name)


def _fingerprints(directory: Path, prefix: str = "") -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in _entries(directory):
        relative = f"{prefix}{entry.name}"
        if entry.is_dir(follow_symlinks=False):
            found.update(_fingerprints(Path(entry.path), f"{relative}/"))
        elif (value := _fingerprint(entry)) is not None:
            found[relative] = value
    return found


def _directories_of(delivered: Mapping[str, str]) -> set[str]:
    return {str(parent) for name in delivered for parent in PurePosixPath(name).parents}


def _holds_a_file(directory: Path) -> bool:
    return any(
        _holds_a_file(Path(entry.path)) if entry.is_dir(follow_symlinks=False) else True
        for entry in _entries(directory)
    )


def _collect(
    directory: Path, prefix: str, delivered: Mapping[str, str], known: set[str], content: _Content
) -> None:
    for entry in _entries(directory):
        relative = f"{prefix}{entry.name}"
        if entry.is_dir(follow_symlinks=False):
            if relative not in known and _holds_a_file(Path(entry.path)):
                # One name for all that is below: there can be many files, and what they are
                # called is not for a job log.
                content.foreign.append(f"{relative}/")
                continue
            _collect(Path(entry.path), f"{relative}/", delivered, known, content)
            content.directories.append(relative)
        elif (relative == _CORE_COPY and entry.is_file(follow_symlinks=False)) or (
            relative in delivered and _fingerprint(entry) == delivered[relative]
        ):
            content.files.append(relative)
        else:
            content.foreign.append(relative)
