"""`platform/rag-collections.json`, the file the knowledge map of the core is rendered from
(Fidonis/papaia#951).

tests/fixtures/rag-collections.json is the contract with the core: the core's tests render
their entries from the same bytes, these tests write them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-mapfile-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-mapfile-workspace-")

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

from app.config import Settings, get_settings  # noqa: E402
from app.core import knowledge_map_jobs, rag_collections_file  # noqa: E402
from app.core.config.service import StepFailedError  # noqa: E402
from app.core.jobs import Job, JobCallback, JobContext, JobQueue, JobStatus  # noqa: E402
from app.core.rag_collections import acl_point_id, meta_point_id  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers.rag_deps import get_http_transport  # noqa: E402
from tests.fake_ingest import TOKEN, FakeIngest  # noqa: E402
from tests.fake_qdrant import API_KEY, FakeQdrant  # noqa: E402

EXAMPLE = Path(__file__).parent / "fixtures" / "rag-collections.json"
NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
_URL = "http://qdrant.test:6333"
_META = "_collection_meta"
_ACL = "_rbac_acl"
_CSRF = "test-csrf-token-value"
_CSRF_HEADER = {"X-CSRF-Token": _CSRF}


def _job(job_id: str, collection: str, connection: str = "default") -> dict[str, Any]:
    return {
        "id": job_id,
        "source": {"type": "local", "path": f"/data/{job_id}"},
        "target": {"collection": collection, "connection": connection},
    }


def _jobs(config_dir: Path, *jobs: dict[str, Any]) -> None:
    path = config_dir / "ai" / "rag" / "catalog" / "jobs.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"version": 1, "jobs": list(jobs)}), encoding="utf-8")


def _grant(qdrant: FakeQdrant, role: str, collection: str, access: str = "r") -> None:
    if _ACL not in qdrant.collections:
        qdrant.add(_ACL, size=1)
    qdrant.put(
        _ACL,
        acl_point_id(role, collection),
        {"role": role, "collection": collection, "access": access, "doc_policy": None},
    )


def _meta(qdrant: FakeQdrant, collection: str, **payload: Any) -> None:
    if _META not in qdrant.collections:
        qdrant.add(_META, size=1)
    qdrant.put(_META, meta_point_id(collection), {"collection": collection, **payload})


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    (directory / ".env").write_text(
        "COMPOSE_PROFILES=keycloak,librechat,rag,knowledge-map\n", encoding="utf-8"
    )
    module = directory / "ai" / "rag" / ".env"
    module.parent.mkdir(parents=True)
    module.write_text(
        f"QDRANT_JWT_SECRET={API_KEY}\nQI_API_TOKEN={TOKEN}\n", encoding="utf-8"
    )
    _jobs(directory, _job("legal", "contracts"), _job("staff", "handbook"))
    return directory


@pytest.fixture
def settings(config_dir: Path) -> Settings:
    get_settings.cache_clear()
    return get_settings().model_copy(
        update={"papaia_config_dir": str(config_dir), "qdrant_url": _URL}
    )


@pytest.fixture
def qdrant() -> FakeQdrant:
    fake = FakeQdrant()
    fake.add("contracts")
    fake.add("handbook")
    _meta(fake, "contracts", data_class="confidential")
    _grant(fake, "legal", "contracts")
    _grant(fake, "group:/legal", "contracts")
    _grant(fake, "user:0b1c", "contracts", "rw")
    _grant(fake, "qdrant-ingest-operator", "*", "m")
    return fake


@pytest.fixture
def ingest(config_dir: Path) -> FakeIngest:
    fake = FakeIngest(config_dir)
    # A class above internal needs an ingester that keeps it (qdrant-ingest 1.4.0).
    fake.features = [*fake.features, "named_sources"]
    fake.seed_run("legal", "2026-12-23T02:00:00+00:00")
    fake.seed_run("legal", "2026-12-24T02:00:12+00:00")
    dry = fake.seed_run("legal", "2026-12-24T08:00:00+00:00")
    fake.runs[dry]["dry_run"] = True
    fake.seed_run("legal", "2026-12-24T09:00:00+00:00", status="failed")
    return fake


@pytest.fixture
def transport(qdrant: FakeQdrant, ingest: FakeIngest) -> httpx.MockTransport:
    return httpx.MockTransport(
        lambda request: (ingest if request.url.host == "qdrant-ingest" else qdrant).handle(request)
    )


class Queue(JobQueue):
    """A queue that never runs what it is given."""

    def __init__(self, config_dir: str) -> None:
        super().__init__(config_dir)
        self.callbacks: dict[str, JobCallback] = {}

    async def enqueue(self, *, callback: JobCallback, **kwargs: Any) -> Job:
        job = await super().enqueue(callback=callback, **kwargs)
        self.callbacks[job.id] = callback
        return job

    def queued(self) -> list[str]:
        return [job.action for job in self.list_jobs()]


@pytest.fixture
def queue(config_dir: Path) -> Queue:
    return Queue(str(config_dir))


async def _refresh(
    settings: Settings, queue: Queue, transport: httpx.MockTransport, **kwargs: Any
) -> bool:
    return await rag_collections_file.refresh(
        settings, queue=queue, user="manager", transport=transport, now=NOW, **kwargs
    )


def _file(config_dir: Path) -> Path:
    return config_dir / "platform" / "rag-collections.json"


def _rows(config_dir: Path) -> dict[str, dict[str, Any]]:
    document = json.loads(_file(config_dir).read_text(encoding="utf-8"))
    return {row["collection"]: row for row in document["collections"]}


async def test_the_file_is_the_one_the_core_is_tested_with(
    settings: Settings, queue: Queue, transport: httpx.MockTransport, config_dir: Path
) -> None:
    assert await _refresh(settings, queue, transport) is True
    assert _file(config_dir).read_bytes() == EXAMPLE.read_bytes().replace(b"\r\n", b"\n")
    if os.name == "posix":
        assert _file(config_dir).stat().st_mode & 0o777 == 0o600


async def test_only_what_a_job_of_the_integrated_qdrant_fills_is_listed(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    qdrant: FakeQdrant,
    config_dir: Path,
) -> None:
    for name in ("personal_u1", "_tune_abc", "elsewhere", "both", "odd"):
        qdrant.add(name)
    _meta(qdrant, "odd", data_class="secret")
    _jobs(
        config_dir,
        _job("legal", "contracts"),
        _job("away", "elsewhere", "warehouse"),
        _job("here", "both"),
        _job("there", "both", "warehouse"),
        _job("strange", "odd"),
        _job("gone", "not-created-yet"),
    )
    assert await _refresh(settings, queue, transport) is True
    assert list(_rows(config_dir)) == ["contracts"]


async def test_a_role_the_map_cannot_show_costs_no_other_value(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    qdrant: FakeQdrant,
    config_dir: Path,
) -> None:
    _grant(qdrant, "Group:/x", "contracts")
    _grant(qdrant, "a|b", "contracts")
    _grant(qdrant, " padded", "contracts")
    assert await _refresh(settings, queue, transport) is True
    assert _rows(config_dir)["contracts"]["read_roles"] == ["legal"]


async def test_a_render_is_queued_only_when_the_map_would_show_something_else(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    qdrant: FakeQdrant,
    ingest: FakeIngest,
    config_dir: Path,
) -> None:
    action = knowledge_map_jobs.RENDER_ACTION
    await _refresh(settings, queue, transport)
    assert queue.queued() == [action]
    queue.list_jobs()[0].status = JobStatus.SUCCEEDED
    ingest.seed_run("legal", "2026-12-24T09:30:00+00:00")
    await _refresh(settings, queue, transport)  # a later run of the same day: no render
    assert queue.queued() == [action]
    assert _rows(config_dir)["contracts"]["last_success_at"] == "2026-12-24T09:30:00Z"
    ingest.seed_run("legal", "2026-12-25T02:00:00+00:00")
    await _refresh(settings, queue, transport)  # the first run of another day
    assert queue.queued() == [action, action]
    for job in queue.list_jobs():
        job.status = JobStatus.SUCCEEDED
    _grant(qdrant, "staff", "handbook")
    await _refresh(settings, queue, transport)
    assert queue.queued() == [action] * 3
    _grant(qdrant, "board", "handbook")
    await _refresh(settings, queue, transport)  # the queued one reads the file when it runs
    assert queue.queued() == [action] * 3


async def test_a_render_that_failed_is_queued_again(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    outcome: list[Exception | None] = [StepFailedError("no render"), None]

    async def _verb(*args: Any, **kwargs: Any) -> None:
        error = outcome.pop(0)
        if error is not None:
            raise error

    monkeypatch.setattr(knowledge_map_jobs, "_verb", _verb)

    async def _run_last() -> None:
        job = queue.list_jobs()[0]
        context = JobContext(job=job, log_path=tmp_path / f"{job.id}.log")
        await queue.callbacks[job.id](context)

    await _refresh(settings, queue, transport)
    with pytest.raises(StepFailedError):
        await _run_last()
    queue.list_jobs()[0].status = JobStatus.FAILED
    assert not _file(config_dir).exists()

    await _refresh(settings, queue, transport)
    assert queue.queued() == [knowledge_map_jobs.RENDER_ACTION] * 2
    await _run_last()
    assert _file(config_dir).is_file()


async def test_no_render_while_the_knowledge_map_is_off(
    settings: Settings, queue: Queue, transport: httpx.MockTransport, config_dir: Path
) -> None:
    (config_dir / ".env").write_text("COMPOSE_PROFILES=librechat,rag\n", encoding="utf-8")
    assert await _refresh(settings, queue, transport) is True
    assert _file(config_dir).is_file() and queue.queued() == []


async def test_nothing_is_written_without_the_rag_system(
    settings: Settings, queue: Queue, transport: httpx.MockTransport, config_dir: Path
) -> None:
    (config_dir / ".env").write_text("COMPOSE_PROFILES=librechat\n", encoding="utf-8")
    assert await _refresh(settings, queue, transport) is True
    assert not _file(config_dir).exists()


async def test_an_unreachable_qdrant_leaves_the_last_file(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    qdrant: FakeQdrant,
    config_dir: Path,
) -> None:
    await _refresh(settings, queue, transport)
    before = _file(config_dir).read_bytes()
    qdrant.down = True
    assert await _refresh(settings, queue, transport) is False
    assert _file(config_dir).read_bytes() == before


async def test_the_file_is_deleted_when_it_cannot_follow_a_change(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    qdrant: FakeQdrant,
    config_dir: Path,
) -> None:
    await _refresh(settings, queue, transport)
    queue.list_jobs()[0].status = JobStatus.SUCCEEDED
    qdrant.down = True
    assert await _refresh(settings, queue, transport, after_change=True) is False
    assert not _file(config_dir).exists()
    # The map drops the roles the file gave it.
    assert queue.queued() == [knowledge_map_jobs.RENDER_ACTION] * 2


async def test_without_the_ingester_the_known_runs_stand(
    settings: Settings,
    queue: Queue,
    transport: httpx.MockTransport,
    ingest: FakeIngest,
    config_dir: Path,
) -> None:
    ingest.down = True
    assert await _refresh(settings, queue, transport) is True
    assert _rows(config_dir)["contracts"]["last_success_at"] is None
    assert _rows(config_dir)["contracts"]["read_roles"] == ["legal"]
    ingest.down = False
    await _refresh(settings, queue, transport)
    ingest.down = True
    assert await _refresh(settings, queue, transport) is True
    assert _rows(config_dir)["contracts"]["last_success_at"] == "2026-12-24T02:00:12Z"


async def test_the_writer_writes_after_its_first_delay(
    settings: Settings, queue: Queue, transport: httpx.MockTransport, config_dir: Path
) -> None:
    writer = rag_collections_file.CollectionsFileWriter(
        settings, queue, transport=transport, delay=0, interval=60, retry=60
    )
    writer.start()
    try:
        for _ in range(200):
            if _file(config_dir).is_file():
                break
            await asyncio.sleep(0.01)
        assert "contracts" in _rows(config_dir)
    finally:
        writer.shutdown()
        await writer.stopped()


# ── the Collections page ────────────────────────────────────────────────────


@pytest.fixture
def client(settings: Settings, transport: httpx.MockTransport) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_http_transport] = lambda: transport
    test_client = TestClient(app, follow_redirects=False)
    session = {
        "user": {
            "sub": "u-1",
            "preferred_username": "tester",
            "roles": ["admin"],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    test_client.cookies.set("papaia_manager_session", signed)
    yield test_client
    get_settings.cache_clear()


def test_a_change_on_the_collections_page_rewrites_the_file(
    client: TestClient, config_dir: Path
) -> None:
    base = "/api/v1/rag/collections"
    response = client.put(
        f"{base}/handbook/roles",
        json={"roles": [{"role": "staff", "access": "r"}]},
        headers=_CSRF_HEADER,
    )
    assert response.status_code == 200, response.text
    assert _rows(config_dir)["handbook"]["read_roles"] == ["staff"]
    response = client.put(
        f"{base}/handbook/data-class", json={"data_class": "personal"}, headers=_CSRF_HEADER
    )
    assert response.status_code == 200, response.text
    assert _rows(config_dir)["handbook"]["data_class"] == "personal"
    response = client.delete(f"{base}/handbook", headers=_CSRF_HEADER)
    assert response.status_code == 204, response.text
    assert list(_rows(config_dir)) == ["contracts"]
