"""The pages under "Memory": the entries of the company and of teams (routers/ui_memory.py).

papaia-memory is a stand-in that behaves as the core's docs/memory.md says (tests/fake_memory.py):
etags, idempotency, four eyes, limits, refused topics. Checked here: who may (the realm role
`memory-editor`, before any token is asked for), what each action sends, what every refusal
looks like to the person, that typed text comes back, that a form sent twice changes once, and
that a text of an entry never becomes markup, a log line or part of an audit row.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/realms/papaia/protocol/openid-connect/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-memory-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-memory-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bs4 import BeautifulSoup, Tag  # noqa: E402
from fake_keycloak import TOKEN, FakeKeycloak  # noqa: E402
from fake_memory import BASE, SALES, FakeMemory, ident  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402
from papaia_kit.audit import validate_event  # noqa: E402
from papaia_kit.correlation import CORRELATION_HEADER  # noqa: E402
from papaia_kit.errors import ErrorClass  # noqa: E402
from papaia_kit.exchange import ExchangeError  # noqa: E402

from app import main as app_main  # noqa: E402
from app.auth.oidc import OIDCClaims  # noqa: E402
from app.auth.roles import has_manager_access  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import kit_audit  # noqa: E402
from app.core import shared_memory as sm  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import ui_memory  # noqa: E402
from app.routers.users_deps import get_keycloak_transport  # noqa: E402

_CSRF = "test-csrf-token-value"
_KEY = "11111111-1111-4111-8111-111111111111"
_KEY2 = "22222222-2222-4222-8222-222222222222"
_COMPANY = "/memory/scopes/company"
_TEAM = f"/memory/scopes/{SALES}"
_SECRET_TEXT = "Rabatt Zwiebelfisch 4711"
_HOSTILE = '<img src=x onerror="alert(1)"><script>alert(2)</script>'
_ME = "u-mira"


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    (directory / ".env").write_text("COMPOSE_PROFILES=memory\n", encoding="utf-8")
    return directory


@pytest.fixture
def memory() -> Iterator[FakeMemory]:
    fake = FakeMemory()
    fake.add_team(SALES, "Vertrieb", "/Vertrieb", ("u-ben",))
    sm.use(sm.Wiring(base_url=BASE, send=fake.send, exchange=fake.exchange))
    yield fake
    sm.use(None)


@pytest.fixture
def keycloak() -> FakeKeycloak:
    fake = FakeKeycloak()
    fake.add_user("anna", user_id="u-anna", first="Anna", last="Berger")
    fake.add_user("ben", user_id="u-ben", first="Ben", last="Huber")
    fake.add_user("carla", user_id="u-carla", first="Carla", enabled=False)
    fake.groups = {"u-ben": ["/Vertrieb/Innendienst"], "u-anna": ["/VertriebSued"]}
    return fake


@pytest.fixture
def tokens() -> list[str]:
    """Every time somebody's access token was asked for."""
    return []


@pytest.fixture
def client(
    config_dir: Path, memory: FakeMemory, keycloak: FakeKeycloak, tokens: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:  # fmt: skip
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "papaia_config_dir": str(config_dir),
            "oidc_issuer_kc_token":
                "https://kc.test/realms/papaia/protocol/openid-connect/token",
            "manager_identity_admin_role": "papaia-admin",
        }
    )

    async def access_token(_request: Any) -> str:
        tokens.append("asked")
        return TOKEN

    monkeypatch.setattr(ui_memory, "user_access_token", access_token)
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_keycloak_transport] = keycloak.transport
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()
    app_main._job_queue = None  # noqa: SLF001


def _as(
    client: TestClient, *roles: str, fresh: bool = False, lang: str = "en"
) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": _ME, "preferred_username": "mira",
            "roles": list(roles or ("user", "papaia-admin", "memory-editor")),
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }  # fmt: skip
    if fresh:
        session["step_up_at"] = int(time.time())
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    client.headers["Accept-Language"] = lang
    return client


def _form(**fields: str) -> dict[str, str]:
    return {"pk_csrf": _CSRF, "key": _KEY, **fields}


def _new(text: str = _SECRET_TEXT, group: str = "rule", data_class: str = "internal") -> (
    dict[str, str]
):
    return _form(text=text, group=group, data_class=data_class)


def _soup(response: Any) -> BeautifulSoup:
    return BeautifulSoup(response.text, "html.parser")


def _one(soup: BeautifulSoup | Tag, selector: str) -> Tag:
    found = soup.select(selector)
    assert len(found) == 1, (selector, len(found))
    return found[0]


def _values(soup: BeautifulSoup) -> dict[str, str]:
    """What the entry form would send if somebody pressed its button now."""
    form = _one(soup, "#memory-form form")
    fields = {str(i["name"]): str(i.get("value", "")) for i in form.select("input[type=hidden]")}
    for radio in form.select("input[type=radio][checked]"):
        fields[str(radio["name"])] = str(radio["value"])
    fields["text"] = _one(form, "textarea").text
    return fields


def _follow(client: TestClient, response: Any) -> BeautifulSoup:
    """The page after a redirect, with the notice the session carried there."""
    assert response.status_code == 303, response.text[:2000]
    return _soup(client.get(response.headers["location"]))


def _notice(soup: BeautifulSoup) -> str:
    return _one(soup, "#memory-notice").get_text(" ", strip=True)


def _problem(soup: BeautifulSoup) -> str:
    return _one(soup, "#memory-problem").get_text(" ", strip=True)


def _entries(config_dir: Path) -> list[dict[str, Any]]:
    path = config_dir / "manager" / "audit.log"
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    found = [json.loads(line) for line in lines if line]
    return [e for e in found if e["action"].startswith("memory.")]


def _rows(config_dir: Path) -> list[dict[str, Any]]:
    path = kit_audit.outbox_path(str(config_dir))
    if not path.exists():
        return []
    with sqlite3.connect(path) as conn:
        found = conn.execute("SELECT body FROM audit_outbox ORDER BY source_seq").fetchall()
    return [json.loads(body) for (body,) in found]


# -- who may -----------------------------------------------------------------------------------

_E, _S = ident(1), ident(2)
_GETS = [
    "/memory", "/memory/inbox", _COMPANY, f"{_COMPANY}/new", f"{_COMPANY}/entries/{_E}/edit",
    f"{_COMPANY}/entries/{_E}/history", f"{_COMPANY}/entries/{_E}/withdraw",
    f"{_COMPANY}/suggestions/{_S}/accept", f"{_COMPANY}/suggestions/{_S}/reject",
    f"{_TEAM}/editors",
]  # fmt: skip
_POSTS = [
    f"{_COMPANY}/new", f"{_COMPANY}/entries/{_E}/edit", f"{_COMPANY}/entries/{_E}/keep",
    f"{_COMPANY}/entries/{_E}/withdraw",
    f"{_COMPANY}/suggestions/{_S}/accept", f"{_COMPANY}/suggestions/{_S}/reject",
    f"{_TEAM}/editors/add", f"{_TEAM}/editors/remove",
]  # fmt: skip


def test_the_lists_above_name_every_route_of_the_area(client: TestClient) -> None:
    def shape(path: str) -> str:
        path = re.sub(r"/scopes/[^/]+", "/scopes/{scope}", path)
        path = re.sub(r"/entries/[^/]+", "/entries/{entry_id}", path)
        return re.sub(r"/suggestions/[^/]+", "/suggestions/{suggestion_id}", path)

    routes = {(m, r.path) for r in ui_memory.router.routes for m in r.methods}  # type: ignore[attr-defined]
    assert routes == {("GET", shape(p)) for p in _GETS} | {("POST", shape(p)) for p in _POSTS}


@pytest.mark.parametrize(
    "roles", [("user",), ("admin", "papaia-admin", "user"), ("papaia-auditor", "papaia-confirm"),
              ("memory-editors",)],
)  # fmt: skip
def test_without_the_role_every_route_is_refused_before_a_token_is_asked_for(
    client: TestClient, memory: FakeMemory, tokens: list[str], roles: tuple[str, ...]
) -> None:
    session = _as(client, *roles, fresh=True)
    for path in _GETS:
        assert session.get(path).status_code == 403, path
    for path in _POSTS:
        assert session.post(path, data=_new()).status_code == 403, path
    assert memory.calls == [] and memory.exchanged == [] and tokens == []


def test_without_the_role_the_area_is_not_in_the_navigation(client: TestClient) -> None:
    for roles in (("user",), ("admin", "papaia-admin")):
        assert 'href="/memory"' not in _as(client, *roles).get("/").text
    assert 'href="/memory"' in _as(client, "memory-editor").get("/").text


def test_the_role_alone_signs_in_and_is_no_administration(client: TestClient) -> None:
    claims = OIDCClaims(sub="u", preferred_username="u", roles=["memory-editor"], exp=0)
    assert has_manager_access(claims, get_settings())
    session = _as(client, "memory-editor")
    assert session.get("/memory").status_code == 200
    for path in ("/settings", "/users", "/addons", "/person-requests"):
        assert session.get(path).status_code == 403, path


def test_nobody_signed_in_is_sent_to_the_sign_in(client: TestClient) -> None:
    client.cookies.clear()
    assert client.get("/memory").headers["location"].startswith("/auth/login")


@pytest.mark.parametrize("path", _POSTS)
@pytest.mark.parametrize("csrf", [None, "", "another-token"])
def test_every_change_needs_the_csrf_token(
    client: TestClient, memory: FakeMemory, path: str, csrf: str | None
) -> None:
    data = _new()
    del data["pk_csrf"]
    if csrf is not None:
        data["pk_csrf"] = csrf
    assert _as(client, fresh=True).post(path, data=data).status_code == 403
    assert memory.writes() == []


@pytest.mark.parametrize(
    "broken",
    [{"key": ""}, {"key": "not-a-key"}, {"extra": "1"}, {"text": "x" * 2001}],
)
def test_a_form_no_page_would_send_is_refused(
    client: TestClient, memory: FakeMemory, broken: dict[str, str]
) -> None:
    response = _as(client).post(f"{_COMPANY}/new", data={**_new(), **broken})
    assert response.status_code == 422
    assert memory.calls == []


def test_a_field_sent_twice_is_refused(client: TestClient, memory: FakeMemory) -> None:
    body = "&".join(f"{k}={v}" for k, v in _new("a").items()) + "&text=b"
    response = _as(client).post(
        f"{_COMPANY}/new", content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 422
    assert memory.calls == []


@pytest.mark.parametrize(
    "path",
    ["/memory/scopes/a%22b", "/memory/scopes/" + "x" * 65, f"{_COMPANY}/entries/1/edit",
     f"{_COMPANY}/suggestions/..%2f/accept"],
)  # fmt: skip
def test_an_id_of_another_shape_names_nothing(
    client: TestClient, memory: FakeMemory, path: str
) -> None:
    assert _as(client).get(path).status_code == 404
    assert memory.calls == []


def test_every_call_carries_the_exchanged_token_and_the_correlation_id(
    client: TestClient, memory: FakeMemory
) -> None:
    _as(client).get(_COMPANY, headers={CORRELATION_HEADER: "abc-123"})
    assert {t for t, _cid in memory.exchanged} == {TOKEN}
    for _method, url, headers, _body in memory.calls:
        assert url.startswith(f"{BASE}/api/shared/scopes")
        assert headers["Authorization"] == f"Bearer memory-token-of-{_ME}"
        assert headers[CORRELATION_HEADER] == "abc-123"


# -- reading -----------------------------------------------------------------------------------


def test_the_overview_shows_company_teams_as_a_tree_and_what_waits(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.four_eyes = True
    # "Innendienst" is technical and no team: its child hangs under the sales team.
    memory.add_team("t-desk", "Kundendienst", "/Vertrieb/Innendienst/Kundendienst")
    memory.add_team("t-site", "Baustelle", "/Baustelle")
    memory.add_team("t-hall", "Halle", "/Technik/Halle")
    memory.add_team("t-desk-b", "Vertrieb Süd", "/Vertrieb Süd")
    memory.add_team("t-head", "Zentrale", "/Zentrale")
    memory.suggest("company", "Eins")
    memory.suggest(SALES, "Zwei")
    soup = _soup(_as(client).get("/memory"))
    tree = _one(soup, "#memory-team-tree")
    top = [li.select_one("a").text for li in tree.find_all("li", recursive=False)]  # type: ignore[union-attr]
    assert top == ["Baustelle", "Halle", "Vertrieb", "Vertrieb Süd", "Zentrale"]
    sales = tree.find_all("li", recursive=False)[2]
    below = sales.select_one("ul").select("a")  # type: ignore[union-attr]
    assert [a.text for a in below] == ["Kundendienst"]
    assert "1 waiting" in sales.text and "1 person may edit" in sales.text
    text = soup.select_one("#pk-main").get_text(" ", strip=True)  # type: ignore[union-attr]
    assert "2 waiting" in text
    assert "Every change waits until another person with this right confirms it." in text
    assert "No page shows you or an administrator the memory of a person" in text


def test_without_four_eyes_the_overview_says_that_a_change_counts_at_once(
    client: TestClient,
) -> None:
    text = _as(client).get("/memory").text
    assert "A change counts as soon as you save it." in text
    assert "Nothing waits" in text


def test_a_company_that_is_off_is_no_link_and_has_no_page(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.company_on = False
    session = _as(client)
    body = session.get("/memory").text
    assert f'href="{_COMPANY}"' not in body and "reach no model" in body
    response = session.get(_COMPANY)
    assert response.status_code == 404
    assert "The memory of the company is switched off" in response.text


def test_teams_that_are_off_are_not_taken_for_no_teams(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.teams_on = False
    session = _as(client)
    body = session.get("/memory").text
    assert "The memory of teams is switched off." in body and "There is no team." not in body
    for path in (_TEAM, f"{_TEAM}/new", f"{_TEAM}/editors"):
        response = session.get(path)
        assert response.status_code == 404
        assert "The memory of teams is switched off" in response.text, path
    memory.teams_on, memory.teams = True, []
    body = session.get("/memory").text
    assert "There is no team." in body and "switched off" not in body


def test_a_scope_groups_its_entries_and_shows_what_is_used(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.add_entry("company", "Fakt eins", kind="fact", data_class="public")
    memory.add_entry("company", "Regel eins")
    memory.add_entry("company", "Bindend eins", binding=True, data_class="confidential")
    soup = _soup(_as(client).get(_COMPANY))
    for group, text in (("binding", "Bindend eins"), ("rule", "Regel eins"),
                        ("fact", "Fakt eins")):  # fmt: skip
        section = _one(soup, f"section[aria-labelledby=memory-group-{group}]")
        assert [p.text for p in section.select("li > p")] == [text]
    assert "3 of 100" in _one(soup, "#memory-used-entries").get_text(" ", strip=True)
    assert "31 of 6,000" in _one(soup, "#memory-used-characters").get_text(" ", strip=True)
    bars = soup.select("progress")
    assert [(b["value"], b["max"]) for b in bars] == [("3", "100"), ("31", "6000")]
    assert all(soup.find(id=b["aria-labelledby"]) for b in bars)
    main = soup.select_one("#pk-main").text  # type: ignore[union-attr]
    assert "Goes to every model, also in the cloud." in main
    assert "as a rule those in-house." in main
    # The company has no editors of its own to name.
    assert "editors" not in str(soup.select_one("#pk-main"))


def test_a_team_names_its_editors_and_the_end_of_their_right(client: TestClient) -> None:
    text = _soup(_as(client).get(_TEAM)).get_text(" ", strip=True)
    assert "Ben Huber" in text and "as long as they are members" in text


def test_the_history_shows_every_version_with_author_and_second_person(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Angebote gelten 20 Tage.", author=None)
    memory._version(  # noqa: SLF001
        "company", entry, {"text": "Angebote gelten 30 Tage.", "kind": "rule", "binding": True,
                           "data_class": "internal"}, "u-anna", _ME,
    )  # fmt: skip
    soup = _soup(_as(client).get(f"{_COMPANY}/entries/{entry}/history"))
    newest, first = soup.select("ol article")
    assert "Version 2" in newest.text and "In effect" in newest.text
    assert _one(newest, "ins").text == "30"
    assert [d.text.strip() for d in newest.select("dd")] == ["Anna Berger", "you"]
    assert [d.text.strip() for d in first.select("dd")] == [
        "a person who is no longer known", "none on record",
    ]  # fmt: skip


def test_a_name_the_account_may_not_look_up_is_a_neutral_text(
    client: TestClient, memory: FakeMemory, keycloak: FakeKeycloak
) -> None:
    memory.suggest("company", "Idee")
    for roles in (("memory-editor",), ("memory-editor", "papaia-admin")):
        keycloak.allowed = False
        body = _as(client, *roles).get("/memory/inbox").text
        assert "a person whose name your account may not see" in body
        assert "u-ben" not in body
    # Without the identity role Keycloak is not even asked.
    keycloak.calls.clear()
    _as(client, "memory-editor").get("/memory/inbox")
    assert keycloak.calls == []


def test_the_inbox_collects_ideas_and_changes_of_every_scope(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.four_eyes = True
    entry = memory.add_entry(SALES, "Angebote gelten 30 Tage.")
    memory.suggest("company", "Herkunft nennen.")
    memory.suggest(SALES, "Angebote gelten 14 Tage.", sub="u-anna", source="change", entry=entry,
                   data_class="public")  # fmt: skip
    soup = _soup(_as(client).get("/memory/inbox"))
    idea = _one(soup, "section[aria-labelledby=memory-ideas] article")
    assert "Company" in idea.text and "Ben Huber" in idea.text
    change = _one(soup, "section[aria-labelledby=memory-changes] article")
    assert _one(change, "del").text == "30" and _one(change, "ins").text == "14"
    # What differs besides the text is said in words.
    assert "Data class changed" in change.text and "Anna Berger" in change.text


def test_one_scope_that_cannot_be_read_does_not_empty_the_inbox(
    client: TestClient, memory: FakeMemory, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory.suggest("company", "Herkunft nennen.")
    memory.suggest(SALES, "Messe im Februar.")
    read = sm.read

    def partly(caller: sm.Caller, scope: str) -> sm.Scope:
        if scope == SALES:
            raise sm.Refusal("unavailable")
        return read(caller, scope)

    monkeypatch.setattr(ui_memory.sm, "read", partly)
    response = _as(client).get("/memory/inbox")
    assert response.status_code == 200
    assert "Herkunft nennen." in response.text
    assert "Missing here: Vertrieb." in response.text


# -- a new entry -------------------------------------------------------------------------------


def test_a_new_entry_sends_what_was_chosen_and_says_that_it_counts(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    session = _as(client)
    response = session.post(f"{_COMPANY}/new", data=_new("  Zeile\r\n eins ", "binding", "public"))
    soup = _follow(session, response)
    assert response.headers["location"] == _COMPANY
    assert "The entry is saved." in _notice(soup)
    [(method, path, headers, body)] = memory.writes()
    assert (method, path) == ("POST", "/api/shared/scopes/company/entries")
    assert headers["Idempotency-Key"] == f'"{_KEY}"' and "If-Match" not in headers
    assert body == {"text": "Zeile eins", "kind": "rule", "binding": True, "data_class": "public"}
    # The notice belongs to one visit.
    assert _soup(session.get(_COMPANY)).select("#memory-notice") == []
    [entry] = _entries(config_dir)
    created = memory.current("company")[0]["id"]
    assert (entry["action"], entry["result"], entry["target"]) == (
        "memory.entry_create", "ok", f"company/{created}",
    )  # fmt: skip


@pytest.mark.parametrize(
    ("group", "sent"),
    [("binding", ("rule", True)), ("rule", ("rule", False)), ("fact", ("fact", False))],
)
def test_the_kind_is_one_choice_for_two_fields(
    client: TestClient, memory: FakeMemory, group: str, sent: tuple[str, bool]
) -> None:
    _as(client).post(f"{_COMPANY}/new", data=_new(group=group))
    body = memory.writes()[0][3]
    assert (body["kind"], body["binding"]) == sent


def test_the_form_shows_the_line_the_model_reads(client: TestClient, memory: FakeMemory) -> None:
    entry = memory.add_entry(SALES, "Nur [intern] sprechen.", binding=True)
    soup = _soup(_as(client).get(f"{_TEAM}/entries/{entry}/edit"))
    line = _one(soup, "#memory-preview code").text
    assert line == "- (team Vertrieb, binding) Nur (intern) sprechen."
    assert _one(soup, "#memory-form")["data-source"] == "team Vertrieb"


def test_a_missing_or_long_text_comes_back_without_a_call(
    client: TestClient, memory: FakeMemory
) -> None:
    session = _as(client)
    for text, message in (("  ", "Enter the text"), ("ä" * 501, "has 501 characters")):
        response = session.post(f"{_COMPANY}/new", data=_new(text))
        assert response.status_code == 422
        soup = _soup(response)
        link = _one(soup, "#memory-errors a")
        assert message in link.text and link["href"] == "#text"
        field = _one(soup, "#text")
        assert field["aria-invalid"] == "true" and "text-error" in str(field["aria-describedby"])
        assert _values(soup)["key"] == _KEY
    assert memory.writes() == []
    session.post(f"{_COMPANY}/new", data=_new("ä" * 500))
    assert memory.texts("company") == ["ä" * 500]


def test_a_choice_no_form_offers_is_refused(client: TestClient, memory: FakeMemory) -> None:
    response = _as(client).post(f"{_COMPANY}/new", data=_new("x", "law", "special"))
    links = {a["href"]: a.text for a in _soup(response).select("#memory-errors a")}
    assert links == {"#group-1": "Choose one of the kinds.",
                     "#data_class-1": "Choose one of the data classes."}  # fmt: skip
    assert memory.writes() == []


@pytest.mark.parametrize(
    ("text", "status", "message"),
    [
        ("Anna hat die Diagnose Grippe.", 422, "something about health"),
        ("Passwort: 1234", 422, "a password, a key"),
        ("Ben ist faul.", 422, "judges a person"),
        ("unsichtbar\u200b", 422, "characters nobody can see"),
    ],
)
def test_a_refused_text_is_explained_and_stays_in_the_form(
    client: TestClient, memory: FakeMemory, config_dir: Path, text: str, status: int, message: str
) -> None:
    response = _as(client).post(f"{_COMPANY}/new", data=_new(text, "fact", "public"))
    assert response.status_code == status
    soup = _soup(response)
    assert message in _one(soup, "#memory-errors a").text
    assert message in _one(soup, "#text-error").text
    sent = _values(soup)
    assert (sent["text"], sent["group"], sent["data_class"]) == (text, "fact", "public")
    assert memory.texts("company") == []
    assert _entries(config_dir)[0]["result"] == "refused"


@pytest.mark.parametrize("topic", [*sm.TOPICS, "weather"])
def test_every_topic_of_the_service_has_a_sentence(
    client: TestClient, memory: FakeMemory, topic: str
) -> None:
    memory_send = memory.send

    def send(method: str, *args: Any) -> tuple[int, bytes]:
        if method == "GET":
            return memory_send(method, *args)
        return 422, json.dumps({"status": 422, "code": "invalid",
                                "module_code": f"memory.topic.{topic}"}).encode()  # fmt: skip

    sm.use(sm.Wiring(base_url=BASE, send=send, exchange=memory.exchange))
    text = _one(_soup(_as(client).post(f"{_COMPANY}/new", data=_new())), "#text-error").text
    assert "Such statements are not kept" in text
    assert ("belongs to a topic that is not kept" in text) == (topic == "weather")
    assert topic == "weather" or "memory.topic" not in text


def test_no_room_left_is_explained_and_keeps_the_text(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.limits["entries"] = 1
    memory.add_entry("company", "Voll.")
    response = _as(client).post(f"{_COMPANY}/new", data=_new())
    soup = _soup(response)
    assert response.status_code == 422
    assert "There is no room left" in _problem(soup)
    assert _values(soup)["text"] == _SECRET_TEXT


def test_an_unchecked_text_waits_with_its_author(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    memory.judge_down = True
    session = _as(client)
    soup = _soup(response := session.post(f"{_COMPANY}/new", data=_new()))
    assert response.status_code == 503
    assert "that model does not answer right now" in _problem(soup)
    assert _entries(config_dir)[0]["result"] == "unavailable"
    memory.judge_down = False
    _follow(session, session.post(f"{_COMPANY}/new", data=_values(soup)))
    assert memory.texts("company") == [_SECRET_TEXT]


def test_a_lost_answer_and_the_same_form_again_change_once(
    client: TestClient, memory: FakeMemory
) -> None:
    session = _as(client)
    memory.lose_answer = True
    soup = _soup(response := session.post(f"{_COMPANY}/new", data=_new()))
    assert response.status_code == 503
    assert "Whether the last change was saved is not certain." in _problem(soup)
    memory.lose_answer = False
    assert _values(soup) == {k: v for k, v in _new().items()}
    again = _follow(session, session.post(f"{_COMPANY}/new", data=_values(soup)))
    assert "already saved" in _notice(again)
    assert memory.texts("company") == [_SECRET_TEXT]


def test_another_text_under_the_same_key_is_not_taken_for_the_first(
    client: TestClient, memory: FakeMemory
) -> None:
    session = _as(client)
    session.post(f"{_COMPANY}/new", data=_new("Erster Text"))
    soup = _soup(response := session.post(f"{_COMPANY}/new", data=_new("Zweiter Text")))
    assert response.status_code == 409
    assert "sent before with another text" in _problem(soup)
    sent = _values(soup)
    assert sent["text"] == "Zweiter Text" and sent["key"] != _KEY
    _follow(session, session.post(f"{_COMPANY}/new", data=sent))
    assert memory.texts("company") == ["Erster Text", "Zweiter Text"]


def test_with_four_eyes_a_new_entry_waits(client: TestClient, memory: FakeMemory) -> None:
    memory.four_eyes = True
    session = _as(client)
    assert "waits until another person" in session.get(f"{_COMPANY}/new").text
    soup = _follow(session, session.post(f"{_COMPANY}/new", data=_new()))
    assert "waits for a second person" in _notice(soup)
    assert memory.texts("company") == [] and len(memory.suggestions) == 1


# -- changing ----------------------------------------------------------------------------------


def test_a_change_sends_only_what_differs_against_the_version_seen(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.")
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/edit"
    form = _values(_soup(session.get(path)))
    soup = _follow(session, session.post(path, data={**form, "data_class": "public"}))
    assert "The change is saved." in _notice(soup)
    [(_m, url, headers, body)] = memory.writes()
    assert url == f"/api/shared/scopes/company/entries/{entry}/update"
    assert headers["If-Match"] == f'"{entry}-1"'
    # The text did not change, so no model has to check it again.
    assert body == {"data_class": "public"}


def test_a_change_from_a_binding_rule_to_a_fact_sends_both_fields(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.", binding=True)
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/edit"
    form = _values(_soup(session.get(path)))
    session.post(path, data={**form, "group": "fact", "text": "Neu."})
    assert memory.writes()[0][3] == {"kind": "fact", "binding": False, "text": "Neu."}


def test_nothing_changed_is_no_new_version(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    entry = memory.add_entry("company", "Alt.")
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/edit"
    form = _values(_soup(session.get(path)))
    assert "You changed nothing" in _notice(_follow(session, session.post(path, data=form)))
    assert memory.writes() == [] and _entries(config_dir) == []


def test_a_stale_change_shows_the_new_state_and_keeps_the_typed_text(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    entry = memory.add_entry("company", "Alt.")
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/edit"
    form = _values(_soup(session.get(path)))
    memory._version(  # noqa: SLF001
        "company", entry, {"text": "Von Anna.", "kind": "fact", "binding": False,
                           "data_class": "public"}, "u-anna", None,
    )  # fmt: skip
    soup = _soup(response := session.post(path, data={**form, "text": "Von mir."}))
    assert response.status_code == 412
    assert "Somebody changed this entry" in _problem(soup)
    current = _one(soup, "#memory-current").text
    assert "Von Anna." in current and "Fact" in current
    sent = _values(soup)
    assert (sent["text"], sent["etag"], sent["seen_text"]) == (
        "Von mir.", f'"{entry}-2"', "Von Anna.",
    )  # fmt: skip
    assert sent["key"] != form["key"]
    assert memory.texts("company") == ["Von Anna."]
    # Saving now is a decision about the new state.
    _follow(session, session.post(path, data=sent))
    assert memory.texts("company") == ["Von mir."]
    assert [e["result"] for e in _entries(config_dir)] == ["conflict", "ok"]


def test_a_change_repeated_after_a_lost_answer_is_not_stale(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.")
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/edit"
    form = {**_values(_soup(session.get(path))), "text": "Neu."}
    memory.lose_answer = True
    soup = _soup(session.post(path, data=form))
    memory.lose_answer = False
    again = _values(soup)
    assert again == form
    assert "already saved" in _notice(_follow(session, session.post(path, data=again)))
    assert len(memory.versions[("company", entry)]) == 2


def test_a_text_for_an_entry_withdrawn_meanwhile_can_become_a_new_one(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.")
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/edit"
    form = _values(_soup(session.get(path)))
    memory._version("company", entry, memory.current("company")[0], "u-anna", None, True)  # noqa: SLF001
    soup = _soup(response := session.post(path, data={**form, "text": "Von mir."}))
    assert response.status_code == 404
    assert "save it as a new entry" in _problem(soup)
    assert _one(soup, "#memory-form form")["action"] == f"{_COMPANY}/new"
    sent = _values(soup)
    assert "etag" not in sent and sent["text"] == "Von mir."
    _follow(session, session.post(f"{_COMPANY}/new", data=sent))
    assert memory.texts("company") == ["Von mir."]


def test_a_second_change_of_a_waiting_entry_is_warned_about(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.")
    memory.suggest("company", "Neu.", source="change", entry=entry)
    session = _as(client)
    assert "already waits" in session.get(f"{_COMPANY}/entries/{entry}/edit").text
    assert "A change waits" in session.get(_COMPANY).text


# -- withdrawing -------------------------------------------------------------------------------


def test_an_entry_is_withdrawn_after_a_question(client: TestClient, memory: FakeMemory) -> None:
    entry = memory.add_entry("company", "Weg damit.")
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/withdraw"
    page = _soup(session.get(path))
    assert "Weg damit." in page.text and memory.writes() == []
    etag = str(_one(page, "input[name=etag]")["value"])
    soup = _follow(session, session.post(path, data=_form(etag=etag)))
    assert "No model receives it any more." in _notice(soup)
    [(_m, url, headers, body)] = memory.writes()
    assert url.endswith(f"/entries/{entry}/withdraw") and headers["If-Match"] == etag
    assert body == {} and memory.texts("company") == []


def test_a_stale_withdrawal_asks_again_about_the_new_state(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.")
    memory._version("company", entry, {**memory.current("company")[0], "text": "Neu."}, "u-anna",  # noqa: SLF001
                    None)  # fmt: skip
    session, path = _as(client), f"{_COMPANY}/entries/{entry}/withdraw"
    soup = _soup(response := session.post(path, data=_form(etag=f'"{entry}-1"')))
    assert response.status_code == 412
    assert "Neu." in soup.text and "Somebody changed this entry" in _problem(soup)
    assert _one(soup, "input[name=etag]")["value"] == f'"{entry}-2"'
    assert _one(soup, "#pk-main input[name=key]")["value"] != _KEY
    assert memory.texts("company") == ["Neu."]


@pytest.mark.parametrize("etag", ["", 'x"\r\nX-Evil: 1', "*"])
def test_a_version_of_another_shape_never_becomes_a_header(
    client: TestClient, memory: FakeMemory, etag: str
) -> None:
    entry = memory.add_entry("company", "Alt.")
    response = _as(client).post(f"{_COMPANY}/entries/{entry}/withdraw", data=_form(etag=etag))
    assert response.status_code == 422
    assert memory.writes() == [] and memory.texts("company") == ["Alt."]


# -- deciding ----------------------------------------------------------------------------------


def _button_form(soup: BeautifulSoup, action: str) -> dict[str, str]:
    form = _one(soup, f'form[action="{action}"]')
    return {str(i["name"]): str(i["value"]) for i in form.select("input")}


@pytest.mark.parametrize(("page", "back"), [("/memory/inbox", "/memory/inbox"),
                                            (_COMPANY, _COMPANY)])  # fmt: skip
def test_an_idea_is_taken_over_from_either_list(
    client: TestClient, memory: FakeMemory, config_dir: Path, page: str, back: str
) -> None:
    idea = memory.suggest("company", "Herkunft nennen.")
    session, path = _as(client), f"{_COMPANY}/suggestions/{idea}/accept"
    response = session.post(path, data=_button_form(_soup(session.get(page)), path))
    assert response.headers["location"] == back
    assert "The suggestion is taken over." in _notice(_follow(session, response))
    assert memory.writes()[0][3] == {}
    assert memory.texts("company") == ["Herkunft nennen."] and memory.suggestions == []
    [entry] = _entries(config_dir)
    assert (entry["action"], entry["params"]) == ("memory.suggestion_accept", {"changed": False})


def test_an_idea_can_be_changed_and_taken_over(client: TestClient, memory: FakeMemory) -> None:
    idea = memory.suggest(SALES, "Herkunft nennen.")
    session, path = _as(client), f"{_TEAM}/suggestions/{idea}/accept"
    form = _values(_soup(session.get(path)))
    session.post(path, data={**form, "text": "Holz: Herkunft nennen.", "group": "binding"})
    assert memory.writes()[0][3] == {
        "text": "Holz: Herkunft nennen.", "kind": "rule", "binding": True,
    }  # fmt: skip
    assert memory.texts(SALES) == ["Holz: Herkunft nennen."]


def test_with_four_eyes_a_taken_idea_waits_for_somebody_else(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.four_eyes = True
    idea = memory.suggest("company", "Herkunft nennen.")
    session, path = _as(client), f"{_COMPANY}/suggestions/{idea}/accept"
    form = _button_form(_soup(session.get(_COMPANY)), path)
    assert "waits for a second person" in _notice(_follow(session, session.post(path, data=form)))
    [waiting] = memory.suggestions
    assert waiting["source"] == "change" and waiting["from"] == _ME


def test_an_idea_decided_meanwhile_keeps_the_typed_text(
    client: TestClient, memory: FakeMemory
) -> None:
    idea = memory.suggest("company", "Herkunft nennen.")
    session, path = _as(client), f"{_COMPANY}/suggestions/{idea}/accept"
    form = _values(_soup(session.get(path)))
    memory.suggestions.clear()
    soup = _soup(response := session.post(path, data={**form, "text": "Von mir."}))
    assert response.status_code == 404
    assert "Somebody decided on this suggestion" in _problem(soup)
    assert _values(soup)["text"] == "Von mir."
    assert _one(soup, "#memory-form form")["action"] == f"{_COMPANY}/new"


def test_a_change_is_confirmed_by_a_second_person(client: TestClient, memory: FakeMemory) -> None:
    memory.four_eyes = True
    entry = memory.add_entry("company", "Alt.")
    change = memory.suggest("company", "Neu.", sub="u-anna", source="change", entry=entry)
    session, path = _as(client), f"{_COMPANY}/suggestions/{change}/accept"
    soup = _soup(session.get("/memory/inbox"))
    # Confirmed as it is: the page offers no way to change it, also not by its address.
    assert f'href="{path}"' not in str(soup)
    assert session.get(path).status_code == 404
    response = session.post(path, data=_button_form(soup, path))
    assert "The change is confirmed" in _notice(_follow(session, response))
    assert memory.versions[("company", entry)][-1]["approved_by"] == _ME


@pytest.mark.parametrize("four_eyes", [True, False])
def test_an_own_change_cannot_be_confirmed_and_says_why(
    client: TestClient, memory: FakeMemory, config_dir: Path, four_eyes: bool
) -> None:
    memory.four_eyes = four_eyes
    entry = memory.add_entry("company", "Alt.")
    change = memory.suggest("company", "Neu.", sub=_ME, source="change", entry=entry)
    session, path = _as(client), f"{_COMPANY}/suggestions/{change}/accept"
    card = _one(_soup(session.get("/memory/inbox")), "article:has(del)")
    assert "You proposed this change yourself" in card.text and card.select("form") == []
    assert ("take it back and make it again" in card.text) is not four_eyes
    # Sent anyway: papaia-memory refuses it, and the list says why.
    response = session.post(path, data=_form(back="inbox", source="change"))
    assert response.status_code == 403
    assert "Another person with the role memory-editor" in _problem(_soup(response))
    assert memory.texts("company") == ["Alt."]
    assert _entries(config_dir)[0]["result"] == "denied"


def test_a_change_of_an_entry_that_moved_on_cannot_be_confirmed(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Alt.")
    change = memory.suggest("company", "Neu.", sub="u-anna", source="change", entry=entry)
    memory._version("company", entry, {**memory.current("company")[0], "text": "Weiter."},  # noqa: SLF001
                    "u-ben", None)  # fmt: skip
    session, path = _as(client), f"{_COMPANY}/suggestions/{change}/accept"
    response = session.post(path, data=_form(back="scope", source="change"))
    assert response.status_code == 412
    assert "Reject it and make the change again" in _problem(_soup(response))
    memory._version("company", entry, memory.current("company")[0], "u-ben", None, True)  # noqa: SLF001
    card = _one(_soup(session.get("/memory/inbox")), "article.pk-card:has(.pk-alert)")
    assert "withdrawn in the meantime" in card.text and card.select("form") == []


@pytest.mark.parametrize(("author", "advice", "button"), [
    ("u-anna", "Reject it; it can be proposed again", "Reject"),
    (_ME, "Take it back and make it again", "Take back"),
])  # fmt: skip
@pytest.mark.parametrize("withdraws", [True, False])
def test_an_outdated_change_says_so_before_the_click(
    client: TestClient, memory: FakeMemory, author: str, advice: str, button: str, withdraws: bool
) -> None:
    memory.four_eyes = True
    entry = memory.add_entry("company", "Alt.")
    memory.suggest("company", "Neu.", sub=author, source="change", entry=entry,
                   withdraws=withdraws)  # fmt: skip
    session = _as(client)
    assert "can no longer be confirmed" not in session.get("/memory/inbox").text
    memory._version("company", entry, {**memory.current("company")[0], "text": "Weiter."},  # noqa: SLF001
                    "u-ben", None)  # fmt: skip
    for page in ("/memory/inbox", _COMPANY):
        card = _one(_soup(session.get(page)), "article:has(.pk-alert)")
        assert advice in card.text
        # No confirmation is offered, and no reason that no longer counts.
        assert card.select("form") == [] and "has to confirm it" not in card.text
        assert card.select_one("a.pk-btn").text.startswith(button)  # type: ignore[union-attr]


def test_a_withdrawal_that_waits_is_shown_as_one(client: TestClient, memory: FakeMemory) -> None:
    entry = memory.add_entry("company", "Weg.")
    memory.suggest("company", "Weg.", sub="u-anna", source="change", entry=entry, withdraws=True)
    card = _one(_soup(_as(client).get(_COMPANY)), "section[aria-labelledby=memory-waiting] article")
    assert "Withdrawal" in card.text and "The entry is to be withdrawn:" in card.text


def test_rejecting_asks_first(client: TestClient, memory: FakeMemory, config_dir: Path) -> None:
    idea = memory.suggest("company", "Unsinn.")
    session, path = _as(client), f"{_COMPANY}/suggestions/{idea}/reject"
    soup = _soup(session.get(f"{path}?back=inbox"))
    assert "Reject this suggestion?" in soup.text and len(memory.suggestions) == 1
    response = session.post(path, data=_button_form(soup, path))
    assert response.headers["location"] == "/memory/inbox"
    assert "rejected and removed" in _notice(_follow(session, response))
    assert memory.suggestions == []
    assert _entries(config_dir)[0]["action"] == "memory.suggestion_reject"


def test_an_own_change_is_taken_back(client: TestClient, memory: FakeMemory) -> None:
    change = memory.suggest("company", "Neu.", sub=_ME, source="change")
    session, path = _as(client), f"{_COMPANY}/suggestions/{change}/reject"
    soup = _soup(session.get(path))
    assert "Take back your change?" in soup.text
    response = session.post(path, data=_button_form(soup, path))
    assert response.headers["location"] == _COMPANY
    assert "Your change is taken back." in _notice(_follow(session, response))


def test_a_decision_somebody_else_made_first_is_said_on_the_list(
    client: TestClient, memory: FakeMemory
) -> None:
    session = _as(client)
    for action in ("accept", "reject"):
        response = session.post(f"{_COMPANY}/suggestions/{_S}/{action}", data=_form(back="inbox"))
        assert response.status_code == 404
        assert "already decided or withdrawn" in _problem(_soup(response))


# -- who may edit a team -----------------------------------------------------------------------


def _names_in(soup: BeautifulSoup) -> list[str]:
    return [p.text for p in soup.select("#memory-named-list p.font-semibold")]


def test_somebody_is_searched_and_named(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    session = _as(client, fresh=True)
    soup = _soup(session.get(f"{_TEAM}/editors?q=anna"))
    assert _names_in(soup) == ["Ben Huber"]
    # A group whose name only begins like the team's is another group.
    assert "Not a member of this team" in soup.text
    form = _button_form(soup, f"{_TEAM}/editors/add")
    assert form["person"] == "u-anna"
    response = session.post(f"{_TEAM}/editors/add", data=form)
    soup = _follow(session, response)
    assert "may edit this team from now on" in _notice(soup)
    assert memory.editors[SALES] == ["u-anna", "u-ben"]
    [(method, path, headers, body)] = memory.writes()
    assert (method, path) == ("PUT", f"/api/shared/scopes/{SALES}/editors")
    assert body == {"editors": ["u-anna", "u-ben"]}
    assert headers["Idempotency-Key"] == f'"{form["key"]}"'
    [entry] = _entries(config_dir)
    assert (entry["action"], entry["target"], entry["params"]) == (
        "memory.editor_add", SALES, {"person": "u-anna"},
    )  # fmt: skip


def test_a_member_of_a_group_below_is_a_member(client: TestClient) -> None:
    soup = _soup(_as(client, fresh=True).get(f"{_TEAM}/editors?q=ben"))
    assert "Not a member of this team" not in soup.text
    assert soup.select(f'form[action="{_TEAM}/editors/add"]') == []


def test_a_disabled_account_is_found_but_not_offered(
    client: TestClient, memory: FakeMemory
) -> None:
    session = _as(client, fresh=True)
    soup = _soup(session.get(f"{_TEAM}/editors?q=carla"))
    assert "Account disabled" in soup.text
    assert soup.select(f'form[action="{_TEAM}/editors/add"]') == []
    for person in ("u-carla", "u-nobody", "../x"):
        response = session.post(f"{_TEAM}/editors/add", data=_form(person=person))
        assert response.status_code == 422
    assert memory.writes() == []


def test_naming_needs_a_fresh_sign_in_and_removing_does_not(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    session = _as(client)
    page = session.get(f"{_TEAM}/editors?q=anna").text
    assert f"/auth/step-up?next={_TEAM}/editors" in page and "memory-search" not in page
    response = session.post(f"{_TEAM}/editors/add", data=_form(person="u-anna"))
    assert response.status_code == 403
    assert memory.writes() == [] and _entries(config_dir)[0]["result"] == "refused"
    soup = _soup(session.get(f"{_TEAM}/editors"))
    form = _button_form(soup, f"{_TEAM}/editors/remove")
    gone = _follow(session, session.post(f"{_TEAM}/editors/remove", data=form))
    assert "may no longer edit" in _notice(gone) and "Nobody is named." in gone.text
    assert memory.editors[SALES] == []


def test_an_editor_may_ask_for_a_fresh_sign_in(client: TestClient) -> None:
    response = _as(client, "memory-editor").get(f"/auth/step-up?next={_TEAM}/editors")
    assert response.status_code == 302 and "prompt=login" in response.headers["location"]


def test_without_the_right_to_look_persons_up_only_removing_is_left(
    client: TestClient, memory: FakeMemory, keycloak: FakeKeycloak
) -> None:
    session = _as(client, "memory-editor", fresh=True)
    soup = _soup(session.get(f"{_TEAM}/editors?q=anna"))
    assert soup.select("#memory-no-search") and "Account u-ben" in soup.text
    response = session.post(f"{_TEAM}/editors/add", data=_form(person="u-anna"))
    assert response.status_code == 422 and keycloak.calls == []
    session.post(f"{_TEAM}/editors/remove", data=_form(person="u-ben"))
    assert memory.editors[SALES] == []


def test_naming_twice_or_removing_nobody_changes_nothing(
    client: TestClient, memory: FakeMemory
) -> None:
    session = _as(client, fresh=True)
    response = session.post(f"{_TEAM}/editors/add", data=_form(person="u-ben"))
    assert "may already edit" in _notice(_follow(session, response))
    session.post(f"{_TEAM}/editors/remove", data=_form(person="u-anna"))
    assert memory.writes() == [] and memory.editors[SALES] == ["u-ben"]


@pytest.mark.parametrize("action", ["add", "remove"])
def test_what_is_no_account_is_refused_and_reaches_no_audit_entry(
    client: TestClient, memory: FakeMemory, config_dir: Path, action: str
) -> None:
    response = _as(client, fresh=True).post(
        f"{_TEAM}/editors/{action}", data=_form(person="free text\nof somebody")
    )
    assert response.status_code == 422 and memory.writes() == []
    assert _entries(config_dir) == []


def test_a_full_list_takes_nobody_more(client: TestClient, memory: FakeMemory) -> None:
    memory.editors[SALES] = [f"u-{n:02d}" for n in range(50)]
    response = _as(client, fresh=True).post(
        f"{_TEAM}/editors/add", data=_form(person="u-anna")
    )
    assert response.status_code == 422
    assert "At most 50 persons" in _problem(_soup(response)) and memory.writes() == []


def test_the_company_has_no_editors_to_name(client: TestClient, memory: FakeMemory) -> None:
    session = _as(client, fresh=True)
    assert session.get(f"{_COMPANY}/editors").status_code == 404
    response = session.post(f"{_COMPANY}/editors/add", data=_form(person="u-anna"))
    assert response.status_code == 404 and memory.writes() == []


def test_a_search_keycloak_does_not_answer_says_so(
    client: TestClient, keycloak: FakeKeycloak
) -> None:
    keycloak.allowed = False
    response = _as(client, fresh=True).get(f"{_TEAM}/editors?q=anna")
    assert response.status_code == 200 and "The search does not work right now" in response.text


# -- while the service cannot be used ----------------------------------------------------------


def test_with_the_profile_off_every_page_explains_how_to_switch_it_on(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    (config_dir / ".env").write_text("COMPOSE_PROFILES=rag\n", encoding="utf-8")
    session = _as(client)
    for path in _GETS:
        response = session.get(path)
        assert response.status_code == 200, path
        assert "papaia-ctl setup --memory" in response.text, path
    assert memory.calls == []


def _refused(error_class: ErrorClass) -> Any:
    def exchange(token: str, cid: str) -> str:
        raise ExchangeError(error_class, "test", audience=sm.AUDIENCE, correlation_id=cid)

    return exchange


@pytest.mark.parametrize(
    ("answer", "status", "heading"),
    [
        (httpx.ConnectError("no route to papaia-memory"), 503, "The memory service does not"),
        ((503, b'{"status": 503, "code": "maintenance"}'), 503, "The memory service does not"),
        ((200, b"<html>proxy</html>"), 503, "The memory service does not"),
        ((200, b'{"four_eyes": "yes"}'), 503, "The memory service does not"),
        ((403, b'{"status": 403, "code": "forbidden"}'), 403, "You may not edit the memory yet"),
        ((401, b'{"status": 401, "code": "unauthorized"}'), 403, "Your sign-in could not be"),
    ],
)
def test_a_service_that_cannot_answer_is_explained(
    client: TestClient, memory: FakeMemory, answer: Any, status: int, heading: str
) -> None:
    memory.fail = answer
    session = _as(client)
    for path in _GETS:
        response = session.get(path)
        assert response.status_code == status, path
        assert heading in _one(_soup(response), "#memory-state-title").text
    response = session.post(f"{_COMPANY}/new", data=_new())
    assert response.status_code == status
    assert _values(_soup(response))["text"] == _SECRET_TEXT


@pytest.mark.parametrize(
    ("error_class", "status", "text"),
    [
        (ErrorClass.INVALID_INPUT, 502, "papaia-ctl realm sync"),
        (ErrorClass.FORBIDDEN_OR_NOT_FOUND, 502, "papaia-ctl realm sync"),
        (ErrorClass.IDENTITY_REVOKED, 403, "Sign out and in again."),
        (ErrorClass.UPSTREAM_UNAVAILABLE, 503, "Reload the page in a moment."),
    ],
)
def test_a_token_that_cannot_be_exchanged_is_explained(
    client: TestClient, memory: FakeMemory, error_class: ErrorClass, status: int, text: str
) -> None:
    sm.use(sm.Wiring(base_url=BASE, send=memory.send, exchange=_refused(error_class)))
    response = _as(client).get("/memory")
    assert response.status_code == status and text in response.text
    assert memory.calls == []


def test_a_team_or_entry_that_is_gone_is_explained(client: TestClient) -> None:
    session = _as(client)
    assert "This memory does not exist" in session.get("/memory/scopes/t-gone").text
    response = session.get(f"{_COMPANY}/entries/{_E}/edit")
    assert response.status_code == 404
    assert "This entry does not exist any more" in response.text


# -- texts of others ---------------------------------------------------------------------------


def test_a_text_or_name_never_becomes_markup(
    client: TestClient, memory: FakeMemory, keycloak: FakeKeycloak
) -> None:
    keycloak.users["u-ben"]["firstName"] = _HOSTILE
    memory.teams[0]["name"] = _HOSTILE
    entry = memory.add_entry(SALES, _HOSTILE, author="u-ben")
    idea = memory.suggest(SALES, _HOSTILE)
    memory.suggest(SALES, f"**{_HOSTILE}**", source="change", entry=entry)
    session = _as(client, fresh=True)
    item = f"{_TEAM}/entries/{entry}"
    for path in ("/memory", "/memory/inbox", _TEAM, f"{item}/edit", f"{item}/history",
                 f"{item}/withdraw", f"{_TEAM}/suggestions/{idea}/accept",
                 f"{_TEAM}/suggestions/{idea}/reject", f"{_TEAM}/editors?q={_HOSTILE}",
                 f"{_TEAM}/editors?q=ben"):  # fmt: skip
        soup = _soup(response := session.get(path))
        assert response.status_code == 200, path
        assert "<img src=x" not in response.text and "alert(2)</script>" not in response.text, path
        assert soup.select("img[src=x]") == [] and _HOSTILE in soup.text, path
        assert " onclick=" not in response.text and " style=" not in response.text, path


def test_typed_markup_comes_back_as_text(client: TestClient, memory: FakeMemory) -> None:
    memory.judge_down = True
    response = _as(client).post(f"{_COMPANY}/new", data=_new(_HOSTILE))
    assert "<img src=x" not in response.text
    assert _values(_soup(response))["text"] == _HOSTILE


def test_the_text_of_the_service_s_error_is_not_shown(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.fail = (503, json.dumps({"status": 503, "code": _HOSTILE, "detail": "s3cret"}).encode())
    body = _as(client).get("/memory").text
    assert "s3cret" not in body and "alert(2)</script>" not in body


def test_no_page_may_be_kept_by_a_cache(client: TestClient, memory: FakeMemory) -> None:
    entry = memory.add_entry("company", "Alt.")
    session = _as(client)
    for path in ("/memory", _COMPANY, f"{_COMPANY}/entries/{entry}/edit"):
        assert session.get(path).headers["cache-control"] == "no-store"


def test_no_text_and_no_token_reaches_a_log_or_an_audit_row(
    client: TestClient, memory: FakeMemory, config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry = memory.add_entry("company", f"{_SECRET_TEXT} alt")
    idea = memory.suggest("company", f"{_SECRET_TEXT} Idee")
    session = _as(client, fresh=True)
    session.post(f"{_COMPANY}/new", data=_new())
    session.post(f"{_COMPANY}/new", data=_new(f"{_SECRET_TEXT} Diagnose"))
    path = f"{_COMPANY}/entries/{entry}"
    form = _values(_soup(session.get(f"{path}/edit")))
    session.post(f"{path}/edit", data={**form, "text": f"{_SECRET_TEXT} neu"})
    session.post(f"{path}/withdraw", data=_form(key=_KEY2, etag=f'"{entry}-2"'))
    session.post(f"{_COMPANY}/suggestions/{idea}/accept", data=_form())
    session.post(f"{_TEAM}/editors/add", data=_form(person="u-anna"))
    memory.fail = httpx.ConnectError(f"{_SECRET_TEXT} {TOKEN}")
    session.post(f"{_COMPANY}/new", data=_new())
    assert len(_entries(config_dir)) == 7
    log = (config_dir / "manager" / "audit.log").read_text(encoding="utf-8")
    outbox = kit_audit.outbox_path(str(config_dir)).read_bytes().decode("latin-1")
    for place in (caplog.text, log, outbox):
        assert "Zwiebelfisch" not in place
        assert TOKEN not in place and "memory-token-of" not in place


def test_every_attempt_is_one_valid_row_that_names_the_entry(
    client: TestClient, memory: FakeMemory, config_dir: Path
) -> None:
    session = _as(client)
    session.post(f"{_COMPANY}/new", data=_new(), headers={CORRELATION_HEADER: "abc-9"})
    session.post(f"{_COMPANY}/suggestions/{_S}/reject", data=_form(key=_KEY2))
    rows = [r for r in _rows(config_dir) if r["operation"].startswith("memory.")]
    created = memory.current("company")[0]["id"]
    assert [(r["operation"], r["result"], r["object_ref"], r["sub"]) for r in rows] == [
        ("memory.entry_create", "allowed", {"type": "memory_entry", "id": created}, _ME),
        ("memory.suggestion_reject", "error", {"type": "memory_entry", "id": _S}, _ME),
    ]
    assert rows[0]["correlation_id"] == "abc-9" == memory.writes()[0][2][CORRELATION_HEADER]
    for row in rows:
        validate_event(row)


# -- in German, and for everybody ----------------------------------------------------------------


def test_the_area_speaks_german(client: TestClient, memory: FakeMemory) -> None:
    memory.four_eyes = True
    entry = memory.add_entry("company", "Alt.", binding=True, author="u-anna", approved_by=_ME)
    memory.suggest("company", "Neu.", sub=_ME, source="change", entry=entry)
    session = _as(client, lang="de")
    body = " ".join(_soup(session.get(_COMPANY)).text.split())
    for text in ("Unternehmen", "Verbindlich", "Vorgaben", "Fakten", "Neuer Eintrag",
                 "Wartet auf eine Entscheidung", "Bestätigen muss sie eine andere Person",
                 "Vorgeschlagen von: Ihnen"):  # fmt: skip
        assert text in body, text
    assert "Gedächtnis" in session.get("/memory").text
    history = _soup(session.get(f"{_COMPANY}/entries/{entry}/history"))
    assert [d.text.strip() for d in history.select("dd")] == ["Anna Berger", "Ihnen"]


def test_every_field_and_button_has_a_name_and_ids_are_unique(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.four_eyes = True
    entry = memory.add_entry(SALES, "Alt.")
    memory.add_entry(SALES, "Noch eine.")
    idea = memory.suggest(SALES, "Idee.")
    memory.suggest(SALES, "Neu.", source="change", entry=entry)
    session = _as(client, fresh=True)
    for path in ("/memory", "/memory/inbox", _TEAM, f"{_TEAM}/new",
                 f"{_TEAM}/entries/{entry}/edit", f"{_TEAM}/suggestions/{idea}/reject",
                 f"{_TEAM}/editors?q=a"):  # fmt: skip
        main = _one(_soup(session.get(path)), "#pk-main")
        ids = [t["id"] for t in main.select("[id]")]
        assert len(ids) == len(set(ids)), path
        labelled = {label["for"] for label in main.select("label[for]")}
        for control in main.select("input:not([type=hidden]), textarea, select"):
            assert control["id"] in labelled, (path, control)
        for t in main.select("[aria-labelledby], [aria-describedby]"):
            for name in str(t.get("aria-labelledby") or t.get("aria-describedby")).split():
                assert main.find(id=name), (path, name)
        # Heard one after the other, buttons of a list still say what they are about.
        names = [b.get_text(" ", strip=True) for b in main.select("a.pk-btn, button.pk-btn")]
        assert len(names) == len(set(names)), (path, names)


# -- what came about by itself ----------------------------------------------------------------


def _hidden(form: Tag) -> dict[str, str]:
    return {str(i["name"]): str(i["value"]) for i in form.select("input[type=hidden]")}


def test_what_several_persons_said_waits_without_them_and_is_taken_over(
    client: TestClient, memory: FakeMemory
) -> None:
    item = memory.suggest(SALES, "Angebote stehen in Pipedrive.", sub=None, source="gathered",
                          kind="fact", data_class="confidential")
    http = _as(client)
    page = _soup(http.get(_TEAM))
    card = _one(page, f'[aria-labelledby="waiting-{item}"]')
    assert "Came about by itself" in card.text
    assert "who they were is not kept" in card.text and "Suggested by" not in card.text
    assert "UTC" not in card.text  # the service tells the day alone
    form = _one(card, f'form[action="{_TEAM}/suggestions/{item}/accept"]')
    assert http.post(form["action"], data=_hidden(form)).status_code == 303
    assert memory.texts(SALES) == ["Angebote stehen in Pipedrive."]


def test_a_contradiction_is_named_without_who_said_it(
    client: TestClient, memory: FakeMemory
) -> None:
    plain = memory.suggest(SALES, "Angebote gehen netto raus.", sub=None, source="gathered")
    other = memory.suggest(SALES, "Angebote stehen in Pipedrive.", sub=None, source="gathered",
                           contested=True)
    page = _soup(_as(client).get(_TEAM))
    said = "Another statement or an entry contradicts this."
    assert said in _one(page, f'[aria-labelledby="waiting-{other}"]').text
    assert said not in _one(page, f'[aria-labelledby="waiting-{plain}"]').text


def test_an_entry_that_came_by_itself_says_so_and_is_kept_with_one_click(
    client: TestClient, memory: FakeMemory
) -> None:
    entry = memory.add_entry("company", "Rechnungen gehen über DATEV.", kind="fact",
                             data_class="confidential", author=None, expires="2027-03-24")
    http = _as(client)
    row = _one(_soup(http.get("/memory/scopes/company")), f"#entry-{entry}")
    assert "Came about by itself, ends on" in row.text
    assert "2027" in _one(row, 'time[datetime="2027-03-24"]').text and "12:00" not in row.text
    history = http.get(f"/memory/scopes/company/entries/{entry}/history").text
    assert "nobody, it came about by itself" in history
    form = _one(row, f'form[action="/memory/scopes/company/entries/{entry}/keep"]')
    assert http.post(form["action"], data=_hidden(form)).status_code == 303
    row = _one(_soup(http.get("/memory/scopes/company")), f"#entry-{entry}")
    assert "Came about by itself" not in row.text and row.select('form[action$="/keep"]') == []


def test_a_suggestion_without_a_person_is_only_taken_from_the_gathering(
    client: TestClient, memory: FakeMemory
) -> None:
    memory.suggest(SALES, "Von niemandem.", sub=None)
    assert "Von niemandem." not in _as(client).get(_TEAM).text
