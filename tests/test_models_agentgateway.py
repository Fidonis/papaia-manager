"""The manager on a stack that runs agentgateway: which gateway is read, what is made of its
answers, and what the Models page and its API show.

agentgateway is the in-memory fake of `tests/fake_agentgateway.py` behind `httpx.MockTransport`;
which gateway runs comes from the root `.env` in the configuration directory, as on a stack.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import tempfile
import time
from collections.abc import Iterator
from datetime import date, timedelta
from html import unescape
from pathlib import Path
from typing import Any

import httpx
import pytest

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-agentgateway-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-agentgateway-workspace-")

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

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app.config import Settings, get_settings  # noqa: E402
from app.core import agentgateway, gateway, model_usage, usage_view  # noqa: E402
from app.core import knowledge_map_governance as gov  # noqa: E402
from app.core.agentgateway import AgentgatewayBackend  # noqa: E402
from app.core.tiles import Tile, load_tiles  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers.models_deps import get_litellm_transport  # noqa: E402
from tests.fake_agentgateway import (  # noqa: E402
    ATTRIBUTE,
    LITERAL_KEY,
    READ_KEY,
    FakeAgentgateway,
)
from tests.fake_model_core import FakeModelCore  # noqa: E402

TODAY = date(2026, 10, 24)
START = TODAY - timedelta(days=6)


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    model_usage.reset_cache()
    monkeypatch.setattr(model_usage, "utc_today", lambda: TODAY)
    monkeypatch.setattr(usage_view, "utc_today", lambda: TODAY)
    yield
    model_usage.reset_cache()


@pytest.fixture
def fake() -> FakeAgentgateway:
    """A week of traffic: a priced model, a local one without a cost, a failover name that is
    not in the model list, a name a caller typed and a request without a model."""
    found = FakeAgentgateway()
    found.use(TODAY, "gpt-4o-mini", prompt=1000, completion=2000, cost=0.0021, ok=10, failed=1)
    found.use(TODAY - timedelta(days=1), "qwen-local", prompt=400, completion=800, ok=4)
    found.use(TODAY - timedelta(days=2), "papaia-failover", prompt=100, completion=100, ok=1)
    found.use(TODAY - timedelta(days=2), "no-such-model", failed=2)
    found.use(TODAY - timedelta(days=2), None, ok=1, failed=1)
    found.use(TODAY - timedelta(days=10), "gpt-4o-mini", prompt=9, completion=9, ok=1)
    return found


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / ".env").write_text(
        "PAPAIA_MODEL_GATEWAY=agentgateway\n"
        "AGENTGATEWAY_PUBLIC_URL=https://gateway.test\n"
        "LITELLM_PUBLIC_URL=https://ai.test\n",
        encoding="utf-8",
    )
    return directory


@pytest.fixture
def settings(config_dir: Path) -> Settings:
    get_settings.cache_clear()
    return get_settings().model_copy(
        update={
            "papaia_config_dir": str(config_dir),
            "agentgateway_manager_read_key": READ_KEY,
        }
    )


@pytest.fixture
def app(settings: Settings, fake: FakeAgentgateway) -> Iterator[FastAPI]:
    application = create_app()
    application.dependency_overrides[get_settings] = lambda: settings
    application.dependency_overrides[get_litellm_transport] = lambda: fake.transport
    yield application
    get_settings.cache_clear()


def _browser(app: FastAPI) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": "11111111-1111-1111-1111-111111111111",
            "preferred_username": "tester",
            "roles": ["admin"],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": "test-csrf-token-value",
    }
    cookie = TimestampSigner(get_settings().manager_session_secret).sign(
        base64.b64encode(json.dumps(session).encode())
    )
    client = TestClient(app, follow_redirects=False)
    client.cookies.set("papaia_manager_session", cookie.decode())
    return client


def _page(client: TestClient, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return response.text


def _text(client: TestClient, path: str) -> str:
    """What a reader sees, roughly: markup dropped, entities decoded, white space folded."""
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", _page(client, path), flags=re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


def _read(settings: Settings, fake: FakeAgentgateway) -> model_usage.Reading:
    import asyncio

    return asyncio.run(
        model_usage.load_reading(
            settings, model_usage.resolve_window("7d"), transport=fake.transport
        )
    )


# ── which gateway ───────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("root_env", "fallback", "expected"),
    [
        ("", "", "litellm"),
        ("PAPAIA_MODEL_GATEWAY=litellm\n", "agentgateway", "litellm"),
        ("PAPAIA_MODEL_GATEWAY=agentgateway\n", "", "agentgateway"),
        ("PAPAIA_MODEL_GATEWAY=\n", "agentgateway", "agentgateway"),
        ("PAPAIA_MODEL_GATEWAY=something\n", "", "litellm"),
    ],
)
def test_the_root_env_says_which_gateway_runs(
    tmp_path: Path, root_env: str, fallback: str, expected: str
) -> None:
    (tmp_path / ".env").write_text(root_env, encoding="utf-8")
    assert gateway.active_gateway(str(tmp_path), fallback) == expected


def test_no_root_env_at_all_means_litellm(tmp_path: Path) -> None:
    assert gateway.active_gateway(str(tmp_path / "nothing")) == "litellm"


def test_the_managers_own_model_calls_follow_the_gateway(
    settings: Settings, config_dir: Path
) -> None:
    assert gateway.chat_url(settings) == "http://model-gateway:4000"
    (config_dir / ".env").write_text("", encoding="utf-8")
    assert gateway.chat_url(settings) == settings.litellm_url


# ── the client ──────────────────────────────────────────────────────────────────────────────


async def test_the_client_sends_the_read_routes_and_no_other(fake: FakeAgentgateway) -> None:
    async with agentgateway.AgentgatewayClient(
        "http://agentgateway:15001", READ_KEY, transport=fake.transport
    ) as client:
        await client.runtime()
        await client.models()
        assert await client.prices() is None  # 404: no price, or a core before them
        await client.summary(START, TODAY)
        for method, path in (("GET", "/api/config"), ("POST", agentgateway.MODELS)):
            with pytest.raises(ValueError, match="not a read route"):
                await client._send(method, path)  # noqa: SLF001
    assert {(method, path) for method, path, _ in fake.requests} == agentgateway.ROUTES


async def test_the_usage_query_asks_for_whole_utc_days_per_model(
    fake: FakeAgentgateway,
) -> None:
    async with agentgateway.AgentgatewayClient(
        "http://agentgateway:15001", READ_KEY, transport=fake.transport
    ) as client:
        await client.summary(START, TODAY)
    assert fake.requests[-1][2] == {
        "timeRange": {"from": "2026-10-18T00:00:00Z", "to": "2026-10-25T00:00:00Z"},
        "bucketSeconds": 86400,
        "groupBy": [{"field": "attributes", "key": ATTRIBUTE}],
    }


def test_the_models_are_read_without_what_their_settings_hold(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    reading = _read(settings, fake)
    assert reading.report is not None
    models = {m.name: m.entry for m in reading.report.models if m.entry is not None}
    described = {
        name: (e.provider, e.host, e.mode, e.address_unknown) for name, e in models.items()
    }
    assert described == {
        "gpt-4o-mini": ("openai", "", "", False),
        "chat-large": ("gemini", "", "", False),
        "qwen-local": ("custom", "localai", "chat", False),
        "bge-m3": ("custom", "localai", "embedding", False),
        "shared-model": ("hosted", "", "", True),
        "voice-stt": ("custom", "voice", "audio_transcription", False),
    }
    assert all(not e.priced for e in models.values())
    assert LITERAL_KEY not in repr(reading)


def test_usage_is_added_up_per_model_and_day(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    reading = _read(settings, fake)
    report = reading.report
    assert report is not None and reading.usage_problem is None
    used = {m.name: m for m in report.models if m.used}
    # The name a caller typed and the request without a model are nobody's usage; a name that
    # answered without being in the list (a failover name) is.
    assert set(used) == {"gpt-4o-mini", "qwen-local", "papaia-failover"}
    assert used["papaia-failover"].entry is None
    mini = used["gpt-4o-mini"].totals
    assert (mini.prompt_tokens, mini.completion_tokens, mini.requests, mini.failed) == (
        1000, 2000, 11, 1
    )
    assert report.totals.spend == pytest.approx(0.0021)
    assert used["qwen-local"].daily[5].requests == 4


@pytest.mark.parametrize(
    ("state", "words"),
    [
        ("down", "agentgateway is not reachable at agentgateway:15001 (ConnectError)."),
        ("garbage", "agentgateway sent an answer the manager could not read."),
        ("key", "agentgateway refused the read key."),
    ],
)
def test_a_gateway_that_cannot_be_read_says_why(
    settings: Settings, fake: FakeAgentgateway, state: str, words: str
) -> None:
    if state == "key":
        settings = settings.model_copy(update={"agentgateway_manager_read_key": "wrong"})
    else:
        setattr(fake, state, True)
    reading = _read(settings, fake)
    assert reading.report is None and reading.problem is not None
    assert words in reading.problem.text()


def test_without_the_read_key_nothing_is_asked(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    reading = _read(
        settings.model_copy(update={"agentgateway_manager_read_key": ""}), fake
    )
    assert reading.problem is not None
    assert "AGENTGATEWAY_MANAGER_READ_KEY is not set" in reading.problem.text()
    assert fake.requests == []


def test_without_a_request_log_the_models_are_read_and_no_figure_is_made_up(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    fake.no_database = True
    reading = _read(settings, fake)
    assert reading.problem is None and reading.report is not None
    assert reading.usage_problem is not None
    assert "not recording requests in a database" in reading.usage_problem.text()
    assert len([m for m in reading.report.models if m.configured]) == 6


def test_another_failure_of_the_usage_query_quotes_nothing(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    fake.summary_status = 500
    reading = _read(settings, fake)
    assert reading.usage_problem is not None
    assert reading.usage_problem.text() == "agentgateway answered with HTTP 500."


def test_switching_the_gateway_is_not_served_from_the_other_ones_cache(
    settings: Settings, config_dir: Path, fake: FakeAgentgateway
) -> None:
    assert _read(settings, fake).gateway == "agentgateway"
    (config_dir / ".env").write_text("PAPAIA_MODEL_GATEWAY=litellm\n", encoding="utf-8")
    assert _read(settings, fake).gateway == "litellm"


# ── prices ──────────────────────────────────────────────────────────────────────────────────


def _priced(fake: FakeAgentgateway, currency: str = "USD") -> None:
    """A price for one model, 0 for another; the rest have none."""
    fake.prices = {
        "gpt-4o-mini": {"input": "0.15", "output": "0.6"},
        "qwen-local": {"input": "0", "output": "0"},
    }
    fake.currency = currency


def test_a_model_has_the_price_the_core_lists_and_none_is_not_zero(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    _priced(fake)
    reading = _read(settings, fake)
    assert reading.report is not None and reading.prices_listed
    models = {m.name: m.entry for m in reading.report.models if m.entry is not None}
    assert (models["gpt-4o-mini"].input_per_million, models["gpt-4o-mini"].output_per_million) == (
        0.15, 0.6,
    )
    assert models["qwen-local"].priced and models["qwen-local"].input_per_million == 0
    assert not models["bge-m3"].priced and models["bge-m3"].input_per_million is None


def test_the_spend_is_what_agentgateway_recorded_whatever_the_price_is_now(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    """A new price counts from the change on: nothing recorded is calculated again."""
    fake.prices = {"gpt-4o-mini": {"input": "1000", "output": "1000"}}
    reading = _read(settings, fake)
    assert reading.report is not None
    assert reading.report.totals.spend == pytest.approx(0.0021)


def test_the_page_shows_prices_and_tells_no_price_from_free(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    _priced(fake)
    client = _browser(app)
    text = _text(client, "/partials/models?view=models")
    assert "Price per 1M tokens (in / out)" in text
    assert "$0.15 / $0.60" in text and "$0 / $0" in text
    assert "no price set" in text
    free = _text(client, "/partials/models?model=qwen-local")
    assert "Price per million tokens, input / output: $0 / $0" in free
    none = _text(client, "/partials/models?model=bge-m3")
    assert "This model has no price, so its calls are recorded without a cost." in none


def test_amounts_are_named_after_the_currency_of_the_installation(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    _priced(fake, currency="EUR")
    client = _browser(app)
    overview = _text(client, "/partials/models?metric=usd")
    assert "EUR, as agentgateway records it" in overview  # both used models have a price
    assert "0.0021 EUR" in overview
    assert "$" not in overview
    models = _text(client, "/partials/models?view=models")
    assert "0.15 EUR / 0.60 EUR" in models
    body = client.get("/api/v1/models").json()
    assert body["currency"] == "EUR"


def test_prices_the_manager_cannot_read_are_not_shown_as_none(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    """A core before prices has no route: no price column, no "no price set"."""
    text = _text(_browser(app), "/partials/models?view=models")
    assert "Price per 1M tokens" not in text and "no price set" not in text


@pytest.mark.parametrize(("status", "listed"), [(200, True), (500, False)])
def test_a_price_route_that_fails_is_not_read_as_no_price(
    settings: Settings, fake: FakeAgentgateway, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, status: int, listed: bool,
) -> None:
    """With a core that prices models, a missing route (no prices here: 404) says that no model
    has a price. A route that fails says nothing about them."""
    FakeModelCore().install(monkeypatch)
    settings.papaia_workspace_dir = str(FakeModelCore.workspace(tmp_path / "workspace"))
    fake.prices_status = status
    reading = _read(settings, fake)
    assert reading.report is not None and reading.prices_listed is listed


# ── the page ────────────────────────────────────────────────────────────────────────────────


def test_the_shell_names_the_gateway_and_links_its_ui(app: FastAPI) -> None:
    client = _browser(app)
    text = _text(client, "/models")
    assert "The models agentgateway serves and what they consumed" in text
    assert "Open agentgateway" in text
    assert 'href="https://gateway.test/ui"' in _page(client, "/models")
    assert "LiteLLM serves" not in text


def test_the_body_shows_status_models_and_usage(app: FastAPI) -> None:
    text = _text(_browser(app), "/partials/models")
    assert "agentgateway is reachable" in text and "6 models served" in text
    assert "USD, as agentgateway records it" not in text  # one model has no recorded cost
    assert "1 model without a recorded cost" in text
    assert "has not applied" not in text


def test_the_table_has_no_price_column_and_marks_a_cost_that_was_not_recorded(
    app: FastAPI,
) -> None:
    client = _browser(app)
    text = _text(client, "/partials/models?view=models")
    assert "Price per 1M tokens" not in text and "no price set" not in text
    assert 'title="agentgateway recorded no cost for this model"' in _page(
        client, "/partials/models?view=models"
    )
    assert "not in agentgateway's model list" in text
    assert LITERAL_KEY not in text


def test_the_detail_of_a_model_says_where_its_spend_comes_from(app: FastAPI) -> None:
    text = _text(_browser(app), "/partials/models?model=gpt-4o-mini")
    assert "agentgateway lists no prices here" in text


def test_a_configuration_that_was_not_applied_is_said(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    fake.stale = True
    text = _text(_browser(app), "/partials/models")
    assert "agentgateway has not applied its newest configuration" in text


def test_without_a_request_log_the_page_lists_the_models_and_shows_no_figures(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    fake.no_database = True
    text = _text(_browser(app), "/partials/models")
    assert "not recording requests in a database" in text
    assert "gpt-4o-mini" in text and "bge-m3" in text
    for absent in ("Spend", "Requests", "$0.00", "Time window", "Price per 1M tokens"):
        assert absent not in text, absent


def test_the_page_says_when_agentgateway_cannot_be_read(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    fake.down = True
    text = _text(_browser(app), "/partials/models")
    assert "Models and usage are not available" in text
    assert "agentgateway is not reachable" in text


# ── the API ─────────────────────────────────────────────────────────────────────────────────


def test_the_api_lists_the_models_and_names_the_gateway(app: FastAPI) -> None:
    body = _browser(app).get("/api/v1/models").json()
    assert body["gateway"] == "agentgateway" and len(body["models"]) == 6
    assert LITERAL_KEY not in json.dumps(body)


def test_the_api_answers_503_for_figures_that_are_not_kept(
    app: FastAPI, fake: FakeAgentgateway
) -> None:
    fake.no_database = True
    client = _browser(app)
    answer = client.get("/api/v1/models/usage")
    assert answer.status_code == 503
    assert "not recording requests" in answer.json()["detail"]
    assert client.get("/api/v1/models").status_code == 200


def test_the_api_adds_up_the_usage(app: FastAPI) -> None:
    body = _browser(app).get("/api/v1/models/usage").json()
    assert body["totals"]["requests"] == 16 and body["complete"] is True


# ── the knowledge map ───────────────────────────────────────────────────────────────────────


async def test_the_map_reads_the_models_of_the_active_gateway(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    live = await gov.read_live_models(settings, fake.transport)
    assert live.available and live.gateway == "agentgateway"
    assert live.deployments is not None
    by_name = {d.name: d for d in live.deployments}
    assert gov.suggested_tier([by_name["qwen-local"]]) == "local"
    assert gov.suggested_tier([by_name["gpt-4o-mini"]]) is None


async def test_a_model_whose_address_is_not_told_never_counts_as_internal(
    settings: Settings,
) -> None:
    fake = FakeAgentgateway(
        models=[
            {
                "kind": "llm.model",
                "id": "m",
                "value": {"name": "m", "provider": {"reference": "ollama"}},
            }
        ]
    )
    live = await gov.read_live_models(settings, fake.transport)
    assert live.deployments is not None
    assert gov.suggested_tier(live.deployments) is None


async def test_the_map_says_when_the_gateway_cannot_be_read(
    settings: Settings, fake: FakeAgentgateway
) -> None:
    fake.down = True
    live = await gov.read_live_models(settings, fake.transport)
    assert not live.available and "agentgateway is not reachable" in live.problem


# ── what follows the gateway elsewhere ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("root_env", "name", "href"),
    [
        ("", "LiteLLM", "{{PAPAIA_HOST}}:8200/ui"),
        ("PAPAIA_MODEL_GATEWAY=agentgateway\n", "agentgateway", "{{AGENTGATEWAY_PUBLIC_URL}}/ui"),
    ],
)
def test_a_fresh_dashboard_gets_the_tile_of_the_gateway_that_runs(
    tmp_path: Path, root_env: str, name: str, href: str
) -> None:
    (tmp_path / ".env").write_text(root_env, encoding="utf-8")
    tiles = [t for t in load_tiles(str(tmp_path)).groups[0].tiles if isinstance(t, Tile)]
    assert [t.name for t in tiles] == ["LibreChat", name]
    assert tiles[1].href == href


@pytest.mark.parametrize(
    ("models", "bucket", "models_listed"),
    [
        ([{"value": {"name": "a", "params": {"baseUrl": "http://[x"}}}], "{}", False),
        (
            [{"value": {"name": "a"}}],
            '{"start": "2026-12-02T00:00:00Z", "group": {"agw.ai.original_model": "a"},'
            ' "inputTokens": 1e999}',
            True,
        ),
    ],
)
def test_a_value_that_cannot_be_read_is_a_message(
    models: list[dict[str, object]], bucket: str, models_listed: bool
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("summary"):
            return httpx.Response(200, text='{"buckets": [' + bucket + "]}")
        return httpx.Response(200, json={"resources": models})

    backend = AgentgatewayBackend(
        "http://agentgateway:15001", "key", transport=httpx.MockTransport(answer)
    )
    found = asyncio.run(backend.snapshot(date(2026, 12, 1), date(2026, 12, 7)))
    problem = found.usage_problem if models_listed else found.problem
    assert problem is not None and "could not read" in problem.text()
    assert bool(found.catalog) is models_listed
