"""The files of a collection as folders: the page, one level at a time, and blocking a folder.

Through the real application against the fake ingester. What matters: a folder that is blocked
leaves the index at once and stays out (its pattern is in the job), nothing else of the job
changes, and allowing it again does not lift a block somebody set on a single file.
"""
from __future__ import annotations

from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app.core.ingest import catalog
from tests import test_ingest_pages as pages
from tests.fake_ingest import ALL_FEATURES, CURATION_FEATURES
from tests.test_ingest_pages import _CSRF, Deployment, _admin, _as, _body, _job

client = pages.client
deployment = pages.deployment

_HEADERS = {"X-CSRF-Token": _CSRF}
_API = "/api/v1/rag/ingest/jobs/handbook"
_TREE = "/partials/ingest/tree/handbook"
_PAGE = "/collections/kb/files"
_PREFIX = "local://handbook/"
_FILES = (
    "readme.md",
    "Sales/offer.pdf",
    "Sales/References/a.pdf",
    "Sales/References/b.pdf",
    "Sales/References 2/c.pdf",
    "mail.eml",
    "mail.eml!parts/terms.pdf",
)


def _document(rel: str, status: str = "indexed") -> dict[str, Any]:
    return {
        "source": _PREFIX + rel,
        "rel_path": rel,
        "status": status,
        "chunk_count": 1,
        "indexed_at": "2026-12-18T09:00:00+00:00",
    }


@pytest.fixture
def filled(deployment: Deployment) -> Deployment:
    deployment.write_catalog(
        _job(description="kept"), defaults={"filters": {"exclude": ["**/*.tmp"]}}
    )
    deployment.ingest.features = [*ALL_FEATURES, *CURATION_FEATURES]
    deployment.ingest.documents["handbook"] = [_document(rel) for rel in _FILES]
    return deployment


def _authored(deployment: Deployment) -> dict[str, Any]:
    document = yaml.safe_load(deployment.jobs_path.read_text(encoding="utf-8"))
    job: dict[str, Any] = document["jobs"][0]
    return job


def _block(client: TestClient, path: str, **body: Any) -> Any:
    return _admin(client).post(
        f"{_API}/folders/block", json={"path": path, **body}, headers=_HEADERS
    )


def _allow(client: TestClient, path: str) -> Any:
    return _admin(client).delete(
        f"{_API}/folders/block", params={"path": path}, headers=_HEADERS
    )


@pytest.mark.parametrize("path", [_PAGE, _TREE])
def test_reading_needs_an_administrator(client: TestClient, filled: Deployment, path: str) -> None:
    client.cookies.clear()
    assert client.get(path, follow_redirects=False).status_code in (307, 401)
    assert _as(client, "user").get(path).status_code == 403


def test_a_folder_changes_only_for_an_administrator_with_the_token(
    client: TestClient, filled: Deployment
) -> None:
    body = {"path": "Sales"}
    assert _as(client, "user").post(
        f"{_API}/folders/block", json=body, headers=_HEADERS
    ).status_code == 403
    assert _admin(client).post(f"{_API}/folders/block", json=body).status_code == 403
    assert _admin(client).delete(f"{_API}/folders/block?path=Sales").status_code == 403
    assert "filters" not in _authored(filled) and filled.ingest.curation_bodies == []


def test_the_page_has_a_tree_for_each_job_of_the_collection(
    client: TestClient, filled: Deployment
) -> None:
    body = _body(client, _PAGE)
    assert f'hx-get="{_TREE}"' in body and 'href="/ingest/jobs/handbook"' in body
    assert "No ingest job writes" in _body(client, "/collections/other/files")


def test_a_level_shows_its_folders_and_files_and_not_what_is_deeper(
    client: TestClient, filled: Deployment
) -> None:
    top = _body(client, _TREE)
    assert 'data-tree-path="Sales"' in top and "4 files" in top
    assert "readme.md" in top and "offer.pdf" not in top
    # What is inside a mail is listed beside it, not as a folder.
    assert "mail.eml!parts/terms.pdf" in top and 'data-path="mail.eml!parts"' not in top

    inside = _body(client, _TREE + "?path=Sales")
    assert "offer.pdf" in inside and 'data-tree-path="Sales/References 2"' in inside
    assert "a.pdf" not in inside and "readme.md" not in inside


def test_the_search_finds_files_in_every_folder_by_their_path(
    client: TestClient, filled: Deployment
) -> None:
    found = _body(client, _TREE + "?q=references")
    assert "Sales/References/a.pdf" in found and "Sales/References 2/c.pdf" in found
    assert "offer.pdf" not in found
    assert "No file matches" in _body(client, _TREE + "?q=nothing-like-it")


def test_a_path_out_of_the_tree_is_refused(client: TestClient, filled: Deployment) -> None:
    assert "must not contain" in _body(client, _TREE + "?path=../x")
    assert _block(client, "../x").status_code == 422


def test_blocking_a_folder_empties_it_now_and_keeps_it_out(
    client: TestClient, filled: Deployment
) -> None:
    before = _authored(filled)
    answer = _block(client, "Sales/References", reason="customer data")

    assert answer.status_code == 200, answer.text
    assert answer.json()["documents"] == 2 and answer.json()["applied"] is True
    job = _authored(filled)
    # The patterns of the defaults would be replaced by a list of its own, so they are in it.
    assert job.pop("filters") == {"exclude": ["**/*.tmp", "Sales/References/**"]}
    assert job == before
    assert sorted(filled.ingest.blocks["handbook"]) == [
        _PREFIX + "Sales/References/a.pdf",
        _PREFIX + "Sales/References/b.pdf",
    ]
    # Its files stay visible, and only the folder can be allowed again.
    level = _body(client, _TREE + "?path=Sales")
    assert 'data-ingest-action="allow-folder"' in level
    inside = _body(client, _TREE + "?path=Sales/References")
    assert "a.pdf" in inside and "Blocked with its folder" in inside
    assert "data-ingest-action" not in inside


def test_allowing_a_folder_keeps_a_file_that_was_blocked_on_its_own(
    client: TestClient, filled: Deployment
) -> None:
    single = _PREFIX + "Sales/References/a.pdf"
    _admin(client).post(
        f"{_API}/blocks", json={"sources": [single], "reason": "wrong"}, headers=_HEADERS
    )
    assert _block(client, "Sales/References").json()["documents"] == 1

    answer = _allow(client, "Sales/References")

    assert answer.status_code == 200 and answer.json()["documents"] == 1
    assert _authored(filled)["filters"]["exclude"] == ["**/*.tmp"]
    assert list(filled.ingest.blocks["handbook"]) == [single]
    assert _allow(client, "Sales/References").status_code == 404


def test_an_excluded_folder_stays_visible_without_files(
    client: TestClient, filled: Deployment
) -> None:
    filled.write_catalog(_job(filters={"exclude": ["Archive/2020/**", "**/*.png"]}))
    assert 'data-tree-path="Archive"' in _body(client, _TREE)
    assert "allow-folder" in _body(client, _TREE + "?path=Archive")


def test_a_blocked_file_stays_in_its_folder_whatever_the_address_looks_like(
    client: TestClient, filled: Deployment
) -> None:
    head = "https://wiki.example.org/docs/handbook/"
    filled.write_catalog(_job(source_template="https://wiki.example.org/docs/{label}/{rel_path}"))
    filled.ingest.documents["handbook"] = [
        {**_document(rel), "source": head + rel} for rel in ("Sales/a.pdf", "readme.md")
    ]
    assert _block(client, "Sales").json()["documents"] == 1

    assert 'data-tree-path="docs"' not in _body(client, _TREE)
    inside = _body(client, _TREE + "?path=Sales")
    assert "a.pdf" in inside and "Blocked with its folder" in inside


def test_a_folder_excluded_by_hand_with_a_leading_slash_is_allowed_again(
    client: TestClient, filled: Deployment
) -> None:
    filled.write_catalog(_job(filters={"exclude": ["/Sales/**", "**/*.png"]}))
    assert _allow(client, "Sales").status_code == 200
    assert _authored(filled)["filters"]["exclude"] == ["**/*.png"]


def test_a_folder_whose_name_is_a_pattern_is_refused_and_nothing_changes(
    client: TestClient, filled: Deployment
) -> None:
    filled.ingest.documents["handbook"].append(_document("Fotos [2024]/x.pdf"))
    assert _block(client, "Fotos [2024]").status_code == 422
    assert "filters" not in _authored(filled) and filled.ingest.curation_bodies == []


def test_the_folders_of_an_embedding_page_job_cannot_be_blocked(
    client: TestClient, filled: Deployment
) -> None:
    managed = catalog.managed_job_id("default", "kb", "upload")
    filled.write_catalog(_job(managed))
    answer = _admin(client).post(
        f"/api/v1/rag/ingest/jobs/{managed}/folders/block", json={"path": "x"}, headers=_HEADERS
    )
    assert answer.status_code == 409


def test_an_older_ingester_shows_the_files_without_the_buttons(
    client: TestClient, filled: Deployment
) -> None:
    filled.ingest.features = list(ALL_FEATURES)
    level = _body(client, _TREE)
    assert "readme.md" in level and "data-ingest-action" not in level
    assert _block(client, "Sales").status_code == 409


def test_names_from_the_source_cannot_break_the_page(
    client: TestClient, filled: Deployment
) -> None:
    filled.ingest.documents["handbook"] = [_document('"><script>x</script>/a.pdf')]
    assert "<script>x" not in _body(client, _TREE)
