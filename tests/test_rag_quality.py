"""The search test and the gold sets: the MCP client of the search server, the metrics, the files
of the gold sets, and the page and API through the real application against a fake search server.

The fake server speaks the part of MCP the manager uses (initialize, tools/list, tools/call),
answers once as JSON and once as an event stream, fences the text of its hits like the real
server, and refuses a collection whose class is above the route class of the request.
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-quality-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-quality-workspace-")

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

from app.config import get_settings  # noqa: E402
from app.core import rag_eval, search_server  # noqa: E402
from app.core.search_server import Hit, SearchRefused  # noqa: E402
from app.core.vectordb.ingest_file import CONNECTIONS_RELPATH  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_rag_quality, ui_rag  # noqa: E402
from app.routers.rag_deps import get_http_transport  # noqa: E402
from tests.fake_qdrant import API_KEY, FakeQdrant, Fleet  # noqa: E402
from tests.fake_search import FakeSearchServer  # noqa: E402

_CSRF = "test-csrf-token-value"
URL = "http://qdrant-mcp:8000/mcp"


# ---------------------------------------------------------------------------
# A fake search server
# ---------------------------------------------------------------------------


@pytest.fixture
def server() -> Iterator[FakeSearchServer]:
    fake = FakeSearchServer()
    fake.add(
        "kb",
        "internal",
        ("handbook/travel.pdf", "travel costs are refunded within a month"),
        ("handbook/holidays.pdf", "holidays need approval"),
        ("misc/canteen.docx", "the canteen opens at noon"),
    )
    fake.add("hr", "confidential", ("salaries.xlsx", "salary bands"))
    search_server.use(
        search_server.Wiring(
            url=URL,
            audience="mcp-qdrant",
            exchange=lambda token, _cid: f"exchanged-{token}",
            transport=httpx.MockTransport(fake.handle),
        )
    )
    yield fake
    search_server.use(None)


# ---------------------------------------------------------------------------
# The client and the metrics
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
async def test_a_search_goes_through_the_session_with_the_exchanged_token(
    server: FakeSearchServer, stream: bool
) -> None:
    server.stream = stream
    settings = get_settings()
    async with search_server.Searcher(settings, "person", "cid-1") as searcher:
        hits = await searcher.search("kb", "travel costs", 2)

    assert [hit.source for hit in hits] == ["handbook/travel.pdf", "handbook/holidays.pdf"]
    assert hits[0].text == "travel costs are refunded within a month"
    assert hits[0].page_start == 2 and hits[0].rank == 1
    assert [seen["method"] for seen in server.seen] == [
        "initialize",
        "notifications/initialized",
        "tools/call",
    ]
    assert {seen["auth"] for seen in server.seen} == {"Bearer exchanged-person"}
    assert server.seen[0]["session"] is None
    assert server.seen[-1]["session"] == "s-1"
    assert server.seen[-1]["route"] is None


async def test_the_route_class_is_sent_and_a_refusal_has_a_code(
    server: FakeSearchServer,
) -> None:
    settings = get_settings()
    async with search_server.Searcher(settings, "p", "c") as searcher:
        with pytest.raises(SearchRefused) as refused:
            await searcher.search("hr", "salary", 5)
    assert refused.value.code == "class_exceeded"

    async with search_server.Searcher(settings, "p", "c", "confidential") as searcher:
        hits = await searcher.search("hr", "salary", 5)
    assert hits[0].source == "salaries.xlsx"
    assert server.seen[-1]["route"] == "confidential"


def test_the_fence_comes_off_only_when_it_wraps_the_text() -> None:
    assert search_server.unfence("<m>\nbody\n</m>", "m") == "body"
    assert search_server.unfence("body", "m") == "body"
    assert search_server.unfence("<m>\nbody\n</m>", None) == "<m>\nbody\n</m>"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("class_exceeded: above", "class_exceeded"),
        ("Collection x not found", "not_found"),
        ("Permission denied", "denied"),
        (
            "forbidden: the calling client 'papaia-manager' is not released for this tool",
            "client_denied",
        ),
        ("boom", "error"),
    ],
)
def test_refusals_are_mapped_to_codes(text: str, code: str) -> None:
    assert search_server.refusal_code(text) == code


def _hit(rank: int, source: str) -> Hit:
    return Hit(rank, 0.5, None, source, "", None, None, None, "")


def test_matching_by_path_or_its_end_and_the_metrics() -> None:
    assert rag_eval.matches("handbook/travel.pdf", "travel.pdf")
    assert rag_eval.matches("Handbook\\Travel.PDF", "handbook/travel.pdf")
    assert not rag_eval.matches("handbook/mytravel.pdf", "travel.pdf")

    hits = [_hit(1, "a.pdf"), _hit(2, "b.pdf"), _hit(3, "dir/c.pdf")]
    assert rag_eval.rank_of(hits, ["c.pdf"]) == 3
    assert rag_eval.rank_of(hits, ["x.pdf"]) is None

    results = [
        rag_eval.ItemResult("q1", ("a",), 1, ()),
        rag_eval.ItemResult("q2", ("b",), 4, ()),
        rag_eval.ItemResult("q3", ("c",), None, (), "denied"),
        rag_eval.ItemResult("q4", (), None, ()),
    ]
    metrics = rag_eval.metrics_of(results, 3)
    assert (metrics.questions, metrics.hits, metrics.errors) == (3, 1, 1)
    assert metrics.hit_at_k == round(1 / 3, 4)
    assert metrics.mrr == round((1 + 0.25) / 3, 4)


def test_recall_and_ndcg_count_every_expected_document_once() -> None:
    hits = [_hit(1, "x.pdf"), _hit(2, "dir/a.pdf"), _hit(3, "dir/a.pdf"), _hit(4, "b.pdf")]
    assert rag_eval.ranks_of(hits, ["b.pdf", "a.pdf", "c.pdf"]) == (2, 4)
    assert rag_eval.ranks_of(hits, ["z.pdf"]) == ()

    both = rag_eval.ItemResult("q", ("a", "b"), 1, (), ranks=(1, 2))
    late = rag_eval.ItemResult("q", ("a", "b"), 2, (), ranks=(2, 4))
    none = rag_eval.ItemResult("q", ("a",), None, ())
    assert rag_eval.metrics_of([both], 5).ndcg_at_k == 1.0
    assert rag_eval.metrics_of([both], 5).recall_at_k == 1.0
    metrics = rag_eval.metrics_of([late], 3)
    assert (metrics.hit_at_k, metrics.recall_at_k) == (1.0, 0.5)
    # 1/log2(3) of a best possible 1 + 1/log2(3).
    assert metrics.ndcg_at_k == 0.3869
    assert rag_eval.metrics_of([none, both], 5).ndcg_at_k == 0.5
    # The best order within k: one expected document of three fits into k = 1.
    three = rag_eval.ItemResult("q", ("a", "b", "c"), 1, (), ranks=(1, 2, 3))
    assert rag_eval.metrics_of([three], 1).ndcg_at_k == 1.0


def _run(ranks: list[int | None], **setup: Any) -> dict[str, Any]:
    route = setup.pop("route_class", None)
    return {"ranks": ranks, "errors": 0, "route_class": route, "setup": {"questions": "d", **setup}}


def test_a_run_is_compared_only_with_one_of_the_same_questions() -> None:
    before = _run([1, 3, None, 2], mode="dense", reranked="no", points=10)
    now = _run([1, 1, 12, None], mode="hybrid", reranked="no", points=10, route_class="internal")
    assert rag_eval.compare(now, before) == {
        "better": 1,  # rank 12 lies below the depth every run looks at
        "worse": 1,
        "changed": ["mode", "route_class"],
    }
    assert rag_eval.compare(before, before) == {"better": 0, "worse": 0, "changed": []}
    assert rag_eval.compare(now, None) is None
    assert rag_eval.compare(_run([1], questions="other"), before) is None
    assert rag_eval.compare(now, {"ranks": [1], "errors": 0}) is None  # an older manager
    assert rag_eval.compare(now, {**before, "errors": 1}) is None


def test_two_runs_of_more_than_ten_hits_are_compared_as_far_as_both_looked() -> None:
    before = {**_run([15, 12, None]), "k": 20}
    now = {**_run([12, 25, 18]), "k": 30}
    assert rag_eval.compare(now, before) == {"better": 2, "worse": 1, "changed": []}
    # Against a run of ten hits, what lies below them says nothing.
    assert rag_eval.compare(now, {**before, "k": 5}) == {"better": 0, "worse": 0, "changed": []}


def test_gold_sets_are_validated_stored_and_keep_a_bounded_history(tmp_path: Path) -> None:
    with pytest.raises(rag_eval.GoldSetError):
        rag_eval.parse_items([{"question": "", "expected": ["a.pdf"]}])
    with pytest.raises(rag_eval.GoldSetError):
        rag_eval.load(str(tmp_path), "../escape")

    items = rag_eval.parse_items(
        [{"question": "  Travel   costs? ", "expected": ["travel.pdf", "travel.pdf"]}, {}]
    )
    assert items == (rag_eval.GoldItem("Travel costs?", ("travel.pdf",)),)
    rag_eval.save_items(str(tmp_path), "kb", items, by="anna")
    metrics = rag_eval.metrics_of([rag_eval.ItemResult("q", ("a",), 1, ())], 5)
    for _ in range(rag_eval.MAX_RUNS + 3):
        rag_eval.record_run(str(tmp_path), "kb", metrics, [], by="anna", route_class=None)

    stored = rag_eval.load(str(tmp_path), "kb")
    assert stored["items"] == [{"question": "Travel costs?", "expected": ["travel.pdf"]}]
    assert len(stored["runs"]) == rag_eval.MAX_RUNS
    assert (tmp_path / "manager" / "rag-eval" / "kb.json").stat().st_mode & 0o777 == 0o640


# ---------------------------------------------------------------------------
# The page and the API
# ---------------------------------------------------------------------------


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    config = tmp_path / "config"
    (config / "manager").mkdir(parents=True)
    (config / CONNECTIONS_RELPATH.parent).mkdir(parents=True, exist_ok=True)
    (config / ".env").write_text("COMPOSE_PROFILES=keycloak,rag\n", encoding="utf-8")
    (config / "ai" / "rag" / ".env").write_text(
        f"QDRANT_JWT_SECRET={API_KEY}\n", encoding="utf-8"
    )
    return config


@pytest.fixture
def client(
    config_dir: Path, server: FakeSearchServer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    async def token(_request: object) -> str:
        return "person"

    monkeypatch.setattr(api_rag_quality, "user_access_token", token)
    monkeypatch.setattr(ui_rag, "user_access_token", token)
    qdrant = FakeQdrant(API_KEY)
    qdrant.add("kb", size=4)
    qdrant.add("hr", size=4)
    fleet = Fleet()
    fleet.add("qdrant.test", qdrant)
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(config_dir), "qdrant_url": "http://qdrant.test:6333"}
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_http_transport] = lambda: fleet.transport()
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()


def _as(client: TestClient, *roles: str) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": "u-1",
            "preferred_username": "Tester",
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


_HEADERS = {"X-CSRF-Token": _CSRF}


def test_the_page_lists_the_collections_and_says_the_server_can_search(
    client: TestClient,
) -> None:
    response = _as(client, "admin").get("/rag/search?collection=hr")

    assert response.status_code == 200
    assert 'x-data="ragQuality()"' in response.text
    island = response.text.split('id="rag-quality"', 1)[1]
    assert '"collection": "hr"' in island or '"collection":"hr"' in island
    assert "The search server cannot be used" not in response.text


def test_the_page_says_so_when_the_server_has_no_text_search(
    client: TestClient, server: FakeSearchServer
) -> None:
    server.tools = ["list_collections"]

    response = _as(client, "admin").get("/rag/search")

    assert "The search server cannot be used" in response.text
    assert "no text search" in response.text


def test_the_search_api_returns_hits_or_the_refusal(client: TestClient) -> None:
    admin = _as(client, "admin")
    found = admin.post(
        "/api/v1/rag/quality/search",
        json={"collection": "kb", "query": "canteen noon", "limit": 1},
        headers=_HEADERS,
    )
    assert found.status_code == 200
    assert found.json()["hits"][0]["source"] == "misc/canteen.docx"

    refused = admin.post(
        "/api/v1/rag/quality/search",
        json={"collection": "hr", "query": "salary"},
        headers=_HEADERS,
    )
    assert refused.status_code == 200
    assert refused.json()["refusal"]["code"] == "class_exceeded"
    assert refused.json()["hits"] == []

    bad = admin.post(
        "/api/v1/rag/quality/search",
        json={"collection": "kb", "query": "x", "route_class": "galactic"},
        headers=_HEADERS,
    )
    assert bad.status_code == 422


def test_the_search_needs_the_csrf_token_and_an_administrator(client: TestClient) -> None:
    body = {"collection": "kb", "query": "x"}
    assert _as(client, "admin").post("/api/v1/rag/quality/search", json=body).status_code == 403
    assert (
        _as(client, "user")
        .post("/api/v1/rag/quality/search", json=body, headers=_HEADERS)
        .status_code
        == 403
    )


def test_a_gold_set_is_saved_run_and_recorded(client: TestClient, config_dir: Path) -> None:
    admin = _as(client, "admin")
    empty = admin.post("/api/v1/rag/quality/gold/kb/run", json={}, headers=_HEADERS)
    assert empty.status_code == 409

    saved = admin.put(
        "/api/v1/rag/quality/gold/kb",
        json={
            "items": [
                {"question": "travel costs refunded", "expected": ["travel.pdf"]},
                {"question": "canteen noon", "expected": ["misc/canteen.docx"]},
                {"question": "parking", "expected": ["parking.pdf"]},
            ]
        },
        headers=_HEADERS,
    )
    assert saved.status_code == 200
    assert len(saved.json()["items"]) == 3

    ran = admin.post("/api/v1/rag/quality/gold/kb/run", json={"k": 1}, headers=_HEADERS)
    assert ran.status_code == 200
    metrics = ran.json()["metrics"]
    assert metrics["questions"] == 3 and metrics["hits"] == 2
    assert [r["rank"] for r in ran.json()["results"]] == [1, 1, None]

    history = admin.get("/api/v1/rag/quality/gold/kb").json()["runs"]
    assert history[0]["ranks"] == [1, 1, None]
    assert history[0]["by"] == "Tester"
    stored = (config_dir / "manager" / "rag-eval" / "kb.json").read_text(encoding="utf-8")
    assert "refunded within" not in stored


def test_a_run_records_its_setup_and_is_compared_with_the_one_before(
    client: TestClient, server: FakeSearchServer
) -> None:
    admin = _as(client, "admin")
    gold = {"items": [{"question": "travel costs refunded", "expected": ["travel.pdf"]}]}
    admin.put("/api/v1/rag/quality/gold/kb", json=gold, headers=_HEADERS)

    def run(k: int = 5) -> dict[str, Any]:
        answer = admin.post("/api/v1/rag/quality/gold/kb/run", json={"k": k}, headers=_HEADERS)
        assert answer.status_code == 200, answer.text
        return answer.json()["run"]

    # A search server before 0.8 says nothing about how it searched.
    first = run()
    assert (first["setup"]["mode"], first["setup"]["reranked"]) == (None, None)
    assert first["compared"] is None
    assert (first["recall_at_k"], first["ndcg_at_k"]) == (1.0, 1.0)

    server.says = {"mode": "hybrid", "reranked": True}
    second = run()
    assert (second["setup"]["mode"], second["setup"]["reranked"]) == ("hybrid", "yes")
    assert second["compared"] == {"better": 0, "worse": 0, "changed": ["mode", "reranked"]}
    shown = admin.get("/api/v1/rag/quality/gold/kb").json()["runs"]
    assert shown[0] == second
    assert shown[1]["compared"] is None

    gold["items"][0]["expected"] = ["holidays.pdf"]
    admin.put("/api/v1/rag/quality/gold/kb", json=gold, headers=_HEADERS)
    assert run()["compared"] is None


def test_a_run_asks_for_as_many_hits_as_it_counts(
    client: TestClient, server: FakeSearchServer
) -> None:
    server.add("long", "internal", *((f"{i:02}.pdf", "same words") for i in range(20)))
    admin = _as(client, "admin")
    gold = {"items": [{"question": "same words", "expected": ["14.pdf"]}]}
    admin.put("/api/v1/rag/quality/gold/long", json=gold, headers=_HEADERS)
    deep = admin.post("/api/v1/rag/quality/gold/long/run", json={"k": 20}, headers=_HEADERS).json()
    assert deep["results"][0]["rank"] == 15
    assert (deep["metrics"]["hit_at_k"], deep["metrics"]["mrr"]) == (1.0, 0.0)
    assert deep["run"]["setup"]["embedding_model"] is None  # a collection the store lacks


def test_a_refused_gold_run_counts_the_questions_as_misses(client: TestClient) -> None:
    admin = _as(client, "admin")
    admin.put(
        "/api/v1/rag/quality/gold/hr",
        json={"items": [{"question": "salary", "expected": ["salaries.xlsx"]}]},
        headers=_HEADERS,
    )
    ran = admin.post("/api/v1/rag/quality/gold/hr/run", json={}, headers=_HEADERS)
    assert ran.json()["metrics"]["errors"] == 1
    assert ran.json()["results"][0]["error"] == "class_exceeded"

    ran = admin.post(
        "/api/v1/rag/quality/gold/hr/run", json={"route_class": "confidential"}, headers=_HEADERS
    )
    assert ran.json()["metrics"]["hits"] == 1


def test_an_unreachable_server_is_a_503(client: TestClient) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    search_server.use(
        search_server.Wiring(URL, "mcp-qdrant", lambda t, c: t, httpx.MockTransport(down))
    )
    response = _as(client, "admin").post(
        "/api/v1/rag/quality/search", json={"collection": "kb", "query": "x"}, headers=_HEADERS
    )
    assert response.status_code == 503
    assert "not reachable" in response.json()["detail"]
