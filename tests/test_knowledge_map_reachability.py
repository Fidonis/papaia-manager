"""The reachability export: rows per role, source and access path, the routes as a separate
table, the fixed sections, the hash, the comparison with an earlier report, missing inputs,
the CSV and the way an administrator reaches it.
"""
from __future__ import annotations

import contextlib
import csv
import io
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app.core import knowledge_map as km
from app.core import knowledge_map_reachability as reach
from app.core.audit import audit_path
from tests.test_knowledge_map import (
    _HEADERS,
    _as,
    config_dir,  # noqa: F401 - fixture of the fixtures below
)
from tests.test_knowledge_map_governance import (
    _GOV,
    RENDER_FINDINGS,
    client,  # noqa: F401 - fixture
    gconfig,  # noqa: F401 - fixture
    litellm,  # noqa: F401 - fixture
    queue,  # noqa: F401 - fixture
    server,  # noqa: F401 - fixture
    write_lints,
)

_NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
_LATER = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
_ROUTES = {
    "format": "papaia.model-routes/1",
    "generated_at": "2026-12-01T08:00:00Z",
    "routes": {"qwen-local": "confidential", "gpt-4o-mini": "internal",
               "unlisted-alias": "public"},
}
_GENERATOR = "papaia-manager test"


def _edit_yaml(path: Path, change: Any) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(document)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


def _routes(config: Path, document: dict[str, Any] | None = None) -> None:
    path = config / reach.ROUTES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_ROUTES if document is None else document), encoding="utf-8")


def _governance(config: Path, **changes: Any) -> None:
    path = km.path_of(str(config), "governance")
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document.update(changes)
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


@pytest.fixture
def rconfig(gconfig: Path) -> Path:  # noqa: F811 - the imported fixture, extended
    _routes(gconfig)
    # The shared findings are written for the governance view; one of them names a server that
    # no source reaches, which would stay untied (its own test below).
    write_lints(gconfig, [RENDER_FINDINGS[1]])
    # The render writes one stamp into lints.yaml and every manifest; the export relies on it.
    stamp = yaml.safe_load((gconfig / "knowledge-map" / "lints.yaml").read_text())["generated_at"]
    for manifest in (gconfig / "knowledge-map" / "manifests").glob("*.yaml"):
        _edit_yaml(manifest, lambda d: d.update(generated_at=stamp))
    return gconfig


def _build(config: Path, now: datetime = _NOW) -> dict[str, Any]:
    return reach.build(str(config), now, _GENERATOR)


def _row(report: dict[str, Any], role: str, source: str, via: str) -> dict[str, Any]:
    return next(r for r in report["rows"]
                if (r["role"], r["source_id"], r["via"]) == (role, source, via))


# ── rows ────────────────────────────────────────────────────────────────────────────────────


def test_rows_are_per_role_source_and_access_path(rconfig: Path) -> None:
    report = _build(rconfig)
    assert report["status"] == {"rows": reach.INPUTS_READ, "routes": reach.INPUTS_READ,
                                "exceptions": reach.INPUTS_READ}
    open_path = _row(report, reach.NO_ROLE_REQUIRED, "wiki.main", "mcp")
    assert open_path["role_origin"] == "none" and open_path["target"] == "MediaWiki"
    assert open_path["classification"] == "confidential"
    assert open_path["classification_origin"] == "operator"
    assert open_path["personal_data"] == "ordinary" and open_path["data_subjects"] == ["employees"]
    # the path's own role replaces the source's (here: none)
    gated = _row(report, "staff", "wiki.main", "rag")
    assert gated["role_origin"] == "path" and gated["target"] == "Qdrant"
    # an add-on's proposal is shown as such, never as the operator's decision
    calendar = _row(report, reach.NO_ROLE_REQUIRED, "mcp.calendar", "mcp")
    assert (calendar["classification"], calendar["classification_origin"]) == (
        "public", "addon_proposal")
    assert calendar["personal_data"] == "unknown"
    keys = [(r["role"], r["source_id"], r["via"], r["target"]) for r in report["rows"]]
    assert keys == sorted(keys) and len(keys) == len(set(keys))


def test_unclassified_source_is_named_as_such(rconfig: Path) -> None:
    write_lints(rconfig, [], proposals={})
    row = _row(_build(rconfig), reach.NO_ROLE_REQUIRED, "mcp.calendar", "mcp")
    assert (row["classification"], row["classification_origin"]) == (
        reach.UNCLASSIFIED, "unclassified")


def test_entry_roles_apply_to_a_path_without_roles_of_its_own(rconfig: Path) -> None:
    manifest = rconfig / "knowledge-map" / "manifests" / "hr.yaml"
    manifest.write_text(yaml.safe_dump({
        "id": "hr.files", "kind": "source", "system": "HR files", "required_roles": ["hr"],
        "access": [{"via": "rag", "target": "Qdrant"}]}), encoding="utf-8")
    row = _row(_build(rconfig), "hr", "hr.files", "rag")
    assert row["role_origin"] == "entry"


def test_credential_and_free_chat_only_where_a_finding_names_the_server(rconfig: Path) -> None:
    write_lints(rconfig, [
        {"severity": "high", "code": "mcp_static_credentials", "target": "mcp.calendar",
         "category": "governance", "params": {"server": "MediaWiki", "entries": ["wiki.main"]}},
        {"severity": "medium", "code": "confidential_in_free_chat", "target": "mcp.calendar",
         "category": "governance", "params": {"server": "MediaWiki", "entries": ["wiki.main"]}},
    ])
    report = _build(rconfig)
    named = _row(report, reach.NO_ROLE_REQUIRED, "wiki.main", "mcp")
    assert (named["credential_type"], named["free_chat"]) == ("shared credential", "possible")
    # the same source over another path, and another source: no finding, no statement
    for other in (_row(report, "staff", "wiki.main", "rag"),
                  _row(report, reach.NO_ROLE_REQUIRED, "mcp.calendar", "mcp")):
        assert (other["credential_type"], other["free_chat"]) == (
            reach.NOT_DETERMINED, reach.NOT_DETERMINED)


def test_an_exception_on_the_server_entry_shows_on_the_rows_its_finding_names(
    rconfig: Path,
) -> None:
    write_lints(rconfig, [
        {"severity": "medium", "code": "confidential_in_free_chat", "target": "mcp.calendar",
         "category": "governance", "params": {"server": "MediaWiki", "entries": ["wiki.main"]}}])
    _governance(rconfig, exceptions=[
        {"finding": "confidential_in_free_chat", "subject": "mcp.calendar",
         "expires": "2026-12-27"}])
    report = _build(rconfig)
    assert [x["subject"] for x in _row(
        report, reach.NO_ROLE_REQUIRED, "wiki.main", "mcp")["exceptions"]] == ["mcp.calendar"]
    # the other path of the source is not what the finding names
    assert _row(report, "staff", "wiki.main", "rag")["exceptions"] == []


def test_without_findings_nothing_is_guessed(rconfig: Path) -> None:
    for row in _build(rconfig)["rows"]:
        assert row["credential_type"] == reach.NOT_DETERMINED
        assert row["free_chat"] == reach.NOT_DETERMINED


def test_exceptions_attach_to_their_source_with_expiry_and_risk_reference(rconfig: Path) -> None:
    _governance(rconfig, exceptions=[
        {"finding": "open_confidential", "subject": "wiki.main", "expires": "2026-12-27",
         "risk_ref": "RISK-7", "accepted_by_role": "ciso", "reason": "Name of a person"}])
    report = _build(rconfig)
    exception = _row(report, "staff", "wiki.main", "rag")["exceptions"]
    assert exception == [{"finding": "open_confidential", "subject": "wiki.main",
                          "expires": "2026-12-27", "expired": False, "risk_ref": "RISK-7",
                          "accepted_by_role": "ciso"}]
    assert "Name of a person" not in json.dumps(report)
    assert _row(_build(rconfig, _LATER), "staff", "wiki.main", "rag")["exceptions"][0]["expired"]
    assert _row(report, reach.NO_ROLE_REQUIRED, "mcp.calendar", "mcp")["exceptions"] == []


# ── routes and the fixed sections ───────────────────────────────────────────────────────────


def test_routes_are_their_own_table_and_never_joined_to_sources(rconfig: Path) -> None:
    report = _build(rconfig)
    assert report["routes"]["generated_at"] == "2026-12-01T08:00:00Z"
    routes = {r["alias"]: r for r in report["routes"]["rows"]}
    assert routes["qwen-local"]["route_class"] == "confidential"
    assert routes["qwen-local"]["tier"] == "local"
    # listed in the route file, not in governance.yaml: the tier is not stated
    assert routes["unlisted-alias"]["tier"] == reach.NOT_DETERMINED
    assert set(routes["qwen-local"]) == {"alias", "route_class", "tier", "exceptions"}
    assert any("nothing maps one to the other" in n for n in report["notes"])
    assert not any("route_class" in r or "alias" in r for r in report["rows"])


def test_fixed_sections_are_always_present(rconfig: Path, tmp_path: Path) -> None:
    for config in (rconfig, tmp_path):
        report = _build(config)
        for section in ("not_class_checked", "limits", "rules", "notes"):
            assert report[section]
        callers = {c["id"] for c in report["not_class_checked"]["callers"]}
        assert callers == {"chat_frontend", "chat_reranker", "map_embedding"}
        assert "per platform design" in report["not_class_checked"]["basis"]
        assert {"tools_that_write", "servers_added_by_hand", "undeclared_servers",
                "workplace_only_servers", "member_counts"} <= {x["id"] for x in report["limits"]}
        member = next(x for x in report["limits"] if x["id"] == "member_counts")
        assert member["status"] == reach.NOT_DETERMINED
        assert {r["id"] for r in report["rules"]} == {"map_visibility", "chat_frontend",
                                                      "workplace"}


def test_what_the_report_does_not_show_comes_first(rconfig: Path) -> None:
    report = _build(rconfig)
    assert list(report)[:3] == ["kind", "version", "not_shown"]
    shown = {x["id"]: x["text"] for x in report["not_shown"]}
    assert set(shown) == {"recorded_roles", "workplace_only_servers", "agents", "chat_not_bound"}
    limits = {x["id"]: x["text"] for x in report["limits"]}
    assert shown["workplace_only_servers"] == limits["workplace_only_servers"]
    assert shown["agents"] == limits["agents"]
    lines = reach.report_csv(report).split("\r\n")
    assert lines[1].startswith("header,")
    assert [line.split(",")[0] for line in lines[2:6]] == ["not_shown"] * 4


def test_a_report_from_before_the_statement_still_compares(rconfig: Path) -> None:
    current = _build(rconfig)
    previous = {k: v for k, v in current.items() if k != "not_shown"}
    assert reach.content_hash(previous) == current["content_sha256"]
    assert "not_shown" not in reach.report_csv(previous)
    changes = reach.compare(previous, current)
    assert changes["previous"]["hash_matches_content"] is True
    assert changes["rows"]["added"] == changes["rows"]["removed"] == []


# ── hash ────────────────────────────────────────────────────────────────────────────────────


def test_hash_is_independent_of_the_export_time_but_not_of_the_content(rconfig: Path) -> None:
    first, second = _build(rconfig), _build(rconfig, datetime(2026, 12, 26, 17, 30, tzinfo=UTC))
    assert first["generated_at"] != second["generated_at"]
    assert first["content_sha256"] == second["content_sha256"]
    # what the file says is what was hashed
    assert reach.content_hash(json.loads(reach.report_json(first))) == first["content_sha256"]
    _governance(rconfig, sources={"wiki.main": {"classification": "internal"}})
    assert _build(rconfig)["content_sha256"] != first["content_sha256"]


def test_header_names_the_inputs(rconfig: Path) -> None:
    report = _build(rconfig)
    assert report["generator"] == _GENERATOR and report["version"] == 1
    assert report["inputs"]["model_routes"] == {
        "status": "read", "format": "papaia.model-routes/1",
        "generated_at": "2026-12-01T08:00:00Z"}
    assert len(report["inputs"]["governance"]["revision"]) == 64
    assert report["inputs"]["lints"]["generated_at"]


# ── missing inputs ──────────────────────────────────────────────────────────────────────────


def test_every_missing_input_is_named_and_marks_its_sections(rconfig: Path) -> None:
    km.path_of(str(rconfig), "governance").unlink()
    (rconfig / "knowledge-map" / "lints.yaml").unlink()
    (rconfig / reach.ROUTES_FILE).unlink()
    report = _build(rconfig)
    ids = {x["id"] for x in report["limits"]}
    assert {"input_missing_governance", "input_missing_lints",
            "input_missing_model_routes"} <= ids
    assert report["status"] == {"rows": "partial", "routes": reach.NOT_DETERMINED,
                                "exceptions": reach.NOT_DETERMINED}
    assert report["routes"]["rows"] == []
    for row in report["rows"]:
        assert row["classification"] == reach.NOT_DETERMINED
        assert row["personal_data"] == reach.NOT_DETERMINED
        assert row["exceptions"] == []


def test_a_manifest_that_cannot_be_read_is_named(rconfig: Path) -> None:
    (rconfig / "knowledge-map" / "manifests" / "broken.yaml").write_text("a: [", encoding="utf-8")
    report = _build(rconfig)
    assert report["status"]["rows"] == "partial"
    limit = next(x for x in report["limits"] if x["id"] == "manifests_unreadable")
    assert "1 manifest" in limit["text"]


def test_an_empty_configuration_is_not_a_clean_report(tmp_path: Path) -> None:
    report = _build(tmp_path)
    assert report["rows"] == [] and report["routes"]["rows"] == []
    assert report["status"] == {"rows": reach.NOT_DETERMINED, "routes": reach.NOT_DETERMINED,
                                "exceptions": reach.NOT_DETERMINED}
    assert {"input_missing_map", "input_missing_governance",
            "input_missing_model_routes"} <= {x["id"] for x in report["limits"]}


@pytest.mark.parametrize("content", ["not json", '{"format": "other/1", "routes": {}}',
                                     '{"format": "papaia.model-routes/1", "routes": []}'])
def test_an_unreadable_route_file_is_named(rconfig: Path, content: str) -> None:
    (rconfig / reach.ROUTES_FILE).write_text(content, encoding="utf-8")
    report = _build(rconfig)
    assert "input_unreadable_model_routes" in {x["id"] for x in report["limits"]}
    assert report["status"]["routes"] == reach.NOT_DETERMINED


def test_an_unparsable_governance_file_is_unreadable(rconfig: Path) -> None:
    km.path_of(str(rconfig), "governance").write_text("a: [unclosed", encoding="utf-8")
    report = _build(rconfig)
    assert report["inputs"]["governance"]["status"] == "unreadable"
    assert report["status"]["exceptions"] == reach.NOT_DETERMINED


# ── comparison ──────────────────────────────────────────────────────────────────────────────


def test_changes_are_compared_by_key(rconfig: Path) -> None:
    _governance(rconfig, exceptions=[
        {"finding": "open_confidential", "subject": "wiki.main", "expires": "2026-12-27"}])
    previous = json.loads(reach.report_json(_build(rconfig)))
    (rconfig / "knowledge-map" / "manifests" / "mcp.calendar.yaml").unlink()
    (rconfig / "knowledge-map" / "manifests" / "new.yaml").write_text(yaml.safe_dump({
        "id": "crm.main", "kind": "source", "system": "CRM",
        "access": [{"via": "rag", "target": "Qdrant"}]}), encoding="utf-8")
    sources = {"wiki.main": {"classification": "strictly_confidential",
                             "personal_data": "ordinary", "data_subjects": ["employees"]}}
    _governance(rconfig, sources=sources)
    routes = dict(_ROUTES["routes"])  # type: ignore[arg-type]
    del routes["gpt-4o-mini"]
    routes["new-alias"] = "internal"
    routes["qwen-local"] = "internal"
    _routes(rconfig, {**_ROUTES, "routes": routes})
    changes = reach.compare(previous, _build(rconfig, _LATER))
    assert changes["previous"]["hash_matches_content"] is True
    key = ("role", "source_id", "via", "target")
    assert [tuple(k[f] for f in key) for k in changes["rows"]["added"]] == [
        (reach.NO_ROLE_REQUIRED, "crm.main", "rag", "Qdrant")]
    assert {k["source_id"] for k in changes["rows"]["removed"]} == {"mcp.calendar"}
    changed = {(c["key"]["source_id"], c["key"]["via"]): c["fields"]
               for c in changes["rows"]["changed"]}
    assert changed[("wiki.main", "rag")]["classification"] == {
        "from": "confidential", "to": "strictly_confidential"}
    assert "exceptions" in changed[("wiki.main", "rag")]
    assert changes["routes"]["added"] == [{"alias": "new-alias"}]
    assert changes["routes"]["removed"] == [{"alias": "gpt-4o-mini"}]
    assert changes["routes"]["changed"] == [{"key": {"alias": "qwen-local"}, "fields": {
        "route_class": {"from": "confidential", "to": "internal"}}}]
    assert changes["exceptions"]["newly_expired"] == [
        {"finding": "open_confidential", "subject": "wiki.main", "expires": "2026-12-27"}]


def test_no_change_is_no_difference(rconfig: Path) -> None:
    previous = json.loads(reach.report_json(_build(rconfig)))
    changes = reach.compare(previous, _build(rconfig, _LATER))
    for section in ("rows", "routes"):
        assert changes[section] == {"comparable": True, "added": [], "removed": [],
                                    "changed": []}
    assert changes["exceptions"]["newly_expired"] == []


@pytest.mark.parametrize("damage", [
    lambda r: r["rows"][0].update(role=[]), lambda r: r.update(exceptions=5),
    lambda r: r["rows"].append(7), lambda r: r.update(rows=[[1]]),
])
def test_a_hand_edited_previous_file_is_refused_not_a_crash(rconfig: Path, damage: Any) -> None:
    previous = json.loads(reach.report_json(_build(rconfig)))
    damage(previous)
    with contextlib.suppress(reach.ReachabilityError):  # a crash (TypeError) would fail here
        reach.compare(previous, _build(rconfig))


@pytest.mark.parametrize("key", ["generated_at", "content_sha256"])
@pytest.mark.parametrize("value", [float("nan"), "\ud800"])
def test_an_unwritable_value_of_the_previous_file_is_refused(
    rconfig: Path, key: str, value: Any
) -> None:
    previous = json.loads(reach.report_json(_build(rconfig)))
    previous[key] = value
    with pytest.raises(reach.ReachabilityError):
        reach.compare(previous, _build(rconfig))


def test_a_section_that_was_not_determined_is_not_compared(rconfig: Path) -> None:
    (rconfig / reach.ROUTES_FILE).unlink()
    previous = json.loads(reach.report_json(_build(rconfig)))
    _routes(rconfig)
    changes = reach.compare(previous, _build(rconfig))
    # every route would otherwise show as added
    assert changes["routes"] == {"comparable": False, "added": [], "removed": [], "changed": []}
    assert changes["rows"]["comparable"] is True


def test_an_edited_previous_report_is_flagged(rconfig: Path) -> None:
    previous = json.loads(reach.report_json(_build(rconfig)))
    previous["rows"][0]["classification"] = "edited by hand"
    assert reach.compare(previous, _build(rconfig))["previous"]["hash_matches_content"] is False


@pytest.mark.parametrize("previous", [None, [], {}, {"kind": "other", "version": 1},
                                      {"kind": reach.KIND, "version": 2}])
def test_a_previous_file_of_another_kind_is_refused(rconfig: Path, previous: Any) -> None:
    with pytest.raises(reach.ReachabilityError):
        reach.compare(previous, _build(rconfig))


# ── CSV ─────────────────────────────────────────────────────────────────────────────────────


def test_csv_cells_are_not_formulas(rconfig: Path) -> None:
    (rconfig / "knowledge-map" / "manifests" / "evil.yaml").write_text(yaml.safe_dump({
        "id": "evil.main", "kind": "source", "system": "=HYPERLINK(\"http://x\")",
        "required_roles": ["@admin"],
        "access": [{"via": "rag", "target": "-cmd"}]}), encoding="utf-8")
    text = reach.report_csv(_build(rconfig))
    rows = list(csv.DictReader(io.StringIO(text)))
    evil = next(r for r in rows if r["source_id"] == "evil.main")
    assert evil["system"].startswith("'=") and evil["role"] == "'@admin"
    assert evil["target"] == "'-cmd"
    for row in rows:
        for cell in row.values():
            assert cell[:1] not in ("=", "+", "-", "@")


def test_csv_carries_the_sections_that_qualify_the_rows(rconfig: Path) -> None:
    rows = list(csv.DictReader(io.StringIO(reach.report_csv(_build(rconfig)))))
    kinds = {r["record"] for r in rows}
    assert {"header", "status", "access", "route", "not_class_checked", "limit", "rule",
            "note"} <= kinds
    header = next(r for r in rows if r["record"] == "header")
    assert _build(rconfig)["content_sha256"] in header["text"]
    route = next(r for r in rows if r["record"] == "route" and r["alias"] == "qwen-local")
    assert (route["route_class"], route["tier"]) == ("confidential", "local")


# ── the endpoints ───────────────────────────────────────────────────────────────────────────


def test_the_json_download_and_the_audit_entry(client: TestClient, rconfig: Path) -> None:  # noqa: F811
    res = _as(client, "admin").get(f"{_GOV}/export/reachability.json")
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/json")
    assert "knowledge-map-reachability.json" in res.headers["content-disposition"]
    report = json.loads(res.text)
    assert report["kind"] == reach.KIND and "changes" not in report
    assert report["content_sha256"] == reach.content_hash(report)
    last = json.loads(audit_path(str(rconfig)).read_text().splitlines()[-1])
    assert last["action"] == "knowledge-map.export"
    assert last["target"] == "knowledge-map:reachability.json"
    assert last["params"] == {"content_sha256": report["content_sha256"]}


def test_the_csv_download(client: TestClient, rconfig: Path) -> None:  # noqa: F811
    res = _as(client, "admin").get(f"{_GOV}/export/reachability.csv")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(res.text)))
    assert any(r["record"] == "access" and r["source_id"] == "wiki.main" for r in rows)
    last = json.loads(audit_path(str(rconfig)).read_text().splitlines()[-1])
    assert last["target"] == "knowledge-map:reachability.csv" and "content_sha256" in last["params"]


def test_posting_an_earlier_report_adds_changes(client: TestClient, rconfig: Path) -> None:  # noqa: F811
    admin = _as(client, "admin")
    previous = json.loads(admin.get(f"{_GOV}/export/reachability.json").text)
    _routes(rconfig, {**_ROUTES, "routes": {"qwen-local": "internal"}})
    res = admin.post(f"{_GOV}/export/reachability.json", json={"previous": previous},
                     headers=_HEADERS)
    assert res.status_code == 200
    report = json.loads(res.text)
    assert {x["alias"] for x in report["changes"]["routes"]["removed"]} == {
        "gpt-4o-mini", "unlisted-alias"}
    # the comparison is not part of what is hashed
    assert report["content_sha256"] == reach.content_hash(report)
    last = json.loads(audit_path(str(rconfig)).read_text().splitlines()[-1])
    assert last["params"] == {"content_sha256": report["content_sha256"]}
    plain = admin.post(f"{_GOV}/export/reachability.json", json={}, headers=_HEADERS)
    assert "changes" not in json.loads(plain.text)


def test_a_wrong_previous_file_is_a_422(client: TestClient) -> None:  # noqa: F811
    res = _as(client, "admin").post(f"{_GOV}/export/reachability.json",
                                    json={"previous": {"kind": "x"}}, headers=_HEADERS)
    assert res.status_code == 422


@pytest.mark.parametrize("name", ["reachability.json", "reachability.csv"])
def test_only_administrators_may_download(client: TestClient, name: str) -> None:  # noqa: F811
    assert _as(client, "user").get(f"{_GOV}/export/{name}").status_code == 403
    client.cookies.clear()
    assert client.get(f"{_GOV}/export/{name}").status_code in (401, 403)


def test_the_comparison_needs_an_administrator_and_the_csrf_token(
    client: TestClient,  # noqa: F811
) -> None:
    url = f"{_GOV}/export/reachability.json"
    assert _as(client, "user").post(url, json={}, headers=_HEADERS).status_code == 403
    assert _as(client, "admin").post(url, json={}).status_code == 403


def test_the_export_writes_nothing_into_the_configuration(rconfig: Path) -> None:
    before = sorted(p.name for p in rconfig.rglob("*") if p.is_file())
    _build(rconfig)
    assert sorted(p.name for p in rconfig.rglob("*") if p.is_file()) == before


# ── what the platform's own render writes ───────────────────────────────────────────────────
#
# tests/data/reachability_render/<variant> holds files the platform's render and its writers
# produced for one small installation (manifests, lints.yaml, governance.yaml, the routes
# file), once with a platform catalog (manifests name servers by catalog id, findings by the
# chat's name) and once without. They are test data, copied unchanged.

# See the README in that directory for the platform version and how the files were made.
_RENDER = Path(__file__).parent / "data" / "reachability_render"


@pytest.fixture(params=["catalog", "nocatalog"])
def rendered(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    target = tmp_path / "config"
    shutil.copytree(_RENDER / request.param, target)
    (target / ".env").write_text("COMPOSE_PROFILES=librechat,knowledge-map,litellm\n",
                                 encoding="utf-8")
    return target


@pytest.fixture
def catalog_render(tmp_path: Path) -> Path:
    target = tmp_path / "config"
    shutil.copytree(_RENDER / "catalog", target)
    (target / ".env").write_text("COMPOSE_PROFILES=librechat,knowledge-map,litellm\n",
                                 encoding="utf-8")
    return target


def _by(report: dict[str, Any], source: str) -> list[dict[str, Any]]:
    return [r for r in report["rows"] if r["source_id"] == source]


def test_findings_are_tied_to_paths_with_and_without_a_catalog(rendered: Path) -> None:
    report = _build(rendered)
    assert report["status"] == {"rows": reach.INPUTS_READ, "routes": reach.INPUTS_READ,
                                "exceptions": reach.INPUTS_READ}
    (hr,) = _by(report, "hr.files")
    # a RAG path is evaluated like an MCP path; the finding names the chat's server
    assert hr["via"] == "rag" and hr["chat_server"] == "Qdrant"
    assert hr["free_chat"] == "possible" and hr["credential_type"] == reach.NOT_DETERMINED
    assert [x["subject"] for x in hr["exceptions"]] == ["mcp.qdrant"]
    assert hr["exceptions"][0]["expired"] is False
    (wiki,) = _by(report, "wiki.content")
    assert wiki["credential_type"] == "shared credential" and wiki["chat_server"] == "Wiki"
    assert wiki["exceptions"][0]["expired"] is True
    (notes,) = _by(report, "open.notes")
    assert (notes["credential_type"], notes["free_chat"]) == (
        reach.NOT_DETERMINED, reach.NOT_DETERMINED)
    assert "findings_not_linked" not in {x["id"] for x in report["limits"]}


def test_roles_need_the_entry_and_the_path(rendered: Path) -> None:
    report = _build(rendered)
    (hr,) = _by(report, "hr.files")
    # entry: hr, path: staff. No role is in both lists: a caller needs one of each.
    assert hr["role"] == reach.ONE_OF_EACH and hr["role_origin"].endswith("one role of each")
    assert (hr["entry_roles"], hr["path_roles"]) == (["hr"], ["staff"])
    (wiki,) = _by(report, "wiki.content")
    assert (wiki["role"], wiki["role_origin"]) == ("staff", "entry")
    (notes,) = _by(report, "open.notes")
    assert notes["role"] == reach.NO_ROLE_REQUIRED


@pytest.mark.parametrize(("entry", "path", "expected"), [
    ([], [], [(reach.NO_ROLE_REQUIRED, "none")]),
    (["a", "b"], [], [("a", "entry"), ("b", "entry")]),
    ([], ["p"], [("p", "path")]),
    (["a", "b"], ["b", "c"], [("b", "entry and path")]),
    (["a"], ["c"], [(reach.ONE_OF_EACH, "entry and path, one role of each")]),
])
def test_the_roles_of_a_row(entry: list[str], path: list[str], expected: list[Any]) -> None:
    assert reach._roles(entry, path) == expected  # noqa: SLF001


def test_privacy_of_the_role_that_accepted_an_exception(rendered: Path) -> None:
    report = _build(rendered)
    by_subject = {x["subject"]: x for x in report["exceptions"]}
    assert by_subject["mcp.qdrant"]["accepted_by_role"] == "dpo"
    assert by_subject["mcp.wiki"]["accepted_by_role"] == reach.GIVEN_NOT_SHOWN
    text = reach.report_json(report) + reach.report_csv(report)
    for private in ("Hans Meier", "Max Mustermann", "Erika Musterfrau", "legacy"):
        assert private not in text


def test_a_re_render_of_the_same_state_keeps_the_hash(rendered: Path) -> None:
    first = _build(rendered)
    # a re-render: the same content under a new stamp, in lints.yaml and every manifest
    for name in ["lints.yaml", *(f"manifests/{p.name}" for p in
                                 (rendered / "knowledge-map" / "manifests").iterdir())]:
        file = rendered / "knowledge-map" / name
        file.write_text(file.read_text().replace("2026-12-26T12:00:00+00:00",
                                                 "2026-12-26T18:30:00+00:00"))
    routes = rendered / reach.ROUTES_FILE
    routes.write_text(routes.read_text().replace("2026-12-20T10:00:00Z", "2026-12-26T11:00:00Z"))
    governance = km.path_of(str(rendered), "governance")
    governance.write_text("# touched\n" + governance.read_text())
    second = reach.build(str(rendered), datetime(2026, 12, 26, 20, 0, tzinfo=UTC),
                         "papaia-manager 9.9.9")
    assert first["generator"] != second["generator"]
    assert first["inputs"]["lints"]["generated_at"] != second["inputs"]["lints"]["generated_at"]
    assert second["status"]["rows"] == reach.INPUTS_READ
    assert first["inputs"]["governance"]["revision"] != second["inputs"]["governance"]["revision"]
    assert first["content_sha256"] == second["content_sha256"]


def test_findings_that_cannot_be_tied_to_a_path_make_the_rows_partial(
    catalog_render: Path,
) -> None:
    manifest = catalog_render / "knowledge-map" / "manifests" / "wiki.content.yaml"
    document = yaml.safe_load(manifest.read_text())
    # a second path whose target is no chat name: the finding could belong to either
    document["access"].append({"via": "rag", "target": "other.collections"})
    manifest.write_text(yaml.safe_dump(document))
    report = _build(catalog_render)
    assert report["status"]["rows"] == "partial"
    assert "findings_not_linked" in {x["id"] for x in report["limits"]}
    assert all(r["credential_type"] == reach.NOT_DETERMINED for r in _by(report, "wiki.content"))


def test_a_rag_path_states_the_class_of_its_collection(rconfig: Path) -> None:
    manifest = rconfig / "knowledge-map" / "manifests" / "docs.yaml"
    manifest.write_text(yaml.safe_dump({
        "id": "docs.rag", "kind": "source", "system": "Docs", "data_class": "confidential",
        "access": [{"via": "rag", "target": "Qdrant"}, {"via": "mcp", "target": "Docs"}]}))
    other = rconfig / "knowledge-map" / "manifests" / "bad.yaml"
    other.write_text(yaml.safe_dump({
        "id": "bad.rag", "kind": "source", "system": "Bad", "data_class": "secret",
        "access": [{"via": "rag", "target": "Qdrant"}]}))
    report = _build(rconfig)
    assert _row(report, reach.NO_ROLE_REQUIRED, "docs.rag", "rag")["route_scale_class"] \
        == "confidential"
    assert _row(report, reach.NO_ROLE_REQUIRED, "docs.rag", "mcp")["route_scale_class"] \
        == reach.NOT_APPLICABLE
    assert _row(report, reach.NO_ROLE_REQUIRED, "bad.rag", "rag")["route_scale_class"] \
        == reach.NOT_DETERMINED


def test_profiles_that_are_off_and_the_sentences_about_the_platform(tmp_path: Path) -> None:
    shutil.copytree(_RENDER / "nocatalog", tmp_path / "c")
    (tmp_path / "c" / ".env").write_text("COMPOSE_PROFILES=librechat\n", encoding="utf-8")
    report = _build(tmp_path / "c")
    ids = {x["id"] for x in report["limits"]}
    assert {"map_profile_off", "gateway_profile_off", "agents",
            "gateway_registered_models"} <= ids
    assert "amendments 1 and 2" in report["not_class_checked"]["basis"]
    embedding = next(c for c in report["not_class_checked"]["callers"]
                     if c["id"] == "map_embedding")
    assert "requests of its callers" in embedding["description"]
    rule = next(r for r in report["rules"] if r["id"] == "map_visibility")
    assert "holds none of its roles" in rule["text"]


def test_a_manifest_that_is_a_symbolic_link_is_refused(rendered: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.yaml"
    outside.write_text(yaml.safe_dump({"id": "evil.x", "kind": "source", "system": "x",
                                       "access": [{"via": "mcp", "target": "X"}]}))
    (rendered / "knowledge-map" / "manifests" / "evil.x.yaml").symlink_to(outside)
    report = _build(rendered)
    assert not _by(report, "evil.x")
    assert "manifests_symlink" in {x["id"] for x in report["limits"]}
    assert report["status"]["rows"] == "partial"


# ── inputs of any shape ─────────────────────────────────────────────────────────────────────


def test_values_outside_the_schema_are_not_shown_as_stated(rendered: Path) -> None:
    _edit_yaml(km.path_of(str(rendered), "governance"),
               lambda d: d["sources"]["hr.files"].update(classification="secret"))
    report = _build(rendered)
    assert report["inputs"]["governance"]["status"] == "unreadable"
    assert all(r["classification"] == reach.NOT_DETERMINED for r in report["rows"])
    assert "governance_invalid" in {x["id"] for x in report["limits"]}


@pytest.mark.parametrize("variant", [
    lambda d: d["exceptions"][0].update(subject=["a", "b"]),
    lambda d: d["exceptions"][0].update(risk_ref=float("nan")),
    lambda d: d["exceptions"][0].update(expires="soon"),
    lambda d: d.update(exceptions="x"),
    lambda d: d.update(sources=[]),
    lambda d: d.update(models={"x": {"tier": 3}}),
])
def test_malformed_governance_never_breaks_the_export(rendered: Path, variant: Any) -> None:
    _edit_yaml(km.path_of(str(rendered), "governance"), variant)
    report = _build(rendered)
    assert report["inputs"]["governance"]["status"] == "unreadable"
    reach.report_json(report)
    reach.report_csv(report)


@pytest.mark.parametrize("content", [
    "{}\n", "findings: oops\n", "- a\n", "findings: []\nproposals: 3\n", "[[[", ""])
def test_a_lints_file_of_the_wrong_shape_is_not_read(rendered: Path, content: str) -> None:
    (rendered / "knowledge-map" / "lints.yaml").write_text(content, encoding="utf-8")
    report = _build(rendered)
    assert report["inputs"]["lints"]["status"] == "unreadable"
    assert report["status"]["rows"] == "partial"
    assert all(r["credential_type"] == reach.NOT_DETERMINED for r in report["rows"])


@pytest.mark.parametrize("document", [
    {"format": "papaia.model-routes/1", "generated_at": "2026-12-01T08:00:00Z",
     "routes": {"a": "galaxy"}},
    {"format": "papaia.model-routes/1", "generated_at": "2026-12-01T08:00:00Z",
     "routes": {"a": 3}},
    {"format": "papaia.model-routes/1", "generated_at": "2026-12-01T08:00:00Z",
     "routes": {"-bad alias": "internal"}},
    {"format": "papaia.model-routes/1", "generated_at": "yesterday", "routes": {}},
    {"format": "papaia.model-routes/1", "routes": {}},
    {"format": "papaia.model-routes/1", "generated_at": "2026-12-01T08:00:00Z", "routes": {},
     "extra": 1},
    {"format": "papaia.model-routes/1", "generated_at": "2026-12-01T08:00:00Z",
     "routes": ["a"]},
    ["list"], 3,
])
def test_a_routes_file_the_platform_would_refuse_is_not_read(
    rendered: Path, document: Any
) -> None:
    (rendered / reach.ROUTES_FILE).write_text(json.dumps(document), encoding="utf-8")
    report = _build(rendered)
    assert report["inputs"]["model_routes"]["status"] == "unreadable"
    assert report["routes"]["rows"] == []


def test_a_routes_file_with_nan_or_too_deep_json_is_unreadable(rendered: Path) -> None:
    path = rendered / reach.ROUTES_FILE
    path.write_text('{"format": NaN}', encoding="utf-8")
    assert _build(rendered)["inputs"]["model_routes"]["status"] == "unreadable"
    path.write_text("[" * 100000, encoding="utf-8")
    assert _build(rendered)["inputs"]["model_routes"]["status"] == "unreadable"
    path.write_bytes(b"\xff\xfe")
    assert _build(rendered)["inputs"]["model_routes"]["status"] == "unreadable"


@pytest.mark.parametrize("manifest", [
    {"id": "x.y", "kind": "source", "topics": 5},
    {"id": "x.y", "kind": "source", "not_covered": 5, "access": 7},
    {"id": "x.y", "kind": ["a"], "system": {"a": 1}, "required_roles": {"a": 1},
     "access": [{"via": ["m"], "target": {"t": 1}, "required_roles": 5}]},
    {"id": "x.y", "kind": "source", "system": float("nan"), "declared_by": float("inf"),
     "access": [{"via": "rag", "target": "T"}], "data_class": ["a"]},
    {"id": "x.y", "kind": "mcp", "access": [None, 3, "a"]},
    {"id": 7, "kind": "source"},
    ["not", "a", "mapping"],
])
def test_a_manifest_of_any_shape_never_breaks_the_export(rendered: Path, manifest: Any) -> None:
    path = rendered / "knowledge-map" / "manifests" / "x.y.yaml"
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    report = _build(rendered)
    reach.report_json(report)
    reach.report_csv(report)


@pytest.mark.parametrize("finding", [
    {"code": "mcp_static_credentials", "target": ["x"],
     "params": {"server": "Q", "entries": "hr.files"}},
    {"code": "mcp_static_credentials", "target": None,
     "params": {"server": ["Q"], "entries": [1]}},
    {"code": "confidential_in_free_chat", "target": 5, "params": 7},
    {"code": ["a"], "params": {"entries": {"a": 1}}},
    "text", None,
])
def test_a_finding_of_any_shape_never_breaks_the_export(rendered: Path, finding: Any) -> None:
    _edit_yaml(rendered / "knowledge-map" / "lints.yaml",
               lambda d: d["findings"].append(finding))
    report = _build(rendered)
    reach.report_json(report)


# ── the comparison endpoint takes any body ──────────────────────────────────────────────────


def test_a_body_that_is_too_large_or_too_deep_is_refused(client: TestClient) -> None:  # noqa: F811
    admin, url = _as(client, "admin"), f"{_GOV}/export/reachability.json"
    huge = b'{"previous": {"kind": "' + b"x" * (5 * 1024 * 1024) + b'"}}'
    assert admin.post(url, content=huge, headers=_HEADERS).status_code == 413
    deep = b'{"previous":' + b'{"a":' * 3000 + b"1" + b"}" * 3000 + b"}"
    assert admin.post(url, content=deep, headers=_HEADERS).status_code == 422
    nested: dict[str, Any] = {"kind": reach.KIND, "version": 1, "rows": [], "status": {},
                              "routes": {"rows": []}}
    node = nested
    for _ in range(200):
        node["x"] = {}
        node = node["x"]
    assert admin.post(url, json={"previous": nested}, headers=_HEADERS).status_code == 422
    assert admin.post(url, content=b"not json", headers=_HEADERS).status_code == 422
    assert admin.post(url, content=b"[1]", headers=_HEADERS).status_code == 422


# ── a lints.yaml of another render, wrong types, directories, .env ──────────────────────────


def test_the_render_writes_one_stamp_into_lints_and_every_manifest(rendered: Path) -> None:
    # what the stale check relies on, verified on the platform's own output
    stamps = {yaml.safe_load(p.read_text())["generated_at"]
              for p in (rendered / "knowledge-map" / "manifests").glob("*.yaml")}
    lints = yaml.safe_load((rendered / "knowledge-map" / "lints.yaml").read_text())
    assert stamps == {lints["generated_at"]}


def test_a_lints_file_of_another_render_is_not_used(rendered: Path) -> None:
    _edit_yaml(rendered / "knowledge-map" / "lints.yaml",
               lambda d: d.update(generated_at="2026-12-25T08:00:00+00:00"))
    report = _build(rendered)
    assert report["inputs"]["lints"]["status"] == "stale"
    assert report["status"]["rows"] == "partial"
    assert "lints_stale" in {x["id"] for x in report["limits"]}
    assert all(r["free_chat"] == reach.NOT_DETERMINED
               and r["credential_type"] == reach.NOT_DETERMINED for r in report["rows"])
    # a manifest newer than lints.yaml (a render that stopped before writing it) counts the same
    other = _build_other_stamp(rendered)
    assert other["inputs"]["lints"]["status"] == "stale"


def _build_other_stamp(config: Path) -> dict[str, Any]:
    _edit_yaml(config / "knowledge-map" / "lints.yaml",
               lambda d: d.update(generated_at="2026-12-26T12:00:00+00:00"))
    _edit_yaml(config / "knowledge-map" / "manifests" / "open.notes.yaml",
               lambda d: d.update(generated_at="2026-12-27T12:00:00+00:00"))
    return _build(config)


def test_a_finding_about_an_entry_the_map_no_longer_has_is_not_tied(
    catalog_render: Path,
) -> None:
    _edit_yaml(catalog_render / "knowledge-map" / "lints.yaml", lambda d: d["findings"].append({
        "severity": "high", "code": "mcp_static_credentials", "target": "mcp.old",
        "category": "governance", "params": {"server": "OldServer", "entries": ["open.notes"]}}))
    report = _build(catalog_render)
    (notes,) = _by(report, "open.notes")
    assert notes["credential_type"] == reach.NOT_DETERMINED
    assert report["status"]["rows"] == "partial"
    assert "findings_not_linked" in {x["id"] for x in report["limits"]}


@pytest.mark.parametrize("change", [
    lambda d: d.update(access="mcp"),
    lambda d: d.update(access={"via": "mcp"}),
    lambda d: d.update(id=7),
    lambda d: d.update(id="Not An Id"),
    lambda d: d["access"][0].update(via=3),
    lambda d: d["access"][0].update(target=["x"]),
    lambda d: d.update(kind=["source"]),
])
def test_a_manifest_with_a_wrong_type_is_counted_not_shown(rendered: Path, change: Any) -> None:
    _edit_yaml(rendered / "knowledge-map" / "manifests" / "wiki.content.yaml", change)
    report = _build(rendered)
    assert report["status"]["rows"] == "partial"
    assert "manifests_unreadable" in {x["id"] for x in report["limits"]}


def test_a_manifest_directory_that_is_a_symbolic_link_is_refused(
    rendered: Path, tmp_path: Path
) -> None:
    real = rendered / "knowledge-map" / "manifests"
    moved = tmp_path / "elsewhere"
    real.rename(moved)
    real.symlink_to(moved, target_is_directory=True)
    report = _build(rendered)
    assert report["rows"] == [] and report["status"]["rows"] == reach.NOT_DETERMINED
    assert "manifests_symlink_directory" in {x["id"] for x in report["limits"]}


def test_an_env_file_that_is_not_text_is_named_not_a_crash(rendered: Path) -> None:
    (rendered / ".env").write_bytes(b"COMPOSE_PROFILES=\xff\xfe\n")
    report = _build(rendered)
    ids = {x["id"] for x in report["limits"]}
    assert "profiles_unreadable" in ids and "map_profile_off" not in ids


def test_profiles_are_read_as_the_platform_reads_them(rendered: Path) -> None:
    # PAPAIA_ACTIVE_MODULES wins over COMPOSE_PROFILES, as in the platform's cluster_profiles
    (rendered / ".env").write_text(
        "COMPOSE_PROFILES=librechat\nPAPAIA_ACTIVE_MODULES=\"knowledge-map, litellm\"\n"
        "SOME_SECRET=do-not-keep-me\n", encoding="utf-8")
    report = _build(rendered)
    ids = {x["id"] for x in report["limits"]}
    assert not ({"map_profile_off", "gateway_profile_off", "profiles_unreadable"} & ids)
    (rendered / ".env").write_text("COMPOSE_PROFILES=librechat\nPAPAIA_ACTIVE_MODULES=\n",
                                   encoding="utf-8")
    assert {"map_profile_off", "gateway_profile_off"} <= {
        x["id"] for x in _build(rendered)["limits"]}
    assert reach._active_profiles(str(rendered)) == set()  # noqa: SLF001
    assert "do-not-keep-me" not in reach.report_json(report)


def test_the_length_of_the_body_is_checked_before_it_is_read() -> None:
    import asyncio  # noqa: PLC0415

    from fastapi import HTTPException  # noqa: PLC0415
    from starlette.requests import Request  # noqa: PLC0415

    from app.routers import api_knowledge_map_governance as api  # noqa: PLC0415

    async def receive() -> dict[str, Any]:
        raise AssertionError("the body must not be read")

    request = Request({"type": "http", "method": "POST", "headers": [
        (b"content-length", str(api._MAX_PREVIOUS_BYTES + 1).encode())]}, receive)  # noqa: SLF001
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api._previous_report(request))  # noqa: SLF001
    assert caught.value.status_code == 413


def test_the_texts_about_models_and_free_text(rconfig: Path) -> None:
    report = _build(rconfig)
    registered = next(x for x in report["limits"] if x["id"] == "gateway_registered_models")
    for part in ("not in the routes file", "router settings and fallbacks",
                 "every key except the master key", "refuses an alias", "that alias's class",
                 "master key are not judged and reach every model"):
        assert part in registered["text"]
    assert any("risk_ref, system and declared_by are free text" in n for n in report["notes"])


# ── a render that held back a mass prune ────────────────────────────────────────────────────

_HELD_BACK = ["open.notes", "wiki.content", "x.s0", "x.s1", "x.s2", "x.s3", "x.s4"]


@pytest.fixture
def heldback(tmp_path: Path) -> Path:
    target = tmp_path / "config"
    shutil.copytree(_RENDER / "heldback", target)
    (target / ".env").write_text("COMPOSE_PROFILES=librechat,knowledge-map,litellm\n",
                                 encoding="utf-8")
    return target


def test_manifests_kept_by_the_prune_guard_do_not_make_lints_stale(heldback: Path) -> None:
    report = _build(heldback)
    # the render wrote lints.yaml with the newest stamp; seven manifests keep the older one
    assert report["inputs"]["lints"]["status"] == "read"
    assert report["status"]["rows"] == "partial"
    limit = next(x for x in report["limits"] if x["id"] == "manifests_held_back")
    assert "7 manifest(s)" in limit["text"]
    assert ", ".join(_HELD_BACK) in limit["text"]
    assert "lints_stale" not in {x["id"] for x in report["limits"]}
    held = {r["source_id"] for r in report["rows"] if r["held_back"]}
    assert held == set(_HELD_BACK)
    # a current manifest is still tied to its finding, a held-back one is not
    (hr,) = _by(report, "hr.files")
    assert hr["held_back"] is False and hr["free_chat"] == "possible"
    (wiki,) = _by(report, "wiki.content")
    assert wiki["held_back"] is True
    assert wiki["credential_type"] == reach.NOT_DETERMINED
    assert wiki["classification_origin"] == "operator"


def test_lints_older_than_the_newest_manifest_stay_stale(heldback: Path) -> None:
    _edit_yaml(heldback / "knowledge-map" / "lints.yaml",
               lambda d: d.update(generated_at="2026-12-26T13:00:00+00:00"))
    report = _build(heldback)
    assert report["inputs"]["lints"]["status"] == "stale"
    assert "manifests_held_back" not in {x["id"] for x in report["limits"]}


# ── a chunked body is not read to the end ───────────────────────────────────────────────────


def test_a_chunked_body_is_cut_off_at_the_limit() -> None:
    import asyncio  # noqa: PLC0415

    from fastapi import HTTPException  # noqa: PLC0415
    from starlette.requests import Request  # noqa: PLC0415

    from app.routers import api_knowledge_map_governance as api  # noqa: PLC0415

    limit = api._MAX_PREVIOUS_BYTES  # noqa: SLF001
    sent = 0

    async def receive() -> dict[str, Any]:
        nonlocal sent
        sent += 1
        # without a length, forever; the reader has to stop by itself
        return {"type": "http.request", "body": b"x" * (limit // 4), "more_body": True}

    request = Request({"type": "http", "method": "POST", "headers": []}, receive)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api._previous_report(request))  # noqa: SLF001
    assert caught.value.status_code == 413
    assert sent == 5


def _allheld(tmp_path: Path) -> Path:
    target = tmp_path / "config"
    shutil.copytree(_RENDER / "allheld", target)
    (target / ".env").write_text("COMPOSE_PROFILES=librechat,knowledge-map,litellm\n",
                                 encoding="utf-8")
    return target


def test_a_render_that_held_back_every_removal_is_not_called_stale(tmp_path: Path) -> None:
    config = _allheld(tmp_path)
    stamps = {yaml.safe_load(p.read_text())["generated_at"]
              for p in (config / "knowledge-map" / "manifests").glob("*.yaml")}
    lints = yaml.safe_load((config / "knowledge-map" / "lints.yaml").read_text())
    assert len(stamps) == 1 and lints["generated_at"] > stamps.pop()
    report = _build(config)
    ids = {x["id"] for x in report["limits"]}
    assert report["inputs"]["lints"]["status"] == "read"
    assert "manifests_held_back" in ids and "lints_stale" not in ids
    assert report["status"]["rows"] == "partial"
    assert report["rows"] and all(r["held_back"] for r in report["rows"])
    assert all(r["free_chat"] == reach.NOT_DETERMINED for r in report["rows"])


def test_lints_newer_than_every_manifest_without_the_marker_stays_stale(tmp_path: Path) -> None:
    config = _allheld(tmp_path)
    (config / "knowledge-map" / ".pending-prune").unlink()
    report = _build(config)
    assert report["inputs"]["lints"]["status"] == "stale"
    assert not any(r["held_back"] for r in report["rows"])
    # a marker that does not name every manifest does not make it a held-back prune either
    (config / "knowledge-map" / ".pending-prune").write_text("hr.files.yaml\n")
    assert _build(config)["inputs"]["lints"]["status"] == "stale"
