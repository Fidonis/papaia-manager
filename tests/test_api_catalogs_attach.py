"""The catalog routes with a core that attaches catalogs (core ADR 0049).

papaia-ctl is a stand-in for the subprocess that keeps a little state: `add` attaches only when
given the hash of its proposal, `list` says what is attached.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-attach-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-attach-workspace-")

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": _CONFIG_DIR,
    "PAPAIA_WORKSPACE_DIR": _WORKSPACE_DIR,
}.items():
    os.environ.setdefault(_key, _value)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import core_catalogs, runner  # noqa: E402
from app.core.catalog_refresh import load_state, record_result  # noqa: E402
from app.core.catalogs import load_registry  # noqa: E402
from app.core.jobs import JobContext, JobQueue  # noqa: E402
from app.main import create_app  # noqa: E402

_CSRF = "test-csrf-token-value"
_URL = "https://git.example.test/acme.git"
_SHOWN = "sha256:" + "a" * 64
_OTHER = "sha256:" + "b" * 64


class _Core:
    def __init__(self, copy: Path) -> None:
        self.copy = copy
        self.attached: dict[str, str] = {}  # handle -> branch
        self.calls: list[list[str]] = []
        self.detach_refusal: str | None = None
        self.refresh_wants_confirmation = False
        self.nothing_to_confirm = False

    def _proposal(self, name: str, **extra: Any) -> dict[str, Any]:
        return {
            "catalog": name, "status": "confirmation_required", "confirmation": _SHOWN,
            "source": _URL, "publisher": "Acme", "namespaces": ["acme"], "reasons": [],
            "changes": [], "warnings": ["short namespace 'acme'"], "entries": [], **extra,
        }

    def answer(self, args: list[str]) -> tuple[int, Any, str]:
        verb, rest = args[0], args[1:]
        options = dict(a[2:].split("=", 1) for a in rest if "=" in a)
        if verb == "list":
            rows = [
                {
                    "catalog": name, "identity": "id", "source": _URL, "local": False,
                    "platform": False, "ref": ref, "content": "c" * 40, "path": str(self.copy),
                    "publisher": "Acme", "key": "SHA256:k", "namespaces": ["acme"],
                }
                for name, ref in self.attached.items()
            ]
            return 0, {"catalogs": rows}, ""
        if verb == "add":
            if options.get("accept") != _SHOWN:
                return 4, self._proposal(options["name"]), ""
            self.attached[options["name"]] = options.get("ref", "")
            return 0, {"status": "added"}, ""
        name = rest[0]
        if verb == "confirm":
            if self.nothing_to_confirm:
                return 0, {"status": "unchanged"}, ""
            if options.get("accept") != _SHOWN:
                return 4, self._proposal(name, ref=options.get("ref")), ""
            self.attached[name] = options.get("ref", self.attached[name])
            return 0, {"status": "updated"}, ""
        if verb == "refresh":
            if self.refresh_wants_confirmation:
                return 4, {"catalogs": [self._proposal(name, reasons=["new namespace"])]}, ""
            return 0, {"catalogs": [{"status": "unchanged"}]}, ""
        if self.detach_refusal:
            return 1, None, f"ERROR: catalog detach: {self.detach_refusal}\n"
        self.attached.pop(name)
        return 0, None, ""

    async def __call__(self, *cmd: str, **_: Any) -> Any:
        args = list(cmd[3:-1])
        self.calls.append(args)
        code, document, err = self.answer(args)
        out = "" if document is None else json.dumps(document) + "\n"

        class _Process:
            returncode = code

            async def communicate(self) -> tuple[bytes, bytes]:
                return out.encode(), err.encode()

        return _Process()

    def made(self, verb: str) -> list[list[str]]:
        return [c for c in self.calls if c[0] == verb]


@pytest.fixture
def workspace_dir(tmp_path: Path) -> Path:
    tools = tmp_path / "workspace" / "papaia" / "tools"
    (tools / "lib" / "sh").mkdir(parents=True)
    (tools / "papaia-ctl").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (tools / "lib" / "sh" / "catalog.sh").write_text("cmd_catalog_attached() {\n}\n", "utf-8")
    return tmp_path / "workspace"


@pytest.fixture
def config_dir(tmp_path: Path) -> str:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    (directory / ".env").write_text("PAPAIA_HOST=https://papaia.test\n", encoding="utf-8")
    return str(directory)


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Core:
    fake = _Core(tmp_path / "copy")
    monkeypatch.setattr(core_catalogs.asyncio, "create_subprocess_exec", fake)
    return fake


@pytest.fixture(autouse=True)
def running(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """No restore, upgrade or stack action runs; a test may add one. Asked through Docker,
    which the stand-in for papaia-ctl would otherwise answer."""
    kinds: set[str] = set()

    async def find_runner(kind: Any = None) -> Any:
        if kind is runner.UPGRADE_KIND and "upgrade" in kinds:
            return type("R", (), {"is_running": True})()
        return None

    monkeypatch.setattr(runner, "find_runner", find_runner)
    return kinds


@pytest.fixture
def client(config_dir: str, workspace_dir: Path) -> Iterator[TestClient]:
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={"papaia_config_dir": config_dir, "papaia_workspace_dir": str(workspace_dir)}
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    test_client = TestClient(app, follow_redirects=False)
    session = {
        "user": {
            "sub": "u-1", "preferred_username": "tester", "roles": ["admin"],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    test_client.cookies.set("papaia_manager_session", signed)
    yield test_client
    get_settings.cache_clear()
    app_main._job_queue = None  # noqa: SLF001


def _post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    return client.post(
        f"/api/v1/catalogs{path}", json=body or {}, headers={"X-CSRF-Token": _CSRF}
    )


def _create(client: TestClient, **extra: Any) -> Any:
    return _post(client, "", {"name": "acme", "type": "git", "url": _URL, **extra})


def _names(config_dir: str) -> list[str]:
    return [c.name for c in load_registry(config_dir).catalogs]


def test_adding_shows_the_proposal_and_keeps_nothing(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    response = _create(client)

    assert response.status_code == 409, response.text
    proposal = response.json()["detail"]["proposal"]
    assert proposal["confirmation"] == _SHOWN
    assert proposal["warnings"] == ["short namespace 'acme'"]
    assert "acme" not in _names(config_dir)
    assert core.made("add") == [["add", _URL, "--name=acme", "--ref=main", "--json"]]


def test_another_hash_attaches_nothing_and_is_not_replaced(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    response = _create(client, accept=_OTHER)

    assert response.status_code == 409
    assert "acme" not in _names(config_dir)
    (add,) = core.made("add")
    assert f"--accept={_OTHER}" in add and f"--accept={_SHOWN}" not in add


def test_the_shown_hash_attaches_the_catalog(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    response = _create(client, accept=_SHOWN)

    assert response.status_code == 201, response.text
    assert response.json()["attached"] is True
    assert response.json()["namespaces"] == ["acme"]
    (add,) = core.made("add")
    assert add[-2:] == [f"--accept={_SHOWN}", "--json"]
    assert "acme" in _names(config_dir)


def test_the_module_catalog_is_never_attached(client: TestClient, core: _Core) -> None:
    response = _create(client, name="suite")

    assert response.status_code == 409
    assert core.made("add") == []


def test_a_listed_catalog_is_attached_afterwards(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    # The catalog every new installation starts with.
    first = _post(client, "/fidonis/attach")
    assert first.status_code == 409
    second = _post(client, "/fidonis/attach", {"accept": first.json()["detail"]["proposal"][
        "confirmation"]})

    assert second.status_code == 200, second.text
    assert second.json()["attached"] is True
    assert core.attached == {"fidonis": "main"}


def test_a_new_branch_is_confirmed_before_it_applies(client: TestClient, core: _Core) -> None:
    _create(client, accept=_SHOWN)

    asked = _post(client, "/acme/confirm", {"ref": "next"})
    assert asked.status_code == 409
    assert core.attached == {"acme": "main"}

    done = _post(client, "/acme/confirm", {"ref": "next", "accept": _SHOWN})
    assert done.status_code == 200, done.text
    assert done.json()["catalog"]["ref"] == "next"


def test_the_source_of_an_attached_catalog_stays(client: TestClient, core: _Core) -> None:
    _create(client, accept=_SHOWN)
    put = lambda body: client.put(  # noqa: E731
        "/api/v1/catalogs/acme", json=body, headers={"X-CSRF-Token": _CSRF}
    )

    assert put({"url": "https://git.example.test/other.git"}).status_code == 409
    assert put({"ref": "next"}).status_code == 409
    assert put({"enabled": False}).status_code == 200


def test_a_refused_detach_keeps_the_catalog_and_says_why(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    _create(client, accept=_SHOWN)
    core.detach_refusal = "add-on wiki is installed from it"
    delete = lambda: client.delete(  # noqa: E731
        "/api/v1/catalogs/acme", headers={"X-CSRF-Token": _CSRF}
    )

    refused = delete()
    assert refused.status_code == 409
    assert "add-on wiki is installed from it" in refused.json()["detail"]
    assert "acme" in _names(config_dir)

    core.detach_refusal = None
    assert delete().status_code == 204
    assert "acme" not in _names(config_dir)


def test_a_refresh_that_needs_a_confirmation_is_only_recorded(
    client: TestClient, core: _Core, config_dir: str, tmp_path: Path
) -> None:
    _create(client, accept=_SHOWN)
    core.refresh_wants_confirmation = True
    queue = JobQueue(tmp_path / "jobs")
    app_main._job_queue = queue  # noqa: SLF001

    job_id = _post(client, "/acme/refresh").json()["job_id"]
    job = queue.get_job(job_id)
    assert job is not None
    queue.jobs_dir.mkdir(parents=True, exist_ok=True)
    callback = queue._callbacks[job_id]  # noqa: SLF001
    asyncio.run(callback(JobContext(job=job, log_path=queue.jobs_dir / f"{job_id}.log")))

    assert load_state(config_dir)["acme"].pending == "new namespace"
    assert core.made("refresh") == [["refresh", "acme", "--json"]]
    assert core.made("confirm") == []


def test_an_older_core_adds_catalogs_as_before(
    client: TestClient, core: _Core, config_dir: str, workspace_dir: Path
) -> None:
    (workspace_dir / "papaia" / "tools" / "lib" / "sh" / "catalog.sh").unlink()

    assert _create(client).status_code == 201
    assert _post(client, "/acme/attach").status_code == 409
    assert core.calls == []
    assert "acme" in _names(config_dir)


def test_the_list_offers_attach_and_shows_what_the_core_holds(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    before = client.get("/partials/catalogs").text
    assert "attach('fidonis')" in before and "review('fidonis')" not in before

    _create(client, accept=_SHOWN)
    core.refresh_wants_confirmation = True
    after = client.get("/partials/catalogs").text

    assert "review('acme')" in after and "attach('acme')" not in after
    assert "SHA256:k" in after and "Acme" in after


def test_the_core_is_left_alone_while_an_upgrade_runs(
    client: TestClient, core: _Core, running: set[str]
) -> None:
    running.add("upgrade")

    response = _create(client, accept=_SHOWN)

    assert response.status_code == 409
    assert "upgrade is still running" in response.json()["detail"]
    assert core.made("add") == []


def test_an_attached_catalog_is_not_refreshed_while_an_upgrade_runs(
    client: TestClient, core: _Core, running: set[str]
) -> None:
    assert _create(client, accept=_SHOWN).status_code == 201
    running.add("upgrade")

    response = client.post("/api/v1/catalogs/acme/refresh", headers={"X-CSRF-Token": _CSRF})

    assert response.status_code == 409
    assert "upgrade is still running" in response.json()["detail"]
    assert core.made("refresh") == []


def test_a_review_that_finds_nothing_ends_the_waiting_note(
    client: TestClient, core: _Core, config_dir: str
) -> None:
    _create(client, accept=_SHOWN)
    record_result(
        config_dir, "acme", trigger="manual", at=datetime.now(UTC), pending="new namespace"
    )
    core.nothing_to_confirm = True

    response = _post(client, "/acme/confirm")

    assert response.json()["status"] == "unchanged", response.text
    assert load_state(config_dir)["acme"].pending is None
