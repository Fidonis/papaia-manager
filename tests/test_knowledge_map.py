"""The knowledge-map page: reading the rendered map, the operator files, the job that writes
them, and the pass-through to the map server's admin API (a fake behind an httpx transport).
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-km-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-km-workspace-")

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

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import knowledge_map as km  # noqa: E402
from app.core.audit import audit_path  # noqa: E402
from app.core.config import service as svc  # noqa: E402
from app.core.ctl import CtlError  # noqa: E402
from app.core.jobs import Job, JobContext, JobQueue  # noqa: E402
from app.core.knowledge_map_jobs import RenderRefusedError, write_callback  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers.knowledge_map_deps import get_knowledge_map_transport  # noqa: E402

_CSRF = "test-csrf-token-value"
_HEADERS = {"X-CSRF-Token": _CSRF}
_BASE = "/api/v1/knowledge-map"
_TOKEN = "admin-token-for-tests"

WIKI = {
    "id": "wiki.main",
    "kind": "source",
    "system": "Company wiki",
    "coverage": "Processes and checklists",
    "topics": [{"id": "org.processes", "label": "Processes"}],
    "example_queries": ["escalation procedure"],
    "access": [
        {"via": "mcp", "target": "MediaWiki", "best_for": "current pages"},
        {"via": "rag", "target": "Qdrant", "collection": "wiki", "required_roles": ["staff"]},
    ],
    "provenance": {"declared_by": "addon:mediawiki"},
}
# What the map server records, as its admin stats and suggestions report it.
TELEMETRY = {"enabled": True, "learning_mode": "aggregate", "retention_days": 30,
             "min_profiles": 3, "min_occurrences": 5}
CALENDAR = {
    "id": "mcp.calendar",
    "kind": "mcp",
    "system": "Calendar",
    "undeclared": True,
    "access": [{"via": "mcp", "target": "Calendar"}],
}


# ── fixtures ────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "knowledge-map" / "manifests").mkdir(parents=True)
    (directory / "ai" / "knowledge-map").mkdir(parents=True)
    (directory / ".env").write_text("COMPOSE_PROFILES=librechat,knowledge-map\n", encoding="utf-8")
    (directory / km.MODULE_ENV).write_text(f"KM_ADMIN_TOKEN={_TOKEN}\n", encoding="utf-8")
    for entry in (WIKI, CALENDAR):
        (directory / "knowledge-map" / "manifests" / f"{entry['id']}.yaml").write_text(
            yaml.safe_dump(entry), encoding="utf-8"
        )
    (directory / "knowledge-map" / "lints.yaml").write_text(
        yaml.safe_dump({
            "generated_at": "2026-11-14T10:00:00+00:00",
            "findings": [{"severity": "high", "code": "undeclared_server",
                          "target": "mcp.calendar", "message": "Calendar describes nothing"}],
            "warnings": [],
        }),
        encoding="utf-8",
    )
    return directory


class FakeMapServer:
    """The admin API of the map server, as far as the page uses it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.decisions: dict[str, str] = {}
        self.stats_days: list[str] = []
        # A test sets these to make the stats answer something else.
        self.stats_body: Any = None
        self.stats_status = 200
        self.suggestions = [
            {"id": "aaaaaaaaaaaa", "kind": "example_query", "target": "wiki.main",
             "title": "Add an example", "evidence": {"occurrences": 6},
             "patch": {"example_queries": ["escalation procedure", "who is on call"]}},
            {"id": "bbbbbbbbbbbb", "kind": "gold_question", "target": None,
             "title": "Keep as gold", "gold": {"q": "weather in Lisbon", "kind": "abstention"}},
            {"id": "cccccccccccc", "kind": "declare", "target": "mcp.calendar",
             "title": "Describe the calendar",
             "declaration": {"sources": [{"id": "calendar.team", "system": "Calendar",
                                          "coverage": "x",
                                          "access": [{"via": "mcp", "target": "Calendar"}]}]}},
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") != f"Bearer {_TOKEN}":
            return httpx.Response(401, json={"error": "unauthorized"})
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        path = request.url.path
        if path == "/admin/api/map":
            return httpx.Response(
                200, json={"entries": [WIKI], "settings": {"embedder": "lexical"}}
            )
        if path == "/admin/api/simulate":
            return httpx.Response(200, json={"abstention": False, "results": [
                {"source_id": "wiki.main", "system": "Company wiki", "confidence": 0.8}]})
        if path == "/admin/api/suggestions":
            open_ = [s for s in self.suggestions if s["id"] not in self.decisions]
            return httpx.Response(200, json={"suggestions": open_, "telemetry": TELEMETRY})
        if path.startswith("/admin/api/suggestions/"):
            self.decisions[path.split("/")[4]] = body["decision"]
            return httpx.Response(200, json={"recorded": True})
        if path == "/admin/api/stats":
            self.stats_days.append(request.url.params.get("days", ""))
            if self.stats_body is not None or self.stats_status != 200:
                return httpx.Response(self.stats_status, json=self.stats_body)
            return httpx.Response(200, json={
                "totals": {"requests": 12, "abstention_rate": 0.25},
                "top_sources": {"wiki.main": 9}, "unmatched": [],
                "telemetry": TELEMETRY})
        if path == "/admin/api/probe":
            return httpx.Response(200, json={"routable": True, "degraded": False, "results": [
                {"question": q, "draft_place": 0, "margin": 0.2, "abstention": False,
                 "ranked": [{"source_id": body["entry"]["id"], "confidence": 0.7}]}
                for q in body["questions"]]})
        if path == "/admin/api/eval":
            return httpx.Response(200, json={"all": {"hit_at_1": 1.0}})
        return httpx.Response(404, json={"error": "not_found"})


@pytest.fixture
def server() -> FakeMapServer:
    return FakeMapServer()


@pytest.fixture
def queue(config_dir: Path) -> Iterator[JobQueue]:
    app_main._job_queue = JobQueue(config_dir=str(config_dir))  # noqa: SLF001
    yield app_main._job_queue  # noqa: SLF001
    app_main._job_queue = None  # noqa: SLF001


@pytest.fixture
def client(config_dir: Path, server: FakeMapServer, queue: JobQueue) -> Iterator[TestClient]:
    get_settings.cache_clear()
    settings = get_settings().model_copy(update={"papaia_config_dir": str(config_dir)})
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_knowledge_map_transport] = lambda: httpx.MockTransport(
        server.handler
    )
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()


def _as(client: TestClient, *roles: str) -> TestClient:
    session = {
        "user": {"sub": "u-1", "preferred_username": "admin", "roles": list(roles),
                 "exp": int(time.time()) + 3600},
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    return client


# ── who may call it ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [_BASE, f"{_BASE}/server", f"{_BASE}/suggestions", f"{_BASE}/unmatched.csv", "/knowledge-map"],
)
def test_only_administrators_may_look(client: TestClient, path: str) -> None:
    assert _as(client, "user").get(path).status_code == 403


def test_nothing_changes_without_the_csrf_token(client: TestClient) -> None:
    admin = _as(client, "admin")
    assert admin.put(f"{_BASE}/files/overrides", json={"content": ""}).status_code == 403
    assert admin.post(f"{_BASE}/simulate", json={"need": "x"}).status_code == 403


# ── reading ─────────────────────────────────────────────────────────────────────────────────


def test_the_overview_reads_the_rendered_map_from_disk(client: TestClient) -> None:
    data = _as(client, "admin").get(_BASE).json()
    assert data["active"] is True and data["admin_api"] is True
    entries = {e["id"]: e for e in data["entries"]}
    assert [p["via"] for p in entries["wiki.main"]["access"]] == ["mcp", "rag"]
    assert entries["wiki.main"]["declared_by"] == "addon:mediawiki"
    assert entries["mcp.calendar"]["undeclared"] is True
    assert data["findings"][0]["code"] == "undeclared_server"
    assert [f["key"] for f in data["files"]] == ["sources", "overrides", "goldset", "governance"]


def test_legacy_single_path_entries_read_as_one_path(tmp_path: Path) -> None:
    (tmp_path / "knowledge-map" / "manifests").mkdir(parents=True)
    (tmp_path / "knowledge-map" / "manifests" / "crm.main.yaml").write_text(
        yaml.safe_dump({"id": "crm.main", "access": {"mcp_server": "crm", "key_tools": ["find"]}}),
        encoding="utf-8",
    )
    (entry,) = km.rendered(str(tmp_path))["entries"]
    assert entry["access"] == [{"via": "mcp", "target": "crm", "key_tools": ["find"]}]


def test_the_page_and_sidebar_follow_the_profile(client: TestClient, config_dir: Path) -> None:
    page = _as(client, "admin").get("/knowledge-map")
    assert page.status_code == 200 and 'href="/knowledge-map"' in page.text
    (config_dir / ".env").write_text("COMPOSE_PROFILES=librechat\n", encoding="utf-8")
    page = _as(client, "admin").get("/knowledge-map")
    assert 'href="/knowledge-map"' not in page.text
    # The way to switch it on is the Modules tab.
    assert 'href="/settings/modules"' in page.text


def test_a_generated_placeholder_is_no_token(config_dir: Path) -> None:
    (config_dir / km.MODULE_ENV).write_text("KM_ADMIN_TOKEN=GENERATE_KM_ADMIN_TOKEN\n")
    assert km.admin_token(str(config_dir)) == ""


# ── the map server ──────────────────────────────────────────────────────────────────────────


def test_simulate_passes_the_role_set_through(client: TestClient, server: FakeMapServer) -> None:
    res = _as(client, "admin").post(
        f"{_BASE}/simulate", json={"need": "escalation", "roles": ["staff"]}, headers=_HEADERS
    )
    assert res.json()["results"][0]["source_id"] == "wiki.main"
    assert server.calls[-1] == ("POST", "/admin/api/simulate",
                                {"need": "escalation", "roles": ["staff"]})


def test_an_unreachable_or_refusing_server_is_a_503(client: TestClient, config_dir: Path) -> None:
    (config_dir / km.MODULE_ENV).write_text("KM_ADMIN_TOKEN=wrong\n")
    res = _as(client, "admin").get(f"{_BASE}/server")
    assert res.status_code == 503 and "refused" in res.json()["detail"]
    (config_dir / km.MODULE_ENV).write_text("")
    res = _as(client, "admin").get(f"{_BASE}/server")
    assert res.status_code == 503 and "KM_ADMIN_TOKEN" in res.json()["detail"]


def test_rejecting_tells_the_server_and_audits(
    client: TestClient, server: FakeMapServer, config_dir: Path
) -> None:
    res = _as(client, "admin").post(
        f"{_BASE}/suggestions/aaaaaaaaaaaa", json={"decision": "rejected"}, headers=_HEADERS
    )
    assert res.json() == {"status": "rejected"}
    assert server.decisions == {"aaaaaaaaaaaa": "rejected"}
    assert "knowledge-map.suggestion.reject" in audit_path(str(config_dir)).read_text()


def test_accepting_queues_a_write_of_the_servers_version(
    client: TestClient, queue: JobQueue
) -> None:
    res = _as(client, "admin").post(
        f"{_BASE}/suggestions/aaaaaaaaaaaa",
        json={"decision": "accepted", "confirm_no_personal_data": True},
        headers=_HEADERS,
    )
    assert res.status_code == 202 and res.json()["file"] == "overrides"
    job = queue.get_job(res.json()["job_id"])
    assert job is not None and job.params["suggestion"] == "aaaaaaaaaaaa"


def test_a_suggestion_that_is_not_on_offer_any_more_is_a_409(client: TestClient) -> None:
    # Ids are hashes of the content: an unknown one is one that changed since the list was read.
    res = _as(client, "admin").post(
        f"{_BASE}/suggestions/dddddddddddd", json={"decision": "accepted"}, headers=_HEADERS
    )
    assert res.status_code == 409 and "decide again" in res.json()["detail"]


# ── the operator files ──────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "content", "fragment"),
    [
        ("sources", "sources:\n  - {id: Bad Id, system: x, coverage: y}\n", "valid id"),
        ("sources", "sources:\n  - {id: a.b, kind: oracle, system: x, coverage: y}\n", "kind"),
        ("sources", "sources:\n  - {id: a.b, kind: reference, system: x, coverage: y}\n",
         "location"),
        ("sources", "sources:\n  - {id: a.b, system: x, coverage: y, access: [{via: rag}]}\n",
         "target"),
        ("overrides", "sources:\n  wiki.main: {id: other}\n", "id"),
        ("goldset", "questions:\n  - {q: hello, kind: single}\n", "expected"),
        ("goldset", "- just a list\n", "mapping"),
    ],
)
def test_drafts_are_checked_before_they_are_written(key: str, content: str, fragment: str) -> None:
    problems = km.check(key, content)
    assert problems and fragment in problems[0]


@pytest.mark.parametrize("entry_id", ["source.a._b", "source.-b", "a..b", "a.b.", "wiki.main\n"])
def test_an_id_the_core_refuses_is_refused_before_the_render(entry_id: str) -> None:
    # The core's rule: every dot-separated segment starts with a letter or a digit.
    content = yaml.safe_dump({"sources": [{"id": entry_id, "system": "x", "coverage": "y"}]})
    problems = km.check("sources", content)
    assert problems and "valid id" in problems[0]


@pytest.mark.parametrize("entry_id", ["wiki", "source.a_b-c", "agent.helpdesk.v2", "a.0"])
def test_an_id_the_core_accepts_passes(entry_id: str) -> None:
    content = yaml.safe_dump({"sources": [{"id": entry_id, "system": "x", "coverage": "y"}]})
    assert km.check("sources", content) == []


def test_a_valid_draft_has_no_problems() -> None:
    assert km.check("sources", yaml.safe_dump({"sources": [{
        "id": "files.protocols", "kind": "reference", "system": "Share",
        "coverage": "PDF protocols", "location": "Nextcloud/04"}]})) == []
    assert km.check("goldset", "questions:\n  - {q: weather, kind: abstention}\n") == []


def test_writing_a_file_queues_a_job_and_refuses_a_stale_revision(
    client: TestClient, config_dir: Path
) -> None:
    admin = _as(client, "admin")
    res = admin.put(f"{_BASE}/files/goldset", json={"content": "questions: []\n", "revision": ""},
                    headers=_HEADERS)
    assert res.status_code == 202
    km.write_file(str(config_dir), "goldset", b"questions: []\n", expected_revision="")
    res = admin.put(f"{_BASE}/files/goldset", json={"content": "questions: []\n", "revision": ""},
                    headers=_HEADERS)
    assert res.status_code == 409
    res = admin.put(f"{_BASE}/files/goldset", json={"content": "- x\n", "revision": ""},
                    headers=_HEADERS)
    assert res.status_code == 422


def test_writes_keep_the_previous_version(config_dir: Path) -> None:
    config = str(config_dir)
    first = km.write_file(config, "overrides", b"sources: {}\n", expected_revision="")
    km.write_file(config, "overrides", b"sources: {a.b: {}}\n", expected_revision=first.revision)
    (backup,) = (config_dir / km.HISTORY_DIR / "overrides").glob("*.bak")
    assert backup.read_bytes() == b"sources: {}\n"
    with pytest.raises(km.KnowledgeMapError):
        km.write_file(config, "overrides", b"x: 1\n", expected_revision=first.revision)


# ── what accepting writes ───────────────────────────────────────────────────────────────────


def test_a_patch_merges_into_existing_overrides(config_dir: Path, server: FakeMapServer) -> None:
    config = str(config_dir)
    km.write_file(config, "overrides",
                  b"sources:\n  wiki.main:\n    owner: ops\n", expected_revision="")
    key, content, revision = km.suggestion_change(config, server.suggestions[0])
    assert key == "overrides" and revision == km.read_file(config, "overrides").revision
    assert yaml.safe_load(content)["sources"]["wiki.main"] == {
        "owner": "ops", "example_queries": ["escalation procedure", "who is on call"]}


def test_a_gold_question_is_appended_once(config_dir: Path, server: FakeMapServer) -> None:
    config = str(config_dir)
    key, content, _ = km.suggestion_change(config, server.suggestions[1])
    km.write_file(config, key, content, expected_revision="")
    _, again, _ = km.suggestion_change(config, server.suggestions[1])
    assert yaml.safe_load(again)["questions"] == [{"q": "weather in Lisbon", "kind": "abstention"}]


def test_a_declaration_goes_into_the_own_entries(config_dir: Path, server: FakeMapServer) -> None:
    key, content, _ = km.suggestion_change(str(config_dir), server.suggestions[2])
    assert key == "sources"
    assert yaml.safe_load(content)["sources"][0]["id"] == "calendar.team"


# ── the job ─────────────────────────────────────────────────────────────────────────────────


class _Verbs:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail = 0

    async def verb(self, **kwargs: Any) -> AsyncGenerator[str, None]:
        self.calls.append([kwargs["verb"], *kwargs["extra_flags"]])
        failing = self.fail > 0
        if failing:
            self.fail -= 1

        async def lines() -> AsyncGenerator[str, None]:
            yield "rendering"
            if failing:
                yield "knowledge map: duplicate id 'wiki.main'"
                raise CtlError("start failed", exit_code=3)

        return lines()


@pytest.fixture
def verbs(monkeypatch: pytest.MonkeyPatch) -> _Verbs:
    recorder = _Verbs()
    monkeypatch.setattr(svc, "run_core_verb", recorder.verb)
    return recorder


def _ctx(tmp_path: Path) -> JobContext:
    from datetime import UTC, datetime  # noqa: PLC0415

    job = Job(id="job-1", action="x", target="y", user="admin", created_at=datetime.now(UTC))
    return JobContext(job=job, log_path=tmp_path / "job.log")


async def test_the_job_writes_renders_and_tells_the_server(
    config_dir: Path, verbs: _Verbs, tmp_path: Path
) -> None:
    told: list[bool] = []

    async def after() -> None:
        told.append(True)

    callback = write_callback(
        key="overrides", content=b"sources: {}\n", expected_revision="", user="admin",
        workspace_dir=str(tmp_path), config_dir=str(config_dir), reason="edited", after=after,
    )
    await callback(_ctx(tmp_path))
    assert verbs.calls == [["start", "--profiles=knowledge-map"]]
    assert told == [True]
    assert km.read_file(str(config_dir), "overrides").raw == b"sources: {}\n"
    assert '"rendered": true' in audit_path(str(config_dir)).read_text()


async def test_a_refused_render_puts_the_previous_file_back(
    config_dir: Path, verbs: _Verbs, tmp_path: Path
) -> None:
    config = str(config_dir)
    before = km.write_file(config, "sources", b"sources: []\n", expected_revision="")
    verbs.fail = 1
    callback = write_callback(
        key="sources", content=b"sources: [{id: wiki.main}]\n", expected_revision=before.revision,
        user="admin", workspace_dir=str(tmp_path), config_dir=config, reason="edited",
    )
    with pytest.raises(RenderRefusedError):
        await callback(_ctx(tmp_path))
    assert km.read_file(config, "sources").raw == b"sources: []\n"
    assert len(verbs.calls) == 2  # the failed render, then the one with the old file


async def test_the_gold_set_is_written_without_a_render(
    config_dir: Path, verbs: _Verbs, tmp_path: Path
) -> None:
    callback = write_callback(
        key="goldset", content=b"questions: []\n", expected_revision="", user="admin",
        workspace_dir=str(tmp_path), config_dir=str(config_dir), reason="edited",
    )
    await callback(_ctx(tmp_path))
    assert verbs.calls == []


def _lints_with(tmp_path: Path, **extra: object) -> dict[str, object]:
    base = tmp_path / "knowledge-map"
    base.mkdir(parents=True)
    (base / "lints.yaml").write_text(yaml.safe_dump({"findings": [], **extra}), encoding="utf-8")
    return km.rendered(str(tmp_path))


_EXPLICIT = {"retention_days": 14, "source": "explicit"}
_SECRECY = {"retention_days": 0, "source": "professional_secrecy"}
_DEFAULT = {"retention_days": 30, "source": "default"}
_NO_NUMBER = {"retention_days": None, "source": "explicit"}


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (_EXPLICIT, _EXPLICIT),
        (_SECRECY, _SECRECY),
        (_DEFAULT, _DEFAULT),
        (_NO_NUMBER, _NO_NUMBER),
        ({"source": "explicit"}, None),
        ({"retention_days": 30, "source": "other"}, None),
        ({"retention_days": "30", "source": "default"}, None),
        ({"retention_days": -1, "source": "default"}, None),
        ({"retention_days": True, "source": "default"}, None),
        ("30 days", None),
    ],
)
def test_the_render_s_telemetry_block_is_read_or_left_out(
    tmp_path: Path, block: object, expected: object
) -> None:
    assert _lints_with(tmp_path, telemetry=block)["telemetry"] == expected


def test_a_core_without_the_telemetry_block_reports_none(tmp_path: Path) -> None:
    assert _lints_with(tmp_path)["telemetry"] is None
    assert km.rendered(str(tmp_path / "nowhere"))["telemetry"] is None


# ── the unanswered questions as CSV ─────────────────────────────────────────────────────────

_UNMATCHED = [
    {"need": "=HYPERLINK(\"http://x\")", "count": 7, "profiles": 4, "code": "no_match"},
    {"need": "parental leave, abroad", "count": 3, "profiles": 3, "code": "low_confidence"},
]
_CSV = f"{_BASE}/unmatched.csv"
_OK = "confirm_no_personal_data=true"


def _csv_rows(text: str) -> list[list[str]]:
    import csv
    import io

    return list(csv.reader(io.StringIO(text)))


def _table(text: str) -> tuple[list[str], list[dict[str, str]]]:
    header, *rows = _csv_rows(text)
    return header, [dict(zip(header, r, strict=True)) for r in rows]


def _get(client: TestClient, query: str) -> Any:
    return _as(client, "admin").get(f"{_CSV}?{query}")


def test_the_unmatched_export_passes_the_period_and_audits(
    client: TestClient, server: FakeMapServer, config_dir: Path
) -> None:
    server.stats_body = {"unmatched": _UNMATCHED, "telemetry": TELEMETRY}
    res = _get(client, f"days=30&{_OK}")
    assert res.status_code == 200
    assert server.stats_days == ["30"]
    assert res.headers["content-type"].startswith("text/csv")
    assert "knowledge-map-unmatched-30d-" in res.headers["content-disposition"]
    assert res.headers["cache-control"] == "no-store"
    header, (first, second) = _table(res.text)
    # No comment row: the first line is the header, every reader takes the file as it is.
    assert res.text.startswith("question,occurrences,")
    assert header == ["question", "occurrences", "role_profiles", "abstention_code", "floor",
                      "min_role_profiles", "list_limit", "covered_days", "note", "period_start",
                      "period_end", "exported_at"]
    # A cell a spreadsheet would run as a formula is neutralised, a comma is quoted.
    assert first["question"] == "'=HYPERLINK(\"http://x\")"
    assert (first["occurrences"], first["role_profiles"], first["abstention_code"]) == (
        "7", "4", "no_match")
    assert second["question"] == "parental leave, abroad"
    assert second["abstention_code"] == "low_confidence"
    # The server's settings differ from its fixed floor: 5 is the suggestions' minimum.
    assert (first["floor"], first["min_role_profiles"], first["list_limit"]) == ("3", "3", "20")
    assert first["covered_days"] == "30" and first["note"] == ""
    assert first["period_start"] < first["period_end"]
    assert first["exported_at"].startswith(first["period_end"])
    log = audit_path(str(config_dir)).read_text()
    assert "knowledge-map.export" in log and "knowledge-map:unmatched-30d" in log
    assert '"confirmed": true' in log
    assert "parental" not in log


def test_the_unmatched_export_needs_the_confirmation(
    client: TestClient, server: FakeMapServer, config_dir: Path
) -> None:
    for query in ("days=14", "days=14&confirm_no_personal_data=false"):
        res = _get(client, query)
        assert res.status_code == 422 and "no names of persons" in res.json()["detail"]
    assert server.stats_days == []
    assert not audit_path(str(config_dir)).exists() or (
        "unmatched" not in audit_path(str(config_dir)).read_text()
    )


def test_the_unmatched_export_defaults_to_14_days(
    client: TestClient, server: FakeMapServer
) -> None:
    assert _get(client, _OK).status_code == 200
    assert server.stats_days == ["14"]


@pytest.mark.parametrize("days", ["7", "0", "90", "abc", ""])
def test_the_unmatched_export_rejects_other_periods(
    client: TestClient, server: FakeMapServer, days: str
) -> None:
    assert _get(client, f"days={days}&{_OK}").status_code == 422
    assert server.stats_days == []


def test_the_unmatched_export_says_when_the_server_keeps_less(
    client: TestClient, server: FakeMapServer
) -> None:
    server.stats_body = {"unmatched": _UNMATCHED, "telemetry": {**TELEMETRY, "retention_days": 7}}
    _header, (first, _second) = _table(_get(client, f"days=30&{_OK}").text)
    assert first["note"] == "retention_shorter" and first["covered_days"] == "7"
    from datetime import date

    assert (date.fromisoformat(first["period_end"])
            - date.fromisoformat(first["period_start"])).days == 7


def test_the_unmatched_export_without_a_retention_says_so(
    client: TestClient, server: FakeMapServer
) -> None:
    server.stats_body = {"unmatched": [{"need": "x", "count": 3, "profiles": 3}]}
    _header, (row,) = _table(_get(client, f"days=30&{_OK}").text)
    assert row["note"] == "retention_unknown" and row["min_role_profiles"] == ""
    _header, (row,) = _table(_get(client, _OK).text)
    assert row["note"] == ""


@pytest.mark.parametrize(
    ("telemetry", "note"),
    [
        ({"enabled": False, "retention_days": 0, "learning_mode": "aggregate"}, "recording_off"),
        ({"retention_days": 0}, "recording_off"),
        ({"enabled": True, "retention_days": 30, "learning_mode": "off"}, "learning_mode_off"),
    ],
)
def test_the_unmatched_export_names_a_server_that_records_nothing(
    client: TestClient, server: FakeMapServer, telemetry: dict[str, Any], note: str
) -> None:
    server.stats_body = {"unmatched": [{"need": "x", "count": 3, "profiles": 3}],
                         "telemetry": telemetry}
    _header, (row,) = _table(_get(client, f"days=30&{_OK}").text)
    assert row["note"] == note


def test_an_empty_list_still_carries_the_note_and_the_period(
    client: TestClient, server: FakeMapServer
) -> None:
    server.stats_body = {"unmatched": [], "telemetry": {**TELEMETRY, "enabled": False}}
    _header, (row,) = _table(_get(client, f"days=30&{_OK}").text)
    assert row["question"] == "" and row["occurrences"] == ""
    assert row["note"] == "recording_off" and row["floor"] == "3"
    assert row["period_start"] < row["period_end"] and row["exported_at"]


def test_a_period_that_starts_in_the_previous_month() -> None:
    from datetime import UTC, datetime

    from app.core import knowledge_map_unmatched as um

    now = datetime(2026, 12, 5, 9, 30, tzinfo=UTC)
    _header, (row,) = _table(um.to_csv(
        {"unmatched": [{"need": "x", "count": 3, "profiles": 3}], "telemetry": TELEMETRY}, 30, now
    ))
    assert (row["period_start"], row["period_end"]) == ("2026-11-05", "2026-12-05")
    assert row["exported_at"] == "2026-12-05T09:30:00+00:00"


def test_implausible_counts_are_left_empty() -> None:
    from app.core import knowledge_map_unmatched as um

    stats = {"unmatched": [{"need": "a", "count": True, "profiles": 0, "code": 5},
                           {"need": "b", "count": -2, "profiles": 3.5}],
             "telemetry": {"min_profiles": True, "retention_days": True}}
    assert um.rows(stats) == [
        {"question": "a", "occurrences": "", "role_profiles": "", "abstention_code": ""},
        {"question": "b", "occurrences": "", "role_profiles": "", "abstention_code": ""},
    ]
    assert um.min_profiles(stats) is None and um.retention_days(stats) is None
    assert um.note(stats, 30) == "retention_unknown"


def test_the_unmatched_export_skips_rows_of_another_shape(
    client: TestClient, server: FakeMapServer
) -> None:
    server.stats_body = {"unmatched": ["x", {"count": 3}, {"need": "ok", "count": "many"}, None]}
    _header, (row,) = _table(_get(client, _OK).text)
    assert (row["question"], row["occurrences"], row["role_profiles"]) == ("ok", "", "")


@pytest.mark.parametrize("body", [{}, {"unmatched": "none"}, {"unmatched": {"a": 1}}])
def test_the_unmatched_export_answers_502_for_an_unexpected_shape(
    client: TestClient, server: FakeMapServer, config_dir: Path, body: dict[str, Any]
) -> None:
    server.stats_body = body
    assert _get(client, _OK).status_code == 502
    assert "unmatched-14d" not in (
        audit_path(str(config_dir)).read_text() if audit_path(str(config_dir)).exists() else ""
    )


def test_the_unmatched_export_answers_503_when_the_server_is_down(
    client: TestClient, server: FakeMapServer
) -> None:
    server.stats_status, server.stats_body = 500, {"error": "boom"}
    res = _get(client, _OK)
    assert res.status_code == 503 and "boom" in res.json()["detail"]


def test_the_unmatched_export_answers_503_without_a_token(
    client: TestClient, config_dir: Path
) -> None:
    (config_dir / km.MODULE_ENV).write_text("KM_ADMIN_TOKEN=\n", encoding="utf-8")
    assert _get(client, _OK).status_code == 503


def test_the_usage_tab_offers_both_periods_and_the_export(client: TestClient) -> None:
    page = _as(client, "admin").get("/knowledge-map").text
    assert "setDays(30)" in page and "downloadCsv()" in page and "csvConfirmed" in page
    # The hint on suggestions names suggestions, so it does not read as the list's floor.
    assert "a suggestion is offered once" in page
