"""The audit entries of one module for auditors (`/audit?module=<id>`, WORK-P30) and the
workplace's page "Enable integrations" on the add-on page.

A module links its line "Audit log (in Manager)" to `/audit?module=<id>` (kit admin map,
entry `audit_log`, `filter: module`). The page shows what papaia-audit answers to the
auditor's own token for the module's audit source, pseudonymous; the manager's own log
stays the page without `module`, for administrators. The stand-ins are the realm's token
endpoint (tests/fake_audit.py) and papaia-audit's `GET /v1/events`.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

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
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-module-audit-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-module-audit-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_audit  # noqa: E402
from bs4 import BeautifulSoup  # noqa: E402
from fastapi import Request  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402
from papaia_kit.catalog import content_hash  # noqa: E402
from papaia_kit.exchange import ClientSecret, ExchangeClient  # noqa: E402

from app.auth.user_token import UserTokenUnavailable  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import module_audit, module_catalog  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import ui, ui_module_audit  # noqa: E402

_CSRF = "test-csrf-token-value"
_PAGE = "/audit?module=work"
_NEXT = "1796200000000.papaia-work.41"


def _event(seq: int, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "format": "papaia.audit/1",
        "time": f"2026-12-02T21:{seq % 60:02d}:05.123Z",
        "source_seq": seq,
        "correlation_id": f"00000000-0000-4000-8000-{seq:012d}",
        "writer": "papaia-work",
        "role": "server",
        "sub": "P-1A2B3C4D",
        "identity_kind": "person",
        "azp": "papaia-work",
        "catalog_id": "work.chat",
        "operation": "conversation.send",
        "effect": "send",
        "result": "allowed",
        "event": "operation",
        "client_ip": None,
        "source": "papaia-work",
        "seq": seq,
        "prev_hash": "sha256:" + "0" * 64,
        "hash": "sha256:" + "1" * 64,
    }
    body.update(extra)
    return body


class FakeEvents:
    """papaia-audit's `GET /v1/events`: answers from `events`, records every call."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.mode = "ok"  # ok | refuse | down | foreign | unavailable | plain
        self.events = [_event(43), _event(42)]
        self.next_page_token: str | None = _NEXT

    def get(self, url: str, headers: Mapping[str, str]) -> tuple[int, str, bytes]:
        self.calls.append({"url": url, "headers": dict(headers)})
        if urlsplit(url).path != "/v1/events":
            return 404, "application/problem+json", b"{}"
        if self.mode == "down":
            raise OSError("connection refused")
        if self.mode == "refuse":
            problem = {
                "class": "forbidden_or_not_found", "code": "AUDIT-READ-403",
                "message": "Das Audit-Log lesen nur Personen mit der Rolle Audit-Prüfung.",
                "hint": "Bitten Sie die Verwaltung um die Rolle.",
            }  # fmt: skip
            return 403, "application/problem+json", json.dumps(problem).encode()
        if self.mode == "unavailable":
            problem = {
                "class": "upstream_unavailable", "code": "AUDIT-READ-503",
                "message": "Die Ablage ist nicht erreichbar.", "hint": "Später erneut.",
            }  # fmt: skip
            return 503, "application/problem+json", json.dumps(problem).encode()
        events = self.events
        if self.mode == "foreign":
            events = [*events, _event(7, source="papaia-flow")]
        doc = {
            "format": "papaia.audit/1",
            "events": events,
            "next_page_token": self.next_page_token,
            "pseudonymous": True,
        }
        media = "text/plain" if self.mode == "plain" else "application/json; charset=utf-8"
        return 200, media, json.dumps(doc).encode()


class World:
    """The stand-ins of one test and what the page asked of them."""

    def __init__(self) -> None:
        self.issuer = fake_audit.FakeIssuer()
        self.audit = FakeEvents()
        self.subject_calls = 0
        self.no_session = False
        settings = get_settings()
        self.exchange = ExchangeClient(
            token_endpoint=settings.oidc_issuer_kc_token,
            client_id=fake_audit.CLIENT_ID,
            auth=ClientSecret("client-secret"),
            transport=self.issuer,
        )
        self.service = module_audit.ModuleAuditService(
            exchange=self.exchange, get=self.audit.get, base_url="https://papaia-audit:8443/"
        )

    async def subject(self, request: Request) -> str:
        self.subject_calls += 1
        if self.no_session:
            raise UserTokenUnavailable("no refresh token")
        return fake_audit.session_token(fake_audit.DORA)

    def asked(self) -> bool:
        return bool(self.subject_calls or self.issuer.forms or self.audit.calls)


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    return directory


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def client(config_dir: Path, world: World) -> Iterator[TestClient]:
    get_settings.cache_clear()
    module_catalog.reset_readers()
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(config_dir), "manager_auditor_role": "papaia-auditor"}
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[ui_module_audit.get_module_audit_service] = lambda: world.service
    app.dependency_overrides[ui_module_audit.get_module_audit_subject] = lambda: world.subject
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()
    module_catalog.reset_readers()


def _as(client: TestClient, *roles: str, language: str = "de") -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": fake_audit.DORA,
            "preferred_username": "dora",
            "roles": list(roles),
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    client.headers["Accept-Language"] = language
    return client


def _local_log(config_dir: Path) -> list[dict[str, Any]]:
    path = config_dir / "manager" / "audit.log"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _cells(html: str) -> list[list[str]]:
    soup = BeautifulSoup(html, "html.parser")
    return [
        [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        for tr in soup.select("tbody tr")
    ]


# -- rights --------------------------------------------------------------------------------


@pytest.mark.parametrize("roles", [("admin",), ("papaia-admin", "admin"), ("user",), ()])
def test_without_the_auditor_role_nothing_is_exchanged_or_asked(
    client: TestClient, world: World, config_dir: Path, roles: tuple[str, ...]
) -> None:
    response = _as(client, *roles).get(_PAGE)
    assert response.status_code == 403
    assert not world.asked()
    (entry,) = _local_log(config_dir)
    assert (entry["action"], entry["target"], entry["result"]) == (
        "audit.module_view", "work", "denied",
    )


def test_the_managers_own_log_stays_for_administrators(
    client: TestClient, world: World
) -> None:
    assert _as(client, "papaia-auditor").get("/audit").status_code == 403
    assert _as(client, "admin").get("/audit").status_code == 200
    assert not world.asked()


# -- the page ------------------------------------------------------------------------------


def test_the_auditor_sees_the_modules_entries_pseudonymous(
    client: TestClient, world: World
) -> None:
    response = _as(client, "papaia-auditor").get(_PAGE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    (form,) = world.issuer.forms
    assert form["audience"] == "papaia-audit"
    (call,) = world.audit.calls
    parts = urlsplit(call["url"])
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "papaia-audit:8443", "/v1/events")
    assert parse_qs(parts.query) == {"source": ["papaia-work"], "limit": ["50"]}
    # The exchanged token, never the session's own.
    assert call["headers"]["Authorization"] == f"Bearer {world.issuer.issued[0]}"
    rows = _cells(response.text)
    assert [r[0] for r in rows] == ["2026-12-02 21:43:05", "2026-12-02 21:42:05"]
    assert rows[0][1:6] == ["operation", "conversation.send work.chat", "send", "allowed",
                            "P-1A2B3C4D"]  # fmt: skip
    assert "papaia-work" in response.text
    soup = BeautifulSoup(response.text, "html.parser")
    older = soup.select_one("#audit-module-older")
    assert older is not None
    assert older["href"] == f"/audit?module=work&page_token={_NEXT}"
    assert soup.select_one("#audit-module-newest") is None
    assert soup.select_one("#audit-module-manager-log") is None


def test_an_auditor_who_administers_gets_back_to_the_managers_log(
    client: TestClient,
) -> None:
    response = _as(client, "papaia-auditor", "admin").get(_PAGE)
    soup = BeautifulSoup(response.text, "html.parser")
    link = soup.select_one("#audit-module-manager-log")
    assert link is not None and link["href"] == "/audit"


def test_the_next_page_passes_the_token_on(client: TestClient, world: World) -> None:
    world.audit.next_page_token = None
    response = _as(client, "papaia-auditor").get(f"{_PAGE}&page_token={_NEXT}")
    assert response.status_code == 200
    (call,) = world.audit.calls
    assert parse_qs(urlsplit(call["url"]).query)["page_token"] == [_NEXT]
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.select_one("#audit-module-older") is None
    assert soup.select_one("#audit-module-newest") is not None


def test_no_entries_say_so(client: TestClient, world: World) -> None:
    world.audit.events, world.audit.next_page_token = [], None
    response = _as(client, "papaia-auditor", language="en").get(_PAGE)
    assert response.status_code == 200
    assert "holds no entries of this module" in response.text


@pytest.mark.parametrize(
    "query",
    ["module=nope", "module=", "module=work&module=flow", "module=work&user=dora",
     "module=work&page_token=../x", "module=work&page_token=1.papaia-work"],
)  # fmt: skip
def test_an_unknown_module_or_parameter_is_refused_before_anything_is_asked(
    client: TestClient, world: World, query: str
) -> None:
    assert _as(client, "papaia-auditor").get(f"/audit?{query}").status_code == 400
    assert not world.asked()


def test_each_module_reads_its_own_source(client: TestClient, world: World) -> None:
    world.audit.events = [_event(1, source="papaia-assist")]
    response = _as(client, "papaia-auditor").get("/audit?module=assistant")
    assert response.status_code == 200
    (call,) = world.audit.calls
    assert parse_qs(urlsplit(call["url"]).query)["source"] == ["papaia-assist"]


# -- failures ------------------------------------------------------------------------------


def test_a_refusal_of_papaia_audit_shows_its_own_text(client: TestClient, world: World) -> None:
    world.audit.mode = "refuse"
    response = _as(client, "papaia-auditor").get(_PAGE)
    assert response.status_code == 403
    assert "nur Personen mit der Rolle Audit-Prüfung" in response.text
    assert _cells(response.text) == []


@pytest.mark.parametrize("mode", ["foreign", "plain"])
def test_an_answer_that_is_not_a_page_of_the_source_shows_nothing(
    client: TestClient, world: World, mode: str
) -> None:
    world.audit.mode = mode
    response = _as(client, "papaia-auditor", language="en").get(_PAGE)
    assert response.status_code == 502
    assert "Nothing of it is shown" in response.text
    assert _cells(response.text) == []
    assert "P-1A2B3C4D" not in response.text


def test_an_unreachable_service_and_its_own_problem_are_named(
    client: TestClient, world: World
) -> None:
    world.audit.mode = "down"
    response = _as(client, "papaia-auditor", language="en").get(_PAGE)
    assert response.status_code == 502
    assert "does not answer" in response.text
    world.audit.mode = "unavailable"
    response = _as(client, "papaia-auditor", language="en").get(_PAGE)
    assert response.status_code == 502
    assert "Die Ablage ist nicht erreichbar." in response.text


def test_a_failed_exchange_asks_nothing_of_papaia_audit(
    client: TestClient, world: World
) -> None:
    world.issuer.mode = "refuse"
    response = _as(client, "papaia-auditor", language="en").get(_PAGE)
    assert response.status_code == 502
    assert "could not be passed on" in response.text
    assert world.audit.calls == []


def test_an_ended_sign_in_leads_to_the_sign_in(client: TestClient, world: World) -> None:
    world.no_session = True
    response = _as(client, "papaia-auditor").get(_PAGE)
    assert response.status_code == 307
    assert response.headers["location"].startswith("/auth/login")
    assert world.issuer.forms == [] and world.audit.calls == []


def test_parse_page_takes_only_the_fields_shown() -> None:
    raw = {
        "format": "papaia.audit/1",
        "events": [_event(5, detail={"x": "y"}, client_ip="10.0.0.1")],
        "next_page_token": None,
        "pseudonymous": True,
    }
    page = module_audit.parse_page(json.dumps(raw).encode(), "papaia-work")
    (row,) = page.rows
    assert set(row) == set(module_audit.FIELDS)
    with pytest.raises(ValueError, match="pseudonymous"):
        module_audit.parse_page(json.dumps({**raw, "pseudonymous": False}).encode(), "papaia-work")


# -- the add-on page: the workplace approves its MCP servers ------------------------------


def _example_catalog() -> dict[str, Any]:
    source = resources.files("papaia_kit").joinpath(
        "_data/contract/examples/platform-services.example.json"
    )
    document: dict[str, Any] = json.loads(source.read_text(encoding="utf-8"))
    return document


def _write_catalog(config: Path, *, workplace: bool = True, admin_url: bool = True) -> None:
    document = _example_catalog()
    services = [e for e in document["services"] if e["kind"] == "mcp"]
    if workplace:
        flow = next(e for e in document["services"] if e["id"] == "flow.console")
        work = copy.deepcopy(flow)
        work.update(
            id="work", provider="core:work", title={"de": "Arbeitsplatz", "en": "Workplace"}
        )
        (item,) = work["ui"]
        item.update(id="work", host_key="work", public_url="https://work.example.org/")
        item.pop("targets", None)
        if admin_url:
            item["admin_url"] = "/admin/integrations"
        else:
            item.pop("admin_url", None)
        work.pop("content_hash", None)
        work["content_hash"] = content_hash(work)
        services.append(work)
    document["services"] = services
    path = config / "platform" / "services.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    module_catalog.reset_readers()


def test_an_addon_with_mcp_servers_links_the_workplaces_integrations(config_dir: Path) -> None:
    _write_catalog(config_dir)
    found = module_catalog.workplace_integrations(str(config_dir), "paperless")
    assert found is not None
    assert found.url == "https://work.example.org/admin/integrations"
    assert len(found.servers) == 1 and found.servers[0]


@pytest.mark.parametrize(
    ("provider", "workplace", "admin_url"),
    [("papaia-flow", True, True), ("paperless", False, True), ("paperless", True, False)],
)
def test_no_link_without_servers_or_without_the_workplaces_page(
    config_dir: Path, provider: str, workplace: bool, admin_url: bool
) -> None:
    _write_catalog(config_dir, workplace=workplace, admin_url=admin_url)
    assert module_catalog.workplace_integrations(str(config_dir), provider) is None


def test_no_link_without_a_catalog(config_dir: Path) -> None:
    module_catalog.reset_readers()
    assert module_catalog.workplace_integrations(str(config_dir), "paperless") is None


def test_the_addon_page_shows_the_link(
    client: TestClient, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_catalog(config_dir)

    async def addon(name: str, settings: Any, catalog: str | None = None) -> dict[str, Any]:
        return {"name": name, "status": "running", "description": "", "actions": []}

    monkeypatch.setattr(ui, "_get_addon", addon)
    response = _as(client, "admin", language="en").get("/partials/addons/paperless")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    link = soup.select_one("#addon-workplace-integrations")
    assert link is not None
    assert link["href"] == "https://work.example.org/admin/integrations"
    assert link.get_text(strip=True) == "Enable integrations"
    assert "the workplace 1 server for integrations" in soup.select_one("#addon-workplace").get_text(" ")

    response = _as(client, "admin").get("/partials/addons/papaia-flow")
    assert response.status_code == 200
    assert "addon-workplace" not in response.text
