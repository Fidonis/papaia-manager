"""`POST /api/v1/addons/{name}/upgrade-plan | upgrade | rollback` and `GET /api/v1/addons/upgrades`.

The version in the catalog is staged and papaia-ctl is asked what an upgrade would do before a job
exists, so the refusals (the compatibility gate, a value the new version needs) are errors of the
request. The job then runs `addon upgrade` and records the outcome in installed.yaml. The queue and
`run_addon_verb` are replaced, so no Docker daemon, no papaia checkout and no worker is needed: the
fake plays papaia-ctl's part, including the one thing the manager depends on, which is that the
registration in deployment.yaml has moved afterwards.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

_SESSION_SECRET = "test-session-secret-value"
_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-addon-upgrade-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-addon-upgrade-workspace-")

os.environ.update(
    OIDC_ISSUER_KC_AUTH="https://kc.test/auth",
    OIDC_ISSUER_KC_TOKEN="https://kc.test/token",
    OIDC_ISSUER_KC_CERTS="https://kc.test/certs",
    MANAGER_ADMIN_ROLE="admin",
    MANAGER_USER_ROLE="user",
    MANAGER_HOST="http://localhost:8120",
    MANAGER_OIDC_CLIENT_SECRET="client-secret",
    MANAGER_SESSION_SECRET=_SESSION_SECRET,
)
# PAPAIA_CONFIG_DIR / PAPAIA_WORKSPACE_DIR are set per test by the fixture, for
# the reason spelled out in test_api_restore_scoped.py.

from fake_keycloak import TOKEN, FakeKeycloak  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import addon_roles, addon_upgrades, core_catalogs  # noqa: E402
from app.core.catalogs import (  # noqa: E402
    Catalog,
    CatalogRegistry,
    CoreCopy,
    materialize_local_addon,
    save_registry,
)
from app.core.ctl import CtlError  # noqa: E402
from app.core.jobs import Job, JobCallback, JobContext  # noqa: E402
from app.core.snapshots import load_installed, managed_snapshot_path, record_installed  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_addon_roles, api_addons  # noqa: E402
from app.routers.users_deps import get_keycloak_transport  # noqa: E402

_CSRF = "test-csrf-token-value"
_CONFIG = Path(_CONFIG_DIR)
_WORKSPACE = Path(_WORKSPACE_DIR)
_CATALOG_SOURCE = _WORKSPACE / "catalog-source"


class _FakeQueue:
    """Keeps the callback instead of handing it to a worker."""

    def __init__(self) -> None:
        self.enqueued: list[dict[str, Any]] = []

    async def enqueue(
        self,
        *,
        action: str,
        target: str,
        user: str,
        params: dict[str, Any] | None = None,
        callback: JobCallback,
    ) -> Job:
        self.enqueued.append(
            {"action": action, "target": target, "params": params, "callback": callback}
        )
        return Job(
            id="job-1",
            action=action,
            target=target,
            user=user,
            created_at=datetime.now(tz=UTC),
            params=params or {},
        )


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> _FakeQueue:
    fake = _FakeQueue()
    monkeypatch.setattr(app_main, "_job_queue", fake)
    return fake


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch, queue: _FakeQueue) -> Iterator[TestClient]:
    monkeypatch.setenv("PAPAIA_CONFIG_DIR", _CONFIG_DIR)
    monkeypatch.setenv("PAPAIA_WORKSPACE_DIR", _WORKSPACE_DIR)
    get_settings.cache_clear()
    yield TestClient(create_app(), follow_redirects=False)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    for child in _CONFIG.iterdir():
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    for child in _WORKSPACE.iterdir():
        shutil.rmtree(child) if child.is_dir() else child.unlink()
    addon_upgrades.invalidate_outdated_count()
    yield


def _as(client: TestClient, role: str) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": "u-1",
            "preferred_username": "tester",
            "roles": [role],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    client.cookies.clear()
    client.cookies.set(
        "papaia_manager_session", TimestampSigner(_SESSION_SECRET).sign(payload).decode()
    )
    return client


# ── The world ───────────────────────────────────────────────────────────────


def _write_addon(directory: Path, version: str, *, env: str = "KEEP=1\n") -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "papaia-app.yaml").write_text(
        f"name: paperless\nversion: {version}\n", encoding="utf-8"
    )
    (directory / ".env.example").write_text(env, encoding="utf-8")
    (directory / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")


def _world(
    *,
    installed: str = "1.0.0",
    offered: str = "1.1.0",
    supported: bool = True,
    active: bool = True,
    managed: bool = True,
    candidate_env: str = "KEEP=1\nNEW_MAIL=CHANGE_ME\n",
    with_catalog: bool = True,
) -> Path:
    """paperless `installed` registered at the old directory, `offered` in a local catalog."""
    script = _WORKSPACE / "papaia" / "tools" / "lib" / "sh" / "addon.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("cmd_addon_upgrade() {\n}\n" if supported else "cmd_addon_install() {\n}\n")

    _write_addon(_CATALOG_SOURCE / "paperless", offered, env=candidate_env)
    if with_catalog:
        save_registry(
            _CONFIG_DIR,
            CatalogRegistry(
                catalogs=[Catalog(name="cat", type="local", path=str(_CATALOG_SOURCE))]
            ),
        )

    current = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", "aaaaaaaaaaaa")
    _write_addon(current, installed)
    _register(current, active=active)
    record_installed(
        _CONFIG_DIR, name="paperless", catalog="cat", commit="a" * 40, manifest_version=installed,
        managed=managed,
    )
    return current


def _document(directory: Path) -> Path:
    """What Paperless-ngx writes with the default of its add-on, `./data/media`."""
    document = directory / "data" / "media" / "documents" / "originals" / "0000001.pdf"
    document.parent.mkdir(parents=True)
    document.write_bytes(b"%PDF-1.7")
    return document


def _register(
    path: Path, *, active: bool = True, previous: dict[str, Any] | None = None,
    name: str = "paperless",
) -> None:
    entry: dict[str, Any] = {"name": name, "path": str(path), "active": active}
    if previous is not None:
        entry["previous"] = previous
    (_CONFIG / "deployment.yaml").write_text(yaml.safe_dump({"addons": [entry]}), encoding="utf-8")


def _deployed() -> dict[str, Any]:
    raw = yaml.safe_load((_CONFIG / "deployment.yaml").read_text(encoding="utf-8"))
    return raw["addons"][0]  # type: ignore[no-any-return]


def _audit() -> list[dict[str, Any]]:
    path = _CONFIG / "manager" / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _plan(
    *, blocked: bool = False, needs: list[str] | None = None, in_place: bool = False,
    new: list[dict[str, Any]] | None = None, reason: str = "needs addon_api 3",
) -> dict[str, Any]:
    keys = new if new is not None else [
        {"key": "NEW_MAIL", "class": "change_me", "value": None, "default": None, "label": "Mail"}
    ]
    return {
        "schema_version": 1,
        "name": "paperless",
        "current": {"version": "1.0.0", "path": "/old"},
        "candidate": {"version": "1.1.0", "path": "/new"},
        "direction": "upgrade",
        "in_place": in_place,
        "env": {"new": keys, "removed": [], "default_changed": []},
        "components": {"added": [], "removed": [], "changed": []},
        "manifest": {
            "version": {"from": "1.0.0", "to": "1.1.0"},
            "addon_api": {"from": 2, "to": 2},
            "attach": {"added": [], "removed": []},
            "replace_secrets_added": [],
            "keycloak": {"clients_added": [], "mappers_added": {}},
        },
        "needs_input": needs if needs is not None else ["NEW_MAIL"],
        "compat": {
            "status": "INCOMPATIBLE" if blocked else "OK", "axis": None, "requirement": None,
            "core_value": None, "reason": reason if blocked else None, "warnings": [],
        },
        "blocked": blocked,
    }


class _FakeCtl:
    """Plays papaia-ctl: answers the dry run, and moves the registration on a real run."""

    def __init__(self, plan: dict[str, Any]) -> None:
        self.plan = plan
        self.calls: list[tuple[str, list[str]]] = []
        self.answers_seen: dict[str, str] | None = None
        self.answers_path: Path | None = None
        self.repoint = True
        self.fail_after_repoint = False
        # What the dry run prints instead of a plan.
        self.refusal: list[str] = []
        # The `names` documents of the dry run of an install: of a candidate, and of the
        # installed version (no --path).
        self.names: dict[str, Any] = _names()
        self.installed_names: dict[str, Any] = _names()
        # What papaia-ctl prints beside the document of a dry run, and whether an install dry
        # run stops there.
        self.beside: list[str] = []
        self.install_fails = False

    async def __call__(
        self, *, verb: str, name: str, extra_flags: list[str] | None = None, **_: Any
    ) -> AsyncIterator[str]:
        flags = list(extra_flags or [])
        self.calls.append((verb, flags))

        async def stream() -> AsyncIterator[str]:
            if "--dry-run" in flags:
                for line in self.beside:
                    yield line
            if verb == "install" and "--dry-run" in flags:
                if self.install_fails:
                    raise CtlError("refused", 2)
                candidate = any(f.startswith("--path=") for f in flags)
                document = {"names": self.names if candidate else self.installed_names}
                for line in json.dumps(document, indent=2).splitlines():
                    yield line
                return
            if verb == "upgrade" and "--dry-run" in flags and self.refusal:
                for line in self.refusal:
                    yield line
                raise CtlError("refused", 2)
            if verb == "upgrade" and "--dry-run" in flags:
                for line in json.dumps(self.plan, indent=2).splitlines():
                    yield line
                if self.plan["blocked"]:
                    raise CtlError("refused", 2)
                return
            if verb == "upgrade":
                target = next(f.split("=", 1)[1] for f in flags if f.startswith("--path="))
                for flag in flags:
                    if flag.startswith("--answers-file="):
                        self.answers_path = Path(flag.split("=", 1)[1])
                        self.answers_seen = dict(
                            line.split("=", 1)
                            for line in self.answers_path.read_text(encoding="utf-8").splitlines()
                        )
                if self.repoint:
                    old = _deployed()["path"]
                    _register(
                        Path(target), name=name,
                        previous={"path": old, "version": "1.0.0", "restore_point": None},
                    )
                yield f"upgrade {name} output"
                if self.fail_after_repoint:
                    raise CtlError("containers could not be recreated", 3)
                return
            if verb == "rollback":
                previous = _deployed()["previous"]["path"]
                if self.repoint:
                    _register(Path(previous))
                yield f"rollback {name} output"
                return
            yield f"{verb} {name} output"

        return stream()


@pytest.fixture
def ctl(monkeypatch: pytest.MonkeyPatch) -> _FakeCtl:
    fake = _FakeCtl(_plan())
    monkeypatch.setattr(addon_upgrades, "run_addon_verb", fake)
    monkeypatch.setattr(api_addons, "run_addon_verb", fake)
    return fake


def _post(
    client: TestClient, path: str, body: dict[str, Any] | None = None, *,
    role: str = "admin", csrf: str | None = _CSRF,
) -> Any:
    headers = {"X-CSRF-Token": csrf} if csrf else {}
    return _as(client, role).post(f"/api/v1/addons/{path}", json=body or {}, headers=headers)


def _run(queue: _FakeQueue, log_path: Path, *, action: str) -> None:
    (entry,) = queue.enqueued
    ctx = JobContext(
        job=Job(
            id="job-1", action=action, target="paperless", user="tester",
            created_at=datetime.now(tz=UTC),
        ),
        log_path=log_path,
    )
    asyncio.run(entry["callback"](ctx))


# ── upgrade-plan ─────────────────────────────────────────────────────────────


def test_the_plan_is_staged_and_returned_with_the_form_for_what_is_asked(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _world()

    response = _post(client, "paperless/upgrade-plan")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plan"]["candidate"]["version"] == "1.1.0"
    assert body["revision"].startswith("local-")
    assert [f["key"] for f in body["form"]] == ["NEW_MAIL"]
    staged = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", body["revision"])
    assert (staged / "papaia-app.yaml").is_file()
    (flags,) = [f for verb, f in ctl.calls if verb == "upgrade"]
    assert flags[:2] == ["--dry-run", "--json"]
    assert flags[2] == f"--path={staged}"


def test_the_plan_carries_the_changelog_of_the_versions_it_brings(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _world()
    (_CATALOG_SOURCE / "paperless" / "CHANGELOG.md").write_text(
        "## [1.1.0] - 2026-10-01\n### Upgrade notes\n- Run it twice.\n\n"
        "## [1.0.0] - 2026-09-01\n- First.\n",
        encoding="utf-8",
    )

    body = _post(client, "paperless/upgrade-plan").json()

    assert body["changelog"] == [
        {"version": "1.1.0", "date": "2026-10-01", "body": "### Upgrade notes\n- Run it twice."}
    ]


def test_an_add_on_without_a_changelog_has_an_empty_one(client: TestClient, ctl: _FakeCtl) -> None:
    _world()

    assert _post(client, "paperless/upgrade-plan").json()["changelog"] == []


def test_the_plan_of_an_old_core_is_refused(client: TestClient, ctl: _FakeCtl) -> None:
    _world(supported=False)

    response = _post(client, "paperless/upgrade-plan")

    assert response.status_code == 409
    assert "1.8.0" in response.json()["detail"]
    assert ctl.calls == []


def test_an_add_on_that_is_not_installed_has_no_plan(client: TestClient, ctl: _FakeCtl) -> None:
    _world()
    (_CONFIG / "manager" / "installed.yaml").unlink()

    assert _post(client, "paperless/upgrade-plan").status_code == 404


def test_an_add_on_the_panel_does_not_manage_has_no_plan(client: TestClient, ctl: _FakeCtl) -> None:
    _world(managed=False)

    assert _post(client, "paperless/upgrade-plan").status_code == 409


def test_an_inactive_add_on_has_no_plan(client: TestClient, ctl: _FakeCtl) -> None:
    _world(active=False)

    response = _post(client, "paperless/upgrade-plan")

    assert response.status_code == 409
    assert "not active" in response.json()["detail"]


def test_a_catalog_that_is_gone_has_no_plan(client: TestClient, ctl: _FakeCtl) -> None:
    _world(with_catalog=False)

    assert _post(client, "paperless/upgrade-plan").status_code == 409


def test_the_plan_needs_the_csrf_token_and_an_administrator(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _world()

    assert _post(client, "paperless/upgrade-plan", csrf=None).status_code == 403
    assert _post(client, "paperless/upgrade-plan", role="user").status_code == 403
    assert ctl.calls == []


def test_a_plan_pruning_keeps_the_registered_directory(client: TestClient, ctl: _FakeCtl) -> None:
    current = _world()
    stale = [
        managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", f"{c}" * 12) for c in "bcde"
    ]
    for i, path in enumerate(stale):
        asyncio.run(materialize_local_addon(_CATALOG_SOURCE / "paperless", path))
        os.utime(path, (1_700_000_000 + i, 1_700_000_000 + i))

    assert _post(client, "paperless/upgrade-plan").status_code == 200

    assert current.is_dir()
    survivors = [p for p in stale if p.is_dir()]
    # The registered directory, the staged candidate and one more: three in all.
    assert len(survivors) == 1


_INSTRUCTIONS = """ERROR: paperless keeps data in the directory of its version:
  data/media

Move it before the upgrade:
  1. papaia-ctl addon stop paperless
  2. Move the directory.
  3. Set MEDIA_DIRECTORY.
  4. papaia-ctl addon start paperless
Nothing was changed."""


def test_instructions_of_papaia_ctl_reach_the_page_with_their_lines(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _world()
    ctl.refusal = _INSTRUCTIONS.splitlines()

    response = _post(client, "paperless/upgrade-plan")

    assert response.status_code == 409
    assert response.json()["detail"] == _INSTRUCTIONS


# ── upgrade ──────────────────────────────────────────────────────────────────


def test_an_upgrade_the_gate_refuses_is_an_error_of_the_request(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()
    ctl.plan = _plan(blocked=True)

    response = _post(client, "paperless/upgrade", {"env": {"NEW_MAIL": "ops@example.org"}})

    assert response.status_code == 409
    assert response.json()["detail"] == "needs addon_api 3"
    assert queue.enqueued == []


def test_an_upgrade_that_would_leave_data_behind_is_refused_with_the_steps(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    """The form of core 1.14.0: the plan is blocked, the gate has no objection, and `data`
    carries the steps."""
    _world()
    ctl.plan = _plan(blocked=True, reason="")
    ctl.plan["data"] = {"blocking": [], "message": _INSTRUCTIONS, "warnings": []}

    assert _post(client, "paperless/upgrade-plan").json()["plan"]["data"]["message"] == (
        _INSTRUCTIONS
    )
    response = _post(client, "paperless/upgrade", {"env": {"NEW_MAIL": "ops@example.org"}})

    assert response.status_code == 409
    assert response.json()["detail"] == _INSTRUCTIONS
    assert queue.enqueued == []


def test_a_blocked_upgrade_without_a_reason_says_so(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()
    ctl.plan = _plan(blocked=True, reason="")

    response = _post(client, "paperless/upgrade", {})

    assert response.status_code == 409
    assert response.json()["detail"] == "this core does not accept the new version"


def test_a_value_the_upgrade_needs_is_asked_for(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()

    response = _post(client, "paperless/upgrade", {})

    assert response.status_code == 422
    assert response.json()["detail"]["field"] == "NEW_MAIL"
    assert queue.enqueued == []


def test_a_key_the_upgrade_does_not_ask_about_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()

    response = _post(
        client, "paperless/upgrade", {"env": {"NEW_MAIL": "a@b.c", "KEEP": "overwritten"}}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["field"] == "KEEP"
    assert queue.enqueued == []


def test_an_upgrade_to_the_directory_the_add_on_runs_from_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()
    ctl.plan = _plan(in_place=True, needs=[])

    assert _post(client, "paperless/upgrade", {}).status_code == 409
    assert queue.enqueued == []


def test_an_upgrade_runs_papaia_ctl_with_the_values_in_a_file_and_records_the_result(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _world()
    revision = _post(client, "paperless/upgrade-plan").json()["revision"]

    response = _post(
        client, "paperless/upgrade",
        {"env": {"NEW_MAIL": "ops@example.org"}, "revision": revision},
    )
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="upgrade")

    (flags,) = [f for verb, f in ctl.calls if verb == "upgrade" and "--dry-run" not in f]
    staged = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", revision)
    assert flags[0] == f"--path={staged}"
    assert "-y" in flags
    assert "--no-backup" not in flags
    # The value reached papaia-ctl through the file and appears on no command line.
    assert ctl.answers_seen == {"NEW_MAIL": "ops@example.org"}
    assert all("ops@example.org" not in f for f in flags)
    assert ctl.answers_path is not None
    assert not ctl.answers_path.exists()

    recorded = load_installed(_CONFIG_DIR)["paperless"]
    assert recorded.manifest_version == "1.1.0"
    assert [h.manifest_version for h in recorded.history] == ["1.0.0"]
    (entry,) = [e for e in _audit() if e["action"] == "upgrade"]
    assert entry["params"]["from"] == "1.0.0"
    assert entry["params"]["to"] == "1.1.0"
    assert entry["params"]["answered"] == ["NEW_MAIL"]
    assert "ops@example.org" not in json.dumps(entry)


def test_the_job_names_the_directory_it_keeps_because_of_its_documents(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    """The second upgrade: the directory from before upgrades is neither registered nor the one
    a rollback goes back to."""
    current = _world(candidate_env="KEEP=1\n")
    legacy = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless")
    _write_addon(legacy, "0.9.0")
    document = _document(legacy)
    _register(current, previous={"path": str(legacy), "version": "0.9.0"})
    ctl.plan = _plan(needs=[], new=[])

    assert _post(client, "paperless/upgrade", {}).status_code == 202
    _run(queue, tmp_path / "job.log", action="upgrade")

    assert document.is_file()
    (line,) = [
        line for line in (tmp_path / "job.log").read_text(encoding="utf-8").splitlines()
        if "kept the version directory" in line
    ]
    assert f"[warn] kept the version directory {legacy}: there is no list of the files" in line


def test_the_restore_point_can_be_turned_off(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _world(candidate_env="KEEP=1\n")
    ctl.plan = _plan(needs=[], new=[])

    assert _post(client, "paperless/upgrade", {"backup": False}).status_code == 202
    _run(queue, tmp_path / "job.log", action="upgrade")

    (flags,) = [f for verb, f in ctl.calls if verb == "upgrade" and "--dry-run" not in f]
    assert "--no-backup" in flags
    assert not any(f.startswith("--answers-file=") for f in flags)


def test_an_upgrade_whose_containers_fail_still_records_the_new_version(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _world(candidate_env="KEEP=1\n")
    ctl.plan = _plan(needs=[], new=[])
    ctl.fail_after_repoint = True

    assert _post(client, "paperless/upgrade", {}).status_code == 202
    with pytest.raises(CtlError):
        _run(queue, tmp_path / "job.log", action="upgrade")

    # papaia-ctl moved the registration before it failed to start the containers, so the
    # panel shows what is registered and offers the way back.
    assert load_installed(_CONFIG_DIR)["paperless"].manifest_version == "1.1.0"


def test_an_upgrade_that_papaia_ctl_refused_leaves_installed_yaml_alone(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _world(candidate_env="KEEP=1\n")
    ctl.plan = _plan(needs=[], new=[])
    ctl.repoint = False
    ctl.fail_after_repoint = True

    assert _post(client, "paperless/upgrade", {}).status_code == 202
    with pytest.raises(CtlError):
        _run(queue, tmp_path / "job.log", action="upgrade")

    assert load_installed(_CONFIG_DIR)["paperless"].manifest_version == "1.0.0"


def test_an_upgrade_of_a_catalog_that_moved_since_the_review_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()

    response = _post(
        client, "paperless/upgrade",
        {"env": {"NEW_MAIL": "a@b.c"}, "revision": "local-20200101000000"},
    )

    assert response.status_code == 409
    assert "Review it again" in response.json()["detail"]
    assert queue.enqueued == []


@pytest.mark.parametrize("route", ["upgrade-plan", "upgrade"])
@pytest.mark.parametrize(
    "revision",
    [
        "",
        "latest",
        "1.1.0",
        "0123456789a",
        "0123456789abc",
        "0123456789AB",
        "local-2026",
        "local-20260101000000 ",
        "local-20260101000000\n",
    ],
)
def test_a_revision_in_another_format_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, route: str, revision: str
) -> None:
    _world()

    response = _post(client, f"paperless/{route}", {"revision": revision})

    assert response.status_code == 422, response.text
    assert ctl.calls == []
    assert queue.enqueued == []


@pytest.mark.parametrize("route", ["upgrade-plan", "upgrade"])
@pytest.mark.parametrize("revision", ["0123456789ab", "local-20200101000000"])
def test_both_revision_formats_are_accepted(
    client: TestClient, ctl: _FakeCtl, route: str, revision: str
) -> None:
    _world()

    response = _post(client, f"paperless/{route}", {"revision": revision})

    # Past the check of the request: no version is staged under this revision.
    assert response.status_code == 409, response.text


@pytest.mark.parametrize("route", ["install", "upgrade-plan", "upgrade"])
@pytest.mark.parametrize(
    "name", ["Paperless", "paper_less", "paperless.old", "a" * 33, "-paperless"]
)
def test_an_add_on_name_in_another_format_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, route: str, name: str
) -> None:
    _world()

    response = _post(client, f"{name}/{route}", {"catalog": "cat"})

    assert response.status_code == 422, response.text
    assert ctl.calls == []
    assert queue.enqueued == []


def test_a_well_formed_name_reaches_the_catalog(client: TestClient, ctl: _FakeCtl) -> None:
    _world()

    response = _post(client, f"{'a' * 32}/install", {"catalog": "cat"})

    assert response.status_code == 404, response.text


def test_the_new_install_notes_of_a_plan_are_read_like_the_installed_ones(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _world()
    ctl.plan["manifest"] = {"install_notes_added": ["a\u202eb", "  ", "next\nline"]}

    plan = _post(client, "paperless/upgrade-plan").json()["plan"]

    assert plan["manifest"]["install_notes_added"] == ["a?b", "next\nline"]


def test_upgrade_is_denied_to_a_plain_user_and_needs_the_csrf_token(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()

    assert _post(client, "paperless/upgrade", role="user").status_code == 403
    assert _post(client, "paperless/upgrade", csrf=None).status_code == 403
    assert queue.enqueued == []


# ── uninstall ───────────────────────────────────────────────────────────────


def test_an_uninstall_deletes_the_versions_and_keeps_documents(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _world()
    source = _CATALOG_SOURCE / "paperless"
    used, clean = (
        managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", c * 12) for c in "bc"
    )
    for path in (used, clean):
        asyncio.run(materialize_local_addon(source, path))
        (path / ".env").write_text("KEEP=1\n", encoding="utf-8")
    legacy = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless")
    _write_addon(legacy, "0.9.0")
    documents = [_document(used), _document(legacy)]

    assert _post(client, "paperless/uninstall").status_code == 202
    _run(queue, tmp_path / "job.log", action="uninstall")

    assert [d.read_bytes() for d in documents] == [b"%PDF-1.7"] * 2
    assert not clean.parent.exists()
    log = (tmp_path / "job.log").read_text(encoding="utf-8")
    assert f"[info] deleted the version directory {clean}" in log
    assert (
        f"[warn] kept the version directory {used}: it holds files that did not come with the"
        " add-on or were changed since: data/"
    ) in log
    assert f"[warn] kept the version directory {legacy}: there is no list" in log
    assert "paperless" not in load_installed(_CONFIG_DIR)


# ── rollback ────────────────────────────────────────────────────────────────


def _upgraded_world(*, restore_point: str | None = None) -> tuple[Path, Path]:
    """paperless registered at the new directory, with the old one as `previous`."""
    old = _world()
    new = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", "bbbbbbbbbbbb")
    _write_addon(new, "1.1.0")
    _register(
        new, previous={"path": str(old), "version": "1.0.0", "restore_point": restore_point}
    )
    record_installed(
        _CONFIG_DIR, name="paperless", catalog="cat", commit="b" * 40, manifest_version="1.1.0",
    )
    return old, new


def test_a_rollback_runs_papaia_ctl_and_records_the_earlier_version(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    old, _new = _upgraded_world()

    response = _post(client, "paperless/rollback", {})
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="rollback")

    assert ctl.calls == [("rollback", ["-y"])]
    assert _deployed()["path"] == str(old)
    assert load_installed(_CONFIG_DIR)["paperless"].manifest_version == "1.0.0"
    (entry,) = [e for e in _audit() if e["action"] == "rollback"]
    assert entry["params"] == {
        "from": "1.1.0", "to": "1.0.0", "restore_data": False, "restore_point": None,
    }


def test_a_rollback_without_an_earlier_version_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _world()

    response = _post(client, "paperless/rollback", {})

    assert response.status_code == 409
    assert "no earlier version" in response.json()["detail"]
    assert queue.enqueued == []


def test_a_rollback_to_files_that_are_gone_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    old, _new = _upgraded_world()
    shutil.rmtree(old)

    response = _post(client, "paperless/rollback", {})

    assert response.status_code == 409
    assert "are gone" in response.json()["detail"]


def test_restoring_the_data_needs_a_restore_point_that_still_exists(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _upgraded_world(restore_point="2026-10-25_10-00-00")

    response = _post(client, "paperless/rollback", {"restore_data": True})

    assert response.status_code == 409
    assert "restore point" in response.json()["detail"]
    assert queue.enqueued == []


def test_a_rollback_with_the_data_passes_the_flag_on(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _upgraded_world(restore_point="2026-10-25_10-00-00")
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "backup.yaml").write_text(
        yaml.safe_dump({"backups": [{"id": "2026-10-25_10-00-00", "result": "ok"}]}),
        encoding="utf-8",
    )
    (_CONFIG / ".env").write_text(f"PAPAIA_BACKUP_DIR={backups}\n", encoding="utf-8")

    assert _post(client, "paperless/rollback", {"restore_data": True}).status_code == 202
    _run(queue, tmp_path / "job.log", action="rollback")

    assert ctl.calls == [("rollback", ["-y", "--restore-data"])]
    (entry,) = [e for e in _audit() if e["action"] == "rollback"]
    assert entry["params"]["restore_point"] == "2026-10-25_10-00-00"


def test_the_data_of_an_encrypted_restore_point_is_refused_and_the_code_goes_back(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _upgraded_world(restore_point="2026-10-25_10-00-00")
    backups = tmp_path / "backups"
    backups.mkdir()
    point = {
        "id": "2026-10-25_10-00-00",
        "result": "ok",
        "recipients": [{"name": "operations", "key": "age1abc"}],
    }
    (backups / "backup.yaml").write_text(yaml.safe_dump({"backups": [point]}), encoding="utf-8")
    (_CONFIG / ".env").write_text(f"PAPAIA_BACKUP_DIR={backups}\n", encoding="utf-8")

    refused = _post(client, "paperless/rollback", {"restore_data": True})

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "restore_point_encrypted"
    assert "--only=addon:paperless --identity=- -y" in detail["command"]
    assert queue.enqueued == []

    assert _post(client, "paperless/rollback", {}).status_code == 202


def test_rollback_is_refused_by_an_old_core(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _upgraded_world()
    (_WORKSPACE / "papaia" / "tools" / "lib" / "sh" / "addon.sh").write_text("# none\n")
    os.utime(
        _WORKSPACE / "papaia" / "tools" / "lib" / "sh" / "addon.sh", (1_800_000_000, 1_800_000_000)
    )

    assert _post(client, "paperless/rollback", {}).status_code == 409


def test_rollback_is_denied_to_a_plain_user_and_needs_the_csrf_token(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _upgraded_world()

    assert _post(client, "paperless/rollback", role="user").status_code == 403
    assert _post(client, "paperless/rollback", csrf=None).status_code == 403
    assert queue.enqueued == []


# ── the overview ────────────────────────────────────────────────────────────


def test_the_overview_lists_the_installed_add_ons_a_catalog_has_a_higher_version_of(
    client: TestClient,
) -> None:
    _world()

    body = _as(client, "admin").get("/api/v1/addons/upgrades").json()

    assert body == {
        "supported": True,
        "upgrades": [
            {"name": "paperless", "installed": "1.0.0", "available": "1.1.0", "catalog": "cat"}
        ],
    }


def test_the_overview_is_empty_when_the_catalog_is_behind(client: TestClient) -> None:
    _world(installed="1.2.0", offered="1.1.0")

    assert _as(client, "admin").get("/api/v1/addons/upgrades").json()["upgrades"] == []


def test_the_overview_is_for_administrators(client: TestClient) -> None:
    assert _as(client, "user").get("/api/v1/addons/upgrades").status_code == 403


def test_the_nav_dot_follows_the_catalogs(client: TestClient) -> None:
    _world()

    dot = _as(client, "admin").get("/partials/nav/addon-upgrades")
    assert dot.status_code == 200
    assert "bg-accent" in dot.text

    addon_upgrades.invalidate_outdated_count()
    _world(installed="1.1.0", offered="1.1.0")
    assert "bg-accent" not in _as(client, "admin").get("/partials/nav/addon-upgrades").text


def _cards_with_an_upgrade(html: str) -> list[str]:
    """The cards that carry the attribute the "show only these" toggle looks for.

    The attribute name also appears in the toggle's own expression, so only a line that is
    nothing but the attribute counts."""
    return re.findall(r"^\s+data-has-upgrade\s*$", html, flags=re.MULTILINE)


def test_the_gallery_lists_the_upgrades_and_can_narrow_the_cards_to_them(
    client: TestClient,
) -> None:
    _world()

    html = _as(client, "admin").get("/partials/addons").text

    assert 'id="addon-upgrades"' in html
    assert "/addons/paperless/upgrade" in html
    assert "Show only these" in html
    assert len(_cards_with_an_upgrade(html)) == 1
    assert "1.0.0 → 1.1.0" in html


def test_the_gallery_has_no_upgrade_box_when_the_catalog_is_not_ahead(
    client: TestClient,
) -> None:
    _world(installed="1.1.0", offered="1.1.0")

    html = _as(client, "admin").get("/partials/addons").text

    assert 'id="addon-upgrades"' not in html
    assert "Show only these" not in html
    assert _cards_with_an_upgrade(html) == []


# ── names an add-on brings (core ADR 0049) ──────────────────────────────────

_SHOWN = "sha256:" + "a" * 64
_OTHER = "sha256:" + "b" * 64


def _names(
    *, required: bool = True, digest: str = _SHOWN, refusals: list[str] | None = None,
    roles: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "module": "wiki",
        "confirmation_required": required,
        "hash": digest,
        "source": "catalog\u202e-source",
        "roles": [{"name": r, "admin": False, "platform": False} for r in roles or []],
        "service_accounts": [],
        "audiences": [],
        "images": ["web: acme/wiki:1"],
        "refusals": refusals or [],
    }


def _names_world() -> None:
    """A core that confirms names, and `wiki` offered next to the installed paperless."""
    _world()
    script = _WORKSPACE / "papaia" / "tools" / "lib" / "sh" / "catalog.sh"
    script.write_text("cmd_catalog_attached() {\n}\n")
    wiki = _CATALOG_SOURCE / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "papaia-app.yaml").write_text("name: wiki\nversion: 1.0.0\n", encoding="utf-8")
    (wiki / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")


def _real_runs(ctl: _FakeCtl, verb: str) -> list[list[str]]:
    return [f for v, f in ctl.calls if v == verb and "--dry-run" not in f]


def _install(client: TestClient, **body: Any) -> Any:
    return _post(client, "wiki/install", {"catalog": "cat", "start": False, **body})


def test_the_install_plan_shows_the_names_and_installs_nothing(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _names_world()

    response = _post(client, "wiki/install-plan", {"catalog": "cat"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["supported"] is True
    assert body["names"]["hash"] == _SHOWN
    # A direction override of the add-on's own text does not reach the page.
    assert body["names"]["source"] == "catalog?-source"
    assert body["names"]["composite"] == "papaia-admin"
    staged = managed_snapshot_path(_WORKSPACE_DIR, "cat", "wiki", body["revision"])
    assert ctl.calls == [("install", ["--dry-run", "--json", f"--path={staged}"])]
    assert queue.enqueued == []


def test_a_core_without_the_commands_has_no_install_plan(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _world()

    response = _post(client, "wiki/install-plan", {"catalog": "cat"})

    assert response.json() == {"supported": False}
    assert ctl.calls == []


def test_the_install_plan_needs_the_csrf_token_and_an_administrator(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()

    assert _post(client, "wiki/install-plan", {"catalog": "cat"}, role="user").status_code == 403
    assert _post(client, "wiki/install-plan", {"catalog": "cat"}, csrf=None).status_code == 403
    assert ctl.calls == []


@pytest.mark.parametrize("accept", [None, _OTHER])
def test_an_install_without_the_confirmation_of_what_is_there_runs_nothing(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, accept: str | None
) -> None:
    _names_world()

    response = _install(client, **({"accept_names": accept} if accept else {}))

    assert response.status_code == 409, response.text
    assert queue.enqueued == []
    assert _real_runs(ctl, "install") == []


@pytest.mark.parametrize("accept", ["yes", "sha256:abc", _SHOWN + " --force", "-y"])
def test_a_confirmation_that_is_no_hash_is_refused(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, accept: str
) -> None:
    _names_world()

    assert _install(client, accept_names=accept).status_code == 422
    assert queue.enqueued == []
    assert ctl.calls == []


def test_a_revision_in_another_format_is_refused_on_install(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()

    assert _install(client, revision="latest", accept_names=_SHOWN).status_code == 422
    assert ctl.calls == []


def test_the_shown_hash_reaches_papaia_ctl_unaltered(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _names_world()
    plan = _post(client, "wiki/install-plan", {"catalog": "cat"}).json()

    response = _install(client, revision=plan["revision"], accept_names=plan["names"]["hash"])
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="install")

    staged = managed_snapshot_path(_WORKSPACE_DIR, "cat", "wiki", plan["revision"])
    assert _real_runs(ctl, "install") == [[f"--path={staged}", f"--accept-names={_SHOWN}"]]
    assert _audit()[-1]["params"]["accept_names"] == _SHOWN


def test_unlisted_images_are_accepted_only_when_asked_for(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _names_world()

    plan = _post(client, "wiki/install-plan", {"catalog": "cat"}).json()
    response = _install(
        client, revision=plan["revision"], accept_names=_SHOWN, accept_unlisted_images=True
    )
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="install")

    (flags,) = _real_runs(ctl, "install")
    assert flags[1:] == [f"--accept-names={_SHOWN}", "--accept-unlisted-images"]


def test_without_a_required_confirmation_no_hash_is_made_up(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _names_world()
    ctl.names = _names(required=False)

    assert _install(client).status_code == 202
    _run(queue, tmp_path / "job.log", action="install")

    (flags,) = _real_runs(ctl, "install")
    assert [f.split("=")[0] for f in flags] == ["--path"]


def test_a_refused_name_is_the_answer_with_its_reason(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _names_world()
    ctl.names = _names(refusals=["role paperless-admin belongs to another add-on"])

    response = _install(client, accept_names=_SHOWN)

    assert response.status_code == 409
    assert response.json()["detail"] == "role paperless-admin belongs to another add-on"
    assert queue.enqueued == []


@pytest.mark.parametrize("accept", [None, _OTHER])
def test_an_upgrade_without_the_confirmation_of_what_is_there_runs_nothing(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, accept: str | None
) -> None:
    _names_world()
    ctl.plan["names"] = _names()
    body = {"env": {"NEW_MAIL": "a@b.c"}, **({"accept_names": accept} if accept else {})}

    response = _post(client, "paperless/upgrade", body)

    assert response.status_code == 409, response.text
    assert "confirmed" in response.json()["detail"]
    assert queue.enqueued == []


def test_the_confirmed_upgrade_passes_the_shown_hash(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path
) -> None:
    _names_world()
    ctl.plan["names"] = _names()

    response = _post(
        client, "paperless/upgrade", {"env": {"NEW_MAIL": "a@b.c"}, "accept_names": _SHOWN}
    )
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="upgrade")

    (flags,) = _real_runs(ctl, "upgrade")
    assert f"--accept-names={_SHOWN}" in flags
    assert "--accept-unlisted-images" not in flags


def test_the_upgrade_plan_says_what_changes_about_the_names(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()
    ctl.plan["names"] = _names(roles=["wiki-editor", "wiki-reader"])
    ctl.installed_names = _names(roles=["wiki-reader", "wiki-writer"])

    response = _post(client, "paperless/upgrade-plan", {"accept_unlisted_images": True})

    assert response.status_code == 200, response.text
    assert response.json()["name_changes"] == [
        {"kind": "roles", "name": "wiki-editor", "change": "added"},
        {"kind": "roles", "name": "wiki-writer", "change": "removed"},
    ]
    (upgrade,) = [f for v, f in ctl.calls if v == "upgrade"]
    assert "--accept-unlisted-images" in upgrade
    # The installed version is described without --path, and nothing but dry runs ran.
    assert ("install", ["--dry-run", "--json"]) in ctl.calls
    assert all("--dry-run" in f for _, f in ctl.calls)


def _attached_copy(content: str, version: str) -> Path:
    """The catalog `cat` attached, with `wiki` in the core's copy of `content`."""
    copy = _CONFIG / "catalogs" / "cat" / content.replace(":", "-")
    wiki = copy / "wiki"
    wiki.mkdir(parents=True)
    (wiki / "papaia-app.yaml").write_text(f"name: wiki\nversion: {version}\n", encoding="utf-8")
    (wiki / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    core = CoreCopy(path=str(copy), content=content, identity="catalog:cat#1")
    save_registry(
        _CONFIG_DIR,
        CatalogRegistry(
            catalogs=[Catalog(name="cat", type="local", path=str(_CATALOG_SOURCE), core=core)]
        ),
    )
    return wiki


def test_an_add_on_of_an_attached_catalog_runs_from_the_copy_of_the_core(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_sync(*_: Any) -> None:
        return None

    monkeypatch.setattr(core_catalogs, "sync_attached", no_sync)
    _names_world()
    first = _attached_copy("sha256:" + "b" * 64, "1.0.0")

    plan = _post(client, "wiki/install-plan", {"catalog": "cat"}).json()

    assert plan["revision"] == "b" * 12
    assert ctl.calls == [("install", ["--dry-run", "--json", f"--path={first}"])]
    stale = _install(client, revision="a" * 12, accept_names=_SHOWN)
    assert stale.status_code == 409
    assert "Review it again" in stale.json()["detail"]
    assert queue.enqueued == []

    response = _install(client, revision=plan["revision"], accept_names=_SHOWN)
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "install.log", action="install")
    queue.enqueued.clear()
    assert _real_runs(ctl, "install") == [[f"--path={first}", f"--accept-names={_SHOWN}"]]
    assert load_installed(_CONFIG_DIR)["wiki"].commit == "b" * 64

    # What papaia-ctl registered is the copy; the manager still counts it as its own.
    _register(first, name="wiki")
    detail = _as(client, "admin").get("/api/v1/addons/wiki").json()
    assert detail["status"] == "installed", detail

    second = _attached_copy("sha256:" + "c" * 64, "1.1.0")
    ctl.plan["names"] = _names(digest=_OTHER)
    ctl.plan["needs_input"] = []
    ctl.plan["env"]["new"] = []
    reviewed = _post(client, "wiki/upgrade-plan").json()
    assert reviewed["revision"] == "c" * 12, reviewed

    response = _post(
        client, "wiki/upgrade", {"revision": reviewed["revision"], "accept_names": _OTHER}
    )
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "upgrade.log", action="upgrade")

    (flags,) = _real_runs(ctl, "upgrade")
    assert f"--path={second}" in flags
    assert f"--accept-names={_OTHER}" in flags
    recorded = load_installed(_CONFIG_DIR)["wiki"]
    assert (recorded.commit, recorded.manifest_version) == ("c" * 64, "1.1.0")


def _document_beside(**extra: Any) -> list[str]:
    """Lines beside the plan that hold a document of their own."""
    document = json.dumps({"names": _names(required=False), **extra}, indent=2)
    return ["WARNING: addon 'wiki': something to say", *document.splitlines()]


@pytest.mark.parametrize("fails", [False, True])
def test_a_second_document_in_the_output_is_not_taken_for_the_plan(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, fails: bool
) -> None:
    _names_world()
    ctl.beside = _document_beside()
    ctl.install_fails = fails

    response = _post(client, "wiki/install-plan", {"catalog": "cat"})

    assert response.status_code == 409, response.text
    assert "something to say" in response.json()["detail"]
    assert _install(client, accept_names=_SHOWN).status_code == 409
    assert queue.enqueued == []


def test_a_second_document_is_not_taken_for_the_upgrade_plan(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()
    ctl.beside = _document_beside()

    response = _post(client, "paperless/upgrade-plan")

    assert response.status_code == 409, response.text


def test_the_reason_of_a_refused_install_is_shown_as_readable_text(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()
    ctl.beside = ["ERROR: addon 'wiki': no role 'a\u202eb'"]
    ctl.install_fails = True

    detail = _post(client, "wiki/install-plan", {"catalog": "cat"}).json()["detail"]

    assert detail == "ERROR: addon 'wiki': no role 'a?b'"


def test_the_reason_of_a_blocked_upgrade_is_shown_as_readable_text(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()
    ctl.plan["blocked"] = True
    ctl.plan["names"] = _names(refusals=["no role 'a\u202eb'"])

    detail = _post(client, "paperless/upgrade", {"env": {}}).json()["detail"]

    assert "a?b" in detail and "\u202e" not in detail


def test_unlisted_images_are_accepted_only_for_a_reviewed_version(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl
) -> None:
    _names_world()

    install = _install(client, accept_names=_SHOWN, accept_unlisted_images=True)
    upgrade = _post(
        client, "paperless/upgrade", {"env": {"NEW_MAIL": "a@b.c"}, "accept_unlisted_images": True}
    )

    assert (install.status_code, upgrade.status_code) == (422, 422)
    assert ctl.calls == []
    assert queue.enqueued == []


def test_the_install_plan_takes_only_a_well_formed_name(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()
    other = _CATALOG_SOURCE / "wiki_x"
    other.mkdir()
    (other / "papaia-app.yaml").write_text("name: wiki_x\nversion: 1.0.0\n", encoding="utf-8")

    response = _post(client, "wiki_x/install-plan", {"catalog": "cat"})

    assert response.status_code == 404, response.text
    assert ctl.calls == []


def test_a_failed_upgrade_dry_run_that_blocks_nothing_is_no_plan(
    client: TestClient, ctl: _FakeCtl
) -> None:
    _names_world()
    ctl.refusal = [
        "ERROR: the dry run stopped",
        *json.dumps({"blocked": False}, indent=2).splitlines(),
    ]

    response = _post(client, "paperless/upgrade-plan")

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "ERROR: the dry run stopped"


# ── Realm roles the other version drops (core ADR 0049) ──────────────────────


class _Roles:
    """The core's review step and the Keycloak that says who holds the listed role."""

    def __init__(self) -> None:
        self.keycloak = FakeKeycloak()
        self.keycloak.roles["docs-old"] = {
            "id": "docs-old", "name": "docs-old", "composite": False, "clientRole": False,
        }
        self.keycloak.add_user("adam", roles=("docs-old",))
        self.dropped = ["docs-old"]
        # The core cannot say which roles these are.
        self.unlisted = False
        # The version directory each review was asked about.
        self.asked: list[str | None] = []

    def _write(self, plan_file: str) -> None:
        Path(plan_file).write_text(json.dumps({"roles": self.dropped}), encoding="utf-8")

    async def review(self, *, plan_file: str, new_path: str | None = None, **_: Any) -> Any:
        self.asked.append(new_path)
        if self.unlisted:
            return 11, "", ""
        self._write(plan_file)
        return (10 if self.dropped else 0), "", ""


@pytest.fixture
def roles(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> _Roles:
    # A realm's token endpoint, which the address of its Admin API is derived from.
    monkeypatch.setenv(
        "OIDC_ISSUER_KC_TOKEN", "https://kc.test/realms/papaia/protocol/openid-connect/token"
    )
    get_settings.cache_clear()
    fake = _Roles()
    client.app.dependency_overrides[get_keycloak_transport] = fake.keycloak.transport
    monkeypatch.setattr(addon_roles, "review_addon_roles", fake.review)

    async def token(_: Any) -> str:
        return TOKEN

    monkeypatch.setattr(api_addon_roles, "user_access_token", token)
    return fake


# `addon.sh` of a core that lists and deletes dropped roles; 1.15.0 has the first step only.
_UNINSTALL_STEP = "_addon_review_roles() {\n}\n"
_DROPPED_STEP = "_addon_review_dropped_roles() {\n}\n"


def _core_steps(*steps: str) -> None:
    script = _WORKSPACE / "papaia" / "tools" / "lib" / "sh" / "addon.sh"
    script.write_text("cmd_addon_upgrade() {\n}\n" + "".join(steps))


def _as_identity_admin(client: TestClient) -> TestClient:
    session = {
        "user": {
            "sub": "u-1", "preferred_username": "tester", "roles": ["admin", "papaia-admin"],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    client.cookies.clear()
    client.cookies.set(
        "papaia_manager_session", TimestampSigner(_SESSION_SECRET).sign(payload).decode()
    )
    return client


def _identity_post(client: TestClient, path: str, body: dict[str, Any] | None = None) -> Any:
    return _as_identity_admin(client).post(
        f"/api/v1/addons/{path}", json=body or {}, headers={"X-CSRF-Token": _CSRF}
    )


def _dropping_world(ctl: _FakeCtl, *steps: str) -> None:
    """An upgrade whose new version drops a role, on a core with `steps`."""
    _world()
    _core_steps(*steps)
    ctl.plan["roles_dropped"] = ["docs-old"]


def _reviewed(client: TestClient) -> dict[str, Any]:
    response = _identity_post(client, "paperless/upgrade-plan")
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


def _upgrade_body(plan: dict[str, Any], confirm: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"revision": plan["revision"], "env": {"NEW_MAIL": "a@b.test"}}
    if confirm is not None:
        body["confirm_delete_roles"] = confirm
    return body


def test_the_upgrade_review_lists_the_dropped_roles_with_their_holders(
    client: TestClient, ctl: _FakeCtl, roles: _Roles
) -> None:
    _dropping_world(ctl, _UNINSTALL_STEP, _DROPPED_STEP)

    plan = _reviewed(client)

    offer = plan["role_removal"]
    assert offer["state"] == "listed"
    assert [(r["name"], r["users"]) for r in offer["roles"]] == [("docs-old", ["adam"])]
    staged = managed_snapshot_path(_WORKSPACE_DIR, "cat", "paperless", plan["revision"])
    assert roles.asked == [str(staged)]


def test_an_upgrade_that_drops_nothing_shows_no_roles(
    client: TestClient, ctl: _FakeCtl, roles: _Roles
) -> None:
    _world()
    _core_steps(_UNINSTALL_STEP, _DROPPED_STEP)
    roles.dropped = []

    assert _reviewed(client)["role_removal"] == {"state": "none"}


def test_an_upgrade_whose_dropped_roles_cannot_be_told_says_so(
    client: TestClient, ctl: _FakeCtl, roles: _Roles
) -> None:
    # The plan of such a version names no dropped role.
    _world()
    _core_steps(_UNINSTALL_STEP, _DROPPED_STEP)
    roles.unlisted = True

    assert _reviewed(client)["role_removal"] == {"state": "unlisted"}


@pytest.mark.parametrize("confirm", [False, True])
def test_the_flag_is_passed_on_only_with_a_confirmation(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles, tmp_path: Path,
    confirm: bool,
) -> None:
    _dropping_world(ctl, _UNINSTALL_STEP, _DROPPED_STEP)
    plan = _reviewed(client)
    body = _upgrade_body(plan, plan["role_removal"]["confirm"] if confirm else None)

    response = _identity_post(client, "paperless/upgrade", body)
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="upgrade")

    (flags,) = [f for verb, f in ctl.calls if verb == "upgrade" and "--dry-run" not in f]
    assert ("--delete-roles" in flags) is confirm
    assert queue.enqueued[0]["params"].get("delete_roles") == (["docs-old"] if confirm else None)


@pytest.mark.parametrize("steps", [(), (_UNINSTALL_STEP,)])
def test_an_upgrade_on_a_core_without_the_step_keeps_the_roles(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles,
    steps: tuple[str, ...],
) -> None:
    _dropping_world(ctl, *steps)
    plan = _reviewed(client)

    assert plan["role_removal"] == {"state": "none"}
    response = _identity_post(
        client, "paperless/upgrade", _upgrade_body(plan, "sha256:" + "0" * 64)
    )
    assert response.status_code == 409
    assert queue.enqueued == []
    assert roles.asked == []


def test_a_distributed_installation_takes_no_confirmation_for_an_upgrade(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles
) -> None:
    _dropping_world(ctl, _UNINSTALL_STEP, _DROPPED_STEP)
    deployed = yaml.safe_load((_CONFIG / "deployment.yaml").read_text(encoding="utf-8"))
    deployed["topology"] = {"mode": "distributed"}
    (_CONFIG / "deployment.yaml").write_text(yaml.safe_dump(deployed), encoding="utf-8")

    plan = _reviewed(client)

    assert plan["role_removal"] == {"state": "none"}
    response = _identity_post(
        client, "paperless/upgrade", _upgrade_body(plan, "sha256:" + "0" * 64)
    )
    assert response.status_code == 409
    assert queue.enqueued == []


def test_an_upgrade_job_whose_dropped_roles_changed_upgrades_nothing(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles, tmp_path: Path
) -> None:
    _dropping_world(ctl, _UNINSTALL_STEP, _DROPPED_STEP)
    plan = _reviewed(client)
    body = _upgrade_body(plan, plan["role_removal"]["confirm"])
    assert _identity_post(client, "paperless/upgrade", body).status_code == 202
    roles.dropped = ["docs-old", "docs-more"]

    with pytest.raises(CtlError, match="Nothing was changed"):
        _run(queue, tmp_path / "job.log", action="upgrade")

    assert [f for verb, f in ctl.calls if verb == "upgrade" and "--dry-run" not in f] == []
    assert ctl.answers_path is None


def _refusing_ctl(monkeypatch: pytest.MonkeyPatch, roles: _Roles) -> None:
    """papaia-ctl that can no longer list the roles when the job runs it."""

    async def run(**_: Any) -> AsyncIterator[str]:
        async def stream() -> AsyncIterator[str]:
            roles.unlisted = True
            yield "refused"
            raise CtlError("papaia-ctl exited with code 2", 2)

        return stream()

    monkeypatch.setattr(api_addons, "run_addon_verb", run)


def test_an_upgrade_refused_for_want_of_the_list_says_so(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _dropping_world(ctl, _UNINSTALL_STEP, _DROPPED_STEP)
    plan = _reviewed(client)
    body = _upgrade_body(plan, plan["role_removal"]["confirm"])
    assert _identity_post(client, "paperless/upgrade", body).status_code == 202
    _refusing_ctl(monkeypatch, roles)

    with pytest.raises(CtlError, match="roles cannot be listed now"):
        _run(queue, tmp_path / "job.log", action="upgrade")


def test_a_rollback_refused_for_want_of_the_list_says_so(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _droppable_rollback(_UNINSTALL_STEP, _DROPPED_STEP)
    body = {"confirm_delete_roles": _rollback_offer(client)["confirm"]}
    assert _identity_post(client, "paperless/rollback", body).status_code == 202
    _refusing_ctl(monkeypatch, roles)

    with pytest.raises(CtlError, match="roles cannot be listed now"):
        _run(queue, tmp_path / "job.log", action="rollback")

    assert roles.asked[-1] == str(old)


def _droppable_rollback(*steps: str) -> Path:
    old, _new = _upgraded_world()
    _core_steps(*steps)
    return old


def _rollback_offer(client: TestClient) -> dict[str, Any]:
    response = _as_identity_admin(client).get("/api/v1/addons/paperless/rollback-roles")
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


@pytest.mark.parametrize("confirm", [False, True])
def test_a_rollback_deletes_roles_only_with_a_confirmation(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles, tmp_path: Path,
    confirm: bool,
) -> None:
    old = _droppable_rollback(_UNINSTALL_STEP, _DROPPED_STEP)
    offer = _rollback_offer(client)
    assert offer["state"] == "listed"
    body = {"confirm_delete_roles": offer["confirm"]} if confirm else {}

    response = _identity_post(client, "paperless/rollback", body)
    assert response.status_code == 202, response.text
    _run(queue, tmp_path / "job.log", action="rollback")

    assert ctl.calls == [("rollback", ["-y", "--delete-roles"] if confirm else ["-y"])]
    assert set(roles.asked) == {str(old)}


def test_a_rollback_on_a_core_without_the_step_takes_no_confirmation(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles
) -> None:
    _droppable_rollback(_UNINSTALL_STEP)

    assert _rollback_offer(client) == {"state": "none"}
    response = _identity_post(
        client, "paperless/rollback", {"confirm_delete_roles": "sha256:" + "0" * 64}
    )
    assert response.status_code == 409
    assert queue.enqueued == []


def test_a_rollback_job_whose_dropped_roles_changed_rolls_nothing_back(
    client: TestClient, queue: _FakeQueue, ctl: _FakeCtl, roles: _Roles, tmp_path: Path
) -> None:
    _droppable_rollback(_UNINSTALL_STEP, _DROPPED_STEP)
    confirm = _rollback_offer(client)["confirm"]
    body = {"confirm_delete_roles": confirm}
    assert _identity_post(client, "paperless/rollback", body).status_code == 202
    roles.dropped = []

    with pytest.raises(CtlError, match="Nothing was changed"):
        _run(queue, tmp_path / "job.log", action="rollback")

    assert ctl.calls == []
