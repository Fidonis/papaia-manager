"""Taking a module from its repository at the source the suite pins (`app.core.module_source`).

The repository is a real one, made here with git and cloned over `file://`: the clone, the check
of the commit and the publish are what is under test, so none of them is replaced. Only the
address check (https only) is stood in for, because a test has no server to ask.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-source-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-source-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from app.core import module_source  # noqa: E402
from app.core.catalogs import (  # noqa: E402
    Catalog,
    CatalogRegistry,
    load_registry,
    save_registry,
    scan_catalog_addons,
)
from app.core.module_catalog import BomModule  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

_NAME = "papaia-flow"


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.org",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.org",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _repository(
    root: Path, *, name: str = _NAME, version: str = "0.1.0", tag: str = "v0.1.0"
) -> tuple[Path, str]:
    """A module repository with the add-on directory in `deploy/papaia-addon`, tagged."""
    repo = root / "source"
    addon = repo / "deploy" / "papaia-addon"
    addon.mkdir(parents=True)
    (addon / "papaia-app.yaml").write_text(
        f"name: {name}\nversion: {version}\n", encoding="utf-8"
    )
    (addon / ".env.example").write_text("PAPAIA_FLOW_PUBLIC_URL=CHANGE_ME\n", encoding="utf-8")
    (addon / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (repo / "README.md").write_text("not part of the add-on\n", encoding="utf-8")
    _git(repo, "init", "--quiet", "--initial-branch=main")
    _git(repo, "add", ".")
    _git(repo, "commit", "--quiet", "-m", "release")
    _git(repo, "tag", "-a", tag, "-m", "release")
    return repo, _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, Path, str]]:
    repo, commit = _repository(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        module_source, "source_url", lambda _template, _name: f"file://{repo.as_posix()}"
    )
    yield workspace, repo, commit


def _module(commit: str | None, **changes: str | None) -> BomModule:
    fields: dict[str, str | None] = {
        "name": _NAME, "version": "0.1.0", "tag": "v0.1.0", "commit": commit, **changes,
    }
    return BomModule(**fields)  # type: ignore[arg-type]


def test_the_add_on_directory_is_published_to_the_suite_catalog(
    world: tuple[Path, Path, str],
) -> None:
    workspace, _repo, commit = world
    dest = asyncio.run(
        module_source.stage_module(workspace_dir=str(workspace), module=_module(commit))
    )
    assert dest == workspace / "addons" / "_suite" / _NAME
    assert sorted(p.name for p in dest.iterdir()) == [
        ".env.example", "docker-compose.yml", "papaia-app.yaml",
    ]
    # The add-ons page finds it there like any other add-on of a catalog.
    found = scan_catalog_addons(workspace / "addons" / "_suite")
    assert [(n, m["version"]) for n, m in found] == [(_NAME, "0.1.0")]


def test_a_second_staging_replaces_the_first(world: tuple[Path, Path, str]) -> None:
    workspace, _repo, commit = world
    for _round in range(2):
        dest = asyncio.run(
            module_source.stage_module(workspace_dir=str(workspace), module=_module(commit))
        )
    assert (dest / "papaia-app.yaml").is_file()
    # Nothing but the module is in the catalog: a leftover of the swap would be listed as an
    # add-on of its own.
    assert [p.name for p in (workspace / "addons" / "_suite").iterdir()] == [_NAME]
    assert [n for n, _m in scan_catalog_addons(workspace / "addons" / "_suite")] == [_NAME]


def test_the_remains_of_an_interrupted_staging_are_not_in_the_way(
    world: tuple[Path, Path, str],
) -> None:
    workspace, _repo, commit = world
    work = workspace / "addons" / "_suite-work"
    (work / _NAME).mkdir(parents=True)
    (work / _NAME / "half.txt").write_text("written before the interruption\n", encoding="utf-8")

    dest = asyncio.run(
        module_source.stage_module(workspace_dir=str(workspace), module=_module(commit))
    )

    assert (dest / "papaia-app.yaml").is_file()
    assert not (dest / "half.txt").exists()
    assert list(work.iterdir()) == []


def test_a_tag_that_moved_is_refused_and_nothing_is_published(
    world: tuple[Path, Path, str],
) -> None:
    workspace, _repo, commit = world
    other = "f" * 40
    assert other != commit
    with pytest.raises(module_source.ModuleFetchError, match="no longer points"):
        asyncio.run(
            module_source.stage_module(workspace_dir=str(workspace), module=_module(other))
        )
    assert not (workspace / "addons" / "_suite").exists()


def test_a_tag_the_repository_does_not_have_is_refused(
    world: tuple[Path, Path, str],
) -> None:
    workspace, _repo, commit = world
    with pytest.raises(module_source.ModuleFetchError, match="could not be taken"):
        asyncio.run(
            module_source.stage_module(
                workspace_dir=str(workspace), module=_module(commit, tag="v9.9.9")
            )
        )
    assert not (workspace / "addons" / "_suite").exists()


@pytest.mark.parametrize(("name", "version"), [("papaia-other", "0.1.0"), (_NAME, "0.2.0")])
def test_an_add_on_directory_that_is_another_module_or_version_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, version: str
) -> None:
    repo, commit = _repository(tmp_path, name=name, version=version)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(
        module_source, "source_url", lambda _template, _name: f"file://{repo.as_posix()}"
    )
    with pytest.raises(module_source.ModuleFetchError, match="does not name this module"):
        asyncio.run(
        module_source.stage_module(workspace_dir=str(workspace), module=_module(commit))
    )
    assert not (workspace / "addons" / "_suite").exists()


def test_a_module_without_tag_or_commit_is_not_fetched(
    world: tuple[Path, Path, str],
) -> None:
    workspace, _repo, commit = world
    for module in (_module(commit, tag=None), _module(None)):
        with pytest.raises(module_source.ModuleSourceError, match="names no source"):
            asyncio.run(
                module_source.stage_module(workspace_dir=str(workspace), module=module)
            )


@pytest.mark.parametrize(
    "template",
    [
        "http://github.com/Fidonis/{name}.git",
        "file:///srv/{name}",
        "ssh://git@github.com/Fidonis/{name}.git",
        "https://github.com/Fidonis/papaia-flow.git",
        "https://github.com/{name}/{name}.git",
        "https://github.com/Fidonis/{name}.git --upload-pack=evil",
        "-c core.sshCommand=evil",
        "",
    ],
)
def test_only_an_https_address_with_the_name_once_is_taken(template: str) -> None:
    with pytest.raises(module_source.ModuleSourceError):
        module_source.source_url(template, "papaia-flow")


def test_the_default_address_names_the_module() -> None:
    assert (
        module_source.source_url(module_source.DEFAULT_SOURCE_URL, "papaia-flow")
        == "https://github.com/Fidonis/papaia-flow.git"
    )
    assert (
        module_source.source_url("https://git.example.org/mirror/{name}", "papaia-data")
        == "https://git.example.org/mirror/papaia-data"
    )


# -- the catalog `suite` in the registry ---------------------------------------------------


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[str, str]:
    config, workspace = tmp_path / "config", tmp_path / "workspace"
    (config / "manager").mkdir(parents=True)
    workspace.mkdir()
    return str(config), str(workspace)


def test_the_suite_catalog_is_added_beside_the_others(dirs: tuple[str, str]) -> None:
    config, workspace = dirs
    save_registry(
        config,
        CatalogRegistry(catalogs=[Catalog(name="fidonis", type="git", url="https://x/y.git")]),
    )
    suite = module_source.ensure_suite_catalog(config, workspace)
    assert (suite.name, suite.type, suite.enabled) == ("suite", "local", True)
    names = [c.name for c in load_registry(config).catalogs]
    assert names == ["fidonis", "suite"]
    # A second call adds nothing.
    module_source.ensure_suite_catalog(config, workspace)
    assert [c.name for c in load_registry(config).catalogs] == ["fidonis", "suite"]


def test_a_switched_off_suite_catalog_is_switched_on(dirs: tuple[str, str]) -> None:
    config, workspace = dirs
    path = str(module_source.suite_catalog_dir(workspace))
    save_registry(
        config,
        CatalogRegistry(catalogs=[Catalog(name="suite", type="local", path=path, enabled=False)]),
    )
    module_source.ensure_suite_catalog(config, workspace)
    assert load_registry(config).catalogs[0].enabled is True


def test_a_catalog_of_that_name_that_is_something_else_is_left_alone(
    dirs: tuple[str, str],
) -> None:
    config, workspace = dirs
    save_registry(
        config,
        CatalogRegistry(catalogs=[Catalog(name="suite", type="git", url="https://x/y.git")]),
    )
    with pytest.raises(module_source.ModuleSourceError, match="Rename it first"):
        module_source.ensure_suite_catalog(config, workspace)
    raw = yaml.safe_load((Path(config) / "manager" / "catalogs.yaml").read_text(encoding="utf-8"))
    assert raw["catalogs"][0]["type"] == "git"
