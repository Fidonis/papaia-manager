"""Attached catalogs (app/core/core_catalogs.py): what `papaia-ctl catalog` is given and what
comes back.

papaia-ctl itself is a stand-in: the process is replaced, so each test sees the exact argument
list. That list is the security boundary -- the confirmation hash a person accepted reaches
papaia-ctl unaltered, nothing else ever confirms, and `-y` is never passed.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from app.core import core_catalogs
from app.core.addon_names import is_confirmed, name_changes
from app.core.catalogs import (
    Catalog,
    CatalogRegistry,
    catalog_scan_path,
    load_registry,
    save_registry,
)
from app.core.core_catalogs import CatalogCommandError

_SHOWN = "sha256:" + "a" * 64


def _content(path: str) -> str:
    return Path(path).read_text(encoding="ascii")


class _Ctl:
    """Stands in for the subprocess: records the argument list and answers once per call."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.answers: list[tuple[int, str, str]] = []
        self.keys: list[str] = []

    def answer(self, document: Any = None, *, code: int = 0, err: str = "") -> None:
        out = "" if document is None else json.dumps(document) + "\n"
        self.answers.append((code, out, err))

    async def __call__(self, *cmd: str, **kwargs: Any) -> Any:
        self.calls.append(list(cmd))
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        self.keys += [_content(a.split("=", 1)[1]) for a in cmd if a.startswith("--key=")]
        code, out, err = self.answers.pop(0)

        class _Process:
            returncode = code

            async def communicate(self) -> tuple[bytes, bytes]:
                return out.encode(), err.encode()

        return _Process()


@pytest.fixture
def dirs(tmp_path: Path) -> dict[str, str]:
    workspace, config = tmp_path / "workspace", tmp_path / "config"
    tools = workspace / "papaia" / "tools"
    (tools / "lib" / "sh").mkdir(parents=True)
    (tools / "papaia-ctl").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (tools / "lib" / "sh" / "catalog.sh").write_text("cmd_catalog_attached() {\n}\n", "utf-8")
    (config / "manager").mkdir(parents=True)
    return {"workspace_dir": str(workspace), "config_dir": str(config)}


@pytest.fixture
def ctl(monkeypatch: pytest.MonkeyPatch) -> _Ctl:
    fake = _Ctl()
    monkeypatch.setattr(core_catalogs.asyncio, "create_subprocess_exec", fake)
    return fake


def _arguments(call: list[str], dirs: dict[str, str]) -> list[str]:
    """What follows `bash papaia-ctl catalog`, without the configuration directory."""
    assert call[0] == "bash" and call[2] == "catalog"
    assert call[-1] == f"--config-dir={dirs['config_dir']}"
    return call[3:-1]


def test_an_older_core_has_no_catalog_commands(tmp_path: Path, dirs: dict[str, str]) -> None:
    assert core_catalogs.core_supports_catalogs(dirs["workspace_dir"])
    assert not core_catalogs.core_supports_catalogs(str(tmp_path / "elsewhere"))


def test_add_without_a_confirmation_only_asks(dirs: dict[str, str], ctl: _Ctl) -> None:
    ctl.answer(
        {"status": "confirmation_required", "confirmation": _SHOWN, "publisher": "Ac\u202eme"},
        code=4,
    )

    outcome = asyncio.run(core_catalogs.add(
        "https://git.example.test/a.git", name="acme", ref="main", **dirs
    ))

    assert outcome.status == "confirmation_required"
    assert outcome.document["confirmation"] == _SHOWN
    assert outcome.document["publisher"] == "Ac?me"
    assert _arguments(ctl.calls[0], dirs) == [
        "add", "https://git.example.test/a.git", "--name=acme", "--ref=main", "--json",
    ]


def test_the_accepted_hash_is_passed_on_as_it_is(dirs: dict[str, str], ctl: _Ctl) -> None:
    ctl.answer({"status": "added"})

    outcome = asyncio.run(core_catalogs.add(
        "/srv/catalog", name="acme", accept=_SHOWN, token_env="ACME_TOKEN", **dirs
    ))

    assert outcome.status == "added"
    assert _arguments(ctl.calls[0], dirs) == [
        "add", "/srv/catalog", "--name=acme", "--token-env=ACME_TOKEN", f"--accept={_SHOWN}",
        "--json",
    ]


@pytest.mark.parametrize("accept", ["yes", "sha256:abc", f"{_SHOWN} -y", _SHOWN.upper()])
def test_anything_that_is_no_hash_starts_nothing(
    dirs: dict[str, str], ctl: _Ctl, accept: str
) -> None:
    with pytest.raises(CatalogCommandError):
        asyncio.run(core_catalogs.confirm("acme", accept=accept, **dirs))
    assert ctl.calls == []


def test_a_source_that_reads_as_an_option_starts_nothing(
    dirs: dict[str, str], ctl: _Ctl
) -> None:
    with pytest.raises(CatalogCommandError):
        asyncio.run(core_catalogs.add("-y", name="acme", **dirs))
    assert ctl.calls == []


def test_a_publisher_key_travels_in_a_file_that_is_removed(
    dirs: dict[str, str], ctl: _Ctl
) -> None:
    ctl.answer({"status": "added"})
    pem = "-----BEGIN PUBLIC KEY-----\r\nMCowBQ\r\n-----END PUBLIC KEY-----"

    asyncio.run(core_catalogs.add("/srv/catalog", name="acme", key=pem, **dirs))

    assert ctl.keys == ["-----BEGIN PUBLIC KEY-----\nMCowBQ\n-----END PUBLIC KEY-----\n"]
    (flag,) = [a for a in ctl.calls[0] if a.startswith("--key=")]
    assert not Path(flag.split("=", 1)[1]).exists()


def test_a_key_that_is_no_public_key_is_refused(dirs: dict[str, str], ctl: _Ctl) -> None:
    with pytest.raises(CatalogCommandError):
        asyncio.run(core_catalogs.confirm("acme", key="-----BEGIN PRIVATE KEY-----", **dirs))
    assert ctl.calls == []


def test_a_refusal_keeps_the_cores_reason(dirs: dict[str, str], ctl: _Ctl) -> None:
    ctl.answer({"status": "refused", "error": "namespace 'acme' is claimed"}, code=1)

    with pytest.raises(CatalogCommandError, match="namespace 'acme' is claimed"):
        asyncio.run(core_catalogs.add("/srv/catalog", name="acme", **dirs))


def test_an_error_without_a_document_is_the_error_line(
    dirs: dict[str, str], ctl: _Ctl
) -> None:
    ctl.answer(code=2, err="some notice\nERROR: the handle 'acme' is taken\n")

    with pytest.raises(CatalogCommandError) as refused:
        asyncio.run(core_catalogs.add("/srv/catalog", name="acme", **dirs))
    assert str(refused.value) == "the handle 'acme' is taken"


def test_a_refresh_never_confirms(dirs: dict[str, str], ctl: _Ctl) -> None:
    ctl.answer(
        {"catalogs": [{"status": "confirmation_required", "confirmation": _SHOWN,
                       "reasons": ["new namespace"]}]},
        code=4,
    )

    outcome = asyncio.run(core_catalogs.refresh("acme", **dirs))

    assert outcome.status == "confirmation_required"
    assert _arguments(ctl.calls[0], dirs) == ["refresh", "acme", "--json"]


def test_no_command_ever_passes_yes(dirs: dict[str, str], ctl: _Ctl) -> None:
    ctl.answer({"status": "added"})
    ctl.answer({"status": "updated"})
    ctl.answer({"catalogs": [{"status": "unchanged"}]})
    ctl.answer()
    ctl.answer({"catalogs": []})

    async def every() -> None:
        await core_catalogs.add("/srv/catalog", name="acme", accept=_SHOWN, **dirs)
        await core_catalogs.confirm("acme", accept=_SHOWN, **dirs)
        await core_catalogs.refresh("acme", **dirs)
        await core_catalogs.detach("acme", **dirs)
        await core_catalogs.list_attached(**dirs)

    asyncio.run(every())

    assert [c[3] for c in ctl.calls] == ["add", "confirm", "refresh", "detach", "list"]
    assert not any(arg in ("-y", "--yes") for call in ctl.calls for arg in call)


def test_a_refused_detach_says_why(dirs: dict[str, str], ctl: _Ctl) -> None:
    ctl.answer(code=1, err="ERROR: catalog detach: add-on wiki is installed from it\n")

    with pytest.raises(CatalogCommandError, match="add-on wiki is installed"):
        asyncio.run(core_catalogs.detach("acme", **dirs))


def _row(name: str, path: str, **extra: Any) -> dict[str, Any]:
    return {
        "catalog": name, "identity": f"id-{name}", "source": "https://git.example.test/a.git",
        "local": False, "platform": False, "ref": "main", "content": "c" * 40, "path": path,
        "publisher": "Acme", "key": None, "namespaces": ["acme"], **extra,
    }


def test_the_entries_follow_what_the_core_has_attached(
    tmp_path: Path, dirs: dict[str, str], ctl: _Ctl
) -> None:
    config = dirs["config_dir"]
    save_registry(config, CatalogRegistry(catalogs=[
        Catalog(name="mine", type="git", url="https://git.example.test/mine.git"),
    ]))
    copy = str(tmp_path / "copy")
    ctl.answer({"catalogs": [_row("acme", copy), {"catalog": "broken", "error": "no state"}]})

    asyncio.run(core_catalogs.sync_attached(**dirs))

    entries = {c.name: c for c in load_registry(config).catalogs}
    assert set(entries) == {"mine", "acme"}
    assert entries["mine"].core is None
    acme = entries["acme"]
    assert acme.core is not None
    assert acme.core.namespaces == ("acme",)
    # Add-ons are read from the content the core accepted.
    assert catalog_scan_path(acme, dirs["workspace_dir"]) == Path(copy)

    # Detached on the host: the entry stays, the core's part goes.
    ctl.answer({"catalogs": []})
    asyncio.run(core_catalogs.sync_attached(**dirs))
    assert all(c.core is None for c in load_registry(config).catalogs)


def test_the_entries_stay_when_the_core_cannot_say(
    dirs: dict[str, str], ctl: _Ctl
) -> None:
    config = dirs["config_dir"]
    save_registry(config, CatalogRegistry(catalogs=[Catalog(name="mine", type="git", url="u")]))
    ctl.answer(code=2, err="ERROR: setup is not done\n")

    asyncio.run(core_catalogs.sync_attached(**dirs))

    assert [c.name for c in load_registry(config).catalogs] == ["mine"]


def test_only_the_shown_hash_confirms() -> None:
    names = {"confirmation_required": True, "hash": _SHOWN}
    assert is_confirmed(names, _SHOWN)
    assert not is_confirmed(names, None)
    assert not is_confirmed(names, "sha256:" + "b" * 64)
    assert is_confirmed({"confirmation_required": False, "hash": _SHOWN}, None)


def test_what_a_new_version_changes_is_listed() -> None:
    old = {
        "service_accounts": [{"id": "wiki-sync", "roles": ["wiki-reader"]}],
        "audiences": [{"audience": "wiki", "effects": ["read"]}],
        "images": ["web: acme/wiki:1"],
    }
    new = {
        "service_accounts": [{"id": "wiki-sync", "roles": ["wiki-admin"]}],
        "audiences": [{"audience": "wiki", "effects": ["read"]}],
        "images": ["web: acme/wiki:2"],
    }
    assert name_changes(old, new) == [
        {"kind": "service_accounts", "name": "wiki-sync", "change": "changed"},
        {"kind": "images", "name": "web: acme/wiki:1", "change": "removed"},
        {"kind": "images", "name": "web: acme/wiki:2", "change": "added"},
    ]
