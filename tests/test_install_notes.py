"""The install notes of an add-on (`install_notes`) are shown as a list after installing it.

Read with the rules of the core's `addons.install_notes`, shown on the page of an installed
add-on from the manifest of the installed version, and carried by the install job so a page
that only redraws the gallery can point at them. The job queue and `run_addon_verb` are
replaced, so no Docker daemon and no papaia checkout is needed.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from bs4 import BeautifulSoup

_SESSION_SECRET = "test-session-secret-value"
for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": _SESSION_SECRET,
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-notes-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-notes-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402
from app.core.audit import audit_path  # noqa: E402
from app.core.catalogs import Catalog, CatalogRegistry, save_registry  # noqa: E402
from app.core.ctl import CtlError  # noqa: E402
from app.core.install_notes import install_notes, install_notes_at  # noqa: E402
from app.core.jobs import Job, JobCallback, JobContext, JobQueue, JobStatus  # noqa: E402
from app.core.snapshots import managed_snapshot_path, record_installed  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_addons, ui  # noqa: E402
from app.routers.api_jobs import _job_dict  # noqa: E402

_CSRF = "test-csrf-token-value"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["Create a user.", "Sign in.  "], ["Create a user.", "Sign in."]),
        ("Create a user.\nThen sign in.\n", ["Create a user.\nThen sign in."]),
        (["", "   ", None, "one"], ["one"]),
        ([3, True], ["3", "True"]),
        # Control and direction characters are not seen but change what is; line breaks stay.
        (["a\u202eb\x07c\u200bd"], ["a?b?c?d"]),
        ("one\r\n\ttwo\u00a0three", ["one\n\ttwo\u00a0three"]),
        ({"a": "b"}, []),
        (7, []),
        (None, []),
    ],
)
def test_entries_are_read_like_the_core_reads_them(value: object, expected: list[str]) -> None:
    assert install_notes({"install_notes": value}) == expected


def test_a_manifest_without_the_key_or_unreadable_names_none(tmp_path: Path) -> None:
    assert install_notes({}) == []
    assert install_notes_at(None) == []
    assert install_notes_at(tmp_path) == []
    (tmp_path / "papaia-app.yaml").write_text("a: [", encoding="utf-8")
    assert install_notes_at(tmp_path) == []
    (tmp_path / "papaia-app.yaml").write_text("- a list\n", encoding="utf-8")
    assert install_notes_at(tmp_path) == []


def _write_addon(directory: Path, version: str, notes: list[str] | None) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"name": "paperless", "version": version}
    if notes is not None:
        manifest["install_notes"] = notes
    (directory / "papaia-app.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    config, workspace = tmp_path / "config", tmp_path / "workspace"
    source = workspace / "catalog-source"
    config.mkdir()
    workspace.mkdir()
    _write_addon(source / "paperless", "2.0.0", ["a step of the catalog's newer version"])
    save_registry(
        str(config),
        CatalogRegistry(catalogs=[Catalog(name="cat", type="local", path=str(source))]),
    )
    return {"config": config, "workspace": workspace}


def _install(world: dict[str, Path], notes: list[str] | None) -> None:
    config, workspace = world["config"], world["workspace"]
    installed = managed_snapshot_path(str(workspace), "cat", "paperless", "aaaaaaaaaaaa")
    _write_addon(installed, "1.0.0", notes)
    (config / "deployment.yaml").write_text(
        yaml.safe_dump(
            {"addons": [{"name": "paperless", "path": str(installed), "active": True}]}
        ),
        encoding="utf-8",
    )
    record_installed(
        str(config), name="paperless", catalog="cat", commit="a" * 40, manifest_version="1.0.0"
    )


@pytest.fixture
def app(world: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> Iterator[FastAPI]:
    async def no_docker(_settings: Settings) -> Any:
        return SimpleNamespace(running_projects=set())

    monkeypatch.setattr(ui, "_load_stack_snapshot", no_docker)
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "papaia_config_dir": str(world["config"]),
            "papaia_workspace_dir": str(world["workspace"]),
        }
    )
    application = create_app()
    application.dependency_overrides[get_settings] = lambda: settings
    yield application
    get_settings.cache_clear()


def _admin(app: FastAPI) -> TestClient:
    session: dict[str, Any] = {
        "user": {"sub": "u-1", "preferred_username": "tester", "roles": ["admin"],
                 "exp": int(time.time()) + 3600},
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    browser = TestClient(app, follow_redirects=False)
    browser.cookies.set("papaia_manager_session", signed)
    browser.headers["Accept-Language"] = "en"
    return browser


def test_the_page_lists_the_steps_of_the_installed_version(
    app: FastAPI, world: dict[str, Path]
) -> None:
    _install(world, ["Create the first user.", "<script>alert(1)</script>"])
    response = _admin(app).get("/partials/addons/paperless")
    assert response.status_code == 200
    card = BeautifulSoup(response.text, "html.parser").select_one("#addon-install-notes")
    assert card is not None
    assert [li.get_text() for li in card.select("ol > li")] == [
        "Create the first user.",
        "<script>alert(1)</script>",
    ]
    assert "<script>alert(1)</script>" not in response.text
    assert "newer version" not in card.get_text()


@pytest.mark.parametrize("notes", [None, []])
def test_no_card_without_steps(
    app: FastAPI, world: dict[str, Path], notes: list[str] | None
) -> None:
    _install(world, notes)
    response = _admin(app).get("/partials/addons/paperless")
    assert response.status_code == 200
    assert "addon-install-notes" not in response.text


def test_no_card_before_the_add_on_is_installed(app: FastAPI) -> None:
    response = _admin(app).get("/partials/addons/paperless")
    assert response.status_code == 200
    assert "addon-install-notes" not in response.text


class _FakeQueue:
    """Keeps the callback instead of handing it to a worker."""

    def __init__(self) -> None:
        self.job: Job | None = None
        self.callback: JobCallback | None = None

    async def enqueue(
        self,
        *,
        action: str,
        target: str,
        user: str,
        params: dict[str, Any] | None = None,
        callback: JobCallback,
    ) -> Job:
        self.job = Job(
            id="job-1", action=action, target=target, user=user,
            created_at=datetime.now(tz=UTC), params=params or {},
        )
        self.callback = callback
        return self.job


def _run_install(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> dict[str, Any]:
    """Install paperless from the catalog and give the finished job as the API answers it."""
    queue = _FakeQueue()
    monkeypatch.setattr(app_main, "_job_queue", queue)

    async def fake_verb(**_kwargs: Any) -> AsyncIterator[str]:
        async def lines() -> AsyncIterator[str]:
            yield "ok"

        return lines()

    monkeypatch.setattr(api_addons, "run_addon_verb", fake_verb)
    response = _admin(app).post(
        "/api/v1/addons/paperless/install",
        json={"catalog": "cat", "start": False},
        headers={"X-CSRF-Token": _CSRF},
    )
    assert response.status_code == 202, response.text
    assert queue.job is not None and queue.callback is not None
    context = JobContext(queue.job, tmp_path / "job.log")
    asyncio.run(queue.callback(context))
    return _job_dict(queue.job)


def test_the_install_job_carries_the_steps(
    app: FastAPI, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    job = _run_install(app, monkeypatch, tmp_path)
    assert job["install_notes"] == ["a step of the catalog's newer version"]


def test_a_job_without_steps_has_no_such_field(
    app: FastAPI, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_addon(world["workspace"] / "catalog-source" / "paperless", "2.0.0", None)
    job = _run_install(app, monkeypatch, tmp_path)
    assert "install_notes" not in job


def test_a_failed_start_keeps_the_steps_out_of_the_audit_log(
    app: FastAPI, world: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    queue = JobQueue(str(world["config"]))
    monkeypatch.setattr(app_main, "_job_queue", queue)

    async def fake_verb(**kwargs: Any) -> AsyncIterator[str]:
        async def lines() -> AsyncIterator[str]:
            if kwargs["verb"] == "start":
                raise CtlError("start failed", 1)
            yield "ok"

        return lines()

    monkeypatch.setattr(api_addons, "run_addon_verb", fake_verb)

    async def run() -> Job:
        response = _admin(app).post(
            "/api/v1/addons/paperless/install",
            json={"catalog": "cat"},
            headers={"X-CSRF-Token": _CSRF},
        )
        assert response.status_code == 202, response.text
        job = queue.get_job(response.json()["job_id"])
        assert job is not None
        worker = asyncio.create_task(queue._worker())
        await queue._queue.join()
        worker.cancel()
        return job

    job = asyncio.run(run())

    assert job.status == JobStatus.FAILED
    assert _job_dict(job)["install_notes"] == ["a step of the catalog's newer version"]
    audit = audit_path(str(world["config"])).read_text(encoding="utf-8")
    assert '"install"' in audit
    assert "newer version" not in audit
