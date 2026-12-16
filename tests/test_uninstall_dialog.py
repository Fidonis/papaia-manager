"""The uninstall dialog of an add-on says what `addon uninstall` keeps on the core it runs
with: from core 1.11.0 on the add-on's configuration files stay with its volumes for a later
install (Fidonis/papaia#523), older cores delete them."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import get_settings
from app.core.papaia_lib import core_version
from app.templating import templates

_KEPT = "Its configuration files and Docker volumes are kept, and installing it again uses them."
_DELETED = "Configuration files on the host are deleted"
_NEW_FILES = "installing it again creates new configuration files."
# What `snapshot_files.delete_if_unchanged` does, on every core.
_STORED = "Files the add-on stored in the directory of its version."
_PACKAGES = "are deleted, except those that hold other files"


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    (tmp_path / "papaia").mkdir()
    monkeypatch.setenv("PAPAIA_WORKSPACE_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _core(workspace: Path, version: str | None) -> None:
    if version is not None:
        (workspace / "papaia" / "VERSION").write_text(version + "\n", encoding="utf-8")


def _dialog() -> str:
    template = templates.env.from_string(
        '{% from "partials/_addon_controls.html" import uninstall_modal %}'
        "{{ uninstall_modal(addon, 'detail') }}"
    )
    return template.render(addon={"name": "wiki", "installed_version": "1.0.0"})


@pytest.mark.parametrize("version", ["1.11.0", "1.11.2", "v1.12.0"])
def test_from_core_1_11_on_the_dialog_names_the_configuration_files_as_kept(
    workspace: Path, version: str
) -> None:
    _core(workspace, version)

    html = _dialog()

    assert _KEPT in html
    assert "Configuration files on the host" in html
    assert _DELETED not in html
    assert _NEW_FILES not in html
    assert _STORED in html
    assert _PACKAGES in html


@pytest.mark.parametrize("version", ["1.10.0", "1.10.1", "unreadable", None])
def test_an_older_or_unknown_core_is_not_promised_the_configuration_files(
    workspace: Path, version: str | None
) -> None:
    _core(workspace, version)

    html = _dialog()

    assert _DELETED in html
    assert _NEW_FILES in html
    assert _KEPT not in html
    assert "Docker volumes (database, uploads, …)" in html
    assert _STORED in html
    assert _PACKAGES in html


def test_core_version_reads_the_version_file(tmp_path: Path) -> None:
    assert core_version(str(tmp_path)) is None
    (tmp_path / "papaia").mkdir()
    (tmp_path / "papaia" / "VERSION").write_text("1.11\n", encoding="utf-8")
    assert core_version(str(tmp_path)) == (1, 11, 0)
    (tmp_path / "papaia" / "VERSION").write_text("1.11.0-rc1\n", encoding="utf-8")
    assert core_version(str(tmp_path)) is None
