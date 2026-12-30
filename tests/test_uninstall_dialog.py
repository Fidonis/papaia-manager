"""The uninstall dialog of an add-on says what `addon uninstall` keeps on the core it runs
with: from core 1.11.0 on the add-on's configuration files stay with its volumes for a later
install (Fidonis/papaia#523), older cores delete them."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import get_settings
from app.core.papaia_lib import _check_core_version, core_version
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
    for unreadable in ("next", "1.x.0", "1.11.0-", "1.11.0-rc 1"):
        (tmp_path / "papaia" / "VERSION").write_text(unreadable + "\n", encoding="utf-8")
        assert core_version(str(tmp_path)) is None, unreadable


@pytest.mark.parametrize("version", ["1.12.0-rc.2", "v1.12.0-rc.2", "1.12.0-rc1", "1.12.0-0.a-b"])
def test_a_pre_release_core_counts_as_the_release_it_is_a_candidate_of(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, version: str
) -> None:
    (tmp_path / "papaia" / "tools").mkdir(parents=True)
    (tmp_path / "papaia" / "VERSION").write_text(version + "\n", encoding="utf-8")
    assert core_version(str(tmp_path)) == (1, 12, 0)

    # The check of the supported range runs for it as well.
    with caplog.at_level("INFO", logger="app.core.papaia_lib"):
        _check_core_version(str(tmp_path))
        (tmp_path / "papaia" / "VERSION").write_text("1.9.0-rc.1\n", encoding="utf-8")
        _check_core_version(str(tmp_path))
    assert "cannot parse" not in caplog.text
    assert f"papaia core version {version} is within supported range" in caplog.text
    assert "papaia core version 1.9.0-rc.1 is outside supported range" in caplog.text


def _menu() -> str:
    template = templates.env.from_string(
        '{% from "partials/_addon_controls.html" import overflow_actions %}'
        "{{ overflow_actions(addon, 'running', 'detail') }}"
    )
    return template.render(
        addon={"name": "wiki", "status": "running", "installed_version": "1.0.0"}
    )


def _script(workspace: Path, text: str) -> None:
    path = workspace / "papaia" / "tools" / "lib" / "sh" / "addon.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_core_without_the_review_step_leaves_the_dialog_as_it_was(workspace: Path) -> None:
    _script(workspace, "cmd_addon_uninstall() {\n}\n")

    html = _dialog()

    assert "confirmRun('uninstallModal', 'detail', 'wiki', 'uninstall')" in html
    assert "deleteRoles" not in html
    assert "roleOffer" not in html
    assert "$refs.uninstallModal.showModal()" in _menu()


def test_with_the_review_step_the_dialog_asks_about_the_realm_roles(workspace: Path) -> None:
    _script(workspace, "_addon_review_roles() {\n}\n")

    html = _dialog()

    assert "openUninstall('wiki')" in _menu()
    assert "uninstall('detail', 'wiki')" in html
    assert "confirmRun('uninstallModal'" not in html
    # Never ticked by the page: only the checkbox itself sets the property.
    assert 'x-model="deleteRoles"' in html
    assert "checked" not in html


def test_an_external_identity_provider_is_offered_no_roles(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _script(workspace, "_addon_review_roles() {\n}\n")
    monkeypatch.setenv("AUTH_PROVIDER", "external_oidc")
    get_settings.cache_clear()

    assert "deleteRoles" not in _dialog()
