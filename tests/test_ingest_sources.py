"""Named sources, registry credentials and the rights provider of qdrant-ingest 1.3.

The mirror of the schema first (what a reference resolves to, what is refused), then the Sources
page's service against the fake ingester (create, change, delete only while unused, the
connection test that says what it cannot check), and the one-time move of a stored credential
into the connection registry, whose order must never leave a job without a credential.
"""
from __future__ import annotations

import dataclasses
import json
import os
import ssl
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from papaia_kit.errors import ErrorClass
from papaia_kit.exchange import ExchangeError

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-sources-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-sources-workspace-")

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

from app.config import get_settings  # noqa: E402
from app.core import connect_registry  # noqa: E402
from app.core.audit import audit_path  # noqa: E402
from app.core.ingest import job_forms, jobspec, registry_move, runs  # noqa: E402
from app.core.ingest import secrets as store  # noqa: E402
from app.core.ingest.client import IngestClient  # noqa: E402
from app.core.ingest.errors import (  # noqa: E402
    CatalogRejected,
    Conflict,
    IngestRejected,
    InvalidJob,
    InvalidRequest,
    NotFound,
)
from app.core.ingest.jobs_service import JobsService  # noqa: E402
from app.core.ingest.jobspec import RuleContext  # noqa: E402
from app.core.ingest.sources_service import REACH_NOT_AVAILABLE, SourcesService  # noqa: E402
from app.core.vectordb.ingest_file import CONNECTIONS_RELPATH  # noqa: E402
from tests.fake_ingest import TOKEN, FakeIngest  # noqa: E402
from tests.fake_qdrant import Fleet  # noqa: E402

KEY = "a-long-random-connections-secret"
VALUE = "s3cr3t-value-that-must-never-leak"
NC_URL = "https://cloud.example.org/remote.php/dav/files/svc-ingest"
CTX = RuleContext(
    connections=frozenset({"default"}),
    secrets=frozenset({"QI_SECRET_DAV"}),
)


def _nextcloud(**overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "name": "cloud",
        "type": "webdav",
        "url": NC_URL,
        "vendor": "nextcloud",
        "user": "svc-ingest",
        "pass": "${env:QI_SECRET_DAV}",
    }
    source.update(overrides)
    return source


def _job(job_id: str, source: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": job_id,
        "source": source,
        "target": {"collection": "kb", "connection": "default"},
        "mode": "upsert",
        "embedding": {"model": "nomic-embed-text"},
    }
    job.update(overrides)
    return job


def _catalog(sources: list[dict[str, Any]], jobs: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": 1, "sources": sources, "jobs": jobs}


def _fields(issues: list[jobspec.Issue]) -> dict[str, str]:
    return {issue.field: issue.message for issue in issues}


# ---------------------------------------------------------------------------
# The mirror of the schema
# ---------------------------------------------------------------------------


def test_a_reference_resolves_to_the_named_definition_with_the_folder_appended() -> None:
    document = _catalog(
        [_nextcloud(path="/Shared")],
        [_job("finance", {"ref": "cloud", "path": "Finance"})],
    )
    sources, issues = jobspec.parse_sources(document)
    resolved, problems = jobspec.resolve_source(document["jobs"][0], sources)

    assert issues == [] and problems == []
    assert resolved["source"]["type"] == "webdav"
    assert resolved["source"]["path"] == "/Shared/Finance"
    # The label of a resolved reference is the job's id unless the reference names one.
    assert resolved["source"]["label"] == "finance"


def test_a_catalog_with_a_named_source_and_its_jobs_is_valid() -> None:
    document = _catalog(
        [_nextcloud()],
        [
            _job("finance", {"ref": "cloud", "path": "Finance"}),
            _job("legal", {"ref": "cloud", "path": "Legal"}),
        ],
    )
    assert jobspec.check_catalog(document, CTX) == []


def test_a_reference_to_an_unknown_source_is_refused_at_the_reference() -> None:
    document = _catalog([], [_job("finance", {"ref": "nowhere"})])

    fields = _fields(jobspec.check_catalog(document, CTX))

    assert any(field.startswith("source") for field in fields), fields


def test_a_registry_reference_is_a_credential_from_the_registry() -> None:
    assert jobspec.credential_origin("${connect:nextcloud-svc}") == "connect"
    assert jobspec.credential_origin("${env:QI_SECRET_DAV}") == "local"
    assert jobspec.credential_origin("plain-text") is None
    assert jobspec.connect_account("${connect:nextcloud-svc}") == "nextcloud-svc"
    assert jobspec.connect_ref("nextcloud-svc") == "${connect:nextcloud-svc}"


def test_the_editor_writes_a_chosen_registry_account_as_a_reference() -> None:
    source = job_forms.authored_source(
        {"type": "webdav", "url": NC_URL, "vendor": "nextcloud", "user": "u",
         "pass": "connect:nextcloud-svc", "label": "docs"}
    )
    written = jobspec.minimise({**_job("docs", source)})

    assert written["source"]["pass"] == "${connect:nextcloud-svc}"


def test_rights_from_nextcloud_need_a_nextcloud_address() -> None:
    document = _catalog(
        [_nextcloud(url="https://dav.example.org/files", rights={"provider": "nextcloud"})],
        [_job("finance", {"ref": "cloud"})],
    )

    fields = _fields(jobspec.check_catalog(document, CTX))

    assert any(field.startswith("sources.cloud") for field in fields), fields


def test_a_job_with_rights_from_its_source_sets_no_folder_rules_and_does_not_append() -> None:
    rights = {"provider": "nextcloud", "group_map": {"Finance": "/staff/finance"}}
    document = _catalog(
        [_nextcloud(rights=rights)],
        [
            _job(
                "finance",
                {"ref": "cloud", "path": "Finance"},
                mode="append",
                target={
                    "collection": "kb",
                    "connection": "default",
                    "acl_rules": [{"prefix": "a/", "groups": ["x"]}],
                },
            )
        ],
    )

    fields = _fields(jobspec.check_catalog(document, CTX))

    assert "target.acl_rules" in fields and "mode" in fields


def test_a_reference_is_written_back_as_a_reference() -> None:
    written = jobspec.minimise(_job("finance", {"ref": "cloud", "path": "Finance", "label": ""}))

    assert written["source"] == {"ref": "cloud", "path": "Finance"}


def test_a_named_source_is_written_without_a_label_and_with_its_rights() -> None:
    entry = SourcesService.entry_of(
        "cloud",
        {
            "type": "webdav", "url": NC_URL, "vendor": "nextcloud", "user": "svc",
            "pass": "QI_SECRET_DAV", "path": "", "rclone_flags": "",
            "rights": {"provider": "nextcloud", "group_map": {" Finance ": " /staff/finance "},
                       "timeout_seconds": None},
        },
    )

    assert entry["name"] == "cloud"
    assert "label" not in entry
    assert entry["pass"] == "${env:QI_SECRET_DAV}"
    assert entry["rights"]["group_map"] == {"Finance": "/staff/finance"}


# ---------------------------------------------------------------------------
# The Sources page's service
# ---------------------------------------------------------------------------


class Env:
    def __init__(
        self, config_dir: Path, jobs: JobsService, sources: SourcesService, ingest: FakeIngest
    ) -> None:
        self.config_dir = config_dir
        self.jobs = jobs
        self.sources = sources
        self.ingest = ingest

    @property
    def jobs_file(self) -> Path:
        return self.config_dir / "ai" / "rag" / "catalog" / "jobs.yaml"

    def write(self, document: Mapping[str, Any]) -> None:
        self.jobs_file.write_text(yaml.safe_dump(dict(document), sort_keys=False), "utf-8")

    def document(self) -> dict[str, Any]:
        return yaml.safe_load(self.jobs_file.read_text(encoding="utf-8"))

    def audit_text(self) -> str:
        path = audit_path(str(self.config_dir))
        return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    config_dir = tmp_path / "config"
    (config_dir / CONNECTIONS_RELPATH.parent).mkdir(parents=True)
    (config_dir / ".env").write_text("COMPOSE_PROFILES=keycloak,rag\n", encoding="utf-8")
    (config_dir / "ai" / "rag" / ".env").write_text(
        f"QI_CONNECTIONS_SECRET={KEY}\nQI_API_TOKEN={TOKEN}\n", encoding="utf-8"
    )
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "papaia_config_dir": str(config_dir),
            "qdrant_ingest_url": "http://qdrant-ingest:8300",
        }
    )

    async def idle(_kind: object) -> None:
        return None

    monkeypatch.setattr(runs.runner, "find_runner", idle)
    ingest = FakeIngest(config_dir)
    ingest.features = [*ingest.features, "named_sources", "rights_provider", "connect_registry"]
    fleet = Fleet()
    fleet.add("qdrant-ingest", ingest)
    client = IngestClient("http://qdrant-ingest:8300", TOKEN, transport=fleet.transport())
    environment = Env(
        config_dir,
        JobsService(settings, client=client),
        SourcesService(settings, client=client),
        ingest,
    )
    environment.write({"version": 1, "jobs": []})
    store.SecretsRepository(config_dir, KEY).set("QI_SECRET_DAV", VALUE)
    yield environment
    connect_registry.use(None)
    get_settings.cache_clear()


def _state(**overrides: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "type": "webdav", "url": NC_URL, "vendor": "nextcloud", "user": "svc-ingest",
        "pass": "QI_SECRET_DAV", "path": "", "rclone_flags": "", "rights": None,
    }
    state.update(overrides)
    return state


async def test_a_new_source_is_written_to_the_file_and_audited(env: Env) -> None:
    saved = await env.sources.save("cloud", _state(), create=True, etag=None, user="admin")

    assert saved.created and saved.verified
    [entry] = env.document()["sources"]
    assert entry["name"] == "cloud" and entry["pass"] == "${env:QI_SECRET_DAV}"
    assert "rag.ingest.source.create" in env.audit_text()
    assert VALUE not in env.audit_text()


async def test_a_saved_source_renders_the_egress_allow_list_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.ingest import egress

    calls: list[str] = []

    async def follow(settings: object) -> egress.Followed:
        calls.append("follow")
        return egress.Followed(False, "run papaia-ctl rag egress")

    monkeypatch.setattr(egress, "follow_catalog", follow)
    saved = await env.sources.save("cloud", _state(), create=True, etag=None, user="admin")
    assert calls == ["follow"]
    assert saved.egress == egress.Followed(False, "run papaia-ctl rag egress")
    # Nothing written, nothing to render.
    again = await env.sources.save(
        "cloud", _state(), create=False, etag=None, user="admin", original="cloud"
    )
    assert calls == ["follow"] and again.egress.done is None


async def test_a_source_with_a_setting_the_manager_does_not_know_is_not_overwritten(
    env: Env,
) -> None:
    await env.sources.save("cloud", _state(), create=True, etag=None, user="admin")
    document = env.document()
    document["sources"][0]["mirror"] = "b"
    env.write(document)

    with pytest.raises(InvalidJob) as refused:
        await env.sources.save(
            "cloud", _state(path="x"), create=False, etag=None, user="admin", original="cloud"
        )

    assert "sources.cloud.mirror" in [issue.field for issue in refused.value.issues]
    assert env.document() == document


async def test_a_second_source_of_the_same_name_is_refused(env: Env) -> None:
    await env.sources.save("cloud", _state(), create=True, etag=None, user="admin")

    with pytest.raises(InvalidJob):
        await env.sources.save("cloud", _state(), create=True, etag=None, user="admin")


async def test_the_list_names_the_jobs_and_the_origin_of_each_credential(env: Env) -> None:
    env.write(
        _catalog(
            [_nextcloud(), _nextcloud(name="registry", **{"pass": "${connect:nc-svc}"})],
            [_job("finance", {"ref": "cloud", "path": "Finance"})],
        )
    )

    view = await env.sources.overview()

    rows = {row.name: row for row in view.items}
    assert rows["cloud"].jobs == ("finance",) and not rows["cloud"].deletable
    assert [c.origin for c in rows["cloud"].credentials] == ["local"]
    assert [c.origin for c in rows["registry"].credentials] == ["connect"]
    assert rows["registry"].deletable


async def test_a_source_a_job_uses_is_not_deleted(env: Env) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))

    with pytest.raises(Conflict):
        await env.sources.delete("cloud", etag=None, user="admin")

    assert env.document()["sources"][0]["name"] == "cloud"


async def test_an_unused_source_is_deleted(env: Env) -> None:
    env.write(_catalog([_nextcloud()], []))

    await env.sources.delete("cloud", etag=None, user="admin")

    assert "sources" not in env.document()
    assert "rag.ingest.source.delete" in env.audit_text()


async def test_a_deleted_source_renders_the_egress_allow_list_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.ingest import egress

    calls: list[bool] = []

    async def follow(settings: object, *, removed: bool = False) -> egress.Followed:
        calls.append(removed)
        return egress.Followed(False, "run papaia-ctl rag egress")

    monkeypatch.setattr(egress, "follow_catalog", follow)
    env.write(_catalog([_nextcloud()], []))

    followed = await env.sources.delete("cloud", etag=None, user="admin")

    assert calls == [True]
    assert followed == egress.Followed(False, "run papaia-ctl rag egress")


async def test_a_deleted_job_renders_the_egress_allow_list_again(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.ingest import egress

    calls: list[bool] = []

    async def follow(settings: object, *, removed: bool = False) -> egress.Followed:
        calls.append(removed)
        return egress.Followed(True)

    monkeypatch.setattr(egress, "follow_catalog", follow)
    inline = {k: v for k, v in _nextcloud().items() if k != "name"}
    env.write(_catalog([], [_job("finance", inline)]))

    result = await env.jobs.delete("finance", etag=None, purge=False, user="admin")

    assert calls == [True]
    assert result.egress == egress.Followed(True)
    assert env.document()["jobs"] == []


async def test_deleting_an_unknown_source_is_not_found(env: Env) -> None:
    with pytest.raises(NotFound):
        await env.sources.delete("nowhere", etag=None, user="admin")


async def test_the_connection_test_checks_what_it_can_and_says_it_cannot_reach(env: Env) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))

    result = await env.sources.test("cloud")

    assert result.issues == ()
    assert result.reach == REACH_NOT_AVAILABLE
    assert result.jobs == ("finance",)


async def test_an_ingester_without_named_sources_makes_the_page_read_only(env: Env) -> None:
    env.ingest.features = [f for f in env.ingest.features if f != "named_sources"]

    view = await env.sources.overview()

    assert view.supported is False and not view.editable


# ---------------------------------------------------------------------------
# Moving a stored credential into the registry
# ---------------------------------------------------------------------------


class FakeRegistry:
    """The administrator routes of the connection registry, in memory."""

    def __init__(self) -> None:
        self.accounts: dict[str, dict[str, Any]] = {}
        self.received: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    def send(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        assert headers["Authorization"] == "Bearer exchanged"
        path = url.removeprefix("https://connect:8080")
        if method == "POST" and path == connect_registry.ACCOUNTS_PATH:
            request = json.loads(body or b"{}")
            self.received.append(request)
            account_id = f"acc{len(self.accounts) + 1}"
            account = {
                "id": account_id, "label": request["label"], "username": request["username"],
                "path": request["path"], "owner": f"service:{request['service_account']}",
                "target": {"id": request["target"], "protocol": "webdav",
                           "host": "cloud.example.org", "port": 443},
            }
            self.accounts[account_id] = account
            return 201, json.dumps(account).encode()
        if method == "DELETE" and path.startswith(connect_registry.ACCOUNTS_PATH + "/"):
            account_id = path.rsplit("/", 1)[-1]
            self.deleted.append(account_id)
            self.accounts.pop(account_id, None)
            return 204, b""
        if method == "GET" and path == connect_registry.ACCOUNTS_PATH:
            body_out = {"accounts": list(self.accounts.values()),
                        "service_accounts": ["svc-rag-ingest"]}
            return 200, json.dumps(body_out).encode()
        return 404, b'{"code": "CONNECT-NOT-FOUND"}'


@pytest.fixture
def registry() -> FakeRegistry:
    fake = FakeRegistry()
    connect_registry.use(
        connect_registry.Wiring(
            base_url="https://connect:8080",
            send=fake.send,
            exchange=lambda _token, _cid: "exchanged",
        )
    )
    return fake


def test_the_plan_names_every_use_and_whether_it_can_move() -> None:
    document = _catalog(
        [_nextcloud()],
        [_job("own", {"type": "webdav", "url": NC_URL, "vendor": "nextcloud", "user": "u",
                      "pass": "${env:QI_SECRET_DAV}", "label": "own"})],
    )

    plan = registry_move.plan(document, "QI_SECRET_DAV")

    assert plan.problem == ""
    assert plan.used_by == ("source:cloud", "own")
    assert plan.field == "pass" and plan.protocol == "webdav"


@pytest.mark.parametrize(("source", "server"), [
    ({"type": "webdav", "url": "https://Cloud.Example.org/dav"}, ("cloud.example.org", 443)),
    ({"type": "webdav", "url": "http://cloud.example.org:8080/"}, ("cloud.example.org", 8080)),
    ({"type": "webdav", "url": "http://cloud.example.org/"}, ("cloud.example.org", 80)),
    ({"type": "webdav", "url": "https://cloud.example.org:99999/"}, ("cloud.example.org", None)),
    ({"type": "webdav", "url": "cloud.example.org/dav"}, ("cloud.example.org", None)),
    ({"type": "sftp", "host": "files.example.org"}, ("files.example.org", 22)),
    ({"type": "sftp", "host": "files.example.org", "port": 2222}, ("files.example.org", 2222)),
    ({"type": "sftp", "host": "files.example.org", "port": "${env:P}"},
     ("files.example.org", None)),
    ({"type": "smb", "host": "files.example.org"}, ("files.example.org", 445)),
])
def test_the_plan_names_host_and_port_of_the_server(
    source: dict[str, Any], server: tuple[str, int | None]
) -> None:
    job = {**source, "label": "x", "user": "u", "pass": "${env:QI_SECRET_DAV}"}
    plan = registry_move.plan(_catalog([], [_job("a", job), _job("b", job)]), "QI_SECRET_DAV")
    assert plan.servers == (server,)


def test_a_source_without_a_server_counts_as_one_of_its_own() -> None:
    job = {"type": "s3", "bucket": "b", "access_key_id": "AKIA",
           "secret_access_key": "${env:QI_SECRET_DAV}", "label": "x"}
    there = _job("there", {**job, "endpoint": "https://s3.example.org"})
    for elsewhere in (job, {**job, "endpoint": ""}):
        plan = registry_move.plan(_catalog([], [_job("aws", elsewhere), there]), "QI_SECRET_DAV")
        assert plan.problem == "" and plan.used_by == ("aws", "there")
        assert plan.servers == (("", None), ("s3.example.org", 443))


def test_an_access_key_id_does_not_move_alone() -> None:
    document = _catalog(
        [],
        [_job("bucket", {"type": "s3", "endpoint": "https://s3.example.org", "bucket": "b",
                         "access_key_id": "${env:QI_SECRET_DAV}", "label": "bucket"})],
    )

    assert registry_move.plan(document, "QI_SECRET_DAV").problem


async def test_a_move_creates_the_account_rewrites_the_references_and_drops_the_value(
    env: Env, registry: FakeRegistry
) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))

    account = await registry_move.move(
        env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
        path="", access_token="person", cid="cid-1", user="admin",
    )

    assert registry.received[0]["secret"] == {"password": VALUE}
    assert registry.received[0]["service_account"] == "svc-rag-ingest"
    assert env.document()["sources"][0]["pass"] == f"${{connect:{account}}}"
    assert "QI_SECRET_DAV" not in store.SecretsRepository(env.config_dir, KEY).snapshot().names
    assert "rag.ingest.secret.move" in env.audit_text()
    assert VALUE not in env.audit_text()


async def test_a_move_the_ingester_refuses_removes_the_account_and_changes_nothing(
    env: Env, registry: FakeRegistry
) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))
    before = env.jobs_file.read_bytes()
    env.ingest.validation_errors = [
        {"job_id": None, "field": "sources.cloud.pass", "message": "unknown account"}
    ]

    with pytest.raises(InvalidJob):
        await registry_move.move(
            env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
            path="", access_token="person", cid="cid-1", user="admin",
        )

    assert registry.deleted == ["acc1"] and registry.accounts == {}
    assert env.jobs_file.read_bytes() == before
    assert "QI_SECRET_DAV" in store.SecretsRepository(env.config_dir, KEY).snapshot().names


@pytest.mark.parametrize("call", ["reload", "config"])
async def test_a_move_the_ingester_answers_with_an_error_leaves_no_dangling_reference(
    env: Env, registry: FakeRegistry, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))
    before = env.jobs_file.read_bytes()
    original = getattr(env.jobs.client, call)
    calls = 0

    async def refuse() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if env.jobs_file.read_bytes() != before:
            raise IngestRejected(500, "broken")
        return await original()

    monkeypatch.setattr(env.jobs.client, call, refuse)

    with pytest.raises(IngestRejected):
        await registry_move.move(
            env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
            path="", access_token="person", cid="cid-1", user="admin",
        )

    assert env.jobs_file.read_bytes() == before
    assert registry.accounts == {}
    assert "QI_SECRET_DAV" in store.SecretsRepository(env.config_dir, KEY).snapshot().names


async def test_a_move_refused_for_a_job_that_references_the_location_is_rolled_back(
    env: Env, registry: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))
    before = env.jobs_file.read_bytes()

    async def refused() -> dict[str, Any]:
        error = {"job_id": "finance", "field": "source.pass", "message": "unknown account"}
        return {"valid": False, "applied": True, "errors": [error]}

    monkeypatch.setattr(env.jobs.client, "config", refused)

    with pytest.raises(CatalogRejected):
        await registry_move.move(
            env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
            path="", access_token="person", cid="cid-1", user="admin",
        )

    assert env.jobs_file.read_bytes() == before
    assert registry.accounts == {}
    assert "QI_SECRET_DAV" in store.SecretsRepository(env.config_dir, KEY).snapshot().names


def _refused_exchange(_token: str, cid: str) -> str:
    raise ExchangeError(
        ErrorClass.FORBIDDEN_OR_NOT_FOUND, "exchange_refused", audience="papaia-connect",
        correlation_id=cid,
    )


def _not_reached(*_args: Any) -> tuple[int, bytes]:
    raise httpx.ConnectError("refused")


def _no_handshake(*_args: Any) -> tuple[int, bytes]:
    raise ssl.SSLCertVerificationError(1, "certificate verify failed")


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"connected": lambda: False}, "not_connected"),
        ({"exchange": _refused_exchange}, "not_paired"),
        ({"send": _not_reached}, "unreachable"),
        ({"send": _no_handshake}, "tls"),
    ],
)
async def test_a_move_that_does_not_reach_the_registry_changes_nothing(
    env: Env, registry: FakeRegistry, changes: dict[str, Any], reason: str
) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))
    jobs, stored = env.jobs_file.read_bytes(), env.config_dir / store.SECRETS_RELPATH
    secrets = stored.read_bytes()
    wiring = connect_registry.Wiring("https://connect:8080", registry.send, lambda _t, _c: "x")
    connect_registry.use(dataclasses.replace(wiring, **changes))

    with pytest.raises(connect_registry.ConnectError) as caught:
        await registry_move.move(
            env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
            path="", access_token="person", cid="cid-1", user="admin",
        )

    assert caught.value.reason == reason
    assert registry.received == []
    assert env.jobs_file.read_bytes() == jobs
    assert stored.read_bytes() == secrets
    assert VALUE not in env.audit_text()


async def test_a_move_the_ingester_did_not_apply_keeps_the_stored_value(
    env: Env, registry: FakeRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.write(_catalog([_nextcloud()], [_job("finance", {"ref": "cloud"})]))

    async def stale() -> dict[str, Any]:
        return {"valid": False, "applied": False, "errors": []}

    monkeypatch.setattr(env.jobs.client, "config", stale)

    await registry_move.move(
        env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
        path="", access_token="person", cid="cid-1", user="admin",
    )

    assert "QI_SECRET_DAV" in store.SecretsRepository(env.config_dir, KEY).snapshot().names


async def test_a_credential_of_the_environment_does_not_move(
    env: Env, registry: FakeRegistry
) -> None:
    rag_env = env.config_dir / "ai" / "rag" / ".env"
    rag_env.write_text(rag_env.read_text() + "QI_SECRET_ENVONLY=x\n", encoding="utf-8")

    with pytest.raises(Conflict):
        await registry_move.move(
            env.jobs, env.jobs.settings, "QI_SECRET_ENVONLY", target="t1", label="",
            username="", path="", access_token="person", cid="cid-1", user="admin",
        )
    assert registry.received == []


async def test_a_credential_nobody_uses_does_not_move(env: Env, registry: FakeRegistry) -> None:
    with pytest.raises(InvalidRequest):
        await registry_move.move(
            env.jobs, env.jobs.settings, "QI_SECRET_DAV", target="t1", label="", username="",
            path="", access_token="person", cid="cid-1", user="admin",
        )
    assert registry.received == []


# ---------------------------------------------------------------------------
# The registry's answers
# ---------------------------------------------------------------------------


def test_only_accounts_of_the_ingester_and_of_the_protocol_are_offered() -> None:
    owned = connect_registry.parse_service_owned(
        json.dumps(
            {
                "accounts": [
                    {"id": "a", "owner": "service:svc-rag-ingest",
                     "target": {"protocol": "webdav", "host": "h"}},
                    {"id": "b", "owner": "service:other",
                     "target": {"protocol": "webdav", "host": "h"}},
                    {"id": "c", "owner": "service:svc-rag-ingest",
                     "target": {"protocol": "smb", "host": "h"}},
                ],
                "service_accounts": ["svc-rag-ingest"],
            }
        ).encode()
    )

    usable = connect_registry.usable_accounts(owned, "svc-rag-ingest", "webdav")

    assert [a.id for a in usable] == ["a"]
    assert connect_registry.usable_accounts(owned, "svc-rag-ingest", "gdrive") == ()


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (403, b'{"code": "CONNECT-FORBIDDEN", "message": "x"}', "no_role"),
        (404, b'{"detail": "Not Found"}', "unsupported"),
        (404, b'{"code": "CONNECT-NOT-FOUND"}', "not_found"),
        (401, b"", "not_accepted"),
        (500, b"boom", "unavailable"),
    ],
)
def test_a_refusal_keeps_only_its_reason(status: int, body: bytes, reason: str) -> None:
    def send(*_args: Any) -> tuple[int, bytes]:
        return status, body

    connect_registry.use(
        connect_registry.Wiring("https://connect:8080", send, lambda _t, _c: "exchanged")
    )
    try:
        with pytest.raises(connect_registry.ConnectError) as caught:
            connect_registry.service_owned(get_settings(), "person", "cid")
    finally:
        connect_registry.use(None)

    assert caught.value.reason == reason
