"""The entry editor: one entry of the AI map as a form, written into sources.yaml (own
entries) or overrides.yaml (declared entries), and the probe of an unsaved entry."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.core import knowledge_map as km
from app.core import knowledge_map_entries as entries
from app.core.jobs import JobQueue
from tests.test_knowledge_map import (
    _BASE,
    _HEADERS,
    WIKI,
    FakeMapServer,
    _as,
    client,  # noqa: F401 - fixture
    config_dir,  # noqa: F401 - fixture
    queue,  # noqa: F401 - fixture
    server,  # noqa: F401 - fixture
)


@pytest.fixture
def cfg(config_dir: Path) -> Path:  # noqa: F811 - the imported fixture
    return config_dir


@pytest.fixture
def api(client: TestClient) -> TestClient:  # noqa: F811 - the imported fixture
    return client


@pytest.fixture
def fake(server: FakeMapServer) -> FakeMapServer:  # noqa: F811 - the imported fixture
    return server


OWN = {
    "id": "files.protocols",
    "kind": "reference",
    "system": "File share",
    "coverage": "Signed maintenance protocols as PDF",
    "location": "Nextcloud, folder 04_Anlagen",
    "owner": "head of service",
}


def _own(config: Path) -> None:
    km.write_file(str(config), "sources", km._dump({"sources": [OWN]}), expected_revision="")
    manifest = {**OWN, "provenance": {"declared_by": "operator"}}
    (config / "knowledge-map" / "manifests" / "files.protocols.yaml").write_text(
        yaml.safe_dump(manifest), encoding="utf-8"
    )


def _doc(config: Path, key: str) -> dict:
    return yaml.safe_load(km.read_file(str(config), key).text) or {}


# ── normalising the form ────────────────────────────────────────────────────────────────────


def test_clean_keeps_the_editable_fields_and_drops_empty_ones() -> None:
    cleaned = entries.clean(
        {
            "system": "  Wiki ",
            "coverage": "",
            "provenance": {"x": 1},
            "owner": "someone",
            "topics": [{"label": "Prozesse & Abläufe"}, {"label": ""}, {"id": "a", "label": "A"}],
            "example_queries": ["q1", " q1 ", "", "q2"],
            "not_covered": [{"what": "invoices", "instead": "erp.main"}, {"what": ""}],
            "access": [{"via": "rag", "target": "Qdrant", "collection": "wiki", "x": "y"}, {}],
        }
    )
    assert cleaned == {
        "system": "Wiki",
        "topics": [
            {"id": "prozesse-ablaeufe", "label": "Prozesse & Abläufe"},
            {"id": "a", "label": "A"},
        ],
        "example_queries": ["q1", "q2"],
        "not_covered": [{"what": "invoices", "instead": "erp.main"}],
        "access": [{"via": "rag", "target": "Qdrant", "collection": "wiki"}],
    }


# ── reading ─────────────────────────────────────────────────────────────────────────────────


def test_the_form_of_an_own_entry_comes_from_sources_yaml(cfg: Path) -> None:
    _own(cfg)
    view = entries.form(str(cfg), "files.protocols")
    assert view["origin"] == "own" and view["file"] == "sources"
    assert view["fields"]["location"] == OWN["location"]
    assert "owner" not in view["fields"]
    # The form shows values of both files an own entry can come from: its revision covers both.
    assert view["revision"] == entries._page_revision(
        km.read_file(str(cfg), "sources"), km.read_file(str(cfg), "overrides")
    )


def test_the_form_of_a_declared_entry_names_the_changed_fields(cfg: Path) -> None:
    km.write_file(
        str(cfg),
        "overrides",
        km._dump({"sources": {"wiki.main": {"coverage": "x", "provenance": 1}}}),
        expected_revision="",
    )
    view = entries.form(str(cfg), "wiki.main")
    assert view["origin"] == "declared" and view["declared_by"] == "addon:mediawiki"
    assert view["overridden"] == ["coverage"]
    assert view["file"] == "overrides"
    with pytest.raises(km.KnowledgeMapError):
        entries.form(str(cfg), "nope")


# ── changing ────────────────────────────────────────────────────────────────────────────────


def test_saving_a_declared_entry_overrides_only_what_differs(cfg: Path) -> None:
    current = entries.form(str(cfg), "wiki.main")["fields"]
    fields = {**current, "coverage": "Processes, checklists and error codes"}
    key, content, _rev, problems = entries.update(str(cfg), "wiki.main", fields, [])
    assert key == "overrides" and not problems
    assert yaml.safe_load(content) == {
        "sources": {"wiki.main": {"coverage": "Processes, checklists and error codes"}}
    }


def test_resetting_a_field_gives_it_back_to_the_declaration(cfg: Path) -> None:
    km.write_file(
        str(cfg),
        "overrides",
        km._dump({"sources": {"wiki.main": {"coverage": "x"}}}),
        expected_revision="",
    )
    _k, content, _r, _p = entries.update(str(cfg), "wiki.main", {}, ["coverage"])
    assert yaml.safe_load(content) == {}


def test_emptying_a_required_field_of_a_declared_entry_is_a_problem(cfg: Path) -> None:
    _k, _c, _r, problems = entries.update(str(cfg), "wiki.main", {"system": ""}, [])
    assert problems


def test_saving_an_own_entry_keeps_its_other_keys(cfg: Path) -> None:
    _own(cfg)
    key, content, _rev, problems = entries.update(
        str(cfg), "files.protocols", {**OWN, "coverage": "Protocols and logbooks"}, []
    )
    assert key == "sources" and not problems
    (saved,) = yaml.safe_load(content)["sources"]
    assert saved["coverage"] == "Protocols and logbooks" and saved["owner"] == OWN["owner"]


# Access path keys the map server reads but the form shows no field for.
_A2A_PATH = {
    "via": "a2a",
    "target": "https://helpdesk.example/agent-card.json",
    "skills": ["ticket-lookup", "password-reset"],
    "note": "only during office hours",
}


def test_saving_an_own_entry_keeps_skills_and_note_of_its_access_paths(cfg: Path) -> None:
    agent = {
        "id": "agent.helpdesk",
        "kind": "agent",
        "system": "Helpdesk agent",
        "coverage": "Tickets and accounts",
        "access": [_A2A_PATH],
    }
    km.write_file(str(cfg), "sources", km._dump({"sources": [agent]}), expected_revision="")
    current = entries.form(str(cfg), "agent.helpdesk")["fields"]
    _k, content, _r, problems = entries.update(
        str(cfg), "agent.helpdesk", {**current, "coverage": "Tickets, accounts and printers"}, []
    )
    assert not problems
    (saved,) = yaml.safe_load(content)["sources"]
    assert saved["access"] == [_A2A_PATH]


def test_an_override_of_the_access_paths_keeps_skills_and_note(cfg: Path) -> None:
    snapshot = {**WIKI["access"][1], "note": "nightly snapshot", "skills": ["search"]}
    declared = {**WIKI, "access": [WIKI["access"][0], snapshot]}
    (cfg / "knowledge-map" / "manifests" / "wiki.main.yaml").write_text(
        yaml.safe_dump(declared), encoding="utf-8"
    )
    current = entries.form(str(cfg), "wiki.main")["fields"]
    access = [{**current["access"][0], "best_for": "live pages"}, current["access"][1]]
    _k, content, _r, problems = entries.update(
        str(cfg), "wiki.main", {**current, "access": access}, []
    )
    assert not problems
    override = yaml.safe_load(content)["sources"]["wiki.main"]
    assert override == {"access": [{**WIKI["access"][0], "best_for": "live pages"}, snapshot]}


def test_a_new_entry_needs_a_free_id_and_its_required_fields(cfg: Path) -> None:
    taken = entries.create(str(cfg), {"id": "wiki.main", "system": "x", "coverage": "y"})
    assert taken[3] and not taken[1]
    _k, content, _r, problems = entries.create(
        str(cfg), {"id": "calendar.team", "system": "Team calendar"}
    )
    assert problems  # no coverage
    key, content, _r, problems = entries.create(
        str(cfg),
        {
            "id": "calendar.team",
            "system": "Team calendar",
            "coverage": "Appointments",
            "access": [{"via": "mcp", "target": "Calendar"}],
        },
    )
    assert key == "sources" and not problems
    assert yaml.safe_load(content)["sources"][0]["kind"] == "source"


def test_only_own_entries_can_be_removed(cfg: Path) -> None:
    _own(cfg)
    _k, content, _r = entries.remove(str(cfg), "files.protocols")
    assert yaml.safe_load(content) == {"sources": []}
    with pytest.raises(km.KnowledgeMapError):
        entries.remove(str(cfg), "wiki.main")


# ── the API ─────────────────────────────────────────────────────────────────────────────────


def test_the_api_queues_entry_changes_and_refuses_stale_or_invalid_ones(
    api: TestClient, cfg: Path
) -> None:
    admin = _as(api, "admin")
    form = admin.get(f"{_BASE}/entries/wiki.main").json()
    body = {"fields": {**form["fields"], "coverage": "More"}, "revision": form["revision"]}
    assert admin.put(f"{_BASE}/entries/wiki.main", json=body, headers=_HEADERS).status_code == 202
    assert admin.put(f"{_BASE}/entries/wiki.main", json=body).status_code == 403
    stale = {**body, "revision": "0" * 64}
    assert admin.put(f"{_BASE}/entries/wiki.main", json=stale, headers=_HEADERS).status_code == 409
    bad = {**body, "fields": {**body["fields"], "system": ""}}
    res = admin.put(f"{_BASE}/entries/wiki.main", json=bad, headers=_HEADERS)
    assert res.status_code == 422 and res.json()["detail"]["problems"]
    new = {
        "fields": {"id": "calendar.team", "system": "Team calendar", "coverage": "Dates"},
        "revision": "",
    }
    assert admin.post(f"{_BASE}/entries", json=new, headers=_HEADERS).status_code == 202
    taken = {**new, "fields": {**new["fields"], "id": "wiki.main"}}
    assert admin.post(f"{_BASE}/entries", json=taken, headers=_HEADERS).status_code == 422
    res = admin.request(
        "DELETE", f"{_BASE}/entries/wiki.main", json={"revision": ""}, headers=_HEADERS
    )
    assert res.status_code == 409
    assert admin.get(f"{_BASE}/entries/nope").status_code == 404
    assert _as(api, "user").get(f"{_BASE}/entries/wiki.main").status_code == 403


def test_the_probe_sends_the_cleaned_draft_to_the_server(
    api: TestClient, fake: FakeMapServer
) -> None:
    admin = _as(api, "admin")
    res = admin.post(
        f"{_BASE}/entries/probe",
        headers=_HEADERS,
        json={
            "fields": {"id": "calendar.team", "coverage": "Dates", "owner": "x"},
            "questions": ["who is on call"],
            "replaces": ["mcp.calendar"],
        },
    )
    assert res.status_code == 200
    method, path, body = fake.calls[-1]
    assert (method, path) == ("POST", "/admin/api/probe")
    assert body == {
        "entry": {"id": "calendar.team", "coverage": "Dates", "system": "calendar.team"},
        "questions": ["who is on call"],
        "replaces": ["mcp.calendar"],
    }
    too_many = {"fields": {}, "questions": ["q"] * 11}
    assert admin.post(f"{_BASE}/entries/probe", headers=_HEADERS, json=too_many).status_code == 422


def test_a_default_value_in_the_form_is_no_change(cfg: Path) -> None:
    current = entries.form(str(cfg), "wiki.main")["fields"]
    _k, content, _r, _p = entries.update(
        str(cfg), "wiki.main", {**current, "on_denied": "hidden", "kind": "source"}, []
    )
    assert yaml.safe_load(content) == {}
    _k, content, _r, _p = entries.update(
        str(cfg), "wiki.main", {**current, "on_denied": "acknowledge"}, []
    )
    assert yaml.safe_load(content) == {"sources": {"wiki.main": {"on_denied": "acknowledge"}}}


# ── required roles ──────────────────────────────────────────────────────────────────────────

# Values the core's render does not read as role names; it shows `km.NO_ROLE` for them.
_NOT_ROLE_LISTS: list[object] = [
    None, "", "  ", 5, 0, True, {"role": "legal"}, {}, [None], [["legal"]]
]


def _stored(config: Path, entry: dict, *others: dict) -> None:
    km.write_file(
        str(config), "sources", km._dump({"sources": [entry, *others]}), expected_revision=""
    )


def _rendered_as(config: Path, entry: dict) -> None:
    (config / "knowledge-map" / "manifests" / f"{entry['id']}.yaml").write_text(
        yaml.safe_dump(entry), encoding="utf-8"
    )


def _with_roles(value: object, *, on_path: bool) -> dict:
    """An own entry that holds `value` as `required_roles`, itself or on its access path."""
    path = {"via": "rag", "target": "Qdrant", "collection": "contracts"}
    entry: dict = {"id": "files.contracts", "system": "Contracts", "coverage": "Contracts"}
    if on_path:
        return {**entry, "access": [{**path, "required_roles": value}]}
    return {**entry, "access": [path], "required_roles": value}


def _roles_of(entry: dict, *, on_path: bool) -> object:
    return (entry["access"][0] if on_path else entry)["required_roles"]


@pytest.mark.parametrize("on_path", [False, True])
def test_one_role_written_as_text_is_read_and_saved_as_a_list_of_one(
    cfg: Path, on_path: bool
) -> None:
    _stored(cfg, _with_roles("legal", on_path=on_path))
    fields = entries.form(str(cfg), "files.contracts")["fields"]
    assert _roles_of(fields, on_path=on_path) == ["legal"]
    _k, content, _r, problems = entries.update(str(cfg), "files.contracts", fields, [])
    (saved,) = yaml.safe_load(content)["sources"]
    assert not problems and _roles_of(saved, on_path=on_path) == ["legal"]


@pytest.mark.parametrize("on_path", [False, True])
@pytest.mark.parametrize("value", _NOT_ROLE_LISTS, ids=repr)
def test_an_own_entry_whose_roles_are_no_list_of_names_is_not_saved(
    cfg: Path, value: object, on_path: bool
) -> None:
    _stored(cfg, _with_roles(value, on_path=on_path))
    fields = entries.form(str(cfg), "files.contracts")["fields"]
    assert _roles_of(fields, on_path=on_path) == [km.NO_ROLE]
    _k, _c, _r, problems = entries.update(str(cfg), "files.contracts", fields, [])
    assert len(problems) == 1 and "not a list of role names" in problems[0]
    # The value as it is stored, sent back unread, is refused the same way.
    raw = _with_roles(value, on_path=on_path)
    assert entries.update(str(cfg), "files.contracts", raw, [])[3] == problems


def test_the_api_refuses_to_save_roles_that_are_no_list_of_names(
    api: TestClient, cfg: Path, queue: JobQueue  # noqa: F811 - the imported fixture
) -> None:
    _stored(cfg, _with_roles({"role": "legal"}, on_path=False))
    before = km.read_file(str(cfg), "sources")
    admin = _as(api, "admin")
    form = admin.get(f"{_BASE}/entries/files.contracts").json()
    body = {"fields": form["fields"], "revision": form["revision"]}
    res = admin.put(f"{_BASE}/entries/files.contracts", json=body, headers=_HEADERS)
    assert res.status_code == 422 and "not a list of role names" in res.json()["detail"]["message"]
    new = {"fields": {**form["fields"], "id": "files.copy"}, "revision": form["revision"]}
    assert admin.post(f"{_BASE}/entries", json=new, headers=_HEADERS).status_code == 422
    assert km.read_file(str(cfg), "sources").raw == before.raw
    assert not queue.list_jobs()


def test_roles_chosen_in_place_of_the_marker_are_saved(cfg: Path) -> None:
    _stored(cfg, _with_roles(None, on_path=False))
    fields = entries.form(str(cfg), "files.contracts")["fields"]
    _k, content, _r, problems = entries.update(
        str(cfg), "files.contracts", {**fields, "required_roles": ["legal"]}, []
    )
    (saved,) = yaml.safe_load(content)["sources"]
    assert not problems and saved["required_roles"] == ["legal"]


def test_a_new_entry_does_not_take_the_marker_as_a_role(cfg: Path) -> None:
    fields = {"id": "files.new", "system": "New", "coverage": "New"}
    for roles in ([km.NO_ROLE], [km.NO_ROLE, "legal"], None, 5):
        problems = entries.create(str(cfg), {**fields, "required_roles": roles})[3]
        assert len(problems) == 1 and "not a list of role names" in problems[0], roles
    _k, content, _r, problems = entries.create(str(cfg), {**fields, "required_roles": "legal"})
    (saved,) = yaml.safe_load(content)["sources"]
    assert not problems and saved["required_roles"] == ["legal"]


def test_an_entry_saves_beside_one_whose_roles_are_no_list_of_names(cfg: Path) -> None:
    other = {"id": "files.other", "system": "Other", "coverage": "Other", "required_roles": None}
    _stored(cfg, _with_roles(["legal"], on_path=False), other)
    fields = entries.form(str(cfg), "files.contracts")["fields"]
    _k, content, _r, problems = entries.update(
        str(cfg), "files.contracts", {**fields, "coverage": "Signed contracts"}, []
    )
    assert not problems and not km.check("sources", content.decode())
    assert yaml.safe_load(content)["sources"][1] == other


def test_an_override_never_writes_the_marker(cfg: Path) -> None:
    path = {"via": "rag", "target": "Qdrant", "collection": "wiki"}
    _rendered_as(
        cfg,
        {**WIKI, "required_roles": [km.NO_ROLE],
         "access": [{**path, "required_roles": [km.NO_ROLE]}]},
    )
    fields = entries.form(str(cfg), "wiki.main")["fields"]

    def save(changes: dict) -> tuple[dict, list[str]]:
        _k, content, _r, problems = entries.update(
            str(cfg), "wiki.main", {**fields, **changes}, []
        )
        return yaml.safe_load(content), problems

    # A change elsewhere leaves the roles to the declaration.
    assert save({"coverage": "More"}) == ({"sources": {"wiki.main": {"coverage": "More"}}}, [])
    assert save({"required_roles": [km.NO_ROLE, "legal"]})[1]
    assert save({"access": [{**fields["access"][0], "best_for": "old pages"}]})[1]
    assert save({"required_roles": ["legal"]}) == (
        {"sources": {"wiki.main": {"required_roles": ["legal"]}}}, []
    )


def test_an_override_value_that_is_not_changed_stays_as_written(cfg: Path) -> None:
    km.write_file(
        str(cfg),
        "overrides",
        km._dump({"sources": {"wiki.main": {"required_roles": {"role": "legal"}}}}),
        expected_revision="",
    )
    _rendered_as(cfg, {**WIKI, "required_roles": [km.NO_ROLE]})
    fields = entries.form(str(cfg), "wiki.main")["fields"]
    _k, content, _r, problems = entries.update(
        str(cfg), "wiki.main", {**fields, "coverage": "More"}, []
    )
    assert not problems
    assert yaml.safe_load(content)["sources"]["wiki.main"] == {
        "required_roles": {"role": "legal"}, "coverage": "More"
    }


def test_the_map_shows_role_lists_however_a_manifest_wrote_them(cfg: Path) -> None:
    _rendered_as(
        cfg,
        {**WIKI, "required_roles": "legal",
         "access": [{"via": "mcp", "target": "MediaWiki", "required_roles": "staff"}]},
    )
    _rendered_as(cfg, {"id": "mcp.empty", "kind": "mcp", "system": "Empty",
                       "required_roles": None})
    _rendered_as(cfg, {"id": "mcp.number", "kind": "mcp", "system": "Number",
                       "required_roles": 5})
    shown = {e["id"]: e for e in km.rendered(str(cfg))["entries"]}
    assert shown["wiki.main"]["required_roles"] == ["legal"]
    assert shown["wiki.main"]["access"][0]["required_roles"] == ["staff"]
    assert shown["mcp.empty"]["required_roles"] == []
    assert shown["mcp.number"]["required_roles"] == [km.NO_ROLE]


def test_the_page_script_knows_the_marker_of_the_render() -> None:
    script = (
        Path(__file__).parents[1]
        / "src/app/static/js/pages/knowledge-map/component.js"
    ).read_text(encoding="utf-8")
    assert f'export const NO_ROLE = "{km.NO_ROLE}";' in script


@pytest.mark.parametrize("on_path", [False, True])
@pytest.mark.parametrize("value", [" legal ", ["legal "], ["r" * 2001, *map(str, range(50))]],
                         ids=["text", "list", "long"])
def test_role_names_are_saved_as_the_render_reads_them(
    cfg: Path, value: object, on_path: bool
) -> None:
    _stored(cfg, _with_roles(value, on_path=on_path))
    fields = entries.form(str(cfg), "files.contracts")["fields"]
    _k, content, _r, problems = entries.update(
        str(cfg), "files.contracts", {**fields, "coverage": "Signed contracts"}, []
    )
    (saved,) = yaml.safe_load(content)["sources"]
    assert not problems and _roles_of(saved, on_path=on_path) == km.read_roles(value)


@pytest.mark.parametrize("key", ["required_roles", "access"])
def test_a_save_without_a_restriction_keeps_the_stored_one(cfg: Path, key: str) -> None:
    stored = _with_roles(["legal"], on_path=False)
    stored["access"][0]["required_roles"] = ["staff"]
    _stored(cfg, stored)
    fields = entries.form(str(cfg), "files.contracts")["fields"]
    del fields[key]
    _k, content, _r, problems = entries.update(str(cfg), "files.contracts", fields, [])
    (saved,) = yaml.safe_load(content)["sources"]
    assert not problems and saved[key] == stored[key]
    # Sent empty, it is removed.
    _k, content, _r, problems = entries.update(str(cfg), "files.contracts", {**fields, key: []}, [])
    (saved,) = yaml.safe_load(content)["sources"]
    assert not problems and key not in saved
