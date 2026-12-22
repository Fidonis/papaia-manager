"""`rag.uploads/put_document@1`: documents from other modules, through the real application.

The caller is a module with a bearer token signed by a key the test makes; the check chain of
the kit verifies it as it would a token of the realm. The ingester is the fake that reads the
real `jobs.yaml`, so a run started after an upload is a run of the job that was written.
"""
from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import jwt
import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-service-uploads-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-service-uploads-workspace-")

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
from papaia_kit.authz import KeySet  # noqa: E402

from app.auth import service_token  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core.audit import audit_path  # noqa: E402
from app.core.ingest import catalog, runs, service_uploads  # noqa: E402
from app.core.ingest.watcher import IngestWatcher  # noqa: E402
from app.core.vectordb.ingest_file import CONNECTIONS_RELPATH  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers.api_service import PUT_DOCUMENT_PATH, PutDocumentBody  # noqa: E402
from app.routers.rag_deps import get_http_transport  # noqa: E402
from tests.fake_ingest import TOKEN, FakeIngest  # noqa: E402
from tests.fake_qdrant import Fleet  # noqa: E402

ISSUER = "https://kc.test/realms/papaia"
AUDIENCE = "papaia-manager-api"
URL = "/api/v1/service" + PUT_DOCUMENT_PATH
REPO = Path(__file__).resolve().parents[1]
_CSRF = "test-csrf-token-value"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


def _keys() -> KeySet:
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_KEY.public_key()))
    jwk.update({"kid": "k1", "alg": "RS256", "use": "sig"})
    return KeySet.from_jwks({"keys": [jwk]})


def token(azp: str = "svc-flow-events", *, audience: str = AUDIENCE, **extra: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": audience,
        "azp": azp,
        "sub": f"sub-of-{azp}",
        "typ": "Bearer",
        "iat": now,
        "exp": now + 300,
        **extra,
    }
    return jwt.encode(claims, _KEY, algorithm="RS256", headers={"kid": "k1", "typ": "JWT"})


def bearer(value: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {value}"}


def document(name: str = "offer.pdf", content: bytes = PDF, **fields: Any) -> dict[str, Any]:
    return {
        "collection": "contracts",
        "folder": "contracts/2026",
        "name": name,
        "content_base64": base64.b64encode(content).decode(),
        **fields,
    }


class Deployment:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.ingest = FakeIngest(config_dir)
        self.fleet = Fleet()
        self.fleet.add("qdrant-ingest", self.ingest)
        self.documents = config_dir / "ai" / "rag" / "documents"

    def write_catalog(self, *jobs: dict[str, Any]) -> None:
        path = self.config_dir / catalog.JOBS_RELPATH
        path.write_text(yaml.safe_dump({"version": 1, "jobs": list(jobs)}), encoding="utf-8")
        self.ingest.load_catalog()

    def allow(self, clients: dict[str, list[str]]) -> None:
        path = self.config_dir / service_token.ALLOWLIST_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"version": 1, "audiences": {AUDIENCE: clients}}), encoding="utf-8"
        )

    def audit_lines(self) -> list[dict[str, Any]]:
        path = audit_path(str(self.config_dir))
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def job(job_id: str, folder: str, *, mode: str = "upsert", **extra: Any) -> dict[str, Any]:
    return {
        "id": job_id,
        "source": {"type": "local", "path": f"/data/local/{folder}"},
        "target": {"collection": "contracts"},
        "mode": mode,
        "filters": {"include": ["**/*.pdf", "**/*.txt", "**/*.docx"]},
        **extra,
    }


@pytest.fixture
def deployment(tmp_path: Path) -> Deployment:
    config_dir = tmp_path / "config"
    (config_dir / "manager").mkdir(parents=True)
    (config_dir / CONNECTIONS_RELPATH.parent).mkdir(parents=True, exist_ok=True)
    (config_dir / ".env").write_text("COMPOSE_PROFILES=keycloak,rag\n", encoding="utf-8")
    (config_dir / "ai" / "rag" / ".env").write_text(
        f"QI_CONNECTIONS_SECRET=s\nQI_API_TOKEN={TOKEN}\n", encoding="utf-8"
    )
    (config_dir / CONNECTIONS_RELPATH).write_text(
        yaml.safe_dump({"version": 1, "connections": [{"name": "default", "url": "http://q:6333"}]}),
        encoding="utf-8",
    )
    (config_dir / "platform").mkdir()
    (config_dir / "platform" / "services.json").write_text(
        json.dumps({"identity": {"issuer": ISSUER}}), encoding="utf-8"
    )
    deployment = Deployment(config_dir)
    (deployment.documents / "contracts").mkdir(parents=True)
    deployment.write_catalog(
        job("contracts", "contracts"),
        job("rebuild", "archive", mode="full"),
    )
    deployment.allow(
        {"svc-flow-events": ["write"], "flow-engine": ["write"], "svc-flow-x": ["read"]}
    )
    service_uploads.set_clients(str(config_dir), "contracts", ["svc-flow-events", "flow-engine"])
    return deployment


@pytest.fixture
def client(deployment: Deployment, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    async def idle(_kind: object) -> None:
        return None

    monkeypatch.setattr(runs.runner, "find_runner", idle)
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(deployment.config_dir), "rag_service_upload_max_mb": 1}
    )
    service_token.use(service_token.ServiceAuth(settings, keys=_keys()))
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_http_transport] = lambda: deployment.fleet.transport()
    yield TestClient(app, follow_redirects=False)
    service_token.use(None)
    get_settings.cache_clear()


def _admin(client: TestClient) -> TestClient:
    session = {
        "user": {
            "sub": "u-1",
            "preferred_username": "Tester",
            "roles": ["admin"],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.set("papaia_manager_session", signed)
    return client


# ── the happy path ────────────────────────────────────────────────────────────


def test_an_approved_service_puts_a_document_and_the_job_runs(
    client: TestClient, deployment: Deployment
) -> None:
    res = client.post(URL, json=document(), headers=bearer(token()))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["job_id"] == "contracts"
    assert body["path"] == "contracts/2026/offer.pdf"
    assert body["replaced"] is False
    assert body["run"]["state"] == "started"
    assert (deployment.documents / "contracts" / "2026" / "offer.pdf").read_bytes() == PDF
    assert [job_id for job_id, _ in deployment.ingest.run_bodies] == ["contracts"]
    entry = deployment.audit_lines()[-1]
    assert entry["action"] == "rag.uploads.put_document"
    assert entry["user"] == "service:svc-flow-events"
    assert entry["params"]["run"] == "started"
    assert "offer" not in json.dumps(entry)


def test_a_delegated_token_of_a_person_is_admitted(client: TestClient) -> None:
    res = client.post(
        URL, json=document(), headers=bearer(token("flow-engine", sid="session-1"))
    )
    assert res.status_code == 201, res.text


def test_the_same_name_replaces_the_document(client: TestClient, deployment: Deployment) -> None:
    client.post(URL, json=document(), headers=bearer(token()))
    deployment.ingest.finish(deployment.ingest.last_run_id())
    res = client.post(URL, json=document(content=PDF + b"%more"), headers=bearer(token()))
    assert res.json()["replaced"] is True
    assert (deployment.documents / "contracts" / "2026" / "offer.pdf").read_bytes().endswith(
        b"%more"
    )


def test_a_busy_job_runs_once_more_after_its_run(
    client: TestClient, deployment: Deployment
) -> None:
    client.post(URL, json=document(), headers=bearer(token()))
    for name in ("b.pdf", "c.pdf"):
        res = client.post(URL, json=document(name), headers=bearer(token()))
        assert res.json()["run"] == {"state": "queued", "run_id": None}
    assert list(service_uploads.pending_jobs(str(deployment.config_dir))) == ["contracts"]
    assert len(deployment.ingest.run_bodies) == 1

    settings = get_settings().model_copy(update={"papaia_config_dir": str(deployment.config_dir)})
    watcher = IngestWatcher(settings, transport=deployment.fleet.transport())
    import asyncio

    assert asyncio.run(watcher.follow_up()) == 1  # the first run still works
    deployment.ingest.finish(deployment.ingest.last_run_id())
    assert asyncio.run(watcher.follow_up()) == 0
    assert len(deployment.ingest.run_bodies) == 2
    assert service_uploads.pending_jobs(str(deployment.config_dir)) == {}


# ── who may call ──────────────────────────────────────────────────────────────


def test_without_a_bearer_token_the_call_is_refused(client: TestClient) -> None:
    assert client.post(URL, json=document()).status_code == 401


def test_an_administrator_session_is_not_a_credential(client: TestClient) -> None:
    res = _admin(client).post(URL, json=document(), headers={"X-CSRF-Token": _CSRF})
    assert res.status_code == 401


def test_a_client_the_allow_list_does_not_release_is_refused(client: TestClient) -> None:
    res = client.post(URL, json=document(), headers=bearer(token("svc-other-thing")))
    assert res.status_code == 401


def test_a_client_released_only_for_reading_is_refused(
    client: TestClient, deployment: Deployment
) -> None:
    service_uploads.set_clients(str(deployment.config_dir), "contracts", ["svc-flow-x"])
    res = client.post(URL, json=document(), headers=bearer(token("svc-flow-x")))
    assert res.status_code == 403


def test_a_token_for_another_audience_is_refused(client: TestClient) -> None:
    res = client.post(URL, json=document(), headers=bearer(token(audience="mcp-qdrant")))
    assert res.status_code == 401


def test_a_released_client_not_approved_for_the_job_is_refused(
    client: TestClient, deployment: Deployment
) -> None:
    service_uploads.set_clients(str(deployment.config_dir), "contracts", ["flow-engine"])
    res = client.post(URL, json=document(), headers=bearer(token()))
    assert res.status_code == 403
    assert deployment.audit_lines()[-1]["result"] == "denied"
    assert not (deployment.documents / "contracts" / "2026").exists()
    assert deployment.ingest.run_bodies == []


def test_without_the_allow_list_every_token_is_refused(
    client: TestClient, deployment: Deployment
) -> None:
    (deployment.config_dir / service_token.ALLOWLIST_PATH).unlink()
    assert client.post(URL, json=document(), headers=bearer(token())).status_code == 401


def test_without_an_issuer_in_the_catalog_nothing_is_checked(
    client: TestClient, deployment: Deployment
) -> None:
    (deployment.config_dir / "platform" / "services.json").write_text("{}", encoding="utf-8")
    assert client.post(URL, json=document(), headers=bearer(token())).status_code == 503


# ── what is accepted ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({"folder": "archive"}, 403),  # no approved job reads that folder
        ({"collection": "other"}, 403),
        ({"folder": "uploads/x"}, 422),
        ({"folder": "contracts/../secret"}, 422),
        ({"name": "a/b.pdf"}, 422),
        ({"name": "notes.md", "content_base64": base64.b64encode(b"# x").decode()}, 422),
        ({"name": "fake.pdf", "content_base64": base64.b64encode(b"hello").decode()}, 422),
        ({"name": "table.xlsx", "content_base64": base64.b64encode(PDF).decode()}, 422),
        ({"content_base64": "not base64!"}, 422),
        ({"extra": True}, 422),
    ],
)
def test_requests_the_job_could_not_take_are_refused(
    client: TestClient, deployment: Deployment, fields: dict[str, Any], status: int
) -> None:
    res = client.post(URL, json=document(**fields), headers=bearer(token()))
    assert res.status_code == status, res.text
    assert deployment.ingest.run_bodies == []


def test_a_name_the_job_filters_leave_out_is_refused(client: TestClient) -> None:
    # csv is a type the operation takes, but the job reads only pdf, txt and docx
    res = client.post(
        URL,
        json=document("notes.csv", b"a,b\n1,2\n"),
        headers=bearer(token()),
    )
    assert res.status_code == 422
    assert "filters" in res.json()["detail"]


def test_a_document_above_the_limit_is_refused(client: TestClient) -> None:
    res = client.post(URL, json=document(content=PDF + b"0" * 2**20), headers=bearer(token()))
    assert res.status_code == 413


def test_office_documents_are_recognised_by_content() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<w/>")
    assert service_uploads.looks_like("docx", buffer.getvalue())
    assert not service_uploads.looks_like("xlsx", buffer.getvalue())
    assert service_uploads.looks_like("txt", "Grüße\n".encode())
    assert not service_uploads.looks_like("txt", b"\x00\x01")


def test_the_job_filters_follow_the_ingester_dialect() -> None:
    target = service_uploads.Target("j", "c", "docs", "docs/a", ("**/*.pdf",), ("drafts/**",))
    assert target.relative("x.pdf") == "a/x.pdf"
    assert service_uploads.read_by_job(target, "x.pdf")
    assert service_uploads.read_by_job(target, "a/x.pdf")
    assert not service_uploads.read_by_job(target, "drafts/x.pdf")
    assert not service_uploads.read_by_job(target, "a/x.docx")


def test_a_symbolic_link_in_the_folder_is_not_followed(
    client: TestClient, deployment: Deployment, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (deployment.documents / "contracts" / "2026").symlink_to(outside)
    res = client.post(URL, json=document(), headers=bearer(token()))
    assert res.status_code == 422
    assert list(outside.iterdir()) == []


def test_a_request_that_arrives_while_a_run_starts_keeps_its_note(tmp_path: Path) -> None:
    config_dir = str(tmp_path)
    first = service_uploads.remember(config_dir, "contracts", "svc-flow-events")
    second = service_uploads.remember(config_dir, "contracts", "flow-engine")

    service_uploads.forget(config_dir, "contracts", first)
    assert service_uploads.pending_jobs(config_dir)["contracts"]["by"] == "flow-engine"

    service_uploads.forget(config_dir, "contracts", second)
    assert service_uploads.pending_jobs(config_dir) == {}


def test_a_damaged_archive_is_not_an_office_document() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text")
    content = bytearray(buffer.getvalue())
    assert service_uploads.looks_like("odt", bytes(content))
    # The compression method of the member, in the central directory: one nobody supports.
    content[content.index(b"PK\x01\x02") + 10] = 99
    assert not service_uploads.looks_like("odt", bytes(content))


def test_deleting_a_job_withdraws_its_approvals(
    client: TestClient, deployment: Deployment
) -> None:
    service_uploads.remember(str(deployment.config_dir), "contracts", "svc-flow-events")
    res = _admin(client).delete(
        "/api/v1/rag/ingest/jobs/contracts", headers={"X-CSRF-Token": _CSRF}
    )
    assert res.status_code == 200, res.text
    assert service_uploads.clients_of(str(deployment.config_dir), "contracts") == []
    assert service_uploads.pending_jobs(str(deployment.config_dir)) == {}


# ── the approvals ─────────────────────────────────────────────────────────────


def test_an_administrator_approves_and_withdraws_clients(
    client: TestClient, deployment: Deployment
) -> None:
    admin = _admin(client)
    url = "/api/v1/rag/ingest/jobs/contracts/service-uploads"
    assert admin.get(url).json()["clients"] == ["flow-engine", "svc-flow-events"]
    res = admin.put(url, json={"clients": ["svc-flow-events"]}, headers={"X-CSRF-Token": _CSRF})
    assert res.status_code == 200
    assert res.json()["clients"] == ["svc-flow-events"]
    assert admin.put(url, json={"clients": []}).status_code == 403  # no CSRF token
    assert admin.put(
        url, json={"clients": ["not a client"]}, headers={"X-CSRF-Token": _CSRF}
    ).status_code == 422
    assert deployment.audit_lines()[-1]["action"] == "rag.uploads.approve"


def test_a_rebuilding_job_cannot_be_approved(client: TestClient) -> None:
    res = _admin(client).put(
        "/api/v1/rag/ingest/jobs/rebuild/service-uploads",
        json={"clients": ["svc-flow-events"]},
        headers={"X-CSRF-Token": _CSRF},
    )
    assert res.status_code == 409


def test_the_overview_of_a_job_lists_the_approved_clients(client: TestClient) -> None:
    page = _admin(client).get("/partials/ingest/jobs/contracts/overview")
    assert page.status_code == 200
    assert 'data-upload-client="svc-flow-events"' in page.text
    assert 'data-ingest-action="uploads-allow"' in page.text


# ── the catalog entry ─────────────────────────────────────────────────────────


def _declaration() -> dict[str, Any]:
    data = yaml.safe_load((REPO / "catalog" / "exposes.yaml").read_text(encoding="utf-8"))
    assert set(data) == {"exposes"}
    return data


def test_the_catalog_declaration_passes_the_kit_schema() -> None:
    import importlib.resources

    import jsonschema

    schema = json.loads(
        importlib.resources.files("papaia_kit")
        .joinpath("_data/schemas/exposes.v1.schema.json")
        .read_text(encoding="utf-8")
    )
    jsonschema.Draft202012Validator(schema).validate(_declaration()["exposes"])


def test_the_catalog_declaration_matches_the_route() -> None:
    (entry,) = _declaration()["exposes"]
    assert entry["id"] == service_uploads.CATALOG_ID
    assert entry["audience"] == get_settings().manager_api_audience
    (operation,) = entry["operations"]
    assert operation["name"] == service_uploads.OPERATION
    assert operation["version"] == service_uploads.VERSION
    assert operation["path"] == URL
    schema = operation["input_schema"]
    assert set(schema["properties"]) == set(PutDocumentBody.model_fields)
    required = {n for n, f in PutDocumentBody.model_fields.items() if f.is_required()}
    assert set(schema["required"]) == required
