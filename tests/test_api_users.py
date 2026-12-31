"""The Users page and API: who may call what, what Keycloak is asked, and what is recorded.

The rules themselves are pinned in `test_users_service.py`; this is the HTTP surface around
them: the role that gates it, the status codes, that nothing is written without the CSRF token,
that every change leaves an audit entry, and that a password is never anywhere but in the one
response that creates it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-users-api-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-users-api-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import chat_history  # noqa: E402
from app.core.audit import audit_path  # noqa: E402
from app.core.ctl import CtlError  # noqa: E402
from app.core.jobs import Job, JobCallback, JobContext, JobStatus  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_users  # noqa: E402
from app.routers.users_deps import get_keycloak_transport, get_user_token  # noqa: E402
from tests.fake_keycloak import TOKEN, FakeKeycloak  # noqa: E402

_CSRF = "test-csrf-token-value"
_CSRF_HEADER = {"X-CSRF-Token": _CSRF}
_ME = "11111111-1111-1111-1111-111111111111"
_TOKEN_URL = "https://kc.test/realms/papaia/protocol/openid-connect/token"
_BASE = "/api/v1/users"


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    (directory / ".env").write_text("PAPAIA_HOST=https://papaia.test\n", encoding="utf-8")
    return directory


@pytest.fixture
def keycloak() -> FakeKeycloak:
    fake = FakeKeycloak(smtp=True)
    fake.add_user("admin", user_id=_ME, roles=("papaia-admin",))
    return fake


def _make_client(config_dir: Path, keycloak: FakeKeycloak, **overrides: Any) -> TestClient:
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "papaia_config_dir": str(config_dir),
            "oidc_issuer_kc_token": _TOKEN_URL,
            "manager_identity_admin_role": "papaia-admin",
            **overrides,
        }
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_keycloak_transport] = lambda: keycloak.transport()
    app.dependency_overrides[get_user_token] = lambda: TOKEN
    return TestClient(app, follow_redirects=False)


@pytest.fixture
def client(config_dir: Path, keycloak: FakeKeycloak) -> Iterator[TestClient]:
    yield _make_client(config_dir, keycloak)
    get_settings.cache_clear()


def _as(client: TestClient, *roles: str, sub: str = _ME) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": sub,
            "preferred_username": "admin",
            "roles": list(roles),
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    return client


def _admin(client: TestClient) -> TestClient:
    return _as(client, "papaia-admin", "admin")


def _audit(config_dir: Path) -> list[dict[str, Any]]:
    path = audit_path(str(config_dir))
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# -- who may call it -----------------------------------------------------------------

_READS = [
    "/api/v1/users",
    "/api/v1/users/roles",
    f"/api/v1/users/{_ME}/roles",
    f"/api/v1/users/{_ME}/sessions",
    f"/api/v1/users/{_ME}/chat-history",
    f"/api/v1/users/{_ME}/chat-history/jobs/{_ME}",
    f"/api/v1/users/{_ME}/work-history",
    f"/api/v1/users/{_ME}/work-history/jobs/{_ME}",
]
_PAGES = ["/users", "/partials/users"]
_WRITES = [
    ("post", "/api/v1/users", {"username": "jane"}),
    ("put", f"/api/v1/users/{_ME}/enabled", {"enabled": False}),
    ("put", f"/api/v1/users/{_ME}/roles", {"roles": []}),
    ("post", f"/api/v1/users/{_ME}/password/temporary", None),
    ("post", f"/api/v1/users/{_ME}/password/email", None),
    ("delete", f"/api/v1/users/{_ME}/sessions", None),
    ("delete", f"/api/v1/users/{_ME}/sessions/{_ME}", None),
    ("post", f"/api/v1/users/{_ME}/chat-history/clear", {"confirmed": True}),
    ("post", f"/api/v1/users/{_ME}/work-history/clear", {"confirmed": True}),
]


@pytest.mark.parametrize("roles", [("admin",), ("user",), ("admin", "user")])
@pytest.mark.parametrize("path", [*_READS, *_PAGES])
def test_an_administrator_without_the_identity_role_is_denied(
    client: TestClient, roles: tuple[str, ...], path: str, keycloak: FakeKeycloak
) -> None:
    assert _as(client, *roles).get(path).status_code == 403
    assert keycloak.calls == [], "Keycloak must not be asked on behalf of a denied account"


@pytest.mark.parametrize("roles", [("admin",), ("user",)])
@pytest.mark.parametrize(("method", "path", "body"), _WRITES)
def test_the_writes_are_denied_without_the_identity_role(
    client: TestClient,
    roles: tuple[str, ...],
    method: str,
    path: str,
    body: Any,
    keycloak: FakeKeycloak,
) -> None:
    response = _as(client, *roles).request(method, path, json=body, headers=_CSRF_HEADER)
    assert response.status_code == 403
    assert keycloak.calls == []


@pytest.mark.parametrize("path", [*_READS, *_PAGES])
def test_anonymous_requests_are_turned_away(client: TestClient, path: str) -> None:
    client.cookies.clear()
    expected = 307 if not path.startswith("/api/") and not path.startswith("/partials/") else 401
    response = client.get(path, headers={"HX-Request": "true"} if "partials" in path else {})
    assert response.status_code == expected


@pytest.mark.parametrize(("method", "path", "body"), _WRITES)
def test_anonymous_writes_are_turned_away(
    client: TestClient, method: str, path: str, body: Any
) -> None:
    client.cookies.clear()
    assert client.request(method, path, json=body).status_code == 401


def test_a_session_that_cannot_produce_a_token_is_signed_out(
    config_dir: Path, keycloak: FakeKeycloak
) -> None:
    client = _make_client(config_dir, keycloak)
    client.app.dependency_overrides.pop(get_user_token)  # type: ignore[attr-defined]
    # The session has no refresh token to ask Keycloak with.
    response = _admin(client).get(_BASE)
    assert response.status_code == 401
    assert keycloak.calls == []


# -- where the accounts live ---------------------------------------------------------


def test_the_page_does_not_exist_where_accounts_are_not_in_the_bundled_keycloak(
    config_dir: Path, keycloak: FakeKeycloak
) -> None:
    client = _make_client(config_dir, keycloak, auth_provider="external_oidc")
    for path in ("/users", "/partials/users", _BASE):
        assert _admin(client).get(path).status_code == 404
    assert keycloak.calls == []
    # ... and the sidebar does not offer it.
    assert 'href="/users"' not in _admin(client).get("/audit").text


def test_an_address_that_is_not_a_keycloak_realm_is_reported(
    config_dir: Path, keycloak: FakeKeycloak
) -> None:
    client = _make_client(config_dir, keycloak, oidc_issuer_kc_token="https://kc.test/token")
    response = _admin(client).get(_BASE)
    assert response.status_code == 503
    assert "OIDC_ISSUER_KC_TOKEN" in response.json()["detail"]
    assert keycloak.calls == []


def test_the_identity_role_is_configurable(config_dir: Path, keycloak: FakeKeycloak) -> None:
    client = _make_client(config_dir, keycloak, manager_identity_admin_role="realm-boss")
    assert _as(client, "papaia-admin", "admin").get(_BASE).status_code == 403
    assert _as(client, "realm-boss").get(_BASE).status_code == 200


# -- reading -------------------------------------------------------------------------


def test_the_list_is_read_with_the_users_own_token(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    keycloak.add_user("jane", email="jane@example.com", roles=("user", "viewer"))
    response = _admin(client).get(_BASE)
    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "ok"
    assert body["total"] == 2
    assert body["smtp"] is True
    jane = next(u for u in body["users"] if u["username"] == "jane")
    assert jane["roles"] == ["user", "viewer"]
    assert next(u for u in body["users"] if u["username"] == "admin")["is_self"] is True


def test_a_page_of_the_list_can_be_asked_for(client: TestClient, keycloak: FakeKeycloak) -> None:
    for number in range(12):
        keycloak.add_user(f"user{number:02d}")
    response = _admin(client).get(_BASE, params={"first": 10, "limit": 5, "search": "user"})
    body = response.json()
    assert (body["total"], body["first"], body["limit"], len(body["users"])) == (12, 10, 5, 2)


@pytest.mark.parametrize("query", [{"limit": 0}, {"limit": 101}, {"first": -1}])
def test_a_page_out_of_range_is_refused(client: TestClient, query: dict[str, int]) -> None:
    assert _admin(client).get(_BASE, params=query).status_code == 422


def test_a_missing_keycloak_right_is_a_403_with_the_way_out(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    keycloak.allowed = False
    response = _admin(client).get(_BASE)
    assert response.status_code == 403
    assert "Associated roles" in response.json()["detail"]


def test_an_unreachable_keycloak_is_a_503(client: TestClient, keycloak: FakeKeycloak) -> None:
    keycloak.down = True
    assert _admin(client).get(_BASE).status_code == 503


def test_a_token_keycloak_refuses_is_a_401(client: TestClient, keycloak: FakeKeycloak) -> None:
    keycloak.token = "another-token"
    assert _admin(client).get(_BASE).status_code == 401


@pytest.mark.parametrize("bad_id", ["not-a-uuid!", "..%2F..", "x" * 80, "ab"])
def test_an_id_that_is_not_one_never_reaches_keycloak(
    client: TestClient, bad_id: str, keycloak: FakeKeycloak
) -> None:
    assert _admin(client).get(f"{_BASE}/{bad_id}/roles").status_code in (404, 422)
    assert keycloak.calls == []


# -- creating ------------------------------------------------------------------------


def test_creating_an_account_returns_its_password_once_and_records_it_nowhere(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    response = _admin(client).post(
        _BASE,
        json={"username": "Jane", "email": "jane@example.com", "first_name": "Jane"},
        headers=_CSRF_HEADER,
    )
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    password = body["temporary_password"]
    assert password and keycloak.passwords[body["id"]] == (password, True)
    assert body["username"] == "jane"

    (entry,) = _audit(config_dir)
    assert entry["action"] == "user.create"
    assert entry["target"] == "jane"
    assert entry["user"] == "admin"
    assert entry["params"] == {"first_login": "temporary", "has_email": True, "email_sent": False}
    audit_text = audit_path(str(config_dir)).read_text(encoding="utf-8")
    assert password not in audit_text
    assert password not in caplog.text


def test_the_roles_for_a_new_account_come_with_the_dashboard_role_marked(
    client: TestClient,
) -> None:
    body = _admin(client).get(f"{_BASE}/roles").json()
    names = [r["name"] for r in body["roles"]]
    assert "offline_access" not in names and "default-roles-papaia" not in names
    assert [r["name"] for r in body["roles"] if r["default"]] == ["user"]


def test_a_new_account_with_roles_is_audited_as_created_and_as_given_the_roles(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).post(
        _BASE, json={"username": "jane", "roles": ["user", "viewer"]}, headers=_CSRF_HEADER
    )
    assert response.status_code == 201
    assert response.json()["roles"] == ["user", "viewer"]
    created_id = response.json()["id"]
    assert keycloak.direct[created_id] >= {"user", "viewer"}
    create, assign = _audit(config_dir)
    assert (create["action"], assign["action"]) == ("user.create", "user.role.assign")
    assert (assign["target"], assign["params"]) == ("jane", {"roles": ["user", "viewer"]})


def test_a_password_keycloak_refuses_leaves_a_partial_entry_and_says_what_is_missing(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    keycloak.reject_passwords = True
    response = _admin(client).post(_BASE, json={"username": "jane"}, headers=_CSRF_HEADER)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "jane was created" in detail and "setting its password" in detail
    (entry,) = _audit(config_dir)
    assert (entry["action"], entry["target"], entry["result"]) == ("user.create", "jane", "partial")
    assert any(u["username"] == "jane" for u in keycloak.users.values())


def test_a_step_that_fails_on_keycloaks_side_is_a_502_with_a_partial_entry(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    keycloak.fail_on = {"POST /role-mappings/realm"}
    response = _admin(client).post(
        _BASE, json={"username": "jane", "roles": ["user"]}, headers=_CSRF_HEADER
    )
    assert response.status_code == 502
    assert "giving it its roles" in response.json()["detail"]
    assert [e["result"] for e in _audit(config_dir)] == ["partial"]


def test_a_mistyped_role_refuses_the_whole_creation(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).post(
        _BASE, json={"username": "jane", "roles": ["ghost"]}, headers=_CSRF_HEADER
    )
    assert response.status_code == 422
    assert keycloak.wrote() == []
    assert _audit(config_dir) == []


def test_creating_with_a_mailed_link_sends_it(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).post(
        _BASE,
        json={"username": "jane", "email": "jane@example.com", "credential": "email"},
        headers=_CSRF_HEADER,
    )
    body = response.json()
    assert (response.status_code, body["email_sent"], body["temporary_password"]) == (
        201,
        True,
        None,
    )
    assert keycloak.mails == [body["id"]]
    assert _audit(config_dir)[0]["params"]["email_sent"] is True


def test_a_write_without_the_csrf_token_changes_nothing(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).post(_BASE, json={"username": "jane"})
    assert response.status_code == 403
    assert keycloak.wrote() == []
    assert _audit(config_dir) == []


@pytest.mark.parametrize(
    "body",
    [
        {"username": "x"},
        {"username": "jane doe"},
        {"username": "jane", "email": "nope"},
        {"username": "jane", "credential": "email"},
        {"username": "jane", "credential": "carrier-pigeon"},
    ],
)
def test_a_request_that_is_not_acceptable_is_refused_before_keycloak(
    client: TestClient, body: dict[str, Any], keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).post(_BASE, json=body, headers=_CSRF_HEADER)
    assert response.status_code == 422
    assert keycloak.wrote() == []
    assert _audit(config_dir) == []


def test_a_username_that_is_taken_is_a_409_and_leaves_no_entry(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    keycloak.add_user("jane")
    response = _admin(client).post(_BASE, json={"username": "jane"}, headers=_CSRF_HEADER)
    assert response.status_code == 409
    assert _audit(config_dir) == []


def test_a_mail_link_is_refused_where_the_realm_cannot_send(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    keycloak.smtp = False
    response = _admin(client).post(
        _BASE,
        json={"username": "jane", "email": "jane@example.com", "credential": "email"},
        headers=_CSRF_HEADER,
    )
    assert response.status_code == 422
    assert keycloak.wrote() == []


# -- enabling and disabling ----------------------------------------------------------


def test_disabling_is_audited_with_whether_the_sessions_ended(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane")
    response = _admin(client).put(
        f"{_BASE}/{user_id}/enabled", json={"enabled": False}, headers=_CSRF_HEADER
    )
    assert response.status_code == 200
    assert response.json() == {"username": "jane", "enabled": False, "sessions_ended": True}
    (entry,) = _audit(config_dir)
    assert (entry["action"], entry["target"], entry["params"]) == (
        "user.disable",
        "jane",
        {"sessions_ended": True},
    )


def test_enabling_is_audited(client: TestClient, keycloak: FakeKeycloak, config_dir: Path) -> None:
    user_id = keycloak.add_user("jane", enabled=False)
    _admin(client).put(f"{_BASE}/{user_id}/enabled", json={"enabled": True}, headers=_CSRF_HEADER)
    (entry,) = _audit(config_dir)
    assert (entry["action"], entry["target"]) == ("user.enable", "jane")


def test_nobody_locks_themselves_out(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).put(
        f"{_BASE}/{_ME}/enabled", json={"enabled": False}, headers=_CSRF_HEADER
    )
    assert response.status_code == 422
    assert keycloak.wrote() == []
    assert _audit(config_dir) == []


# -- roles ---------------------------------------------------------------------------


def test_the_roles_to_choose_from_are_listed(client: TestClient, keycloak: FakeKeycloak) -> None:
    user_id = keycloak.add_user("jane", roles=("viewer",))
    body = _admin(client).get(f"{_BASE}/{user_id}/roles").json()
    assert body["username"] == "jane"
    names = [r["name"] for r in body["roles"]]
    assert "offline_access" not in names and "default-roles-papaia" not in names
    assert next(r for r in body["roles"] if r["name"] == "viewer")["direct"] is True


def test_roles_are_assigned_and_revoked_with_one_entry_each(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane", roles=("user", "viewer"))
    response = _admin(client).put(
        f"{_BASE}/{user_id}/roles", json={"roles": ["user", "manager-admin"]}, headers=_CSRF_HEADER
    )
    assert response.json() == {
        "username": "jane",
        "added": ["manager-admin"],
        "removed": ["viewer"],
    }
    assign, revoke = _audit(config_dir)
    assert (assign["action"], assign["params"]) == (
        "user.role.assign",
        {"roles": ["manager-admin"]},
    )
    assert (revoke["action"], revoke["params"]) == ("user.role.revoke", {"roles": ["viewer"]})


def test_the_highest_role_can_be_assigned_here(client: TestClient, keycloak: FakeKeycloak) -> None:
    user_id = keycloak.add_user("jane", roles=("user",))
    response = _admin(client).put(
        f"{_BASE}/{user_id}/roles", json={"roles": ["user", "papaia-admin"]}, headers=_CSRF_HEADER
    )
    assert response.status_code == 200
    assert "papaia-admin" in keycloak.direct[user_id]


def test_a_choice_that_changes_nothing_leaves_no_entry(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane", roles=("user",))
    _admin(client).put(f"{_BASE}/{user_id}/roles", json={"roles": ["user"]}, headers=_CSRF_HEADER)
    assert _audit(config_dir) == []


def test_an_unknown_role_is_a_422(client: TestClient, keycloak: FakeKeycloak) -> None:
    user_id = keycloak.add_user("jane")
    response = _admin(client).put(
        f"{_BASE}/{user_id}/roles", json={"roles": ["ghost"]}, headers=_CSRF_HEADER
    )
    assert response.status_code == 422
    assert "ghost" in response.json()["detail"]


def test_nobody_takes_their_own_identity_role_away_here(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    response = _admin(client).put(f"{_BASE}/{_ME}/roles", json={"roles": []}, headers=_CSRF_HEADER)
    assert response.status_code == 422
    assert keycloak.direct[_ME] == {"papaia-admin"}
    assert _audit(config_dir) == []


# -- passwords -----------------------------------------------------------------------


def test_a_temporary_password_is_returned_once_and_not_recorded(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    user_id = keycloak.add_user("jane")
    response = _admin(client).post(f"{_BASE}/{user_id}/password/temporary", headers=_CSRF_HEADER)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    password = response.json()["temporary_password"]
    assert keycloak.passwords[user_id] == (password, True)
    (entry,) = _audit(config_dir)
    assert (entry["action"], entry["target"]) == ("user.password.temporary", "jane")
    assert password not in audit_path(str(config_dir)).read_text(encoding="utf-8")
    assert password not in caplog.text


def test_a_reset_link_is_mailed_and_audited(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane", email="jane@example.com")
    response = _admin(client).post(f"{_BASE}/{user_id}/password/email", headers=_CSRF_HEADER)
    assert response.json() == {"username": "jane", "email_sent": True}
    assert keycloak.mails == [user_id]
    assert _audit(config_dir)[0]["action"] == "user.password.reset-email"


def test_a_reset_link_needs_an_address(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane")
    response = _admin(client).post(f"{_BASE}/{user_id}/password/email", headers=_CSRF_HEADER)
    assert response.status_code == 422
    assert _audit(config_dir) == []


# -- sessions ------------------------------------------------------------------------


def test_the_sessions_of_an_account_are_listed(client: TestClient, keycloak: FakeKeycloak) -> None:
    user_id = keycloak.add_user("jane")
    keycloak.add_session(user_id, ip="10.0.0.9", clients=("librechat",))
    body = _admin(client).get(f"{_BASE}/{user_id}/sessions").json()
    assert body["username"] == "jane"
    assert body["is_self"] is False
    assert body["sessions"][0]["ip_address"] == "10.0.0.9"
    assert body["sessions"][0]["clients"] == ["librechat"]
    assert _admin(client).get(f"{_BASE}/{_ME}/sessions").json()["is_self"] is True


def test_one_session_ends_and_is_audited(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane")
    session = keycloak.add_session(user_id)
    response = _admin(client).delete(f"{_BASE}/{user_id}/sessions/{session}", headers=_CSRF_HEADER)
    assert response.status_code == 204
    assert keycloak.sessions[user_id] == []
    (entry,) = _audit(config_dir)
    assert (entry["action"], entry["target"]) == ("user.session.revoke", "jane")


def test_a_session_id_in_keycloaks_own_format_is_accepted(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    user_id = keycloak.add_user("jane")
    session = keycloak.add_session(user_id)
    assert len(session) == 24, "not a UUID, like the ones a real Keycloak hands out"
    response = _admin(client).delete(f"{_BASE}/{user_id}/sessions/{session}", headers=_CSRF_HEADER)
    assert response.status_code == 204


@pytest.mark.parametrize("bad", ["short", "has space!!", "a/b/c/d/e/f/g/h", "x" * 200])
def test_a_session_id_that_is_not_one_never_reaches_keycloak(
    client: TestClient, keycloak: FakeKeycloak, bad: str
) -> None:
    user_id = keycloak.add_user("jane")
    calls = len(keycloak.calls)
    response = _admin(client).delete(f"{_BASE}/{user_id}/sessions/{bad}", headers=_CSRF_HEADER)
    assert response.status_code in (404, 422)
    assert len(keycloak.calls) == calls


def test_a_session_that_is_not_the_accounts_is_a_404(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    jane = keycloak.add_user("jane")
    foreign = keycloak.add_session(keycloak.add_user("other"))
    response = _admin(client).delete(f"{_BASE}/{jane}/sessions/{foreign}", headers=_CSRF_HEADER)
    assert response.status_code == 404
    assert _audit(config_dir) == []


def test_all_sessions_end_and_are_counted_in_the_entry(
    client: TestClient, keycloak: FakeKeycloak, config_dir: Path
) -> None:
    user_id = keycloak.add_user("jane")
    keycloak.add_session(user_id)
    keycloak.add_session(user_id)
    response = _admin(client).delete(f"{_BASE}/{user_id}/sessions", headers=_CSRF_HEADER)
    assert response.json() == {"username": "jane", "ended": 2}
    (entry,) = _audit(config_dir)
    assert (entry["action"], entry["params"]) == ("user.session.revoke-all", {"sessions": 2})


def test_nobody_ends_all_of_their_own_sessions_here(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    response = _admin(client).delete(f"{_BASE}/{_ME}/sessions", headers=_CSRF_HEADER)
    assert response.status_code == 422


# -- the audit trail covers every change ---------------------------------------------

_AUDITED = {
    ("POST", "/api/v1/users"): "user.create",
    ("PUT", "/api/v1/users/{user_id}/enabled"): "user.enable|user.disable",
    ("PUT", "/api/v1/users/{user_id}/roles"): "user.role.assign|user.role.revoke",
    ("POST", "/api/v1/users/{user_id}/password/temporary"): "user.password.temporary",
    ("POST", "/api/v1/users/{user_id}/password/email"): "user.password.reset-email",
    ("DELETE", "/api/v1/users/{user_id}/sessions/{session_id}"): "user.session.revoke",
    ("DELETE", "/api/v1/users/{user_id}/sessions"): "user.session.revoke-all",
    ("POST", "/api/v1/users/{user_id}/chat-history/clear"): "user.chat-history.clear",
    ("POST", "/api/v1/users/{user_id}/work-history/clear"): "user.work-history.clear",
}


def test_every_route_that_changes_something_is_one_this_module_audits(client: TestClient) -> None:
    """A new mutating route has to be added to `_AUDITED` -- and so to a test above."""
    # The routes of an included router are not listed on the app in this FastAPI; its schema
    # is the complete list.
    paths: dict[str, dict[str, Any]] = client.app.openapi()["paths"]  # type: ignore[attr-defined]
    changing = {
        (method.upper(), path)
        for path, operations in paths.items()
        if path.startswith(_BASE)
        for method in operations
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
    }
    assert changing == set(_AUDITED)


# -- the pages -----------------------------------------------------------------------


def test_the_page_has_its_list_and_its_dialogs(client: TestClient) -> None:
    response = _admin(client).get("/users")
    assert response.status_code == 200
    text = response.text
    assert 'id="user-list"' in text
    assert "New user" in text
    for dialog in (
        "new-user-modal",
        "user-secret-modal",
        "user-roles-modal",
        "user-sessions-modal",
        "user-password-modal",
        "user-toggle-modal",
    ):
        assert f'id="{dialog}"' in text


def test_the_sidebar_offers_the_page_to_the_identity_role_only(client: TestClient) -> None:
    assert 'href="/users"' in _admin(client).get("/audit").text
    assert 'href="/users"' not in _as(client, "admin").get("/audit").text


def test_the_list_partial_shows_the_accounts_and_no_dialogs(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    keycloak.add_user(
        "jane",
        email="jane@example.com",
        first="Jane",
        last="Doe",
        roles=("viewer",),
        actions=("UPDATE_PASSWORD",),
    )
    keycloak.add_user("gone", enabled=False)
    response = _admin(client).get("/partials/users")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    text = response.text
    assert "jane" in text and "Jane Doe" in text and "jane@example.com" in text
    assert "Must change password" in text
    assert "Disabled" in text
    assert "viewer" in text
    assert 'data-smtp="true"' in text
    assert "You" in text, "the signed-in account is marked"
    assert "<dialog" not in text, "the dialogs live on the page and survive a reload of the list"
    assert "Enable account" in text and "Disable account" in text


def test_the_signed_in_account_cannot_be_disabled_from_its_own_row(client: TestClient) -> None:
    text = _admin(client).get("/partials/users").text
    assert "Disable account" not in text


def test_the_partial_says_when_nothing_matches(client: TestClient) -> None:
    text = _admin(client).get("/partials/users", params={"search": "nobody-by-that-name"}).text
    assert "No user matches" in text


def test_the_partial_explains_a_missing_right(client: TestClient, keycloak: FakeKeycloak) -> None:
    keycloak.allowed = False
    response = _admin(client).get("/partials/users")
    assert response.status_code == 200
    assert "cannot manage users yet" in response.text
    assert "Associated roles" in response.text


def test_the_partial_explains_an_unreachable_keycloak(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    keycloak.down = True
    response = _admin(client).get("/partials/users")
    assert response.status_code == 200
    assert "Keycloak does not answer" in response.text


def test_the_partial_pages_with_prev_and_next(client: TestClient, keycloak: FakeKeycloak) -> None:
    for number in range(30):
        keycloak.add_user(f"user{number:02d}")
    text = _admin(client).get("/partials/users").text
    assert "1–25 of 31" in text
    assert '"first": 25' in text


# -- clearing an account's chat history ----------------------------------------------

_JANE = "22222222-2222-2222-2222-222222222222"
_DRY_RUN = """\
Would remove from jane@example.com's history:
  conversations      4 (including 2 sub-threads)
  messages           10
  files              3
  shared links       1
  tool call records  0
Nothing was changed (dry run).
"""
_REMOVED = _DRY_RUN.replace("Would remove", "Removed").replace(
    "Nothing was changed (dry run).\n", ""
)


class _FakeQueue:
    """The job queue's surface the chat history routes use; `run` is the worker's part."""

    def __init__(self, jobs_dir: Path) -> None:
        self.jobs_dir = jobs_dir
        self.jobs: dict[str, Job] = {}
        self.callbacks: dict[str, JobCallback] = {}

    async def enqueue(
        self,
        *,
        action: str,
        target: str,
        user: str,
        params: dict[str, Any] | None = None,
        callback: JobCallback,
    ) -> Job:
        job = Job(
            id=str(uuid.uuid4()),
            action=action,
            target=target,
            user=user,
            created_at=datetime.now(tz=UTC),
            params=params or {},
        )
        self.jobs[job.id] = job
        self.callbacks[job.id] = callback
        return job

    def get_job(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def read_log(self, job_id: str, offset: int = 0) -> str:
        path = self.jobs_dir / f"{job_id}.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def run(self, job_id: str) -> None:
        job = self.jobs[job_id]
        ctx = JobContext(job=job, log_path=self.jobs_dir / f"{job_id}.log")
        try:
            asyncio.run(self.callbacks.pop(job_id)(ctx))
            job.status = JobStatus.SUCCEEDED
        except Exception as exc:
            ctx.log(f"--- ERROR: {exc} ---")
            job.status = JobStatus.FAILED


@pytest.fixture
def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _FakeQueue:
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    fake = _FakeQueue(jobs)
    monkeypatch.setattr(app_main, "_job_queue", fake)
    return fake


def _core_with_clear_history(workspace: Path) -> Path:
    lib = workspace / "papaia" / "tools" / "lib"
    (lib / "sh").mkdir(parents=True)
    (lib / "sh" / "librechat.sh").write_text("cmd_librechat_clear_history() {\n}\n", "utf-8")
    (lib / "cli.py").write_text('sub.add_parser("librechat-clear-history")\n', "utf-8")
    return workspace


@pytest.fixture
def chats(
    tmp_path: Path, config_dir: Path, keycloak: FakeKeycloak, queue: _FakeQueue
) -> Iterator[TestClient]:
    keycloak.add_user("jane", user_id=_JANE, email="jane@example.com")
    workspace = _core_with_clear_history(tmp_path / "workspace")
    yield _admin(_make_client(config_dir, keycloak, papaia_workspace_dir=str(workspace)))
    get_settings.cache_clear()


def _dry_run(
    monkeypatch: pytest.MonkeyPatch, result: tuple[int, str, str] = (0, _DRY_RUN, "")
) -> list[str]:
    asked: list[str] = []

    async def count(*, email: str, **_: Any) -> tuple[int, str, str]:
        asked.append(email)
        return result

    monkeypatch.setattr(chat_history, "count_chat_history", count)
    return asked


def _deletion(
    monkeypatch: pytest.MonkeyPatch, lines: list[str], *, exit_code: int = 0
) -> list[str]:
    asked: list[str] = []

    async def clear(*, email: str, **_: Any) -> AsyncIterator[str]:
        asked.append(email)

        async def output() -> AsyncIterator[str]:
            for line in lines:
                yield line
            if exit_code:
                raise CtlError(f"papaia-ctl exited with code {exit_code}", exit_code)

        return output()

    monkeypatch.setattr(api_users, "clear_chat_history", clear)
    return asked


def _clear(client: TestClient, body: Any = None) -> Any:
    return client.post(
        f"{_BASE}/{_JANE}/chat-history/clear",
        json={"confirmed": True} if body is None else body,
        headers=_CSRF_HEADER,
    )


def _outcome(client: TestClient, job_id: str) -> dict[str, Any]:
    response = client.get(f"{_BASE}/{_JANE}/chat-history/jobs/{job_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_the_dry_run_counts_what_would_go_for_the_accounts_address(
    chats: TestClient, monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    asked = _dry_run(monkeypatch)
    response = chats.get(f"{_BASE}/{_JANE}/chat-history")
    assert response.status_code == 200, response.text
    body = response.json()
    assert asked == ["jane@example.com"], "the address is Keycloak's, never the browser's"
    assert body["username"] == "jane"
    assert body["counts"]["conversations"] == 4
    assert body["counts"]["sub_threads"] == 2
    assert body["counts"]["empty"] is False
    assert _audit(config_dir) == [], "a dry run changes nothing and is not a change"


def test_an_account_without_an_address_is_told_so(
    chats: TestClient, keycloak: FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _dry_run(monkeypatch)
    nobody = keycloak.add_user("kiosk")
    response = chats.get(f"{_BASE}/{nobody}/chat-history")
    assert response.status_code == 422
    assert "no email address" in response.json()["detail"]
    assert asked == []


def test_a_user_librechat_does_not_know_is_the_cores_reason(
    chats: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "LibreChat has no user with the e-mail address 'jane@example.com'."
    _dry_run(monkeypatch, (1, "", f"ERROR: {reason}\n"))
    response = chats.get(f"{_BASE}/{_JANE}/chat-history")
    assert response.status_code == 422
    assert response.json()["detail"] == reason


def test_an_older_core_gets_a_refusal_and_nothing_runs(
    client: TestClient, keycloak: FakeKeycloak, queue: _FakeQueue, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The default workspace of `client` has no core with the command.
    keycloak.add_user("jane", user_id=_JANE, email="jane@example.com")
    asked = _dry_run(monkeypatch)
    _admin(client)
    preview = client.get(f"{_BASE}/{_JANE}/chat-history")
    clear = _clear(client)
    for response in (preview, clear):
        assert response.status_code == 409
        assert "1.9.0" in response.json()["detail"]
    assert asked == []
    assert queue.jobs == {}


def test_the_row_menu_offers_clearing_chats_only_with_a_core_that_can(
    client: TestClient, chats: TestClient
) -> None:
    text = chats.get("/partials/users").text
    assert "Clear chats…" in text
    assert "user-chats" in text
    assert "1.9.0" not in text

    # The core of `chats` has no `work clear-history`: the dialog is told to leave it out.
    assert '"chat": true' in text and '"work": false' in text

    older = _admin(client).get("/partials/users").text
    assert "Clear chats…" in older
    assert "user-chats" not in older, "an older core gets the entry disabled"
    assert 'class="disabled"' in older and "1.9.0" in older


def test_the_page_has_the_clear_chats_dialog(chats: TestClient) -> None:
    text = chats.get("/users").text
    assert 'id="user-chats-modal"' in text
    dialog = text[text.index('id="user-chats-modal"'):]
    dialog = dialog[: dialog.index("</dialog>")]
    assert 'x-data="clearChats()"' in dialog
    assert '@click="submit()"' in dialog
    # The page carries no script of its own; the dialog's component sends the confirmation,
    # and only from its button (submit).
    module = Path(__file__).resolve().parents[1] / "src/app/static/js/pages/users-dialogs.js"
    source = module.read_text(encoding="utf-8")
    submit = source[source.index("      async submit() {", source.index("function clearChats()")):]
    submit = submit[: submit.index("      async poll(")]
    assert 'part.path + "/clear"), { confirmed: true }' in submit
    assert source.count("confirmed: true") == 1
    # One block per history, each with its counts and its own outcome.
    for part in ("work", "chat"):
        assert f'x-show="{part}.offered"' in dialog
        assert f'x-model="{part}.chosen"' in dialog
        assert f'x-text="{part}.error"' in dialog


@pytest.mark.parametrize("body", [{}, {"confirmed": False}, None])
def test_the_deletion_is_refused_without_a_confirmation(
    chats: TestClient,
    queue: _FakeQueue,
    config_dir: Path,
    keycloak: FakeKeycloak,
    body: Any,
) -> None:
    keycloak.calls.clear()
    response = chats.post(f"{_BASE}/{_JANE}/chat-history/clear", json=body, headers=_CSRF_HEADER)
    assert response.status_code == 422
    assert "confirmed" in response.json()["detail"]
    assert queue.jobs == {}
    assert keycloak.calls == []
    assert _audit(config_dir) == []


def test_the_deletion_needs_the_csrf_token(
    chats: TestClient, queue: _FakeQueue, config_dir: Path
) -> None:
    response = chats.post(f"{_BASE}/{_JANE}/chat-history/clear", json={"confirmed": True})
    assert response.status_code == 403
    assert queue.jobs == {}


def test_a_confirmed_deletion_runs_as_a_job_and_is_audited_with_the_counts(
    chats: TestClient, queue: _FakeQueue, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _deletion(monkeypatch, _REMOVED.splitlines())
    response = _clear(chats)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    job = queue.jobs[job_id]
    assert job.action == "user.chat-history.clear"
    assert job.target == "jane"
    assert _audit(config_dir) == [], "nothing is recorded before the job has run"

    assert _outcome(chats, job_id)["status"] == "queued"
    queue.run(job_id)

    assert asked == ["jane@example.com"]
    (entry,) = _audit(config_dir)
    assert entry["action"] == "user.chat-history.clear"
    assert entry["target"] == "jane"
    assert entry["result"] == "ok"
    assert entry["job_id"] == job_id
    assert entry["params"]["conversations"] == 4
    assert entry["params"]["messages"] == 10
    outcome = _outcome(chats, job_id)
    assert outcome["status"] == "succeeded"
    assert outcome["error"] is None
    assert outcome["counts"]["files"] == 3


def test_files_that_stayed_make_a_partial_entry_and_a_failed_job(
    chats: TestClient, queue: _FakeQueue, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [
        *_REMOVED.splitlines(),
        "  1 file(s) could not be removed from storage and were kept: a.png",
    ]
    _deletion(monkeypatch, lines, exit_code=1)
    job_id = _clear(chats).json()["job_id"]
    queue.run(job_id)

    (entry,) = _audit(config_dir)
    assert entry["result"] == "partial"
    assert entry["params"]["files_failed"] == 1
    outcome = _outcome(chats, job_id)
    assert outcome["status"] == "failed"
    assert outcome["counts"]["files_failed"] == 1
    assert outcome["error"]


def test_a_failed_deletion_shows_the_cores_reason(
    chats: TestClient, queue: _FakeQueue, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "LibreChat is not running. Clearing a history needs the running stack."
    _deletion(monkeypatch, [f"ERROR: {reason}"], exit_code=1)
    job_id = _clear(chats).json()["job_id"]
    queue.run(job_id)

    # The queue's worker records a failed job itself; the callback adds nothing.
    assert _audit(config_dir) == []
    outcome = _outcome(chats, job_id)
    assert outcome["status"] == "failed"
    assert outcome["counts"] is None
    assert outcome["error"] == reason


def test_the_outcome_is_only_found_for_its_own_account(
    chats: TestClient, queue: _FakeQueue, keycloak: FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    _deletion(monkeypatch, _REMOVED.splitlines())
    job_id = _clear(chats).json()["job_id"]
    other = keycloak.add_user("joe", email="joe@example.com")
    assert chats.get(f"{_BASE}/{other}/chat-history/jobs/{job_id}").status_code == 404
    assert chats.get(f"{_BASE}/{_JANE}/chat-history/jobs/{uuid.uuid4()}").status_code == 404


# -- workplace history ---------------------------------------------------------------

_WORK_DRY_RUN = """Would remove from jane@example.com's history:
  conversations      3
  messages           12
  files              1
  tool call records  2
  1 conversation(s) in use (for example an answer being written) would be kept; run the command \
again for them.
Nothing was changed (dry run).
"""
_WORK_REMOVED = """Removed from jane@example.com's history:
  conversations      3
  messages           12
  files              1
  tool call records  2
"""


def _core_with_clear_work_history(workspace: Path) -> Path:
    lib = workspace / "papaia" / "tools" / "lib"
    (lib / "sh").mkdir(parents=True, exist_ok=True)
    (lib / "sh" / "work.sh").write_text("cmd_work_clear_history() {\n}\n", "utf-8")
    cli = lib / "cli.py"
    text = cli.read_text("utf-8") if cli.exists() else ""
    cli.write_text(text + 'sub.add_parser("work-clear-history")\n', "utf-8")
    return workspace


def _workplace_on(config_dir: Path) -> None:
    with (config_dir / ".env").open("a", encoding="utf-8") as env:
        env.write("COMPOSE_PROFILES=manager,work,librechat\n")


@pytest.fixture
def workplace(
    tmp_path: Path, config_dir: Path, keycloak: FakeKeycloak, queue: _FakeQueue
) -> Iterator[TestClient]:
    """A core with both commands, on an installation with the workplace and the chat."""
    keycloak.add_user("jane", user_id=_JANE, email="jane@example.com")
    workspace = _core_with_clear_work_history(_core_with_clear_history(tmp_path / "workspace"))
    _workplace_on(config_dir)
    yield _admin(_make_client(config_dir, keycloak, papaia_workspace_dir=str(workspace)))
    get_settings.cache_clear()


def _work_dry_run(
    monkeypatch: pytest.MonkeyPatch, result: tuple[int, str, str] = (0, _WORK_DRY_RUN, "")
) -> list[str]:
    asked: list[str] = []

    async def count(*, email: str, **_: Any) -> tuple[int, str, str]:
        asked.append(email)
        return result

    monkeypatch.setattr(chat_history, "count_work_history", count)
    return asked


def _work_deletion(
    monkeypatch: pytest.MonkeyPatch, lines: list[str], *, exit_code: int = 0
) -> list[str]:
    asked: list[str] = []

    async def clear(*, email: str, **_: Any) -> AsyncIterator[str]:
        asked.append(email)

        async def output() -> AsyncIterator[str]:
            for line in lines:
                yield line
            if exit_code:
                raise CtlError(f"papaia-ctl exited with code {exit_code}", exit_code)

        return output()

    monkeypatch.setattr(api_users, "clear_work_history", clear)
    return asked


def _clear_work(client: TestClient) -> Any:
    return client.post(
        f"{_BASE}/{_JANE}/work-history/clear", json={"confirmed": True}, headers=_CSRF_HEADER
    )


def test_the_workplace_dry_run_counts_and_names_what_is_kept(
    workplace: TestClient, monkeypatch: pytest.MonkeyPatch, config_dir: Path
) -> None:
    asked = _work_dry_run(monkeypatch)
    response = workplace.get(f"{_BASE}/{_JANE}/work-history")
    assert response.status_code == 200, response.text
    counts = response.json()["counts"]
    assert asked == ["jane@example.com"]
    assert (counts["conversations"], counts["messages"], counts["skipped"]) == (3, 12, 1)
    assert counts["empty"] is False
    assert _audit(config_dir) == []


def test_an_account_without_an_address_is_told_so_for_the_workplace(
    workplace: TestClient, keycloak: FakeKeycloak, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _work_dry_run(monkeypatch)
    nobody = keycloak.add_user("kiosk")
    response = workplace.get(f"{_BASE}/{nobody}/work-history")
    assert response.status_code == 422
    assert "workplace" in response.json()["detail"]
    assert "LibreChat" not in response.json()["detail"]
    assert asked == []


def test_the_cores_reason_for_the_workplace_is_shown(
    workplace: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "The workplace is not running. Clearing a history goes through the workplace itself."
    _work_dry_run(monkeypatch, (1, "", f"ERROR: {reason}\n"))
    response = workplace.get(f"{_BASE}/{_JANE}/work-history")
    assert response.status_code == 422
    assert response.json()["detail"] == reason


def test_a_confirmed_workplace_deletion_is_a_job_of_its_own_and_is_audited(
    workplace: TestClient, queue: _FakeQueue, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _work_deletion(monkeypatch, _WORK_REMOVED.splitlines())
    response = _clear_work(workplace)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    assert queue.jobs[job_id].action == "user.work-history.clear"
    queue.run(job_id)

    assert asked == ["jane@example.com"]
    (entry,) = _audit(config_dir)
    assert entry["action"] == "user.work-history.clear"
    assert entry["result"] == "ok"
    assert entry["params"]["conversations"] == 3
    assert "skipped" not in entry["params"]
    outcome = workplace.get(f"{_BASE}/{_JANE}/work-history/jobs/{job_id}").json()
    assert outcome["status"] == "succeeded"
    assert outcome["counts"]["messages"] == 12
    # Each history has its own jobs: the other one's route does not find this one.
    assert workplace.get(f"{_BASE}/{_JANE}/chat-history/jobs/{job_id}").status_code == 404


def test_a_failed_workplace_deletion_leaves_the_chat_one_as_it_was(
    workplace: TestClient, queue: _FakeQueue, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = "Nothing was deleted: the erasure journal cannot be written."
    _work_deletion(monkeypatch, [f"ERROR: {reason}"], exit_code=1)
    _deletion(monkeypatch, _REMOVED.splitlines())
    work_job = _clear_work(workplace).json()["job_id"]
    chat_job = _clear(workplace).json()["job_id"]
    queue.run(work_job)
    queue.run(chat_job)

    failed = workplace.get(f"{_BASE}/{_JANE}/work-history/jobs/{work_job}").json()
    assert (failed["status"], failed["error"], failed["counts"]) == ("failed", reason, None)
    assert _outcome(workplace, chat_job)["status"] == "succeeded"
    assert [e["action"] for e in _audit(config_dir)] == ["user.chat-history.clear"]


def test_a_core_without_the_workplace_command_gets_a_refusal_and_nothing_runs(
    chats: TestClient, queue: _FakeQueue, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _workplace_on(config_dir)
    asked = _work_dry_run(monkeypatch)
    for response in (chats.get(f"{_BASE}/{_JANE}/work-history"), _clear_work(chats)):
        assert response.status_code == 409
        assert "1.16.0" in response.json()["detail"]
    assert asked == []
    assert queue.jobs == {}


def test_an_installation_without_the_workplace_profile_is_not_offered_it(
    workplace: TestClient, config_dir: Path, queue: _FakeQueue
) -> None:
    (config_dir / ".env").write_text("COMPOSE_PROFILES=manager,librechat\n", encoding="utf-8")
    response = workplace.get(f"{_BASE}/{_JANE}/work-history")
    assert response.status_code == 409
    assert "switched off" in response.json()["detail"]
    text = workplace.get("/partials/users").text
    assert '"work": false' in text
    assert queue.jobs == {}


@pytest.mark.parametrize(
    ("profiles", "chat"), [("manager,work,librechat", "true"), ("manager,work", "false")]
)
def test_the_row_menu_says_which_histories_can_be_cleared(
    tmp_path: Path,
    config_dir: Path,
    keycloak: FakeKeycloak,
    queue: _FakeQueue,
    profiles: str,
    chat: str,
) -> None:
    keycloak.add_user("jane", user_id=_JANE, email="jane@example.com")
    workspace = _core_with_clear_work_history(_core_with_clear_history(tmp_path / "workspace"))
    # A core that can switch the chat off names it in its module table.
    (workspace / "papaia" / "tools" / "lib" / "modules.py").write_text(
        'MODULES = {"librechat": ModuleSpec(name="librechat")}\n', encoding="utf-8"
    )
    (config_dir / ".env").write_text(f"COMPOSE_PROFILES={profiles}\n", encoding="utf-8")
    client = _admin(_make_client(config_dir, keycloak, papaia_workspace_dir=str(workspace)))
    text = client.get("/partials/users").text
    get_settings.cache_clear()
    # With the chat off the entry still opens the dialog, for the workplace alone.
    assert f'"chat": {chat}' in text and '"work": true' in text
    assert 'class="disabled"' not in text
