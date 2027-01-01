"""The page "Service credentials": accounts papaia Connect keeps for services.

What matters most here is what must not happen: a credential a person enters is in no page, no
address, no message, no log line, no audit entry and no session, whatever goes wrong, and only
the role `connect-admin` with a fresh sign-in stores or deletes one. papaia Connect is simulated
(`FakeConnect`) with the shapes and refusals of its interface.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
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
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-service-accounts-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-service-accounts-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import connect_registry as registry  # noqa: E402
from app.core import data_classes, kit_audit  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import ui_person_requests, ui_service_accounts  # noqa: E402

PAGE = "/service-accounts"
OWNER = "svc-sample-sync"
SECRETS = {"token": "tok-CANARY-1", "client_secret": "cs-CANARY-2", "api_key": "ak-CANARY-3"}
KEY = "-----BEGIN PRIVATE KEY-----\nCANARY-4\n-----END PRIVATE KEY-----\n"
_CSRF = "test-csrf-token-value"
_BASE = "https://connect.test:8080"


def _target(ident: str, protocol: str, state: str = "approved") -> dict[str, Any]:
    return {"id": ident, "protocol": protocol, "host": f"{protocol}.example.test", "port": 443,
            "kind": "", "state": state}  # fmt: skip


class FakeConnect:
    def __init__(self) -> None:
        self.targets = [_target("t-rest", "rest"), _target("t-sftp", "sftp"),
                        _target("t-s3", "s3"), _target("t-wait", "imap", "proposed")]  # fmt: skip
        self.accounts: list[dict[str, Any]] = [
            {"id": "acc-old", "label": "Messages", "username": "4711", "path": "",
             "owner": f"service:{OWNER}", "target": self.targets[0]},
        ]  # fmt: skip
        self.posted: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.refuse: tuple[int, str] | None = None
        self.fail: Exception | None = None
        self.refuse_all = False

    def send(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        path = url.removeprefix(_BASE)
        assert headers["Authorization"] == "Bearer connect-person-token"
        if method == "GET" and not self.refuse_all:
            if path == "/api/v1/targets":
                return 200, json.dumps({"targets": self.targets}).encode()
            listed = {"accounts": self.accounts, "service_accounts": [OWNER]}
            return 200, json.dumps(listed).encode()
        if self.fail is not None:
            raise self.fail
        if self.refuse is not None:
            return self.refuse[0], json.dumps({"code": self.refuse[1]}).encode()
        if method == "DELETE":
            ident = path.rsplit("/", 1)[1]
            if ident not in [a["id"] for a in self.accounts]:
                return 404, b'{"code": "CONNECT-NOT-FOUND"}'
            self.deleted.append(ident)
            self.accounts = [a for a in self.accounts if a["id"] != ident]
            return 204, b""
        assert method == "POST" and body is not None
        sent = json.loads(body)
        self.posted.append(sent)
        account = {"id": "acc-new", "label": sent["label"], "username": sent["username"],
                   "path": sent["path"], "owner": f"service:{sent['service_account']}",
                   "target": next(t for t in self.targets if t["id"] == sent["target"])}
        self.accounts.append(account)
        return 201, json.dumps(account).encode()


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    (directory / ".env").write_text("PAPAIA_HOST=https://papaia.test\n", encoding="utf-8")
    return directory


@pytest.fixture
def connect() -> Iterator[FakeConnect]:
    fake = FakeConnect()
    registry.use(registry.Wiring(
        base_url=_BASE, send=fake.send, exchange=lambda token, cid: f"connect-{token}"))
    yield fake
    registry.use(None)


@pytest.fixture
def client(config_dir: Path, connect: FakeConnect) -> Iterator[TestClient]:
    get_settings.cache_clear()
    settings = get_settings().model_copy(update={"papaia_config_dir": str(config_dir)})
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[ui_person_requests.person_token] = lambda: "person-token"
    app.dependency_overrides[ui_service_accounts.get_available] = lambda: True
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()
    app_main._job_queue = None  # noqa: SLF001


def _session(
    client: TestClient, *, roles: tuple[str, ...] = ("user", "connect-admin"), fresh: bool = True
) -> TestClient:
    session: dict[str, Any] = {
        "user": {"sub": "u-nora", "preferred_username": "nora", "roles": list(roles),
                 "exp": int(time.time()) + 3600},
        "_csrf_token": _CSRF,
    }  # fmt: skip
    if fresh:
        session["step_up_at"] = int(time.time())
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    return client


def _data(**changes: str) -> dict[str, str]:
    return {"pk_csrf": _CSRF, "service_account": OWNER, "target": "t-rest", "replace": "",
            "label": "Messages 2", "username": "4711", "path": "", **SECRETS, **changes}


def _add(client: TestClient, **changes: str) -> httpx.Response:
    data = _data(**changes)
    # As the browser sends it: multipart, every field.
    return client.post(f"{PAGE}/new", files={k: (None, v) for k, v in data.items()})


def _entries(config_dir: Path) -> list[dict[str, Any]]:
    path = config_dir / "manager" / "audit.log"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [e for e in map(json.loads, lines) if e["action"].startswith("connect.")]


def _everything_written(config_dir: Path) -> bytes:
    kit_audit.outbox_path(str(config_dir))
    return b"".join(p.read_bytes() for p in config_dir.rglob("*") if p.is_file())


# -- the list and who sees it ----------------------------------------------------------------


def test_the_list_shows_the_accounts_and_only_approved_targets(client: TestClient) -> None:
    response = _session(client, fresh=False).get(PAGE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.text
    for text in (OWNER, "Messages", "rest.example.test:443 (rest)", "4711", "acc-old"):
        assert text in body
    assert "t-wait" not in body and "imap.example.test" not in body
    assert '<a href="/connect-targets/new">Propose it as a target</a>' in body


@pytest.mark.parametrize("roles", [("user",), ("admin", "user"), ("papaia-admin", "admin")])
def test_no_other_role_reaches_the_page(
    client: TestClient, connect: FakeConnect, roles: tuple[str, ...]
) -> None:
    session = _session(client, roles=roles)
    assert session.get(PAGE).status_code == 403
    assert session.get(f"{PAGE}/new?target=t-rest&service_account={OWNER}").status_code == 403
    assert _add(session).status_code == 403
    assert session.post(f"{PAGE}/acc-old/delete", data={"pk_csrf": _CSRF}).status_code == 403
    assert connect.posted == [] and connect.deleted == []


def test_the_role_alone_signs_in_and_may_confirm_its_sign_in(client: TestClient) -> None:
    session = _session(client, roles=("connect-admin",))
    assert session.get(PAGE).status_code == 200
    answer = session.get(f"/auth/step-up?next={PAGE}")
    assert answer.status_code == 302 and "prompt=login" in answer.headers["location"]


def test_the_navigation_offers_the_page_to_the_role_only_where_connect_runs(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert f'href="{PAGE}"' not in _session(client, roles=("user", "connect-admin")).get("/").text
    monkeypatch.setattr(registry, "available", lambda settings: True)
    assert f'href="{PAGE}"' in _session(client).get("/").text
    assert f'href="{PAGE}"' not in _session(client, roles=("admin", "user")).get("/").text


def test_without_connect_the_page_says_so(client: TestClient) -> None:
    client.app.dependency_overrides[ui_service_accounts.get_available] = lambda: False  # type: ignore[attr-defined]
    body = _session(client).get(PAGE).text
    assert "runs without papaia Connect" in body


@pytest.mark.parametrize(("status", "code", "shown"), [
    (403, "CONNECT-FORBIDDEN", 403), (500, "X", 503),
])
def test_a_registry_that_refuses_the_list_is_named(
    client: TestClient, connect: FakeConnect, status: int, code: str, shown: int
) -> None:
    connect.refuse_all, connect.refuse = True, (status, code)
    response = _session(client).get(PAGE)
    assert response.status_code == shown
    assert 'id="service-accounts-problem"' in response.text


# -- the form --------------------------------------------------------------------------------


@pytest.mark.parametrize(("target", "fields"), [
    ("t-rest", ["token", "client_secret", "api_key", "password"]),
    ("t-s3", ["secret_access_key"]),
    ("t-sftp", ["password", "private_key", "passphrase"]),
])
def test_the_form_offers_the_fields_of_the_protocol_as_password_fields(
    client: TestClient, target: str, fields: list[str]
) -> None:
    body = _session(client).get(f"{PAGE}/new?service_account={OWNER}&target={target}").text
    form = body.split('id="service-account-form"', 1)[1].split("</form>", 1)[0]
    for name in ui_service_accounts.FIELDS:
        assert (f'name="{name}"' in form) is (name in fields)
    for name in set(fields) - {"private_key"}:
        line = next(x for x in form.splitlines() if f'name="{name}"' in x)
        assert 'type="password"' in line and 'autocomplete="new-password"' in line
        assert "value=" not in line and f'<label for="account-{name}">' in form
        assert f"account-{name}-hint" in line
    if "private_key" in fields:
        assert '<input type="file" id="account-private_key"' in form


def test_without_a_fresh_sign_in_there_is_no_form_and_the_way_back_keeps_the_choice(
    client: TestClient
) -> None:
    body = _session(client, fresh=False).get(
        f"{PAGE}/new?service_account={OWNER}&target=t-rest").text
    assert "service-account-form" not in body
    href = body.split("/auth/step-up?next=", 1)[1].split('"', 1)[0]
    back = parse_qs(urlsplit("/auth/step-up?next=" + href).query)["next"][0]
    assert back.startswith(f"{PAGE}/new?") and "target=t-rest" in back


@pytest.mark.parametrize("query", [
    f"service_account={OWNER}&target=t-wait", f"service_account={OWNER}&target=x",
    "service_account=svc-other&target=t-rest", "replace=nothing",
])
def test_a_choice_connect_does_not_offer_opens_no_form(client: TestClient, query: str) -> None:
    response = _session(client).get(f"{PAGE}/new?{query}")
    assert response.status_code == 404 and "service-account-form" not in response.text


# -- adding and replacing --------------------------------------------------------------------


def test_an_account_with_three_secrets_is_stored_and_its_id_shown(
    client: TestClient, connect: FakeConnect, config_dir: Path
) -> None:
    session = _session(client)
    answer = _add(session)
    assert answer.status_code == 303
    assert answer.headers["location"] == f"{PAGE}?added=acc-new"
    assert connect.posted == [{
        "service_account": OWNER, "target": "t-rest", "label": "Messages 2",
        "username": "4711", "secret": SECRETS, "path": "",
    }]
    body = session.get(answer.headers["location"]).text
    assert "The id of the new account is acc-new." in body
    (entry,) = _entries(config_dir)
    assert (entry["action"], entry["target"], entry["result"]) == (
        "connect.service_account.add", "acc-new", "ok")
    assert entry["params"]["fields"] == "token, client_secret, api_key"
    assert "Messages 2" not in json.dumps(entry) and "4711" not in json.dumps(entry)


def test_replacing_adds_a_second_account_and_reminds_of_the_old_one(
    client: TestClient, connect: FakeConnect
) -> None:
    session = _session(client)
    form = session.get(f"{PAGE}/new?replace=acc-old").text
    assert 'value="Messages"' in form and 'value="4711"' in form
    answer = _add(session, replace="acc-old")
    assert answer.headers["location"] == f"{PAGE}?added=acc-new&replaces=acc-old"
    body = session.get(answer.headers["location"]).text
    assert "The old account “Messages” (acc-old) still works." in body
    assert connect.deleted == [] and len(connect.accounts) == 2


def test_a_link_cannot_name_another_account_as_the_replaced_one(
    client: TestClient, connect: FakeConnect
) -> None:
    connect.accounts.append({"id": "acc-else", "label": "Payroll", "username": "1", "path": "",
                             "owner": "service:svc-else", "target": connect.targets[0]})
    session = _session(client)
    for query in ("added=acc-old&replaces=acc-else", "added=acc-old&replaces=acc-old"):
        assert "still works" not in session.get(f"{PAGE}?{query}").text


def test_the_choice_tells_data_class_and_missing_encryption_of_every_target(
    client: TestClient, connect: FakeConnect
) -> None:
    twin = {**_target("t-twin", "rest"), "max_class": "internal", "tls": False}
    connect.targets = [{**_target("t-rest", "rest"), "max_class": "personal", "tls": True}, twin]
    session = _session(client)
    options = re.findall(r'<option value="(t-[a-z]+)"[^>]*>([^<]+)<', session.get(PAGE).text)
    assert dict(options) == {
        "t-rest": f"rest.example.test:443 (rest) · {data_classes.title('personal')}",
        "t-twin": f"rest.example.test:443 (rest) · {data_classes.title('internal')}"
                  " · Not encrypted",
    }
    form = session.get(f"{PAGE}/new?service_account={OWNER}&target=t-twin").text
    assert "Not encrypted" in form


def test_the_form_asks_not_to_save_the_password_in_the_browser(client: TestClient) -> None:
    body = _session(client).get(f"{PAGE}/new?service_account={OWNER}&target=t-rest").text
    assert body.index("offers to save the password, decline.") < body.index('type="password"')


def test_a_private_key_comes_as_a_file(client: TestClient, connect: FakeConnect) -> None:
    data = {k: v for k, v in _data(target="t-sftp", password="").items() if k not in SECRETS}
    files: dict[str, Any] = {k: (None, v) for k, v in data.items()}
    files["private_key"] = ("id_ed25519", KEY.encode(), "application/octet-stream")
    files["passphrase"] = (None, "pp-CANARY")
    assert _session(client).post(f"{PAGE}/new", files=files).status_code == 303
    assert connect.posted[0]["secret"] == {"private_key": KEY, "passphrase": "pp-CANARY"}


# -- refusals, and where a secret must not turn up -------------------------------------------


@pytest.mark.parametrize(("changes", "says"), [
    ({"label": ""}, "Enter 1 to 80 characters."),
    ({"label": "x" * 81}, "Enter 1 to 80 characters."),
    ({"username": ""}, "Enter 1 to 254 characters."),
    ({"path": "documents"}, "Enter a path that starts with /"),
    ({"path": "/a/../b"}, "Enter a path that starts with /"),
    ({"token": "tok-CANARY-1 "}, "starts or ends with a space"),
    ({"token": "CANARY" * 700}, "At most 4096 characters."),
    ({"token": "", "client_secret": "", "api_key": ""}, "at least one of the secret fields"),
])
def test_a_refused_form_keeps_the_plain_fields_and_empties_the_secret_ones(
    client: TestClient, connect: FakeConnect, config_dir: Path, changes: dict[str, str], says: str
) -> None:
    response = _add(_session(client), **changes)
    assert response.status_code == 422 and says in response.text
    assert "CANARY" not in response.text
    assert 'aria-invalid="true"' in response.text and "pk-error-summary" in response.text
    assert connect.posted == []


@pytest.mark.parametrize("name", ["service_account", "secret", "token2"])
def test_a_form_with_another_or_a_repeated_field_is_refused(
    client: TestClient, connect: FakeConnect, name: str
) -> None:
    fields = [(k, (None, v)) for k, v in _data().items()] + [(name, (None, "CANARY"))]
    response = _session(client).post(f"{PAGE}/new", files=fields)
    assert response.status_code == 422 and "CANARY" not in response.text
    assert connect.posted == []


def test_a_form_that_is_too_large_is_refused_before_it_is_read(
    client: TestClient, connect: FakeConnect
) -> None:
    response = _add(_session(client), token="CANARY" * 6000)
    assert response.status_code == 413 and "CANARY" not in response.text
    assert connect.posted == []


@pytest.mark.parametrize(("path", "back"), [
    ("/new", f"{PAGE}/new"),
    ("/acc-old/delete", f"{PAGE}/acc-old/delete"),
])
def test_a_form_sent_after_the_session_ended_goes_nowhere(
    client: TestClient, connect: FakeConnect, path: str, back: str
) -> None:
    client.cookies.clear()
    data = {k: (None, v) for k, v in _data().items()}
    response = client.post(PAGE + path, files=data, follow_redirects=False)
    # No redirect: a 307 would make the browser send the secrets again, to the login.
    assert response.status_code == 401 and "location" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert "Your session has ended. Nothing was saved." in response.text
    assert f'href="/auth/login?next={back}"' in response.text
    assert "CANARY" not in response.text and connect.posted == []


def test_the_forms_need_the_session_token(client: TestClient, connect: FakeConnect) -> None:
    session = _session(client)
    assert _add(session, pk_csrf="other").status_code == 403
    assert session.post(f"{PAGE}/acc-old/delete", data={"pk_csrf": "x"}).status_code == 403
    assert connect.posted == [] and connect.deleted == []


def test_without_a_fresh_sign_in_nothing_is_stored_or_deleted(
    client: TestClient, connect: FakeConnect, config_dir: Path
) -> None:
    session = _session(client, fresh=False)
    answer = _add(session)
    assert answer.status_code == 403 and "CANARY" not in answer.text
    gone = session.post(f"{PAGE}/acc-old/delete", data={"pk_csrf": _CSRF})
    assert gone.status_code == 403
    assert connect.posted == [] and connect.deleted == []
    assert [e["result"] for e in _entries(config_dir)] == ["refused", "refused"]


FAILURES = [
    ((403, "CONNECT-TARGET-NOT-APPROVED"), None, 422, "not approved, or no longer"),
    ((400, "CONNECT-INVALID"), None, 422, "refused the values"),
    ((403, "CONNECT-FORBIDDEN"), None, 403, "administrator role of the connection registry"),
    (None, httpx.ReadTimeout("CANARY-X"), 503, "may be stored all the same"),
    (None, httpx.ConnectError("CANARY-X"), 503, "cannot reach the connection registry"),
]


@pytest.mark.parametrize(("refuse", "fail", "status", "says"), FAILURES)
def test_whatever_fails_no_secret_is_shown_logged_or_kept(
    client: TestClient, connect: FakeConnect, config_dir: Path, caplog: pytest.LogCaptureFixture,
    refuse: tuple[int, str] | None, fail: Exception | None, status: int, says: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    connect.refuse, connect.fail = refuse, fail
    answer = _add(_session(client))
    assert answer.status_code == status and says in answer.text
    assert "CANARY" not in answer.text and "CANARY" not in caplog.text
    assert "CANARY" not in str(answer.headers)
    assert b"CANARY" not in _everything_written(config_dir)
    cookie = client.cookies.get("papaia_manager_session", "")
    assert b"CANARY" not in base64.b64decode(cookie.split(".")[0] + "==")
    (entry,) = _entries(config_dir)
    refused = refuse == (403, "CONNECT-FORBIDDEN")  # a refusal, not an error
    assert entry["result"] == ("denied" if refused else "failed") and entry["params"]["reason"]


def test_a_stored_secret_is_in_no_log_audit_row_address_or_session(
    client: TestClient, config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    session = _session(client)
    answer = _add(session)
    page = session.get(answer.headers["location"])
    for text in (caplog.text, str(answer.headers), answer.text, page.text):
        assert "CANARY" not in text
    assert b"CANARY" not in _everything_written(config_dir)


# -- deleting --------------------------------------------------------------------------------


def test_deleting_asks_first_and_then_deletes(
    client: TestClient, connect: FakeConnect, config_dir: Path
) -> None:
    session = _session(client)
    question = session.get(f"{PAGE}/acc-old/delete").text
    assert "loses this access at once" in question and "acc-old" in question
    assert connect.deleted == []
    answer = session.post(f"{PAGE}/acc-old/delete", data={"pk_csrf": _CSRF})
    assert answer.status_code == 303 and connect.deleted == ["acc-old"]
    assert "The account is deleted." in session.get(answer.headers["location"]).text
    (entry,) = _entries(config_dir)
    assert (entry["target"], entry["result"]) == ("acc-old", "ok")


def test_an_account_that_is_not_there_is_not_deleted(
    client: TestClient, connect: FakeConnect
) -> None:
    session = _session(client)
    gone = session.get(f"{PAGE}/nothing/delete")
    assert gone.status_code == 404 and gone.headers["content-type"].startswith("text/html")
    assert "There is no such account." in gone.text
    for ident in ("nothing", "%2e%2e", "a%20b"):
        answer = session.post(f"{PAGE}/{ident}/delete", data={"pk_csrf": _CSRF})
        assert answer.status_code == 404
    assert connect.deleted == []


def test_an_id_in_the_address_claims_nothing(client: TestClient) -> None:
    session = _session(client)
    assert "service-account-added" not in session.get(f"{PAGE}?added=acc-none").text
    assert "service-account-deleted" not in session.get(f"{PAGE}?deleted=acc-old").text


def test_the_pages_carry_no_inline_script_or_style(client: TestClient) -> None:
    session = _session(client)
    for path in ("", f"/new?service_account={OWNER}&target=t-rest", "/acc-old/delete"):
        main = session.get(PAGE + path).text.split("<main", 1)[1]
        assert " onclick=" not in main and " style=" not in main
