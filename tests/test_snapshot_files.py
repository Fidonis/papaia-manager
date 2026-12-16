"""Deleting the directory of an add-on's version only while nothing but the version is in it
(app.core.snapshot_files): what counts as part of it, what keeps the directory, and that a
directory that stays is complete."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from app.core import snapshot_files
from app.core.snapshot_files import (
    SnapshotKeptError,
    delete_if_unchanged,
    file_list_path,
    new_staging_dir,
    publish_staging,
)

_DELIVERED = {
    "papaia-app.yaml": b"name: paperless\nversion: 1.0.0\n",
    "docker-compose.yml": b"services: {}\n",
    "config/init.sh": b"#!/bin/sh\n",
    "data/.gitkeep": b"",
}


def _publish(dest: Path, files: dict[str, bytes] | None = None) -> Path:
    staging = new_staging_dir(dest)
    for name, content in (files or _DELIVERED).items():
        path = staging / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    publish_staging(staging, dest)
    return dest


@pytest.fixture
def snapshot(tmp_path: Path) -> Path:
    return _publish(tmp_path / "aaaaaaaaaaaa" / "paperless")


def _files(directory: Path) -> set[str]:
    return {p.relative_to(directory).as_posix() for p in directory.rglob("*") if p.is_file()}


def test_a_version_nothing_was_written_to_is_deleted_with_its_list(snapshot: Path) -> None:
    assert file_list_path(snapshot).is_file()

    assert delete_if_unchanged(snapshot) is None

    assert list(snapshot.parent.iterdir()) == []


def test_empty_directories_and_the_env_of_papaia_ctl_do_not_keep_it(snapshot: Path) -> None:
    (snapshot / ".env").write_text("SECRET=x\n", encoding="utf-8")
    (snapshot / "data" / "media" / "documents").mkdir(parents=True)
    (snapshot / "consume").mkdir()

    assert delete_if_unchanged(snapshot) is None

    assert not snapshot.exists()


def _add(name: str) -> Callable[[Path], None]:
    def write(snapshot: Path) -> None:
        (snapshot / name).parent.mkdir(parents=True, exist_ok=True)
        (snapshot / name).write_bytes(b"%PDF-1.7")

    return write


def _change(snapshot: Path) -> None:
    (snapshot / "docker-compose.yml").write_bytes(b"services: {mine: {}}\n")


def _replace_by_directory(snapshot: Path) -> None:
    (snapshot / "docker-compose.yml").unlink()
    _add("docker-compose.yml/upload.pdf")(snapshot)


@pytest.mark.parametrize(
    ("write", "named"),
    [
        (_add("data/media/documents/originals/0000001.pdf"), "data/media/"),
        (_add("export/letter.pdf"), "export/"),
        (_add("notes.txt"), "notes.txt"),
        (_add("config/.env"), "config/.env"),
        (_change, "docker-compose.yml"),
        (_replace_by_directory, "docker-compose.yml/"),
    ],
)
def test_what_did_not_come_with_the_version_keeps_it_complete(
    snapshot: Path, write: Callable[[Path], None], named: str
) -> None:
    write(snapshot)
    before = _files(snapshot)

    reason = delete_if_unchanged(snapshot)

    assert reason is not None
    assert reason.endswith(f": {named}")
    assert _files(snapshot) == before
    assert file_list_path(snapshot).is_file()


def test_the_reason_names_places_and_not_every_file(snapshot: Path) -> None:
    for i in range(30):
        _add(f"data/media/{i}.pdf")(snapshot)
    for i in range(7):
        _add(f"note-{i}.txt")(snapshot)

    reason = delete_if_unchanged(snapshot)

    assert reason is not None
    assert reason.endswith("data/media/, note-0.txt, note-1.txt, note-2.txt, note-3.txt and 3 more")


def test_a_directory_without_a_list_stays(snapshot: Path) -> None:
    file_list_path(snapshot).unlink()

    reason = delete_if_unchanged(snapshot)

    assert reason is not None
    assert "no list" in reason
    assert _files(snapshot) == set(_DELIVERED)


def test_a_directory_without_a_list_and_without_a_file_is_deleted(tmp_path: Path) -> None:
    (tmp_path / "paperless" / "data" / "media").mkdir(parents=True)

    assert delete_if_unchanged(tmp_path / "paperless") is None

    assert not (tmp_path / "paperless").exists()


@pytest.mark.parametrize("content", ["{", "[]", '{"version": 2, "files": {}}', '{"version": 1}'])
def test_a_list_that_cannot_be_read_keeps_the_directory(snapshot: Path, content: str) -> None:
    file_list_path(snapshot).write_text(content, encoding="utf-8")

    reason = delete_if_unchanged(snapshot)

    assert reason is not None
    assert "cannot be read" in reason
    assert _files(snapshot) == set(_DELIVERED)


def test_a_directory_that_cannot_be_read_keeps_the_version(
    snapshot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed = snapshot / "data" / "media"
    closed.mkdir()
    scandir = os.scandir

    def refuse(path: str | Path) -> object:
        if Path(path) == closed:
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)

    monkeypatch.setattr(snapshot_files.os, "scandir", refuse)

    reason = delete_if_unchanged(snapshot)

    monkeypatch.undo()
    assert reason == "it cannot be read completely (data/media: Permission denied)"
    assert _files(snapshot) == set(_DELIVERED)


def test_a_directory_that_cannot_be_emptied_is_not_begun(
    snapshot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (snapshot / "data" / "media" / "documents").mkdir(parents=True)
    monkeypatch.setattr(
        snapshot_files.os, "access", lambda path, _mode: Path(path) != snapshot / "data" / "media"
    )

    reason = delete_if_unchanged(snapshot)

    assert reason is not None
    assert "no permission to change" in reason
    assert _files(snapshot) == set(_DELIVERED)


def test_a_file_written_while_the_version_is_deleted_stays(
    snapshot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check and the deletion are two steps, and the add-on may still run between them."""
    access = os.access

    def late(path: str | Path, mode: int) -> bool:
        _add("data/late.pdf")(snapshot)
        return access(path, mode)

    monkeypatch.setattr(snapshot_files.os, "access", late)

    reason = delete_if_unchanged(snapshot)

    assert reason is not None
    assert reason.startswith("it could not be deleted completely (data: ")
    assert (snapshot / "data" / "late.pdf").read_bytes() == b"%PDF-1.7"


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege on Windows")
def test_a_link_is_compared_by_its_target_and_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "document.pdf").write_bytes(b"%PDF-1.7")
    dest = tmp_path / "aaaaaaaaaaaa" / "paperless"
    staging = new_staging_dir(dest)
    (staging / "papaia-app.yaml").write_bytes(b"name: paperless\n")
    (staging / "current").symlink_to("papaia-app.yaml")
    publish_staging(staging, dest)

    (dest / "media").symlink_to(outside)
    reason = delete_if_unchanged(dest)
    assert reason is not None
    assert reason.endswith(": media")

    (dest / "media").unlink()
    assert delete_if_unchanged(dest) is None
    assert (outside / "document.pdf").is_file()


def test_a_version_is_published_over_an_untouched_one(snapshot: Path) -> None:
    _publish(snapshot, {"papaia-app.yaml": b"name: paperless\nversion: 1.0.1\n"})

    assert _files(snapshot) == {"papaia-app.yaml"}
    assert sorted(p.name for p in snapshot.parent.iterdir()) == [
        "_paperless.files.json", "paperless",
    ]
    assert delete_if_unchanged(snapshot) is None


def test_a_version_is_not_published_over_data(snapshot: Path) -> None:
    _add("data/media/1.pdf")(snapshot)
    before = _files(snapshot)

    with pytest.raises(SnapshotKeptError, match="is not replaced: .*data/media/"):
        _publish(snapshot, {"papaia-app.yaml": b"name: paperless\nversion: 1.0.1\n"})

    assert _files(snapshot) == before
    assert sorted(p.name for p in snapshot.parent.iterdir()) == [
        "_paperless.files.json", "paperless",
    ]
