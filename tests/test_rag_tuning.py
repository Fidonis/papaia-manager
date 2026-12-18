"""The tuning wizard of a job: the grid, the sample, the model gate, and a whole session through
the real application against the fake ingester (with sandboxes), a fake Qdrant and a fake
search server.

A sandbox of the fake ingester turns ready on its first read; the test then makes its
collection exist in Qdrant (so the grant can be written) and on the search server (so the
questions find something), with chunks that favour one variant.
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
import yaml

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-tuning-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-tuning-workspace-")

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
from app.core import model_client, rag_eval, rag_tuning, search_server  # noqa: E402
from app.core.ingest import catalog, runs  # noqa: E402
from app.core.vectordb.ingest_file import CONNECTIONS_RELPATH  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_rag_quality  # noqa: E402
from app.routers.rag_deps import get_http_transport  # noqa: E402
from tests.fake_ingest import TOKEN, FakeIngest  # noqa: E402
from tests.fake_qdrant import ACL, API_KEY, FakeQdrant, Fleet  # noqa: E402
from tests.fake_search import FakeSearchServer  # noqa: E402

_CSRF = "test-csrf-token-value"
_HEADERS = {"X-CSRF-Token": _CSRF}
FEATURES = ["documents", "chunk_preview", "sandbox"]


# ---------------------------------------------------------------------------
# The parts
# ---------------------------------------------------------------------------


def test_the_grid_of_variants_and_its_limits() -> None:
    grid = rag_tuning.variants_of([400, 200, 200], [0, 50, 300], None)
    assert [(v["words"], v["overlap"]) for v in grid] == [
        (200, 0),
        (200, 50),
        (400, 0),
        (400, 50),
        (400, 300),
    ]
    assert {v["status"] for v in grid} == {"pending"}
    with pytest.raises(rag_tuning.TuningError):
        rag_tuning.variants_of([100, 200, 300, 400], [0, 10, 20], None)
    with pytest.raises(rag_tuning.TuningError):
        rag_tuning.variants_of([5], [0], None)
    with pytest.raises(rag_tuning.TuningError):
        rag_tuning.variants_of([100], [0], "pages")


def test_the_sample_starts_with_the_expected_files() -> None:
    items = (
        rag_eval.GoldItem("a?", ("travel.pdf",)),
        rag_eval.GoldItem("b?", ("gone.pdf",)),
    )
    indexed = [f"f{i}.pdf" for i in range(12)] + ["handbook/travel.pdf"]
    files, usable, left_out = rag_tuning.choose_sample(items, indexed)
    assert files[0] == "handbook/travel.pdf"
    assert len(files) == rag_tuning.MAX_SAMPLE_FILES
    assert usable == [0]
    assert left_out == ["b?"]


def test_proposals_keep_only_files_of_the_sample() -> None:
    answer = 'Sure: [{"question": "Who pays travel?", "file": "travel.pdf"}, ' \
        '{"question": "Invented?", "file": "nowhere.pdf"}, "junk"]'
    found = rag_tuning.proposals_from(answer, ["handbook/travel.pdf"], 5)
    assert found == [{"question": "Who pays travel?", "expected": ["handbook/travel.pdf"]}]
    assert rag_tuning.proposals_from("no list here", ["a"], 5) == []


def test_the_explanation_is_sent_metrics_and_parameters_only() -> None:
    session = {
        "questions": [{"question": "secret question text", "expected": ["x.pdf"]}],
        "files": ["x.pdf"],
        "variants": [
            {"key": "v1", "words": 200, "overlap": 0, "strategy": None, "chunks": 9,
             "metrics": {"hit_at_k": 1.0, "mrr": 1.0, "k": 5}},
        ],
    }
    content = json.dumps(rag_tuning.explanation_messages(session, "de"))
    assert "secret question text" not in content
    assert "x.pdf" not in content
    assert '\\"mrr\\": 1.0' in content
    assert "German" in content


def _catalog(config_dir: Path, models: list[dict[str, Any]]) -> None:
    path = config_dir / "platform" / "services.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"services": [], "models": models}), encoding="utf-8")


def test_the_model_gate_follows_the_catalog(tmp_path: Path) -> None:
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(tmp_path), "manager_model_key": ""}
    )
    assert not model_client.gate(settings, "internal").usable

    keyed = settings.model_copy(update={"manager_model_key": "sk-module"})
    assert "not listed" in model_client.gate(keyed, "internal").reason
    _catalog(tmp_path, [{"alias": "papaia-chat-fast", "max_class": "internal"}])
    assert model_client.gate(keyed, "internal").usable
    assert not model_client.gate(keyed, "confidential").usable
    _catalog(tmp_path, [{"alias": "papaia-chat-fast", "max_class": "secret", "test_backend": True}])
    assert not model_client.gate(keyed, "internal").usable


async def test_a_model_call_names_the_data_class_and_uses_the_module_key(tmp_path: Path) -> None:
    _catalog(tmp_path, [{"alias": "papaia-chat-fast", "max_class": "confidential"}])
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(tmp_path), "manager_model_key": "sk-module"}
    )
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": " fine "}}]})

    text = await model_client.chat(
        settings,
        "confidential",
        [{"role": "user", "content": "hi"}],
        transport=httpx.MockTransport(answer),
    )
    assert text == "fine"
    assert seen[0].url.path == "/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-module"
    assert seen[0].headers["x-papaia-data-class"] == "confidential"
    assert json.loads(seen[0].content)["model"] == "papaia-chat-fast"


# ---------------------------------------------------------------------------
# A session through the application
# ---------------------------------------------------------------------------


class Deployment:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.ingest = FakeIngest(config_dir)
        self.ingest.features = list(FEATURES)
        self.qdrant = FakeQdrant(API_KEY)
        self.qdrant.add("kb", size=4)
        self.fleet = Fleet()
        self.fleet.add("qdrant-ingest", self.ingest)
        self.fleet.add("qdrant.test", self.qdrant)
        self.search = FakeSearchServer()
        self.ingest.on_sandbox_ready = self.ready

    def ready(self, record: dict[str, Any]) -> None:
        """The sandbox exists: in Qdrant, and on the search server with chunks that put the
        expected document first only for the small chunks."""
        self.qdrant.add(record["collection"], size=4)
        small = record["chunking"].get("words") == 100
        travel = "travel costs refunded" if small else "travel"
        self.search.add(
            record["collection"],
            "internal",
            ("other.pdf", "costs refunded quickly"),
            ("handbook/travel.pdf", travel),
        )

    def write_job(self, **chunking: Any) -> None:
        path = self.config_dir / catalog.JOBS_RELPATH
        job = {
            "id": "docs",
            "source": {"type": "local", "label": "docs", "path": "/data/local/docs"},
            "target": {"collection": "kb", "connection": "default"},
            "mode": "upsert",
            "embedding": {"model": "nomic-embed-text"},
            "chunking": chunking or {"words": 300, "overlap": 30},
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"version": 1, "jobs": [job]}), encoding="utf-8")
        self.ingest.load_catalog()
        self.ingest.documents["docs"] = [
            {"rel_path": name, "status": "indexed", "chunk_count": 3}
            for name in ("handbook/travel.pdf", "other.pdf")
        ]


@pytest.fixture
def deployment(tmp_path: Path) -> Deployment:
    config_dir = tmp_path / "config"
    (config_dir / "manager").mkdir(parents=True)
    (config_dir / CONNECTIONS_RELPATH.parent).mkdir(parents=True, exist_ok=True)
    (config_dir / ".env").write_text("COMPOSE_PROFILES=keycloak,rag\n", encoding="utf-8")
    (config_dir / "ai" / "rag" / ".env").write_text(
        f"QI_CONNECTIONS_SECRET=s\nQI_API_TOKEN={TOKEN}\nQDRANT_JWT_SECRET={API_KEY}\n",
        encoding="utf-8",
    )
    deployment = Deployment(config_dir)
    deployment.write_job()
    return deployment


@pytest.fixture
def client(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def idle(_kind: object) -> None:
        return None

    async def token(_request: object) -> str:
        return "person"

    monkeypatch.setattr(runs.runner, "find_runner", idle)
    monkeypatch.setattr(api_rag_quality, "user_access_token", token)
    monkeypatch.setattr(rag_tuning, "SETTLE_SECONDS", 0.0)
    search_server.use(
        search_server.Wiring(
            "http://qdrant-mcp:8000/mcp",
            "mcp-qdrant",
            lambda t, _c: t,
            httpx.MockTransport(deployment.search.handle),
        )
    )
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "papaia_config_dir": str(deployment.config_dir),
            "qdrant_url": "http://qdrant.test:6333",
            "qdrant_ingest_url": "http://qdrant-ingest:8300",
        }
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_http_transport] = lambda: deployment.fleet.transport()
    yield TestClient(app, follow_redirects=False)
    search_server.use(None)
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


def test_the_tab_is_offered_only_with_the_sandbox_features(
    client: TestClient, deployment: Deployment
) -> None:
    admin = _as(client, "admin")
    assert 'data-tab="tuning"' in admin.get("/ingest/jobs/docs").text
    assert 'x-data="ragTuning()"' in admin.get("/partials/ingest/jobs/docs/tuning").text

    deployment.ingest.features = ["documents"]
    assert 'data-tab="tuning"' not in admin.get("/ingest/jobs/docs").text
    state = admin.get("/api/v1/rag/tuning/jobs/docs").json()
    assert state["available"] is False
    assert "sandboxes" in state["reason"]
    started = admin.post(
        "/api/v1/rag/tuning/jobs/docs/start", json={"sizes": [100]}, headers=_HEADERS
    )
    assert started.status_code == 409


def test_a_session_measures_ranks_and_applies_a_variant(
    client: TestClient, deployment: Deployment
) -> None:
    admin = _as(client, "admin")
    state = admin.get("/api/v1/rag/tuning/jobs/docs").json()
    assert state["available"] is True
    assert state["chunking"]["words"] == 300
    assert state["model"]["usable"] is False

    no_gold = admin.post(
        "/api/v1/rag/tuning/jobs/docs/start", json={"sizes": [100, 400]}, headers=_HEADERS
    )
    assert no_gold.status_code == 409

    admin.put(
        "/api/v1/rag/quality/gold/kb",
        json={
            "items": [
                {"question": "travel costs refunded", "expected": ["travel.pdf"]},
                {"question": "parking", "expected": ["parking.pdf"]},
            ]
        },
        headers=_HEADERS,
    )
    started = admin.post(
        "/api/v1/rag/tuning/jobs/docs/start",
        json={"sizes": [100, 400], "overlaps": [0]},
        headers=_HEADERS,
    )
    assert started.status_code == 200
    session = started.json()["session"]
    assert session["files"] == ["handbook/travel.pdf", "other.pdf"]
    assert len(session["questions"]) == 1
    assert session["warnings"]
    assert [v["status"] for v in session["variants"]] == ["building", "building"]
    assert deployment.ingest.sandbox_bodies[0]["files"] == ["handbook/travel.pdf", "other.pdf"]
    assert deployment.ingest.sandbox_bodies[0]["chunking"] == {"words": 100, "overlap": 0}

    for _ in range(4):
        session = admin.post("/api/v1/rag/tuning/jobs/docs/step", headers=_HEADERS).json()[
            "session"
        ]
        if session["status"] == "done":
            break
    assert session["status"] == "done"
    by_key = {v["key"]: v for v in session["variants"]}
    assert by_key["v1"]["metrics"]["mrr"] == 1.0
    assert by_key["v2"]["metrics"]["mrr"] == 0.5
    assert session["ranking"] == ["v1", "v2"]
    # The searches named the class of the collection, and nothing is left behind.
    assert {seen["route"] for seen in deployment.search.seen if seen["method"] == "tools/call"} == {
        "internal"
    }
    assert deployment.ingest.sandboxes == {}
    assert not any(c.startswith("_tune_") for _r, c, _a in deployment.qdrant.grants())
    left = [name for name in deployment.qdrant.collections if name != ACL]
    assert not any(name.startswith("_tune_") for name in left)

    applied = admin.post(
        "/api/v1/rag/tuning/jobs/docs/apply", json={"variant": "v1"}, headers=_HEADERS
    )
    assert applied.status_code == 200, applied.text
    written = yaml.safe_load((deployment.config_dir / catalog.JOBS_RELPATH).read_text())
    assert written["jobs"][0]["chunking"]["words"] == 100
    assert written["jobs"][0]["chunking"]["overlap"] == 0


def test_proposals_go_through_the_gate_with_the_class_of_the_collection(
    client: TestClient, deployment: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = _as(client, "admin")
    refused = admin.post("/api/v1/rag/tuning/jobs/docs/propose", json={}, headers=_HEADERS)
    assert refused.status_code == 409
    assert "model key" in refused.json()["detail"]

    calls: list[tuple[str, str]] = []

    async def chat(_settings: object, data_class: str, messages: list[dict[str, str]],
                   **_kw: object) -> str:
        calls.append((data_class, messages[-1]["content"]))
        return json.dumps([{"question": "Who refunds travel?", "file": "handbook/travel.pdf"}])

    monkeypatch.setattr(
        model_client, "gate", lambda _s, _c: model_client.ModelGate(True, "papaia-chat-fast")
    )
    monkeypatch.setattr(model_client, "chat", chat)
    deployment.ingest.preview_chunks = {
        "handbook/travel.pdf": [{"index": 0, "text": "Travel costs are refunded."}]
    }
    proposed = admin.post("/api/v1/rag/tuning/jobs/docs/propose", json={}, headers=_HEADERS)
    assert proposed.status_code == 200
    assert proposed.json()["items"] == [
        {"question": "Who refunds travel?", "expected": ["handbook/travel.pdf"]}
    ]
    assert calls[0][0] == "internal"
    assert "Travel costs are refunded." in calls[0][1]


def test_the_tuning_api_needs_an_administrator(client: TestClient) -> None:
    assert _as(client, "user").get("/api/v1/rag/tuning/jobs/docs").status_code == 403
    assert (
        _as(client, "admin").post("/api/v1/rag/tuning/jobs/docs/step").status_code == 403
    )



class _Ingest:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_sandbox(self, sandbox_id: str) -> None:
        self.deleted.append(sandbox_id)


async def test_a_variant_whose_every_question_is_refused_fails() -> None:
    async def refuse(_collection: str, _question: str, _limit: int) -> list[Any]:
        raise search_server.SearchRefused("denied", "no grant")

    async def nothing(_collection: str) -> None:
        return None

    ingest = _Ingest()
    tools = rag_tuning.Tools(
        ingest=ingest,  # type: ignore[arg-type]
        grant=nothing,
        purge=nothing,
        search=refuse,
        settle_seconds=0,
    )
    variant = {"key": "v1", "words": 100, "overlap": 0, "status": "settling",
               "sandbox_id": "abc", "ready_at": 0, "granted": True, "metrics": None}
    session = {"status": "running", "job_id": "docs", "k": 5, "variants": [variant],
               "questions": [{"question": "q?", "expected": ["a.pdf"]}]}

    await rag_tuning.step(session, tools)

    assert variant["status"] == "failed"
    assert "denied" in variant["error"]
    assert variant["metrics"] is None
    assert rag_tuning.ranked(session) == []
    assert ingest.deleted == ["abc"]
    assert session["status"] == "done"
