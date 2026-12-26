"""Suggestions and the entry editor for an entry of the operator's own: the change lands where
the editor reads it, and an override an earlier release wrote for such an entry is shown,
kept and removable, not silently winning over every save."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app.core import knowledge_map as km
from app.core import knowledge_map_entries as entries
from tests.test_knowledge_map import (
    _BASE,
    _HEADERS,
    FakeMapServer,
    _as,
    client,  # noqa: F401 - fixture
    config_dir,  # noqa: F401 - fixture
    queue,  # noqa: F401 - fixture
    server,  # noqa: F401 - fixture
)

OWN = {
    "id": "own.canteen",
    "kind": "reference",
    "system": "Canteen",
    "coverage": "Menu and opening hours of the canteen",
    "location": "Ground floor",
    "topics": [{"id": "canteen.menu", "label": "Menu"}],
    "example_queries": ["What is on the menu today?"],
}


def _suggestion(**patch: Any) -> dict[str, Any]:
    return {"id": "aaaaaaaaaaaa", "kind": "example_query", "target": "own.canteen", "patch": patch}


def _doc(config: Path, key: str) -> dict[str, Any]:
    return yaml.safe_load(km.read_file(str(config), key).text) or {}


def _write(config: Path, key: str, document: dict[str, Any]) -> None:
    current = km.read_file(str(config), key)
    km.write_file(str(config), key, km._dump(document), expected_revision=current.revision)


def _apply(config: Path, key: str, content: bytes) -> None:
    current = km.read_file(str(config), key)
    km.write_file(str(config), key, content, expected_revision=current.revision)


def _rendered(config: Path) -> dict[str, Any]:
    """What the core's render makes of the entry: the own entry, an override over it (a list
    replaced whole)."""
    (own,) = _doc(config, "sources")["sources"]
    return {**own, **(_doc(config, "overrides").get("sources") or {}).get("own.canteen", {})}


@pytest.fixture
def own(config_dir: Path) -> Path:  # noqa: F811
    _write(config_dir, "sources", {"sources": [OWN]})
    return config_dir


@pytest.fixture
def legacy(own: Path) -> Path:
    """An installation that accepted a suggestion for its own entry with an earlier release."""
    _write(own, "overrides", {"sources": {"own.canteen": {
        "example_queries": ["What is on the menu today?", "Is there soup?"],
        "topics": [
            {"id": "canteen.menu", "label": "Menu"},
            {"id": "only.override", "label": "Kept"},
        ],
    }}})
    return own


# ── where an accepted suggestion goes ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "patch",
    [
        {"example_queries": ["What is on the menu today?", "lunch plan"]},
        {"not_covered": [{"what": "invoices", "instead": "erp.main"}]},
        {"source_of_truth_for": ["canteen.menu"]},
    ],
)
def test_a_patch_for_an_own_entry_goes_into_sources_yaml(own: Path, patch: dict[str, Any]) -> None:
    key, content, revision = km.suggestion_change(str(own), _suggestion(**patch))
    assert key == "sources" and revision == km.read_file(str(own), "sources").revision
    (entry,) = yaml.safe_load(content)["sources"]
    assert {k: entry[k] for k in patch} == patch and entry["location"] == "Ground floor"
    assert km.check(key, content.decode("utf-8"), str(own)) == []


def test_a_patch_for_a_declared_entry_still_goes_into_the_overrides(own: Path) -> None:
    key, _, _ = km.suggestion_change(
        str(own), {"kind": "example_query", "target": "wiki.main",
                   "patch": {"example_queries": ["a"]}})
    assert key == "overrides"


def test_a_patch_for_a_field_the_override_holds_goes_into_the_override(legacy: Path) -> None:
    key, content, _ = km.suggestion_change(
        str(legacy),
        _suggestion(example_queries=["What is on the menu today?", "Is there soup?", "new"]),
    )
    assert key == "overrides"
    entry = yaml.safe_load(content)["sources"]["own.canteen"]
    assert entry["example_queries"][-1] == "new"
    # nothing of the old override is lost, including the topic only the override has
    assert [t["id"] for t in entry["topics"]] == ["canteen.menu", "only.override"]


def test_a_patch_for_another_field_of_an_overridden_entry_goes_into_sources_yaml(
    legacy: Path,
) -> None:
    key, content, _ = km.suggestion_change(
        str(legacy), {**_suggestion(not_covered=[{"what": "invoices"}]), "kind": "not_covered"})
    assert key == "sources"
    (entry,) = yaml.safe_load(content)["sources"]
    assert entry["not_covered"] == [{"what": "invoices"}]


# ── the editor with an override ─────────────────────────────────────────────────────────────


def test_the_form_of_an_own_entry_without_override_is_the_entry(own: Path) -> None:
    form = entries.form(str(own), "own.canteen")
    assert (form["file"], form["overridden"]) == ("sources", [])
    assert form["fields"]["example_queries"] == OWN["example_queries"]


def test_the_form_shows_what_applies_and_which_fields_are_adjusted(legacy: Path) -> None:
    form = entries.form(str(legacy), "own.canteen")
    assert form["origin"] == "own" and form["file"] == "overrides"
    assert form["overridden"] == ["example_queries", "topics"]
    assert form["fields"]["example_queries"] == ["What is on the menu today?", "Is there soup?"]
    assert [t["id"] for t in form["fields"]["topics"]] == ["canteen.menu", "only.override"]
    assert form["revision"] == entries._page_revision(
        km.read_file(str(legacy), "sources"), km.read_file(str(legacy), "overrides")
    )


def test_a_save_changes_what_the_map_renders_and_loses_nothing(legacy: Path) -> None:
    config = str(legacy)
    fields = entries.form(config, "own.canteen")["fields"]
    fields["example_queries"].append("Saved in the editor")
    fields["system"] = "Canteen (ground floor)"  # a field the override does not hold
    key, content, revision, problems = entries.update(config, "own.canteen", fields, [])
    assert key == "overrides" and problems == []
    assert revision == km.read_file(config, "overrides").revision
    _apply(legacy, key, content)
    merged = _rendered(legacy)
    # what the page confirmed is what applies
    assert merged["example_queries"][-1] == "Saved in the editor"
    assert merged["system"] == "Canteen (ground floor)"
    assert [t["id"] for t in merged["topics"]] == ["canteen.menu", "only.override"]
    # and the entry itself was not touched
    assert _doc(legacy, "sources")["sources"] == [OWN]


def test_accept_then_save_ends_in_the_merged_result(legacy: Path) -> None:
    config = str(legacy)
    soup = ["What is on the menu today?", "Is there soup?"]
    key, content, _ = km.suggestion_change(config, _suggestion(example_queries=[*soup, "accepted"]))
    _apply(legacy, key, content)
    assert entries.form(config, "own.canteen")["fields"]["example_queries"][-1] == "accepted"
    fields = entries.form(config, "own.canteen")["fields"]
    fields["example_queries"].append("saved")
    key, content, _, _ = entries.update(config, "own.canteen", fields, [])
    _apply(legacy, key, content)
    assert _rendered(legacy)["example_queries"] == [*soup, "accepted", "saved"]
    assert _doc(legacy, "sources")["sources"] == [OWN]


def test_a_reset_removes_the_field_from_the_override_and_the_entry_applies_again(
    legacy: Path,
) -> None:
    config = str(legacy)
    fields = entries.form(config, "own.canteen")["fields"]
    reset = ["example_queries", "topics"]
    key, content, _, _ = entries.update(config, "own.canteen", fields, reset)
    _apply(legacy, key, content)
    assert "own.canteen" not in (_doc(legacy, "overrides").get("sources") or {})
    merged = _rendered(legacy)
    assert merged["example_queries"] == OWN["example_queries"] and merged["topics"] == OWN["topics"]
    assert entries.form(config, "own.canteen")["file"] == "sources"


def test_an_own_entry_with_an_override_is_not_removed_until_it_is_reset(legacy: Path) -> None:
    with pytest.raises(km.KnowledgeMapError, match="adjustment"):
        entries.remove(str(legacy), "own.canteen")


def test_an_own_entry_without_override_is_saved_into_sources_yaml_as_before(own: Path) -> None:
    config = str(own)
    fields = entries.form(config, "own.canteen")["fields"]
    fields["example_queries"].append("more")
    key, content, _, _ = entries.update(config, "own.canteen", fields, [])
    assert key == "sources"
    assert yaml.safe_load(content)["sources"][0]["example_queries"][-1] == "more"


# ── a suggestion that is no longer offered ──────────────────────────────────────────────────


def test_accepting_a_suggestion_that_changed_is_a_409_with_the_reload_text(
    client: TestClient, server: FakeMapServer  # noqa: F811
) -> None:
    res = _as(client, "admin").post(
        f"{_BASE}/suggestions/dddddddddddd", json={"decision": "accepted"}, headers=_HEADERS
    )
    assert res.status_code == 409
    assert "was not accepted" in res.json()["detail"] and "reloaded" in res.json()["detail"]


# ── removing an entry, and the adjustment ───────────────────────────────────────────────────


def _override(config: Path, value: Any) -> None:
    _write(config, "overrides", {"sources": {"own.canteen": value}})


@pytest.mark.parametrize(
    "value", [{"owner": "ops"}, {"counter_examples": ["x"]}, {"kind": "reference"}]
)
def test_an_adjustment_with_fields_blocks_the_removal_and_says_how_to_go_on(
    own: Path, value: dict[str, Any]
) -> None:
    _override(own, value)
    with pytest.raises(km.KnowledgeMapError, match="Remove the adjustment"):
        entries.remove(str(own), "own.canteen")


@pytest.mark.parametrize("value", [{}, None])
def test_an_empty_or_null_adjustment_blocks_nothing(own: Path, value: Any) -> None:
    _override(own, value)
    key, content, _ = entries.remove(str(own), "own.canteen")
    assert key == "sources" and yaml.safe_load(content)["sources"] == []


def test_a_declared_entry_keeps_its_message_with_or_without_an_override(own: Path) -> None:
    for value in (None, {"owner": "ops"}):
        _write(own, "overrides", {"sources": {} if value is None else {"wiki.main": value}})
        with pytest.raises(km.KnowledgeMapError, match="declared elsewhere"):
            entries.remove(str(own), "wiki.main")


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ({"owner": "ops"}, ["owner"]),
        ({"counter_examples": ["x"], "kind": "source"}, ["counter_examples", "kind"]),
        ({}, []),
        (None, []),
    ],
)
def test_the_form_names_every_field_of_the_adjustment_also_those_it_does_not_show(
    own: Path, value: Any, shown: list[str]
) -> None:
    _override(own, value)
    form = entries.form(str(own), "own.canteen")
    assert form["adjustment"] == sorted(shown)
    if value and not (set(value) & set(entries.EDITABLE)):
        assert form["file"] == "sources" and form["overridden"] == []


def test_an_entry_without_an_override_has_no_adjustment(own: Path) -> None:
    assert entries.form(str(own), "own.canteen")["adjustment"] is None


def test_removing_the_adjustment_takes_everything_out_and_then_the_entry_can_go(own: Path) -> None:
    _override(own, {"owner": "ops", "counter_examples": ["x"], "example_queries": ["a"]})
    key, content, revision = entries.reset_adjustment(str(own), "own.canteen")
    assert key == "overrides" and revision == km.read_file(str(own), "overrides").revision
    assert yaml.safe_load(content) is None or yaml.safe_load(content) == {}
    _apply(own, key, content)
    assert entries.form(str(own), "own.canteen")["adjustment"] is None
    assert _rendered(own) == OWN
    assert entries.remove(str(own), "own.canteen")[0] == "sources"


def test_other_overrides_stay_when_the_adjustment_goes(own: Path) -> None:
    _write(own, "overrides",
           {"sources": {"own.canteen": {"owner": "x"}, "wiki.main": {"owner": "y"}}})
    _, content, _ = entries.reset_adjustment(str(own), "own.canteen")
    assert yaml.safe_load(content) == {"sources": {"wiki.main": {"owner": "y"}}}


def test_only_an_own_entry_with_an_adjustment_has_one_to_remove(own: Path) -> None:
    with pytest.raises(km.KnowledgeMapError, match="no adjustment"):
        entries.reset_adjustment(str(own), "own.canteen")
    with pytest.raises(km.KnowledgeMapError, match="declared elsewhere"):
        entries.reset_adjustment(str(own), "wiki.main")


# ── two editors ─────────────────────────────────────────────────────────────────────────────


def _put(admin: TestClient, revision: str, **fields: Any) -> Any:
    form = entries.form(str(_CFG["dir"]), "own.canteen")["fields"]
    return admin.put(
        f"{_BASE}/entries/own.canteen",
        json={"fields": {**form, **fields}, "revision": revision}, headers=_HEADERS)


_CFG: dict[str, Path] = {}


@pytest.mark.parametrize("changes", ["sources", "overrides"])
def test_a_change_of_either_file_after_the_form_was_read_is_refused(
    client: TestClient, config_dir: Path, changes: str  # noqa: F811
) -> None:
    _CFG["dir"] = config_dir
    _write(config_dir, "sources", {"sources": [OWN]})
    _override(config_dir, {"example_queries": ["a"]})
    admin = _as(client, "admin")
    page = admin.get(f"{_BASE}/entries/own.canteen").json()
    # the other editor changes one of the two files
    if changes == "sources":
        _write(config_dir, "sources", {"sources": [{**OWN, "location": "First floor"}]})
    else:
        _override(config_dir, {"example_queries": ["a", "b"]})
    res = _put(admin, page["revision"], system="Canteen 2")
    assert res.status_code == 409 and "changed after the page loaded it" in res.json()["detail"]


def test_a_save_on_the_revision_the_page_read_goes_through(
    client: TestClient, config_dir: Path  # noqa: F811
) -> None:
    _CFG["dir"] = config_dir
    _write(config_dir, "sources", {"sources": [OWN]})
    _override(config_dir, {"example_queries": ["a"]})
    admin = _as(client, "admin")
    page = admin.get(f"{_BASE}/entries/own.canteen").json()
    assert _put(admin, page["revision"], system="Canteen 2").status_code == 202


def test_the_revision_of_an_own_entry_covers_both_files(own: Path) -> None:
    before = entries.form(str(own), "own.canteen")["revision"]
    _override(own, {"owner": "ops"})
    assert entries.form(str(own), "own.canteen")["revision"] != before


def test_the_adjustment_is_removed_through_the_api_and_a_stale_revision_is_refused(
    client: TestClient, config_dir: Path  # noqa: F811
) -> None:
    _write(config_dir, "sources", {"sources": [OWN]})
    _override(config_dir, {"owner": "ops"})
    admin = _as(client, "admin")
    page = admin.get(f"{_BASE}/entries/own.canteen").json()
    assert page["adjustment"] == ["owner"]
    stale = admin.request("DELETE", f"{_BASE}/entries/own.canteen/adjustment",
                          json={"revision": "0" * 64}, headers=_HEADERS)
    assert stale.status_code == 409
    ok = admin.request("DELETE", f"{_BASE}/entries/own.canteen/adjustment",
                       json={"revision": page["revision"]}, headers=_HEADERS)
    assert ok.status_code == 202 and ok.json()["file"] == "overrides"
    assert admin.request("DELETE", f"{_BASE}/entries/wiki.main/adjustment",
                         json={"revision": ""}, headers=_HEADERS).status_code == 409
