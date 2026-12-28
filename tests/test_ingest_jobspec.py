"""The mirror of the ingester's job schema: what is valid, what is written, what is refused."""
from __future__ import annotations

import copy
from typing import Any

import pytest

from app.core.ingest import job_forms, jobspec
from app.core.ingest.jobspec import Issue, RuleContext

CTX = RuleContext(
    connections=frozenset({"default", "research"}),
    secrets=frozenset({"QI_SECRET_DAV", "QI_SECRET_S3_KEY", "QI_SECRET_S3_SECRET"}),
)


def _local(**overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "id": "handbook",
        "source": {"type": "local", "label": "handbook", "path": "/data/local/handbook"},
        "target": {"collection": "kb", "connection": "default"},
        "mode": "upsert",
        "embedding": {"model": "nomic-embed-text"},
    }
    job.update(overrides)
    return job


def _fields(issues: list[Issue]) -> dict[str, str]:
    return {issue.field: issue.message for issue in issues}


# ---------------------------------------------------------------------------
# The mirror matches what the editor renders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source_type", jobspec.SOURCE_TYPES)
def test_every_field_of_a_source_has_an_input_and_the_other_way_round(source_type: str) -> None:
    form = jobspec.form_keys(source_type)
    # The rights provider of a WebDAV source is edited on the Sources page, not in the job form.
    model = jobspec.model_keys(source_type) - {"rclone_flags", "rights"}

    assert form == model, (
        f"{source_type}: only in the form {form - model}, only in the schema {model - form}"
    )


def test_the_nine_source_types_are_all_offered() -> None:
    assert set(jobspec.SOURCE_FORMS) == set(jobspec.SOURCE_TYPES)
    assert len(jobspec.SOURCE_TYPES) == 9
    assert [form["type"] for form in jobspec.source_forms()] == list(jobspec.SOURCE_TYPES)


def test_the_password_key_is_pass_as_in_the_file() -> None:
    assert "pass" in jobspec.model_keys("webdav")
    assert "pass" in jobspec.secret_keys_of("sftp")
    assert jobspec.secret_keys_of("local") == frozenset()


# ---------------------------------------------------------------------------
# Validation, with the field in the ingester's dotted form
# ---------------------------------------------------------------------------


def test_a_minimal_local_job_is_valid() -> None:
    spec, issues = jobspec.parse_job(_local())

    assert issues == []
    assert spec is not None and spec.id == "handbook"


@pytest.mark.parametrize(
    ("source", "valid"),
    [
        ({"type": "s3", "label": "x", "bucket": "b"}, True),
        ({"type": "s3", "label": "x"}, False),
        (
            {
                "type": "webdav",
                "label": "x",
                "url": "https://d.test",
                "pass": "${env:QI_SECRET_DAV}",
            },
            True,
        ),
        ({"type": "sftp", "label": "x", "host": "h", "port": 70000}, False),
        ({"type": "smb", "label": "x", "host": "h", "share": "s"}, True),
        ({"type": "ftp", "label": "x", "host": "h", "tls": True}, True),
        ({"type": "gdrive", "label": "x"}, True),
        ({"type": "azureblob", "label": "x", "account": "a", "container": "c"}, True),
        ({"type": "http", "label": "x", "url": "https://files.test/"}, True),
        ({"type": "carrier-pigeon", "label": "x"}, False),
    ],
)
def test_each_source_type_is_validated(source: dict[str, Any], valid: bool) -> None:
    spec, issues = jobspec.parse_job(_local(source=source))

    assert (spec is not None) is valid
    assert bool(issues) is not valid


def test_problems_name_the_field_without_the_source_type_in_it() -> None:
    _, issues = jobspec.parse_job(_local(source={"type": "s3", "label": "x"}))

    assert _fields(issues) == {"source.bucket": "this is required"}
    assert issues[0].job_id == "handbook"


def test_a_key_the_ingester_does_not_know_is_named() -> None:
    _, issues = jobspec.parse_job(_local(colour="blue"))

    assert _fields(issues) == {"colour": "is not a setting this version of the manager knows"}


def test_a_credential_typed_into_the_file_is_refused_with_a_way_out() -> None:
    source = {"type": "webdav", "label": "x", "url": "https://d.test", "pass": "hunter2"}

    _, issues = jobspec.parse_job(_local(source=source))

    assert list(_fields(issues)) == ["source.pass"]
    assert "stored credential" in issues[0].message


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"id": "Not A Slug"}, "id"),
        ({"mode": "sync"}, "mode"),
        ({"target": {"collection": "-bad", "connection": "default"}}, "target.collection"),
        ({"target": {"collection": "kb", "connection": "Default"}}, "target.connection"),
        (
            {"target": {"collection": "kb", "connection": "default", "extra_payload": {"text": 1}}},
            "target.extra_payload",
        ),
        ({"chunking": {"words": 100, "overlap": 100}}, "chunking"),
        ({"schedule": {"cron": "0 3 * * *", "every": "1h"}}, "schedule"),
        ({"schedule": {"every": "soon"}}, "schedule"),
        ({"filters": {"max_file_bytes": 0}}, "filters.max_file_bytes"),
        ({"safety": {"max_delete_ratio": 2}}, "safety.max_delete_ratio"),
        ({"source_template": "{label}"}, "source_template"),
        ({"chunking": {"max_chars": 199}}, "chunking.max_chars"),
        ({"extraction": {"engine": "unstructured"}}, "extraction.engine"),
        ({"extraction": {"engine": "docling", "ocr": True}}, "extraction.ocr"),
        (
            {"target": {"collection": "kb", "connection": "default", "acl_users": [" "]}},
            "target.acl_users.0",
        ),
        (
            {"target": {"collection": "kb", "connection": "default", "acl_groups": "/team"}},
            "target.acl_groups",
        ),
        (
            {
                "target": {
                    "collection": "kb",
                    "connection": "default",
                    "extra_payload": {"acl_groups": ["/x"]},
                }
            },
            "target.extra_payload",
        ),
        (
            {"target": {"collection": "kb", "connection": "default",
                        "acl_rules": [{"prefix": "a/../b", "users": ["x"]}]}},
            "target.acl_rules.0.prefix",
        ),
        (
            {"target": {"collection": "kb", "connection": "default",
                        "acl_rules": [{"prefix": "/"}]}},
            "target.acl_rules.0.prefix",
        ),
        (
            {"target": {"collection": "kb", "connection": "default",
                        "acl_rules": [{"prefix": "hr", "users": ["x"], "roles": ["y"]}]}},
            "target.acl_rules.0.roles",
        ),
        (
            {"target": {"collection": "kb", "connection": "default",
                        "acl_rules": [{"prefix": "hr/"}, {"prefix": "hr", "users": ["x"]}]}},
            "target.acl_rules",
        ),
    ],
)
def test_the_rules_of_the_schema_are_applied(override: dict[str, Any], field: str) -> None:
    _, issues = jobspec.parse_job(_local(**override))

    assert field in {issue.field for issue in issues}, issues


def test_rights_are_normalised_as_the_ingester_normalises_them() -> None:
    target = {
        "collection": "kb",
        "connection": "default",
        "acl_users": [" jdoe "],
        "acl_rules": [{"prefix": "/Gescha\u0308ftsfu\u0308hrung/", "groups": [" /gf "]}],
    }

    spec, issues = jobspec.parse_job(_local(target=target))

    assert issues == [] and spec is not None
    assert spec.target.acl_users == ["jdoe"]
    [rule] = spec.target.acl_rules
    # Slashes at either end go, and an umlaut written as letter plus accent is composed.
    assert rule.prefix == "Gesch\u00e4ftsf\u00fchrung"
    assert rule.groups == ["/gf"] and rule.users == []


def test_extraction_is_a_section_of_the_catalog_defaults() -> None:
    job = _local()
    spec, issues = jobspec.parse_job(job, {"extraction": {"engine": "docling", "fallback": False}})

    assert issues == [] and spec is not None
    assert (spec.extraction.engine, spec.extraction.fallback) == ("docling", False)
    assert jobspec.section_defaults("extraction") == {"engine": "tika", "fallback": True}
    assert jobspec.section_defaults("chunking")["max_chars"] is None


def test_the_catalog_defaults_are_part_of_the_job() -> None:
    job = _local()
    del job["embedding"]

    spec, issues = jobspec.parse_job(job, {"embedding": {"model": "from-defaults"}})

    assert issues == [] and spec is not None
    assert spec.embedding.model == "from-defaults"


def test_the_ingesters_merge_replaces_lists_and_merges_mappings() -> None:
    merged = jobspec.effective(
        {"filters": {"include": ["*.md"]}, "schedule": {"every": "1h"}},
        {"filters": {"include": ["*.pdf"], "exclude": ["tmp/**"]}, "unknown": {"x": 1}},
    )

    assert merged["filters"] == {"include": ["*.md"], "exclude": ["tmp/**"]}
    assert "unknown" not in merged


# ---------------------------------------------------------------------------
# What is written back
# ---------------------------------------------------------------------------


def test_a_job_that_keeps_every_default_is_written_short() -> None:
    form_state = {
        "id": "handbook",
        "enabled": True,
        "description": "  ",
        "source": {"type": "local", "label": "handbook", "path": "/data/local/handbook"},
        "target": {
            "collection": "kb",
            "connection": "default",
            "acl_tags": [],
            "extra_payload": {},
        },
        "mode": "upsert",
        "full_scope": "job",
        "append_probe": "auto",
        "mcp_allow_full": False,
        "expand_embedded": False,
        "source_template": "{scheme}://{label}/{rel_path}",
        "filters": {"include": [], "exclude": [], "max_file_bytes": None},
        "schedule": {"jitter_seconds": 30, "run_on_startup": "if_missed", "timezone": None},
        "chunking": {"strategy": "auto", "words": 400, "overlap": 50, "max_chars": None},
        "extraction": {"engine": "tika", "fallback": True},
        "embedding": {"model": "nomic-embed-text", "batch_size": None},
        "safety": {"max_delete_ratio": 0.25, "empty_source_guard": True},
    }

    # No `extraction` and no `max_chars`: a job that keeps them keeps the parameter hash of
    # earlier releases of the ingester and is not embedded again, and an ingester before 1.2
    # would refuse the keys.
    assert jobspec.minimise(form_state) == _local()


def test_a_value_equal_to_the_catalog_default_is_left_out_but_an_override_is_kept() -> None:
    defaults = {
        "chunking": {"words": 512, "overlap": 64},
        "schedule": {"timezone": "Europe/Berlin"},
    }
    state = _local(
        chunking={"strategy": "auto", "words": 512, "overlap": 50},
        schedule={"timezone": "Europe/Berlin"},
    )

    out = jobspec.minimise(state, defaults)

    # words equals the catalog default and goes; overlap equals only the schema default but
    # differs from the catalog's 64, so it is an override and stays.
    assert out["chunking"] == {"overlap": 50}
    assert "schedule" not in out


def test_the_embedding_model_is_written_even_when_it_is_the_catalog_default() -> None:
    out = jobspec.minimise(_local(), {"embedding": {"model": "nomic-embed-text"}})

    assert out["embedding"] == {"model": "nomic-embed-text"}


def test_source_defaults_and_empty_values_are_dropped_and_required_ones_kept() -> None:
    source = {
        "type": "sftp",
        "label": "legal",
        "host": "sftp.example.com",
        "port": 22,
        "user": "",
        "path": "/",
        "pass": "QI_SECRET_DAV",
        "key_file": "",
    }

    out = jobspec.minimise(_local(source=source))["source"]

    assert out == {
        "type": "sftp",
        "label": "legal",
        "host": "sftp.example.com",
        "pass": "${env:QI_SECRET_DAV}",
    }


def test_a_reference_stays_a_reference_and_a_literal_is_left_for_the_schema_to_refuse() -> None:
    kept = jobspec.minimise(
        _local(source={"type": "webdav", "label": "x", "url": "https://d.test",
                       "pass": "${env:QI_SECRET_DAV}"})
    )["source"]
    typed = jobspec.minimise(
        _local(source={"type": "webdav", "label": "x", "url": "https://d.test", "pass": "hunter2"})
    )["source"]

    assert kept["pass"] == "${env:QI_SECRET_DAV}"
    assert typed["pass"] == "hunter2"
    _, issues = jobspec.parse_job({**_local(), "source": typed})
    assert [issue.field for issue in issues] == ["source.pass"]


def test_a_disabled_job_and_a_description_are_kept() -> None:
    out = jobspec.minimise(_local(enabled=False, description=" Nightly "))

    assert out["enabled"] is False
    assert out["description"] == "Nightly"
    assert list(out)[:3] == ["id", "enabled", "description"]


def test_minimising_a_valid_job_twice_changes_nothing() -> None:
    worked_example = {
        "id": "acme-reports",
        "description": "Quarterly reports",
        "source": {
            "type": "s3",
            "label": "acme-reports",
            "bucket": "acme-corp-reports",
            "prefix": "published/",
            "region": "eu-central-1",
            "access_key_id": "${env:QI_SECRET_S3_KEY}",
            "secret_access_key": "${env:QI_SECRET_S3_SECRET}",
            "rclone_flags": ["--s3-no-check-bucket"],
        },
        "filters": {"include": ["**/*.pdf"], "exclude": ["**/drafts/**"]},
        "target": {
            "collection": "corporate-knowledge",
            "connection": "default",
            "acl_tags": ["dept:finance"],
            "extra_payload": {"origin": "s3"},
        },
        "mode": "upsert",
        "schedule": {"cron": "0 2 * * *"},
        "chunking": {"words": 512, "overlap": 64},
        "embedding": {"model": "nomic-embed-text"},
    }
    spec, issues = jobspec.parse_job(worked_example)
    assert issues == [] and spec is not None

    once = jobspec.minimise(copy.deepcopy(worked_example))

    assert once == worked_example
    assert jobspec.minimise(copy.deepcopy(once)) == once


# ---------------------------------------------------------------------------
# The rules of the loader that need a context
# ---------------------------------------------------------------------------


def _doc(*jobs: dict[str, Any], defaults: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"version": 1, "defaults": defaults or {}, "jobs": list(jobs)}


def _check(*jobs: dict[str, Any], **kw: Any) -> list[Issue]:
    ctx = kw.pop("ctx", CTX)
    return jobspec.check_catalog(_doc(*jobs, **kw), ctx)


def test_a_clean_catalog_has_no_issues() -> None:
    assert _check(_local()) == []


def test_each_per_job_rule_of_the_loader_is_applied() -> None:
    bad = _local(
        id="bad",
        source={"type": "local", "label": "x", "path": "/etc"},
        target={"collection": "kb2", "connection": "nowhere"},
        schedule={"cron": "not a cron", "timezone": "Nowhere/Land"},
    )
    del bad["embedding"]

    by_field = _fields(_check(bad))

    assert "source.path" in by_field and "/data/local" in by_field["source.path"]
    assert "target.connection" in by_field and "nowhere" in by_field["target.connection"]
    assert "schedule.cron" in by_field
    assert "schedule.timezone" in by_field
    assert "embedding.model" in by_field


def test_a_disabled_job_needs_no_model_but_is_still_checked() -> None:
    quiet = _local(
        id="quiet", enabled=False, source={"type": "local", "label": "q", "path": "/etc"}
    )
    del quiet["embedding"]

    by_field = _fields(_check(quiet))

    assert "embedding.model" not in by_field
    assert "source.path" in by_field


def test_a_missing_credential_is_reported_and_an_unknown_set_is_not_checked() -> None:
    webdav = _local(
        source={"type": "webdav", "label": "x", "url": "https://d.test",
                "pass": "${env:QI_SECRET_NOPE}"}
    )

    assert "source.pass" in _fields(_check(webdav))
    assert _check(webdav, ctx=RuleContext(connections=CTX.connections, secrets=None)) == []


def test_an_unknown_set_of_connections_is_not_checked() -> None:
    job = _local(target={"collection": "kb", "connection": "anything"})

    assert _check(job, ctx=RuleContext(connections=None, secrets=CTX.secrets)) == []


def test_the_cross_job_rules_of_the_loader() -> None:
    first = _local()
    twin = _local(id="twin")  # same collection and label
    other_model = _local(
        id="other-model",
        source={"type": "local", "label": "m", "path": "/data/local/m"},
        embedding={"model": "bge-m3"},
    )
    other_db = _local(
        id="other-db",
        source={"type": "local", "label": "d", "path": "/data/local/d"},
        target={"collection": "kb", "connection": "research"},
    )
    system = _local(
        id="system",
        source={"type": "local", "label": "s", "path": "/data/local/s"},
        target={"collection": "_rbac_acl", "connection": "default"},
    )

    issues = _check(first, twin, other_model, other_db, system, first)
    by_job = {(issue.job_id, issue.field) for issue in issues}

    assert ("twin", "source.label") in by_job
    assert ("other-model", "embedding.model") in by_job
    assert ("other-db", "target.connection") in by_job
    assert ("system", "target.collection") in by_job
    assert ("handbook", "id") in by_job  # listed twice


def test_a_disabled_job_does_not_collide_with_anything() -> None:
    twin = _local(id="twin", enabled=False)

    assert _check(_local(), twin) == []


def test_issues_of_one_job_can_be_picked_out() -> None:
    issues = jobspec.check_one(_doc(_local(), _local(id="twin")), "twin", CTX)

    assert [issue.field for issue in issues] == ["source.label"]
    assert jobspec.check_one(_doc(_local()), "handbook", CTX) == []


def test_a_catalog_that_is_not_one_is_reported_as_the_ingester_would() -> None:
    assert _fields(jobspec.check_catalog({"version": 2}, CTX)) == {
        "version": "unsupported catalog version 2; expected 1"
    }
    assert "defaults" in _fields(
        jobspec.check_catalog({"version": 1, "defaults": {"surprise": {}}}, CTX)
    )
    assert "jobs" in _fields(jobspec.check_catalog({"version": 1, "jobs": "nope"}, CTX))
    assert "jobs[0]" in _fields(jobspec.check_catalog({"version": 1, "jobs": ["x"]}, CTX))


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("handbook", None),
        ("Handbook", "lowercase"),
        ("", "lowercase"),
        ("new", "reserved"),
        ("mgr-kb-1234-u", "Embedding page"),
    ],
)
def test_the_id_of_a_new_job(value: str, problem: str | None) -> None:
    result = jobspec.id_problem(value)

    if problem is None:
        assert result is None
    else:
        assert result is not None and problem in result


# ---------------------------------------------------------------------------
# Document rights and extraction through the editor
# ---------------------------------------------------------------------------

# The example of the ingester's documentation (docs/jobs-yaml.md, "Access fields").
_RIGHTS = {
    "collection": "team-files",
    "connection": "default",
    "acl_groups": ["/team"],
    "acl_rules": [
        {"prefix": "management", "groups": ["/management"]},
        {"prefix": "management/personnel", "users": ["jdoe"], "groups": []},
    ],
}


def _rights_job(**overrides: Any) -> dict[str, Any]:
    return _local(target=copy.deepcopy(_RIGHTS), **overrides)


def test_a_job_with_rights_is_written_without_losing_any() -> None:
    raw = _rights_job()

    out = jobspec.minimise(copy.deepcopy(raw))

    assert out["target"]["acl_groups"] == ["/team"]
    assert out["target"]["acl_rules"] == [
        {"prefix": "management", "groups": ["/management"]},
        {"prefix": "management/personnel", "users": ["jdoe"]},
    ]
    before, _ = jobspec.parse_job(raw)
    after, _ = jobspec.parse_job(out)
    assert before is not None and after is not None
    assert after.target == before.target
    assert jobspec.minimise(copy.deepcopy(out)) == out


def test_a_rule_that_names_nobody_is_kept_as_one() -> None:
    raw = _local(
        target={
            "collection": "kb",
            "connection": "default",
            "acl_groups": ["/team"],
            "acl_rules": [{"prefix": "secret"}],
        }
    )

    out = jobspec.minimise(raw)

    # Dropping it would open the folder to the job-wide groups.
    assert out["target"]["acl_rules"] == [{"prefix": "secret", "users": [], "groups": []}]
    spec, issues = jobspec.parse_job(out)
    assert issues == [] and spec is not None
    assert spec.target.acl_rules[0].users == [] and spec.target.acl_rules[0].groups == []


@pytest.mark.parametrize(
    "raw",
    [
        _rights_job(),
        _rights_job(
            extraction={"engine": "docling", "fallback": False},
            chunking={"max_chars": 2000},
        ),
        _local(extraction={"engine": "docling"}),
        _local(chunking={"words": 300, "overlap": 30, "max_chars": 1500}),
    ],
    ids=["rights", "rights-docling-cap", "docling", "cap"],
)
def test_a_job_round_trips_through_the_editor(raw: dict[str, Any]) -> None:
    state = job_forms.form_state(copy.deepcopy(raw), None)

    entry, issues = job_forms.authored(state, None)

    assert issues == []
    before, _ = jobspec.parse_job(raw)
    after, problems = jobspec.parse_job(entry)
    assert problems == [] and before is not None and after is not None
    assert after.model_dump() == before.model_dump()
    assert entry.get("extraction") == raw.get("extraction")
    assert entry.get("chunking", {}).get("max_chars") == raw.get("chunking", {}).get("max_chars")


def test_the_editor_shows_the_rights_and_the_extraction_a_job_inherits() -> None:
    defaults = {"extraction": {"engine": "docling"}, "chunking": {"max_chars": 1200}}

    state = job_forms.form_state(_rights_job(), defaults)

    assert state["target"]["acl_groups"] == ["/team"]
    assert state["target"]["acl_users"] == []
    assert state["target"]["acl_rules"] == [
        {"prefix": "management", "users": [], "groups": ["/management"]},
        {"prefix": "management/personnel", "users": ["jdoe"], "groups": []},
    ]
    assert state["extraction"] == {"engine": "docling", "fallback": True}
    assert state["chunking"]["max_chars"] == 1200
    # Inherited and unchanged, so nothing of it is written into the job.
    entry, _ = job_forms.authored(state, defaults)
    assert "extraction" not in entry and "max_chars" not in entry.get("chunking", {})


def test_the_rule_rows_of_the_editor_become_rules() -> None:
    state = job_forms.form_state(_local(), None)
    state["target"]["acl_users"] = "jdoe\n\n  asmith \n"
    state["target"]["acl_rules"] = [
        {"prefix": "hr", "users": "", "groups": "/hr\n/gf"},
        {"prefix": "", "users": "", "groups": ""},  # an empty row the person added
        {"prefix": "closed", "users": "", "groups": ""},
    ]

    entry, issues = job_forms.authored(state, None)

    assert issues == []
    assert entry["target"]["acl_users"] == ["jdoe", "asmith"]
    assert entry["target"]["acl_rules"] == [
        {"prefix": "hr", "groups": ["/hr", "/gf"]},
        {"prefix": "closed", "users": [], "groups": []},
    ]


def test_a_rule_row_without_a_folder_is_refused_by_name() -> None:
    state = job_forms.form_state(_local(), None)
    state["target"]["acl_rules"] = [{"prefix": "", "users": "jdoe", "groups": ""}]

    entry, _ = job_forms.authored(state, None)
    _, issues = jobspec.parse_job(entry)

    assert "target.acl_rules.0.prefix" in _fields(issues)


# ---------------------------------------------------------------------------
# Fields of qdrant-ingest 1.3: keyword search, tables, document properties, review
# ---------------------------------------------------------------------------


def _with_13_fields() -> dict[str, Any]:
    return _local(
        target={"collection": "kb", "connection": "default", "hybrid": True},
        chunking={"table": {"header": "first_row", "unit": "group", "group_by": "order"}},
        document_metadata=["date", "author"],
        review="flagged",
    )


def test_the_fields_of_ingest_1_3_are_valid_and_kept_when_written() -> None:
    job = _with_13_fields()

    jobspec.JobSpec.model_validate(job)
    written = jobspec.minimise(job, None)

    assert written["target"]["hybrid"] is True
    assert written["chunking"]["table"] == {
        "header": "first_row",
        "unit": "group",
        "group_by": "order",
    }
    assert written["document_metadata"] == ["date", "author"]
    assert written["review"] == "flagged"


def test_a_job_without_the_fields_of_ingest_1_3_is_written_without_them() -> None:
    written = jobspec.minimise(
        _local(target={"collection": "kb", "connection": "default", "hybrid": False},
               document_metadata=[], review="off"),
        None,
    )

    assert "hybrid" not in written["target"]
    assert "document_metadata" not in written
    assert "review" not in written


def test_the_editor_keeps_the_fields_of_ingest_1_3_through_a_save() -> None:
    job = _with_13_fields()

    state = job_forms.form_state(job, None)
    again, issues = job_forms.authored(copy.deepcopy(state), None)

    assert issues == []
    assert again["target"]["hybrid"] is True
    assert again["chunking"]["table"] == job["chunking"]["table"]
    assert again["document_metadata"] == ["date", "author"]
    assert again["review"] == "flagged"


@pytest.mark.parametrize(
    "change",
    [
        {"review": "sometimes"},
        {"document_metadata": ["date", "date"]},
        {"chunking": {"table": {"unit": "group"}}},
    ],
)
def test_wrong_values_of_the_fields_of_ingest_1_3_are_refused(change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        jobspec.JobSpec.model_validate(_local(**change))


def test_extra_payload_may_not_set_a_field_the_job_writes_itself() -> None:
    job = _local(
        target={
            "collection": "kb",
            "connection": "default",
            "extra_payload": {"document_date": "x"},
        },
        document_metadata=["date"],
    )

    with pytest.raises(ValueError, match="document_date"):
        jobspec.JobSpec.model_validate(job)


# ---------------------------------------------------------------------------
# Fields of qdrant-ingest 1.5, and settings of an ingester newer than the manager
# ---------------------------------------------------------------------------


def _with_15_fields() -> dict[str, Any]:
    return _local(
        target={"collection": "kb", "connection": "default", "text_index": True},
        expand_archives=True,
    )


def test_the_fields_of_ingest_1_5_are_valid_and_survive_a_save_of_the_editor() -> None:
    job = _with_15_fields()

    spec, problems = jobspec.parse_job(job)
    again, issues = job_forms.authored(copy.deepcopy(job_forms.form_state(job, None)), None)

    assert problems == [] and spec is not None
    assert spec.expand_archives is True and spec.target.text_index is True
    assert issues == []
    assert again["expand_archives"] is True and again["target"]["text_index"] is True


def test_a_job_without_the_fields_of_ingest_1_5_is_written_without_them() -> None:
    written, issues = job_forms.authored(job_forms.form_state(_local(), None), None)

    assert issues == []
    assert "expand_archives" not in written and "text_index" not in written["target"]


def test_the_editor_can_turn_the_fields_of_ingest_1_5_off_again() -> None:
    state = job_forms.form_state(_with_15_fields(), None)
    state["expand_archives"] = False
    state["target"]["text_index"] = False

    written, _ = job_forms.authored(state, None)

    assert "expand_archives" not in written and "text_index" not in written["target"]


@pytest.mark.parametrize(
    "change", [{"expand_archives": "often"}, {"target": {"text_index": "maybe"}}]
)
def test_wrong_values_of_the_fields_of_ingest_1_5_are_refused(change: dict[str, Any]) -> None:
    job = _with_15_fields()
    job["target"] = {**job["target"], **change.pop("target", {})}

    with pytest.raises(ValueError):
        jobspec.JobSpec.model_validate({**job, **change})


# One value other than the default for every setting of a job. A setting added to the mirror
# without a value here fails the test below, and one the editor forgets fails the next.
_EVERY_SETTING: dict[str, Any] = {
    "id": "docs",
    "enabled": False,
    "description": "d",
    "source": {"type": "local", "label": "l", "path": "/data/local/a"},
    "filters": {"include": ["**/*.pdf"], "exclude": ["**/tmp/**"], "max_file_bytes": 1048576},
    "target": {
        "collection": "kb",
        "connection": "default",
        "acl_tags": ["dept:a"],
        "acl_users": ["u"],
        "acl_groups": ["g"],
        "acl_rules": [{"prefix": "a/", "users": ["u"], "groups": ["g"]}],
        "extra_payload": {"origin": "x"},
        "hybrid": True,
        "text_index": True,
    },
    "mode": "full",
    "full_scope": "collection",
    "append_probe": "state",
    "schedule": {
        "cron": "0 4 * * mon",
        "timezone": "Europe/Berlin",
        "jitter_seconds": 7,
        "misfire_grace_seconds": 9,
        "run_on_startup": "never",
    },
    "chunking": {
        "strategy": "sheet_rows",
        "words": 300,
        "overlap": 20,
        "max_chars": 9000,
        "table": {"header": "first_row", "unit": "group", "group_by": "order"},
    },
    "extraction": {"engine": "docling", "fallback": False},
    "embedding": {"model": "m", "batch_size": 3},
    "safety": {"max_delete_ratio": 0.4, "empty_source_guard": False},
    "mcp_allow_full": True,
    "expand_embedded": True,
    "expand_archives": True,
    "source_template": "x/{label}/{rel_path}",
    "document_metadata": ["date"],
    "review": "new",
}


def test_the_example_names_every_setting_of_a_job() -> None:
    models = {
        "filters": jobspec.FiltersSpec,
        "chunking": jobspec.ChunkingSpec,
        "extraction": jobspec.ExtractionSpec,
        "embedding": jobspec.EmbeddingSpec,
        "safety": jobspec.SafetySpec,
        "target": jobspec.TargetSpec,
    }

    assert set(_EVERY_SETTING) == set(jobspec.JobSpec.model_fields)
    for section, model in models.items():
        assert set(_EVERY_SETTING[section]) == set(model.model_fields), section
    # `every` is the alternative to `cron`; a schedule has one of them.
    assert set(_EVERY_SETTING["schedule"]) | {"every"} == set(jobspec.ScheduleSpec.model_fields)


def test_every_setting_of_a_job_survives_a_save_of_the_editor() -> None:
    assert jobspec.parse_job(_EVERY_SETTING)[1] == []

    written, issues = job_forms.authored(
        copy.deepcopy(job_forms.form_state(_EVERY_SETTING, None)), None
    )

    assert issues == []
    assert written == _EVERY_SETTING


def test_a_setting_of_a_newer_ingester_is_found_wherever_it_stands() -> None:
    job = _local(
        target={
            "collection": "kb",
            "connection": "default",
            "acl_rules": [{"prefix": "a/", "readers": ["x"]}],
            "colour": "red",
        },
        chunking={"words": 300, "sentences": True},
        surprise=1,
    )
    job["source"]["mirror"] = "b"

    assert jobspec.unknown_job_fields(job) == [
        "chunking.sentences",
        "source.mirror",
        "surprise",
        "target.acl_rules.0.readers",
        "target.colour",
    ]
    assert jobspec.unknown_job_fields(_local()) == []
    assert jobspec.unknown_job_fields(_local(source={"ref": "nas", "depth": 2})) == [
        "source.depth"
    ]


def test_a_copy_of_a_job_with_an_unknown_setting_is_refused_as_well() -> None:
    state = job_forms.form_state(_local(surprise=1), None)

    _, issues = job_forms.authored(state, None)

    assert list(_fields(issues)) == ["surprise"]
    assert "would remove it" in _fields(issues)["surprise"]


def test_the_jobs_of_a_collection_must_agree_on_keyword_search() -> None:
    first = _local()
    second = _local(
        id="second",
        source={"type": "local", "label": "second", "path": "/data/local/second"},
        target={"collection": "kb", "connection": "default", "hybrid": True},
    )

    issues = jobspec.check_catalog({"version": 1, "jobs": [first, second]}, CTX)

    assert ("second", "target.hybrid") in {(i.job_id, i.field) for i in issues}
