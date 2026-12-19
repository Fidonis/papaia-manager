"""The RAG overview: one row per collection, and the files that failed across all jobs.

The rows first (which collection a job writes into, the worst state wins), then the page
through the real application against the fake ingester and a fake Qdrant: a collection with a
failed file, a job target that does not exist yet, and an ingester without the documents
feature.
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

import pytest
import yaml

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-overview-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-overview-workspace-")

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
from app.core import rag_overview  # noqa: E402
from app.core.ingest import catalog, runs  # noqa: E402
from app.core.ingest.jobs_service import CatalogView, IngesterState, JobRow  # noqa: E402
from app.core.ingest.runs import RunView  # noqa: E402
from app.core.rag_collections import CollectionInfo, CollectionsView  # noqa: E402
from app.core.vectordb.ingest_file import CONNECTIONS_RELPATH  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers.rag_deps import get_http_transport  # noqa: E402
from tests.fake_ingest import TOKEN, FakeIngest  # noqa: E402
from tests.fake_qdrant import API_KEY, FakeQdrant, Fleet  # noqa: E402
from tests.shell_nav import current_rows  # noqa: E402

_CSRF = "test-csrf-token-value"


# ---------------------------------------------------------------------------
# The rows
# ---------------------------------------------------------------------------


def _run(status: str = "success", started: str = "2026-12-01T10:00:00Z", **kw: Any) -> RunView:
    return RunView(
        run_id=kw.get("run_id", "r-" + started),
        job_id=kw.get("job_id", "a"),
        mode="upsert",
        status=status,
        label=status,
        active=status == "running",
        started_at=started,
        finished_at=None if status == "running" else started,
        error=None,
        counters={"docs_failed": kw.get("failed", 0)},
    )


def _row(job_id: str, collection: str, **kw: Any) -> JobRow:
    last = kw.get("last_run")
    return JobRow(
        id=job_id,
        state=kw.get("state", "loaded"),
        state_text="",
        note="",
        problems=(),
        enabled=kw.get("enabled", True),
        managed=False,
        in_file=True,
        description="",
        full_scope="job",
        source_type="local",
        source_title="",
        source_label=job_id,
        source_detail="",
        source_ref="",
        credential_origins=(),
        connection=kw.get("connection", ""),
        collection=collection,
        mode="upsert",
        mode_label="",
        schedule="",
        next_run_at=kw.get("next_run_at"),
        paused_in_ingester=False,
        last_run=last,
        active_run=last if last is not None and last.active else None,
        documents=None,
        chunks=None,
        etag="e",
    )


def _catalog(*rows: JobRow) -> CatalogView:
    return CatalogView(
        ingester=IngesterState(reachable=True, usable=True),
        jobs=rows,
        file_problem=None,
        exists=True,
        writable=True,
        revision="r",
        problems_elsewhere=(),
        legacy=False,
        leftovers=0,
        connections=("default",),
    )


def _collections(*names: str, connection: str = "default") -> CollectionsView:
    infos = tuple(
        CollectionInfo(
            name=name,
            points=10,
            vector_size=4,
            distance="Cosine",
            status="green",
            embedding_model="nomic",
            has_meta=True,
            grants=(),
        )
        for name in names
    )
    return CollectionsView(available=True, collections=infos, connection=connection)


def test_a_row_per_collection_and_per_job_target_on_the_connection() -> None:
    rows = rag_overview.build_rows(
        _collections("kb", "unused"),
        _catalog(
            _row("a", "kb", last_run=_run()),
            _row("b", "new-target"),
            _row("c", "elsewhere", connection="other"),
        ),
        {},
    )

    by_name = {row.name: row for row in rows}
    assert set(by_name) == {"kb", "unused", "new-target"}
    assert by_name["kb"].job_ids == ("a",)
    assert by_name["kb"].status == "ok"
    assert by_name["unused"].status == "idle"
    assert not by_name["new-target"].exists
    assert by_name["new-target"].status == "missing"


def test_the_worst_state_wins_and_sorts_first() -> None:
    rows = rag_overview.build_rows(
        _collections("fine", "broken", "busy", "flaky"),
        _catalog(
            _row("a", "fine", last_run=_run()),
            _row("b", "broken", last_run=_run("failed")),
            _row("c", "busy", last_run=_run("running")),
            _row("d", "flaky", last_run=_run()),
        ),
        {"d": 3},
    )

    assert [(row.name, row.status) for row in rows] == [
        ("broken", "failed"),
        ("flaky", "attention"),
        ("busy", "running"),
        ("fine", "ok"),
    ]
    assert rows[1].failed_files == 3


def test_the_latest_run_and_the_soonest_schedule_of_enabled_jobs() -> None:
    rows = rag_overview.build_rows(
        _collections("kb"),
        _catalog(
            _row("a", "kb", last_run=_run(started="2026-12-01T10:00:00Z"),
                 next_run_at="2026-12-20"),
            _row("b", "kb", last_run=_run(started="2026-12-03T10:00:00Z"),
                 next_run_at="2026-12-19"),
            _row("c", "kb", enabled=False, next_run_at="2026-12-18"),
        ),
        {},
    )

    assert rows[0].last_run is not None and rows[0].last_run.started_at.startswith("2026-12-03")
    assert rows[0].next_run_at == "2026-12-19"


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


class Deployment:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.ingest = FakeIngest(config_dir)
        self.qdrant = FakeQdrant(API_KEY)
        self.qdrant.add("kb", size=4)
        self.fleet = Fleet()
        self.fleet.add("qdrant-ingest", self.ingest)
        self.fleet.add("qdrant.test", self.qdrant)

    def write_catalog(self, *jobs: dict[str, Any]) -> None:
        path = self.config_dir / catalog.JOBS_RELPATH
        path.write_text(yaml.safe_dump({"version": 1, "jobs": list(jobs)}), encoding="utf-8")
        self.ingest.load_catalog()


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
    # No stored default connection: the stack's own Qdrant and key stand in for it.
    return Deployment(config_dir)


@pytest.fixture
def client(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def idle(_kind: object) -> None:
        return None

    monkeypatch.setattr(runs.runner, "find_runner", idle)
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


def _job(job_id: str, collection: str = "kb") -> dict[str, Any]:
    return {
        "id": job_id,
        "source": {"type": "local", "label": job_id, "path": f"/data/local/{job_id}"},
        "target": {"collection": collection, "connection": "default"},
        "mode": "upsert",
        "embedding": {"model": "nomic-embed-text"},
    }


@pytest.mark.parametrize("path", ["/rag/overview", "/partials/rag/overview"])
def test_the_overview_needs_an_administrator(client: TestClient, path: str) -> None:
    assert client.get(path).status_code in (307, 401)
    assert _as(client, "user").get(path).status_code == 403


def test_the_overview_page_lights_its_own_entry(client: TestClient) -> None:
    response = _as(client, "admin").get("/rag/overview")

    assert response.status_code == 200
    assert current_rows(response.text) == ["/rag/overview"]
    assert 'id="rag-quality"' in response.text


def test_the_overview_lists_collections_and_failed_files_with_links(
    client: TestClient, deployment: Deployment
) -> None:
    deployment.write_catalog(_job("handbook"), _job("fresh", collection="not-yet"))
    run_id = deployment.ingest.seed_run("handbook", "2026-12-10T08:00:00Z")
    deployment.ingest.documents["handbook"] = [
        {"rel_path": "a.pdf", "source": "handbook/a.pdf", "status": "indexed", "chunk_count": 3},
        {
            "rel_path": "broken.pdf",
            "source": "handbook/broken.pdf",
            "status": "failed_extract",
            "last_error": "Tika could not read it",
            "last_run_id": run_id,
            "chunk_count": 0,
        },
    ]

    body = _as(client, "admin").get("/partials/rag/overview").text

    assert "kb" in body and "not-yet" in body
    assert 'href="/ingest/jobs/handbook"' in body
    assert f'href="/ingest/runs/{run_id}"' in body
    assert "broken.pdf" in body and "Tika could not read it" in body
    assert 'href="/ingest/jobs/handbook#files"' in body
    assert 'data-rag-retry="handbook"' in body
    # The indexed file is not a failure.
    assert "a.pdf" not in body


def test_without_the_documents_feature_the_counts_come_from_the_last_run(
    client: TestClient, deployment: Deployment
) -> None:
    deployment.ingest.features = ["run_progress"]
    deployment.write_catalog(_job("handbook"))

    body = _as(client, "admin").get("/partials/rag/overview").text

    assert "does not report what happened to each file" in body
    assert "data-rag-retry" not in body


def test_an_unreachable_ingester_still_lists_the_collections(
    client: TestClient, deployment: Deployment
) -> None:
    deployment.ingest.down = True

    body = _as(client, "admin").get("/partials/rag/overview").text

    assert "The ingester cannot be asked" in body
    assert "kb" in body
