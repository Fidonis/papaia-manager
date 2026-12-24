"""The realm roles of an add-on over the API: `GET .../uninstall-roles` and
`.../rollback-roles`, and `POST .../uninstall` with a confirmation (core ADR 0049).

`--delete-roles` reaches papaia-ctl only for a confirmation of exactly the list that was shown,
from an account that may manage roles, and only where the core has the review step. The queue,
`run_addon_verb` and the review are replaced and Keycloak is `fake_keycloak`, so no Docker
daemon, core checkout or worker is needed. The same for upgrade and rollback is in
`test_api_addons_upgrade.py`.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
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
_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-addon-roles-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-addon-roles-workspace-")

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

from fake_keycloak import TOKEN, FakeKeycloak  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import addon_roles  # noqa: E402
from app.core.ctl import CtlError  # noqa: E402
from app.core.jobs import Job, JobCallback, JobContext  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_addon_roles, api_addons  # noqa: E402
from app.routers.users_deps import get_keycloak_transport  # noqa: E402

_CSRF = "test-csrf-token-value"
# A realm's token endpoint, which the address of its Admin API is derived from.
_REALM_TOKEN_URL = "https://kc.test/realms/papaia/protocol/openid-connect/token"
_CONFIG = Path(_CONFIG_DIR)
_WORKSPACE = Path(_WORKSPACE_DIR)
ADMIN = ("admin",)
IDENTITY_ADMIN = ("admin", "papaia-admin")


class _FakeQueue:
    """Keeps the callback instead of handing it to a worker."""

    def __init__(self) -> None:
        self.enqueued: list[dict[str, Any]] = []

    async def enqueue(
        self, *, action: str, target: str, user: str,
        params: dict[str, Any] | None = None, callback: JobCallback,
    ) -> Job:
        self.enqueued.append({"params": params, "callback": callback})
        return Job(
            id="job-1", action=action, target=target, user=user,
            created_at=datetime.now(tz=UTC), params=params or {},
        )


class _Review:
    """Plays the core's review step: what `roles` it lists, or `code` when it cannot."""

    def __init__(self) -> None:
        self.roles = ["docs-admin", "docs-user"]
        self.code = 10
        self.asked: list[str | None] = []

    def _write(self, plan_file: str) -> None:
        if self.code == 10:
            Path(plan_file).write_text(json.dumps({"roles": self.roles}), encoding="utf-8")

    async def __call__(self, *, plan_file: str, new_path: str | None = None, **_: Any) -> Any:
        self.asked.append(new_path)
        self._write(plan_file)
        return self.code, "", ""


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> _FakeQueue:
    fake = _FakeQueue()
    monkeypatch.setattr(app_main, "_job_queue", fake)
    return fake


@pytest.fixture
def keycloak() -> FakeKeycloak:
    fake = FakeKeycloak()
    for name in ("docs-admin", "docs-user"):
        fake.roles[name] = {"id": name, "name": name, "composite": False, "clientRole": False}
    fake.add_user("adam", roles=("docs-user",))
    fake.role_groups["docs-admin"] = ["/office"]
    return fake


@pytest.fixture
def review(monkeypatch: pytest.MonkeyPatch) -> _Review:
    fake = _Review()
    monkeypatch.setattr(addon_roles, "review_addon_roles", fake)
    return fake


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The flags of every papaia-ctl verb a job ran."""
    seen: list[list[str]] = []

    async def run_addon_verb(*, extra_flags: list[str] | None = None, **_: Any) -> Any:
        seen.append(list(extra_flags or []))

        async def lines() -> AsyncIterator[str]:
            yield "done"

        return lines()

    monkeypatch.setattr(api_addons, "run_addon_verb", run_addon_verb)
    return seen


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, queue: _FakeQueue, keycloak: FakeKeycloak
) -> Iterator[TestClient]:
    monkeypatch.setenv("PAPAIA_CONFIG_DIR", _CONFIG_DIR)
    monkeypatch.setenv("PAPAIA_WORKSPACE_DIR", _WORKSPACE_DIR)
    # Set here: other test modules set the variable to another value when they are imported.
    monkeypatch.setenv("OIDC_ISSUER_KC_TOKEN", _REALM_TOKEN_URL)
    get_settings.cache_clear()
    app = create_app()
    app.dependency_overrides[get_keycloak_transport] = keycloak.transport

    async def token(_: Any) -> str:
        return TOKEN

    monkeypatch.setattr(api_addon_roles, "user_access_token", token)
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _world() -> None:
    for root in (_CONFIG, _WORKSPACE):
        for child in root.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    _core("_addon_review_roles() {\n}\n")
    (_CONFIG / "deployment.yaml").write_text(
        yaml.safe_dump({"addons": [{"name": "docs", "path": "/versions/1", "active": True}]}),
        encoding="utf-8",
    )


def _core(script: str) -> None:
    path = _WORKSPACE / "papaia" / "tools" / "lib" / "sh" / "addon.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")


def _as(client: TestClient, roles: tuple[str, ...]) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": "u-1", "preferred_username": "tester", "roles": list(roles),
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


def _offer(client: TestClient, roles: tuple[str, ...] = IDENTITY_ADMIN) -> dict[str, Any]:
    response = _as(client, roles).get("/api/v1/addons/docs/uninstall-roles")
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


def _uninstall(
    client: TestClient, body: dict[str, Any] | None = None,
    roles: tuple[str, ...] = IDENTITY_ADMIN,
) -> Any:
    return _as(client, roles).post(
        "/api/v1/addons/docs/uninstall", json=body or {}, headers={"X-CSRF-Token": _CSRF}
    )


def _run(queue: _FakeQueue, tmp_path: Path) -> str:
    (entry,) = queue.enqueued
    ctx = JobContext(
        job=Job(
            id="job-1", action="uninstall", target="docs", user="tester",
            created_at=datetime.now(tz=UTC),
        ),
        log_path=tmp_path / "job.log",
    )
    asyncio.run(entry["callback"](ctx))
    return (tmp_path / "job.log").read_text(encoding="utf-8")


def _audit() -> list[dict[str, Any]]:
    path = _CONFIG / "manager" / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# ── What the dialog is told ──────────────────────────────────────────────────


def test_the_roles_are_listed_with_their_users_and_groups(
    client: TestClient, review: _Review
) -> None:
    offer = _offer(client)

    assert offer["state"] == "listed"
    assert offer["confirm"].startswith("sha256:")
    admin, user = offer["roles"]
    assert (admin["name"], admin["users"], admin["groups"]) == ("docs-admin", [], ["/office"])
    assert (user["name"], user["users"], user["groups"]) == ("docs-user", ["adam"], [])
    assert review.asked == [None]


def test_without_the_role_for_users_and_roles_no_holders_are_told(
    client: TestClient, review: _Review, keycloak: FakeKeycloak
) -> None:
    offer = _offer(client, ADMIN)

    assert offer == {
        "state": "forbidden",
        "names": ["docs-admin", "docs-user"],
        "required_role": "papaia-admin",
    }
    assert keycloak.calls == []


@pytest.mark.parametrize(("code", "state"), [(0, "none"), (11, "unlisted"), (2, "unlisted")])
def test_nothing_is_offered_without_a_list(
    client: TestClient, review: _Review, code: int, state: str
) -> None:
    review.code = code

    assert _offer(client) == {"state": state}


def test_holders_that_cannot_be_read_offer_nothing(
    client: TestClient, review: _Review, keycloak: FakeKeycloak
) -> None:
    keycloak.allowed = False

    assert _offer(client) == {"state": "unlisted"}


def test_an_older_core_is_not_asked(client: TestClient, review: _Review) -> None:
    _core("cmd_addon_uninstall() {\n}\n")

    assert _offer(client) == {"state": "none"}
    assert review.asked == []


def test_an_external_identity_provider_is_not_asked(
    client: TestClient, review: _Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTH_PROVIDER", "external_oidc")
    get_settings.cache_clear()

    assert _offer(client) == {"state": "none"}
    assert review.asked == []


def test_only_a_registered_add_on_is_asked_about(client: TestClient, review: _Review) -> None:
    response = _as(client, IDENTITY_ADMIN).get("/api/v1/addons/other/uninstall-roles")

    assert response.status_code == 404
    assert review.asked == []


def test_a_rollback_without_an_earlier_version_offers_nothing(
    client: TestClient, review: _Review
) -> None:
    _core("_addon_review_dropped_roles() {\n}\n")

    response = _as(client, IDENTITY_ADMIN).get("/api/v1/addons/docs/rollback-roles")

    assert response.json() == {"state": "none"}
    assert review.asked == []


def test_a_rollback_asks_about_the_version_it_goes_back_to(
    client: TestClient, review: _Review, tmp_path: Path
) -> None:
    _core("_addon_review_dropped_roles() {\n}\n")
    previous = tmp_path / "1"
    previous.mkdir()
    (_CONFIG / "deployment.yaml").write_text(
        yaml.safe_dump({"addons": [{
            "name": "docs", "path": "/versions/2", "active": True,
            "previous": {"path": str(previous), "version": "1.0.0"},
        }]}),
        encoding="utf-8",
    )

    response = _as(client, IDENTITY_ADMIN).get("/api/v1/addons/docs/rollback-roles")

    assert response.json()["state"] == "listed"
    assert review.asked == [str(previous)]


# ── Uninstall ────────────────────────────────────────────────────────────────


def test_an_uninstall_without_a_confirmation_keeps_the_roles(
    client: TestClient, queue: _FakeQueue, review: _Review, calls: list[list[str]],
    tmp_path: Path,
) -> None:
    assert _uninstall(client).status_code == 202
    _run(queue, tmp_path)

    assert calls == [[]]
    assert review.asked == []
    assert queue.enqueued[0]["params"] == {"clean_up": False}


def test_a_confirmed_uninstall_deletes_the_roles(
    client: TestClient, queue: _FakeQueue, review: _Review, calls: list[list[str]],
    tmp_path: Path,
) -> None:
    confirm = _offer(client)["confirm"]

    response = _uninstall(client, {"clean_up": True, "confirm_delete_roles": confirm})
    assert response.status_code == 202, response.text
    log = _run(queue, tmp_path)

    assert calls == [["--clean-up", "--delete-roles"]]
    assert "docs-admin, docs-user" in log
    (entry,) = _audit()
    assert entry["params"]["delete_roles"] == ["docs-admin", "docs-user"]


@pytest.mark.parametrize("change", ["users", "roles", "unlisted"])
def test_a_confirmation_of_another_list_is_refused(
    client: TestClient, queue: _FakeQueue, review: _Review, keycloak: FakeKeycloak, change: str
) -> None:
    confirm = _offer(client)["confirm"]
    if change == "users":
        keycloak.add_user("late", roles=("docs-user",))
    elif change == "roles":
        review.roles = ["docs-user"]
    else:
        review.code = 11

    response = _uninstall(client, {"confirm_delete_roles": confirm})

    assert response.status_code == 409
    assert "confirm again" in response.json()["detail"]
    assert queue.enqueued == []


def test_a_confirmation_counts_only_for_the_dialog_it_came_from(
    client: TestClient, queue: _FakeQueue, review: _Review, tmp_path: Path
) -> None:
    _core("_addon_review_roles() {\n}\n_addon_review_dropped_roles() {\n}\n")
    previous = tmp_path / "1"
    previous.mkdir()
    (_CONFIG / "deployment.yaml").write_text(
        yaml.safe_dump({"addons": [{
            "name": "docs", "path": "/versions/2", "active": True,
            "previous": {"path": str(previous), "version": "1.0.0"},
        }]}),
        encoding="utf-8",
    )
    rollback = _as(client, IDENTITY_ADMIN).get("/api/v1/addons/docs/rollback-roles").json()
    # The same roles with the same holders, confirmed for the rollback.
    assert rollback["roles"] == _offer(client)["roles"]

    response = _uninstall(client, {"confirm_delete_roles": rollback["confirm"]})

    assert response.status_code == 409
    assert queue.enqueued == []


def test_a_malformed_name_is_refused_before_the_core_is_asked(
    client: TestClient, queue: _FakeQueue, review: _Review
) -> None:
    response = _as(client, IDENTITY_ADMIN).post(
        "/api/v1/addons/Bad_Name/uninstall",
        json={"confirm_delete_roles": "sha256:" + "0" * 64},
        headers={"X-CSRF-Token": _CSRF},
    )

    assert response.status_code == 422
    assert review.asked == []
    assert queue.enqueued == []


def test_a_confirmation_needs_the_role_for_users_and_roles(
    client: TestClient, queue: _FakeQueue, review: _Review
) -> None:
    confirm = _offer(client)["confirm"]
    review.asked.clear()

    response = _uninstall(client, {"confirm_delete_roles": confirm}, ADMIN)

    assert response.status_code == 403
    assert queue.enqueued == []
    assert review.asked == []


def test_an_older_core_takes_no_confirmation(
    client: TestClient, queue: _FakeQueue, review: _Review
) -> None:
    confirm = _offer(client)["confirm"]
    _core("cmd_addon_uninstall() {\n}\n")

    response = _uninstall(client, {"confirm_delete_roles": confirm})

    assert response.status_code == 409
    assert queue.enqueued == []


@pytest.mark.parametrize("value", [True, "yes", "sha256:short"])
def test_a_confirmation_is_a_hash_and_nothing_else(
    client: TestClient, queue: _FakeQueue, value: object
) -> None:
    assert _uninstall(client, {"confirm_delete_roles": value}).status_code == 422
    assert queue.enqueued == []


@pytest.mark.parametrize("change", ["roles", "unlisted"])
def test_a_job_whose_roles_changed_uninstalls_nothing(
    client: TestClient, queue: _FakeQueue, review: _Review, calls: list[list[str]],
    tmp_path: Path, change: str,
) -> None:
    confirm = _offer(client)["confirm"]
    assert _uninstall(client, {"confirm_delete_roles": confirm}).status_code == 202
    if change == "roles":
        review.roles = ["docs-admin", "docs-user", "docs-new"]
    else:
        review.code = 11

    with pytest.raises(CtlError, match="Nothing was changed"):
        _run(queue, tmp_path)

    assert calls == []
    assert _audit() == []


def test_an_uninstall_refused_for_want_of_the_list_says_so(
    client: TestClient, queue: _FakeQueue, review: _Review, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    confirm = _offer(client)["confirm"]
    assert _uninstall(client, {"confirm_delete_roles": confirm}).status_code == 202

    async def run(**_: Any) -> AsyncIterator[str]:
        async def stream() -> AsyncIterator[str]:
            review.code = 11
            yield "refused"
            raise CtlError("papaia-ctl exited with code 2", 2)

        return stream()

    monkeypatch.setattr(api_addons, "run_addon_verb", run)

    with pytest.raises(CtlError, match="roles cannot be listed now"):
        _run(queue, tmp_path)
