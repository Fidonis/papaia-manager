"""The page "Targets for credentials", and the way over both pages to a stored credential.

papaia Connect is simulated with its rules (`FakeTargets`): who may propose, approve and withdraw,
and that a proposer is refused while the four-eyes setting is on.
"""
from __future__ import annotations

import html
import json
import re
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_service_accounts_page import (  # noqa: E402
    _CSRF,
    OWNER,
    SECRETS,
    FakeConnect,
    _add,
    _entries,
    _session,
    client,  # noqa: F401 - fixture
    config_dir,  # noqa: F401 - fixture
)

from app.auth.oidc import OIDCClaims  # noqa: E402
from app.auth.roles import has_manager_access  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import connect_registry as registry  # noqa: E402
from app.routers import ui_connect_targets  # noqa: E402

PAGE = "/connect-targets"
ADMIN = ("user", "connect-admin")
CONFIRM = ("user", "papaia-confirm")
SPEC = {"kind": "rest:", "host": "api.example.com", "port": "", "max_class": "personal",
        "groups": ""}  # fmt: skip


class FakeTargets(FakeConnect):
    """Connect for the person signed in as `roles`; she is always `u-nora`."""

    def __init__(self) -> None:
        super().__init__()
        self.targets, self.accounts = [], []
        self.four_eyes = True
        self.roles: tuple[str, ...] = ADMIN
        self.fail_next: tuple[int, str] | None = None

    def add(self, ident: str, by: str, state: str = "proposed") -> None:
        self.targets.append({
            "id": ident, "protocol": "rest", "kind": "", "host": f"{ident}.example.com",
            "port": 443, "max_class": "internal", "groups": ["services-only-0a1b2c3d4e5f6071"],
            "tls": True, "state": state, "proposed_by": by, "approved_by": "",
        })  # fmt: skip

    def send(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        path, admin = url.split(":8080", 1)[1], "connect-admin" in self.roles
        if not path.startswith("/api/v1/targets") or (method == "GET"):
            return super().send(method, url, headers, body)

        def refused(status: int, code: str) -> tuple[int, bytes]:
            return status, json.dumps({"code": code}).encode()

        if self.fail_next:
            return refused(*self.fail_next)
        if path == "/api/v1/targets":
            sent = json.loads(body or b"{}")
            if not admin:
                return refused(403, "CONNECT-FORBIDDEN")
            if not re.fullmatch(r"[a-z0-9.-]+", sent["host"]) or not sent["groups"]:
                return refused(400, "CONNECT-INVALID")
            target = {**sent, "id": f"t{len(self.targets)}", "proposed_by": "u-nora",
                      "state": "proposed" if self.four_eyes else "approved"}
            self.targets.append(target)
            return 201, json.dumps(target).encode()
        ident, step = path.split("/")[-2:]
        target = next(t for t in self.targets if t["id"] == ident)
        if step == "withdraw":
            if not admin:
                return refused(403, "CONNECT-FORBIDDEN")
            target["state"] = "withdrawn"
        else:
            if not (admin or (self.four_eyes and "papaia-confirm" in self.roles)):
                return refused(403, "CONNECT-FORBIDDEN")
            if target["state"] != "proposed":
                return refused(409, "CONNECT-STATE")
            if target["proposed_by"] == "u-nora" and self.four_eyes:
                return refused(403, "CONNECT-FOUR-EYES")
            target["state"] = "approved"
        return 200, json.dumps(target).encode()


@pytest.fixture
def connect() -> Iterator[FakeTargets]:
    fake = FakeTargets()
    registry.use(registry.Wiring(base_url="https://connect.test:8080", send=fake.send,
                                 exchange=lambda token, cid: f"connect-{token}"))
    yield fake
    registry.use(None)


def _as(
    client: TestClient, connect: FakeTargets, roles: tuple[str, ...] = ADMIN, fresh: bool = True  # noqa: F811
) -> TestClient:
    connect.roles = roles
    return _session(client, roles=roles, fresh=fresh)


def _post(client: TestClient, path: str, **data: str) -> httpx.Response:  # noqa: F811
    return client.post(f"{PAGE}{path}", data={"pk_csrf": _CSRF, **data})


# -- an administrator without context, over both pages ---------------------------------------


def _text(body: str) -> str:
    main = body.split("<main", 1)[1].split("</main>", 1)[0]
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main)))


def _follow(session: TestClient, body: str, label: str) -> str:
    """Click what the page itself offers under `label`; nothing else is known."""
    main = body.split("<main", 1)[1]
    found = re.search(rf'<a [^>]*href="([^"]+)"[^>]*>\s*{re.escape(label)}\s*</a>', main)
    assert found, f"no link {label!r} on the page"
    answer = session.get(html.unescape(found[1]))
    assert answer.status_code == 200
    return answer.text


@pytest.mark.parametrize("four_eyes", [False, True])
def test_the_pages_lead_from_nothing_to_a_stored_credential(
    client: TestClient, connect: FakeTargets, four_eyes: bool  # noqa: F811
) -> None:
    connect.four_eyes = four_eyes
    session = _as(client, connect)
    # The page for the credentials says what is missing, what it is, and where to go.
    body = session.get("/service-accounts").text
    assert "A target is the server the service signs in to" in _text(body)
    body = _follow(session, body, "Propose a target")
    for name in ("kind", "host", "port", "max_class", "groups"):
        assert f'name="{name}"' in body and f'id="target-{name}-hint"' in body
    answer = _post(session, "/new", **SPEC)
    assert answer.status_code == 303
    body = session.get(answer.headers["location"]).text
    if four_eyes:
        said = _text(body)
        assert "another person has to approve it" in said and "open this page" in said
        assert "Continue with the credentials" not in said
        connect.targets[0]["proposed_by"] = "u-other"  # now the second person looks at it
        second = _as(client, connect, CONFIRM)
        body = _follow(second, second.get(PAGE).text, "Look at it")
        assert "api.example.com:443" in _text(body) and "No person, services only" in _text(body)
        done = _post(second, "/t0/approve")
        said = _text(second.get(done.headers["location"]).text)
        assert "The person who proposed it can now store the credentials; tell that person." in said
        session = _as(client, connect)
        body = session.get(PAGE).text
        body = _follow(session, body, "To the credentials")
    else:
        assert "is approved. Next, the credentials for it can be stored." in _text(body)
        body = _follow(session, body, "Continue with the credentials")
    assert '<option value="t0"' in body
    assert "service-account-form" in session.get(
        f"/service-accounts/new?service_account={OWNER}&target=t0").text
    answer = _add(session, target="t0")
    assert connect.posted[0]["secret"] == SECRETS
    assert "Enter it where the service asks" in _text(session.get(answer.headers["location"]).text)


# -- proposing -------------------------------------------------------------------------------


def test_without_a_group_the_target_gets_one_nobody_is_in(
    client: TestClient, connect: FakeTargets, config_dir: Path  # noqa: F811
) -> None:
    session = _as(client, connect)
    _post(session, "/new", **SPEC)
    _post(session, "/new", **{**SPEC, "host": "Files.Example.com", "kind": "webdav:nextcloud",
                              "groups": "vertrieb, einkauf", "unencrypted": "yes"})
    first, second = connect.targets
    assert (first["protocol"], first["host"], first["port"], first["tls"]) == (
        "rest", "api.example.com", 443, True)
    assert re.fullmatch(r"services-only-[0-9a-f]{16}", first["groups"][0])
    assert (second["kind"], second["host"], second["groups"], second["tls"]) == (
        "nextcloud", "files.example.com", ["vertrieb", "einkauf"], False)
    assert [e["action"] for e in _entries(config_dir)] == ["connect.target.propose"] * 2


@pytest.mark.parametrize("host", ["10.0.0.5", "192.168.1.20", "localhost.example.com", "local"])
def test_a_server_inside_the_network_can_be_proposed(
    client: TestClient, connect: FakeTargets, host: str  # noqa: F811
) -> None:
    assert _post(_as(client, connect), "/new", **{**SPEC, "host": host}).status_code == 303


@pytest.mark.parametrize(("groups", "says"), [
    (["services-only-0a1b2c3d4e5f6071"],
     "No person, services only (services-only-0a1b2c3d4e5f6071)"),
    (["services-only-team"], "Persons with one of these roles: services-only-team"),
    (["services-only-0a1b2c3d4e5f60711"],
     "Persons with one of these roles: services-only-0a1b2c3d4e5f60711"),
    (["services-only-0a1b2c3d4e5f6071", "einkauf"],
     "Persons with one of these roles: services-only-0a1b2c3d4e5f6071, einkauf"),
])
def test_the_second_person_reads_the_groups_and_who_proposed(
    client: TestClient, connect: FakeTargets, groups: list[str], says: str  # noqa: F811
) -> None:
    connect.add("waits", "u-other")
    connect.targets[0]["groups"] = groups
    said = _text(_as(client, connect, CONFIRM).get(f"{PAGE}/waits/approve").text)
    assert says in said and ("No person" in said) == says.startswith("No person")
    assert "Proposed by u-other" in said and "whose it is" in said


def test_the_confirmation_role_of_connect_alone_signs_in(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    # MANAGER_CONFIRM_ROLE may name another role; papaia Connect knows its own only.
    settings = get_settings().model_copy(update={"manager_confirm_role": "another-role"})
    client.app.dependency_overrides[get_settings] = lambda: settings  # type: ignore[attr-defined]
    connect.add("waits", "u-other")
    claims = OIDCClaims(sub="u", preferred_username="u", exp=0, roles=["papaia-confirm"])
    assert has_manager_access(claims, settings)
    session = _as(client, connect, ("papaia-confirm",))
    assert session.get(PAGE).status_code == 200
    assert session.get(f"/auth/step-up?next={PAGE}").status_code == 302


def test_the_form_says_when_a_target_counts_at_once(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    said = _text(_as(client, connect).get(f"{PAGE}/new").text)
    assert "off, the target counts as soon as you propose it." in said


def test_the_form_says_what_a_group_means(client: TestClient, connect: FakeTargets) -> None:  # noqa: F811
    said = _text(_as(client, connect).get(f"{PAGE}/new").text)
    assert "then no person can store an account for it" in said
    assert "Roles of persons" in said and "Groups of persons have no effect here" in said


@pytest.mark.parametrize(("changes", "says"), [
    ({"kind": ""}, "Choose the kind of server."),
    ({"kind": "ftp:"}, "Choose the kind of server."),
    ({"host": "https://api.example.com/"}, "without https, port, path or spaces"),
    ({"host": "api.example.com:443"}, "without https, port, path or spaces"),
    ({"host": ""}, "Enter the name of the server alone"),
    *(({"host": h}, "the server's own machine or a local one") for h in (
        "localhost", "LOCALHOST.", "db.localhost", "127.0.0.1", "127.9.9.9", "127.1", "2130706433",
        "0x7f.0.0.1", "0.0.0.0", "169.254.169.254", "::1", "[::1]", "fe80::1", "fe80::1%eth0",
        "::ffff:127.0.0.1", "ip6-localhost", "ip6-loopback", "localhost.localdomain",
        "localhost6", "localhost6.localdomain6")),
    *(({"groups": g}, "are reserved") for g in (
        "services-only-team", "einkauf, Services-Only-x", "/services-only-team",
        "services-only-0a1b2c3d4e5f6071")),
    ({"groups": "/team"}, "Enter roles by their name, without a slash."),
    ({"groups": "sales, /company/team"}, "Enter roles by their name, without a slash."),
    ({"port": "0"}, "Enter a number from 1 to 65535."),
    ({"port": "99999999"}, "Enter a number from 1 to 65535."),
    ({"port": "00000700000"}, "Enter a number from 1 to 65535."),
    ({"kind": "sql:"}, "Enter a number from 1 to 65535."),
    ({"max_class": ""}, "Choose the highest data class."),
])
def test_a_common_mistake_is_named_at_its_field(
    client: TestClient, connect: FakeTargets, changes: dict[str, str], says: str  # noqa: F811
) -> None:
    answer = _post(_as(client, connect), "/new", **{**SPEC, **changes})
    assert answer.status_code == 422 and says in _text(answer.text)
    assert 'aria-invalid="true"' in answer.text and connect.targets == []


def test_what_connect_refuses_is_said_in_plain_words(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    session = _as(client, connect)
    answer = _post(session, "/new", **{**SPEC, "host": "api_1.example.com"})
    assert answer.status_code == 422 and "papaia Connect refused the target." in answer.text
    assert 'value="api_1.example.com"' in answer.text and "CONNECT-INVALID" not in answer.text
    assert _post(session, "/new", **SPEC).status_code == 303
    again = _post(session, "/new", **SPEC)
    assert again.status_code == 409 and "exists already" in again.text


# -- approving, refusing, withdrawing --------------------------------------------------------


def test_the_proposer_gets_no_approval_and_connect_refuses_it_anyway(
    client: TestClient, connect: FakeTargets, config_dir: Path  # noqa: F811
) -> None:
    connect.add("mine", "u-nora")
    session = _as(client, connect)
    assert f"{PAGE}/mine/approve" not in session.get(PAGE).text
    assert "connect-target-decide" not in session.get(f"{PAGE}/mine/approve").text
    answer = _post(session, "/mine/approve")
    assert answer.status_code == 403 and "asks for another person" in answer.text
    assert connect.targets[0]["state"] == "proposed"
    assert _entries(config_dir)[0]["params"]["reason"] == "four_eyes"


def test_the_confirming_person_sees_and_approves_waiting_targets_only(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    connect.add("waits", "u-other")
    connect.add("ready", "u-other", "approved")
    session = _as(client, connect, CONFIRM)
    body = session.get(PAGE).text
    assert "waits.example.com" in body and "ready.example.com" not in body
    assert "/withdraw" not in body and "/service-accounts" not in body.split("<main", 1)[1]
    assert session.get(f"{PAGE}/new").status_code == 403
    assert _post(session, "/new", **SPEC).status_code == 403
    assert _post(session, "/waits/withdraw").status_code == 403
    assert _post(session, "/waits/approve").status_code == 303
    assert [t["state"] for t in connect.targets] == ["approved", "approved"]


@pytest.mark.parametrize(("state", "says"), [
    ("proposed", "A refused target does not come back."),
    ("approved", "loses its access at once"),
])
def test_an_administrator_refuses_or_withdraws_after_a_question(
    client: TestClient, connect: FakeTargets, state: str, says: str  # noqa: F811
) -> None:
    connect.add("old", "u-other", state)
    session = _as(client, connect)
    # Read aloud, the button says what it shows.
    shown = "Refuse" if state == "proposed" else "Withdraw"
    body = session.get(PAGE).text
    link = re.search(r'href="[^"]*/old/withdraw" aria-label="([^"]+)">([^<]+)<', body)
    assert link and link.groups() == (f"{shown} old.example.com", shown)
    assert says in session.get(f"{PAGE}/old/withdraw").text
    assert connect.targets[0]["state"] == state
    answer = _post(session, "/old/withdraw")
    body = session.get(answer.headers["location"]).text
    assert "is withdrawn." in body and "One withdrawn target is not shown." in body
    assert session.get(f"{PAGE}/old/withdraw").status_code == 404


def _four_eyes(monkeypatch: pytest.MonkeyPatch, connect: FakeTargets, on: bool) -> None:
    connect.four_eyes = on
    monkeypatch.setattr(ui_connect_targets, "four_eyes_required", lambda _catalog: on)


def test_with_four_eyes_off_a_proposer_approves_an_own_waiting_target(
    client: TestClient, connect: FakeTargets, config_dir: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connect.add("mine", "u-nora")
    connect.add("other", "u-other")
    session = _as(client, connect)
    _four_eyes(monkeypatch, connect, False)
    body = session.get(PAGE).text
    assert "so you may approve it yourself" in _text(body) and f"{PAGE}/mine/approve" in body
    page = session.get(f"{PAGE}/mine/approve").text
    assert "the same person proposed and approved it" in _text(page)
    assert 'id="connect-target-decide"' in page
    for ident in ("mine", "other"):
        assert _post(session, f"/{ident}/approve").status_code == 303
    own, other = _entries(config_dir)
    assert own["params"] == {"selbstfreigabe": True} and not other.get("params")
    # A proposal that counts at once is the same: nobody else looked at it.
    assert _post(session, "/new", **SPEC).status_code == 303
    assert _entries(config_dir)[-1]["params"]["selbstfreigabe"] is True


def test_papaia_connect_decides_while_it_has_not_seen_the_setting_change(
    client: TestClient, connect: FakeTargets, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    connect.add("mine", "u-nora")
    session = _as(client, connect)
    _four_eyes(monkeypatch, connect, False)
    connect.four_eyes = True
    assert _post(session, "/mine/approve").status_code == 403
    assert connect.targets[0]["state"] == "proposed"


def test_without_a_platform_catalog_four_eyes_count_as_on(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    connect.add("mine", "u-nora")
    connect.four_eyes = False
    body = _as(client, connect).get(PAGE).text
    assert "another person has to approve it" in _text(body) and "/mine/approve" not in body


@pytest.mark.parametrize("roles", [ADMIN, CONFIRM])
def test_an_address_alone_claims_no_change(
    client: TestClient, connect: FakeTargets, roles: tuple[str, ...]  # noqa: F811
) -> None:
    connect.add("ready", "u-other", "approved")
    connect.add("waits", "u-other")
    session = _as(client, connect, roles)
    for ident in ("ready", "waits", "nothing", "%3Cb%3E"):
        assert "connect-target-changed" not in session.get(f"{PAGE}?done={ident}").text


def test_a_change_is_said_only_while_the_target_still_has_that_state(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    connect.add("waits", "u-other")
    session = _as(client, connect)
    where = _post(session, "/waits/approve").headers["location"]
    assert "is approved. Next" in session.get(where).text
    connect.targets[0]["state"] = "withdrawn"
    assert "connect-target-changed" not in session.get(where).text


def test_withdrawing_says_what_stops_and_what_to_do_in_order(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    connect.add("old", "u-other", "approved")
    said = _text(_as(client, connect).get(f"{PAGE}/old/withdraw").text)
    steps = ["loses its access at once", "no longer handed out", "Propose the new target",
             "Store the credentials anew"]
    assert sorted(steps, key=said.index) == steps


def test_a_decision_somebody_else_took_meanwhile_is_named(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    connect.add("raced", "u-other")
    connect.add("waits", "u-other")
    session = _as(client, connect)
    connect.targets[0]["state"] = "approved"  # somebody else was faster
    answer = _post(session, "/raced/approve")
    assert answer.status_code == 409 and "in the meantime" in _text(answer.text)
    assert "waits.example.com" in _text(answer.text)
    connect.targets[0]["state"] = "withdrawn"
    late = session.get(f"{PAGE}/raced/approve")
    assert late.status_code == 404 and late.headers["content-type"].startswith("text/html")
    assert "no longer waiting" in _text(late.text)


def test_a_refusal_of_connect_is_audited_as_denied(
    client: TestClient, connect: FakeTargets, config_dir: Path  # noqa: F811
) -> None:
    connect.add("mine", "u-nora")
    session = _as(client, connect)
    assert _post(session, "/mine/approve").status_code == 403
    connect.fail_next = (403, "CONNECT-FORBIDDEN")
    assert _post(session, "/mine/withdraw").status_code == 403
    assert [(e["result"], e["params"]["reason"]) for e in _entries(config_dir)] == [
        ("denied", "four_eyes"), ("denied", "no_role")]


# -- who may, and with what ------------------------------------------------------------------


@pytest.mark.parametrize("roles", [("user",), ("admin", "user"), ("papaia-admin", "admin")])
def test_no_other_role_reaches_the_targets(
    client: TestClient, connect: FakeTargets, roles: tuple[str, ...]  # noqa: F811
) -> None:
    connect.add("waits", "u-other")
    session = _as(client, connect, roles)
    for path in ("", "/new", "/waits/approve", "/waits/withdraw"):
        assert session.get(PAGE + path).status_code == 403
    for path in ("/new", "/waits/approve", "/waits/withdraw"):
        assert _post(session, path).status_code == 403
    assert connect.targets[0]["state"] == "proposed"


def test_every_change_needs_a_fresh_sign_in_and_the_session_token(
    client: TestClient, connect: FakeTargets, config_dir: Path  # noqa: F811
) -> None:
    connect.add("waits", "u-other")
    session = _as(client, connect, fresh=False)
    assert 'id="target-host"' not in session.get(f"{PAGE}/new").text
    assert "/auth/step-up?next=" in session.get(f"{PAGE}/waits/approve").text
    for path in ("/new", "/waits/approve", "/waits/withdraw"):
        assert _post(session, path, **(SPEC if path == "/new" else {})).status_code == 403
    assert [e["result"] for e in _entries(config_dir)] == ["refused"] * 3
    session = _as(client, connect)
    for path in ("/new", "/waits/approve", "/waits/withdraw"):
        assert session.post(PAGE + path, data={"pk_csrf": "other"}).status_code == 403
    assert _post(session, "/waits/approve", groups="x").status_code == 422
    assert len(connect.targets) == 1 and connect.targets[0]["state"] == "proposed"


def test_the_kinds_are_those_of_connect() -> None:
    assert {p for p, _kind in ui_connect_targets.KINDS} == {
        "imap", "caldav", "carddav", "smtp", "sql", "rest", "mcp", "webdav", "smb", "s3", "sftp"}
    assert {k for p, k in ui_connect_targets.KINDS if p == "webdav"} == {
        "nextcloud", "owncloud", "sharepoint"}


def test_the_pages_carry_no_inline_script_or_style(
    client: TestClient, connect: FakeTargets  # noqa: F811
) -> None:
    connect.add("waits", "u-other")
    session = _as(client, connect)
    for path in ("", "/new", "/waits/approve", "/waits/withdraw"):
        main = session.get(PAGE + path).text.split("<main", 1)[1]
        assert " onclick=" not in main and " style=" not in main
