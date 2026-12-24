"""Quality flags, approvals and the block list of an ingest job: the API, the tab and the editor.

Through the real application against the fake ingester. What matters: only an administrator with
the CSRF token decides, the person recorded is the signed-in one whatever the request says, a
refusal of the ingester keeps its meaning (404 for an unknown job, 422 for a foreign document),
and the audit log says how many and what was decided, never which documents.
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.audit import audit_path
from app.core.ingest import curation
from tests import test_ingest_pages as pages
from tests.fake_ingest import ALL_FEATURES, CURATION_FEATURES
from tests.test_ingest_pages import _CSRF, Deployment, _admin, _as, _body, _boot, _job

# The fixtures of the page tests: the application against the fake ingester.
client = pages.client
deployment = pages.deployment

_BASE = "/api/v1/rag/ingest/jobs/handbook"
_TAB = "/partials/ingest/jobs/handbook/quality"
_HEADERS = {"X-CSRF-Token": _CSRF}
_PREFIX = "local://handbook/"


def _document(name: str, status: str = "indexed", *flags: str, detail: str = "") -> dict[str, Any]:
    quality = {"flags": list(flags), "detail": detail, "flagged_at": "2026-12-18T09:00:00+00:00"}
    return {
        "source": _PREFIX + name,
        "rel_path": name,
        "status": status,
        "chunk_count": 1 if status == "indexed" else 0,
        "indexed_at": "2026-12-18T09:00:00+00:00",
        "quality": quality if flags else None,
    }


@pytest.fixture
def curated(deployment: Deployment) -> Deployment:
    """A job with an indexed, a damaged, a scanned and two waiting documents."""
    deployment.write_catalog(_job(review="new"))
    deployment.ingest.features = [*ALL_FEATURES, *CURATION_FEATURES]
    deployment.ingest.documents["handbook"] = [
        _document("rules.md"),
        _document("old.pdf", "indexed", "garbled", detail="12 % replacement characters"),
        _document("scan.pdf", "skipped_no_text", "scanned"),
        _document("new/a.pdf", "pending_review", "partial"),
        _document("new/b.pdf", "pending_review"),
    ]
    return deployment


def _audit(deployment: Deployment) -> list[dict[str, Any]]:
    path = audit_path(str(deployment.config_dir))
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [entry for entry in map(json.loads, lines) if "ingest" in entry["action"]]


def _post(client: TestClient, what: str, body: dict[str, Any], base: str = _BASE) -> httpx.Response:
    return _admin(client).post(f"{base}/{what}", json=body, headers=_HEADERS)


# ---------------------------------------------------------------------------
# Who may call what
# ---------------------------------------------------------------------------

_CHANGES = [
    ("POST", "/review", {"sources": [_PREFIX + "new/a.pdf"], "decision": "approve"}),
    ("POST", "/blocks", {"sources": [_PREFIX + "rules.md"]}),
    ("DELETE", "/blocks?source=x", None),
]


@pytest.mark.parametrize("path", ["/quality", "/blocks"])
def test_reading_needs_an_administrator(client: TestClient, curated: Deployment, path: str) -> None:
    client.cookies.clear()
    assert client.get(_BASE + path).status_code == 401
    assert _as(client, "user").get(_BASE + path).status_code == 403
    assert _admin(client).get(_BASE + path).status_code == 200


@pytest.mark.parametrize(("method", "path", "body"), _CHANGES)
def test_deciding_needs_an_administrator_and_the_csrf_token(
    client: TestClient, curated: Deployment, method: str, path: str, body: Any
) -> None:
    def send(api: TestClient, headers: dict[str, str]) -> int:
        return api.request(method, _BASE + path, json=body, headers=headers).status_code

    client.cookies.clear()
    assert send(client, _HEADERS) == 401
    assert send(_as(client, "user"), _HEADERS) == 403
    assert send(_admin(client), {}) == 403
    assert send(_admin(client), {"X-CSRF-Token": "wrong"}) == 403
    assert curated.ingest.curation_bodies == [] and _audit(curated) == []


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


def test_approving_records_the_person_and_starts_no_run(
    client: TestClient, curated: Deployment
) -> None:
    sources = [_PREFIX + "new/a.pdf", _PREFIX + "new/b.pdf"]

    done = _post(client, "review", {"sources": sources, "decision": "approve"})

    assert done.status_code == 200
    assert done.json() == {"approved": 2, "rejected": 0, "removed": 0}
    assert curated.ingest.curation_bodies == [
        ("handbook", "review", {"sources": sources, "decision": "approve", "by": "Tester"})
    ]
    assert curated.ingest.runs == {}
    (entry,) = _audit(curated)
    assert (entry["action"], entry["target"], entry["user"]) == (
        "rag.ingest.review", "handbook", "Tester",
    )  # fmt: skip
    assert entry["params"] == {
        "decision": "approve", "documents": 2, "approved": 2, "rejected": 0, "removed": 0,
    }  # fmt: skip


def test_an_approved_document_waits_on_until_the_next_run(
    client: TestClient, curated: Deployment
) -> None:
    source = _PREFIX + "new/a.pdf"
    _post(client, "review", {"sources": [source], "decision": "approve"})
    assert "new/a.pdf" in _body(client, f"{_TAB}?section=waiting")

    curated.ingest.index_approved("handbook")

    waiting = _body(client, f"{_TAB}?section=waiting")
    assert "new/a.pdf" not in waiting and "new/b.pdf" in waiting


def test_rejecting_puts_the_document_on_the_block_list(
    client: TestClient, curated: Deployment
) -> None:
    source = _PREFIX + "new/b.pdf"

    done = _post(
        client, "review", {"sources": [source], "decision": "reject", "reason": " draft of Jane "}
    )

    assert done.json() == {"approved": 0, "rejected": 1, "removed": 0}
    (row,) = _admin(client).get(f"{_BASE}/blocks").json()["items"]
    assert (row["source"], row["reason"], row["blocked_by"]) == (source, "draft of Jane", "Tester")


def test_blocking_removes_at_once_and_unblocking_takes_it_off_the_list(
    client: TestClient, curated: Deployment
) -> None:
    source = _PREFIX + "rules.md"

    blocked = _post(client, "blocks", {"sources": [source, source], "reason": ""})
    assert blocked.json() == {"blocked": 1, "removed": 1}, "a document named twice counts once"
    assert "reason" not in curated.ingest.curation_bodies[-1][2], "an empty reason is none"

    gone = _admin(client).delete(f"{_BASE}/blocks", params={"source": source}, headers=_HEADERS)
    assert gone.status_code == 200 and gone.json() == {"unblocked": source}
    assert _admin(client).get(f"{_BASE}/blocks").json() == {"items": []}

    again = _admin(client).delete(f"{_BASE}/blocks", params={"source": source}, headers=_HEADERS)
    assert again.status_code == 404 and source in again.json()["detail"]
    assert [entry["action"] for entry in _audit(curated)] == [
        "rag.ingest.block", "rag.ingest.unblock",
    ]  # fmt: skip


def test_the_audit_log_names_no_document_and_no_reason(
    client: TestClient, curated: Deployment
) -> None:
    names = [_PREFIX + "new/a.pdf", _PREFIX + "new/b.pdf", _PREFIX + "rules.md"]
    _post(client, "review", {"sources": names[:1], "decision": "approve"})
    _post(client, "review", {"sources": names[1:2], "decision": "reject", "reason": "about Jane"})
    _post(client, "blocks", {"sources": names[2:], "reason": "about Jane"})
    _admin(client).delete(f"{_BASE}/blocks", params={"source": names[2]}, headers=_HEADERS)

    entries = _audit(curated)

    assert len(entries) == 4
    text = json.dumps(entries)
    assert "Jane" not in text and "local://" not in text
    assert not any(name in text for name in ("a.pdf", "b.pdf", "rules.md"))


@pytest.mark.parametrize(("method", "path", "body"), _CHANGES)
def test_an_unknown_job_is_a_404(
    client: TestClient, curated: Deployment, method: str, path: str, body: Any
) -> None:
    response = _admin(client).request(
        method, f"/api/v1/rag/ingest/jobs/ghost{path}", json=body, headers=_HEADERS
    )

    assert response.status_code == 404 and "ghost" in response.json()["detail"]
    assert _admin(client).get("/api/v1/rag/ingest/jobs/ghost/quality").status_code == 404
    assert _audit(curated) == []


@pytest.mark.parametrize(
    ("what", "extra"), [("review", {"decision": "approve"}), ("review", {"decision": "reject"}),
                        ("blocks", {})]
)  # fmt: skip
def test_a_document_of_another_job_is_a_422_and_changes_nothing(
    client: TestClient, curated: Deployment, what: str, extra: dict[str, str]
) -> None:
    response = _post(client, what, {"sources": ["local://payroll/salaries.xlsx"], **extra})

    assert response.status_code == 422
    assert curated.ingest.blocks["handbook"] == {} and curated.ingest.approvals == {}
    assert _audit(curated) == []


@pytest.mark.parametrize(
    "body",
    [
        {"sources": [], "decision": "approve"},
        {"sources": [""], "decision": "approve"},
        {"sources": ["x"] * 501, "decision": "approve"},
        {"sources": ["x" * 4097], "decision": "approve"},
        {"sources": ["x"], "decision": "maybe"},
        {"sources": ["x"], "decision": "reject", "reason": "r" * 501},
        # The person is the signed-in one; a request cannot name another.
        {"sources": ["x"], "decision": "approve", "by": "somebody-else"},
    ],
)
def test_a_malformed_decision_never_reaches_the_ingester(
    client: TestClient, curated: Deployment, body: dict[str, Any]
) -> None:
    assert _post(client, "review", body).status_code == 422
    assert curated.ingest.curation_bodies == []


def test_an_older_ingester_is_a_409_and_a_down_one_a_503(
    client: TestClient, curated: Deployment
) -> None:
    body = {"sources": [_PREFIX + "rules.md"]}
    curated.ingest.features = list(ALL_FEATURES)
    older = _post(client, "blocks", body)
    assert older.status_code == 409 and "newer release" in older.json()["detail"]
    assert _admin(client).get(f"{_BASE}/quality").status_code == 409

    curated.ingest.down = True
    assert _post(client, "blocks", body).status_code == 503


# ---------------------------------------------------------------------------
# The tab
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("missing", CURATION_FEATURES)
def test_the_tab_and_the_dialog_are_hidden_without_one_of_the_three_features(
    client: TestClient, curated: Deployment, missing: str
) -> None:
    offered = _body(client, "/ingest/jobs/handbook")
    assert 'data-tab="quality"' in offered and 'id="ingest-curate"' in offered

    curated.ingest.features = [f for f in curated.ingest.features if f != missing]
    hidden = _body(client, "/ingest/jobs/handbook")
    assert 'data-tab="quality"' not in hidden and 'id="ingest-curate"' not in hidden
    assert "Use a newer release" in _body(client, _TAB)
    assert 'data-kind="block"' not in _body(client, "/partials/ingest/jobs/handbook/files")


def test_the_tab_lists_what_waits_what_is_flagged_and_what_is_blocked(
    client: TestClient, curated: Deployment
) -> None:
    _post(client, "blocks", {"sources": [_PREFIX + "rules.md"], "reason": "<b>outdated</b>"})

    body = _body(client, _TAB)
    waiting, flagged, blocked = re.split(r'id="quality-(?:flagged|blocked)"', body)

    assert "new/a.pdf" in waiting and "new/b.pdf" in waiting and "old.pdf" not in waiting
    assert "Partly read" in waiting and "Run now" in waiting
    assert "Approving one starts no run" in waiting
    assert "old.pdf" in flagged and "Unreadable text" in flagged
    assert "12 % replacement characters" in flagged
    assert "scan.pdf" in flagged and "Scan without text" in flagged
    assert _PREFIX + "rules.md" in blocked and "Tester" in blocked
    assert "&lt;b&gt;outdated&lt;/b&gt;" in blocked


def test_a_job_the_ingester_has_not_loaded_says_so_in_every_list(
    client: TestClient, curated: Deployment
) -> None:
    curated.ingest.jobs.clear()

    assert _body(client, _TAB).count("The ingester does not know this job.") == 3


def test_an_unknown_flag_is_shown_by_its_raw_name(client: TestClient, curated: Deployment) -> None:
    curated.ingest.documents["handbook"] = [_document("x.pdf", "indexed", "watermarked<i>")]

    for path in (_TAB, "/partials/ingest/jobs/handbook/files"):
        body = _body(client, path)
        assert "watermarked&lt;i&gt;" in body and "watermarked<i>" not in body


@pytest.mark.parametrize("value", [None, "empty", {"flags": None}, {"flags": [None, 3, ""]}, 7])
def test_flags_of_an_unexpected_shape_are_none(value: Any) -> None:
    assert curation.flags(value) == []


def test_the_parts_page_on_their_own(client: TestClient, curated: Deployment) -> None:
    curated.ingest.documents["handbook"] = [
        _document(f"w{i:03}.pdf", "pending_review") for i in range(60)
    ]
    many = [f"{_PREFIX}b{i:03}.pdf" for i in range(60)]
    _post(client, "blocks", {"sources": many})

    whole = _body(client, _TAB)
    assert "w049.pdf" in whole and "w050.pdf" not in whole and "1–50 of 60" in whole
    second = _body(client, f"{_TAB}?section=waiting&offset=50")
    assert "w050.pdf" in second and "w049.pdf" not in second and "b000.pdf" not in second
    blocked = _body(client, f"{_TAB}?section=blocked&offset=50")
    assert "b059.pdf" in blocked and "b049.pdf" not in blocked and "w0" not in blocked


def test_the_files_tab_shows_the_flags_and_offers_to_block(
    client: TestClient, curated: Deployment
) -> None:
    body = _body(client, "/partials/ingest/jobs/handbook/files")

    assert "Unreadable text" in body and "Partly read" in body
    assert f'data-kind="block"\n                      data-source="{_PREFIX}rules.md"' in body


# ---------------------------------------------------------------------------
# The setting
# ---------------------------------------------------------------------------


def test_the_editor_offers_the_setting_only_together_with_the_tab(
    client: TestClient, curated: Deployment
) -> None:
    boot = _boot(_body(client, "/ingest/jobs/handbook/edit"))
    assert boot["review"] is True and [r["value"] for r in boot["reviews"]] == [
        "off", "new", "flagged",
    ]  # fmt: skip
    assert boot["state"]["review"] == "new"

    curated.ingest.features = [*ALL_FEATURES, "review"]
    alone = _boot(_body(client, "/ingest/jobs/handbook/edit"))
    assert alone["review"] is False, "nothing could release what the job holds back"
    assert alone["state"]["review"] == "new", "a save keeps what the file says"


def test_the_setting_is_written_to_the_job(client: TestClient, curated: Deployment) -> None:
    boot = _boot(_body(client, "/ingest/jobs/handbook/edit"))
    state = {**boot["state"], "review": "flagged"}

    saved = _admin(client).put(
        _BASE, json={"job": state, "etag": boot["etag"]}, headers=_HEADERS
    )

    assert saved.status_code == 200, saved.text
    assert "review: flagged" in curated.jobs_path.read_text(encoding="utf-8")
