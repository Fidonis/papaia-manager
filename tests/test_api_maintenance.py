"""The delete-restore-points endpoint, and what it refuses.

Nothing here forks papaia-ctl. The queue is constructed but never started, so an
enqueued job stays queued and its callback is invoked by hand against a stubbed
`run_core_verb` -- the same shape as test_api_restore_scoped.py, which is how the
built argv gets asserted without a Docker daemon.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

_SESSION_SECRET = "test-session-secret-value"
_CONFIG_DIR = tempfile.mkdtemp(prefix="papaia-config-")
_WORKSPACE_DIR = tempfile.mkdtemp(prefix="papaia-workspace-")
_BACKUP_DIR = tempfile.mkdtemp(prefix="papaia-backup-")

_POINTS = ("2026-07-30_10-19-38", "2026-07-31_11-00-00", "2026-08-01_12-30-00")

Path(_CONFIG_DIR, ".env").write_text(
    f"PAPAIA_HOST=https://papaia.test\nPAPAIA_BACKUP_DIR={_BACKUP_DIR}\n",
    encoding="utf-8",
)


def _seed_catalogue() -> None:
    for point in _POINTS:
        Path(_BACKUP_DIR, point).mkdir(parents=True, exist_ok=True)
    Path(_BACKUP_DIR, "backup.yaml").write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "backups": [
                    {
                        "id": point,
                        "path": str(Path(_BACKUP_DIR, point)),
                        "created_at": f"2026-07-30T0{i}:00:00Z",
                        "papaia_version": "1.2.0",
                        "project": "papaia",
                        "size_mb": 12.0,
                        "result": "ok",
                        "artifacts": 3,
                        "addons": [],
                    }
                    for i, point in enumerate(_POINTS)
                ],
            }
        ),
        encoding="utf-8",
    )


_seed_catalogue()

os.environ.update(
    OIDC_ISSUER_KC_AUTH="https://kc.test/auth",
    OIDC_ISSUER_KC_TOKEN="https://kc.test/token",
    OIDC_ISSUER_KC_CERTS="https://kc.test/certs",
    MANAGER_ADMIN_ROLE="admin",
    MANAGER_USER_ROLE="user",
    MANAGER_HOST="http://localhost:8120",
    MANAGER_OIDC_CLIENT_SECRET="client-secret",
    MANAGER_SESSION_SECRET=_SESSION_SECRET,
)
# PAPAIA_CONFIG_DIR / PAPAIA_WORKSPACE_DIR are set per test by the fixture, for
# the reason spelled out in test_api_restore_scoped.py.

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core.jobs import JobContext, JobQueue  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import api_maintenance  # noqa: E402

_CSRF = "test-csrf-token-value"
_URL = "/api/v1/maintenance/restore-points/delete"


async def _no_runner(kind: object = None) -> None:
    return None


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setenv("PAPAIA_CONFIG_DIR", _CONFIG_DIR)
    monkeypatch.setenv("PAPAIA_WORKSPACE_DIR", _WORKSPACE_DIR)
    get_settings.cache_clear()
    _seed_catalogue()
    app_main._job_queue = JobQueue(config_dir=_CONFIG_DIR)  # noqa: SLF001
    monkeypatch.setattr(api_maintenance.runner, "find_runner", _no_runner)
    yield TestClient(create_app(), follow_redirects=False)
    get_settings.cache_clear()
    app_main._job_queue = None  # noqa: SLF001


def _admin(client: TestClient) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": "u-1",
            "preferred_username": "tester",
            "roles": ["admin"],
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    payload = base64.b64encode(json.dumps(session).encode())
    client.cookies.clear()
    client.cookies.set(
        "papaia_manager_session", TimestampSigner(_SESSION_SECRET).sign(payload).decode()
    )
    return client


def _delete(client: TestClient, ids: list[str]) -> Any:
    return _admin(client).post(
        _URL, json={"restore_points": ids}, headers={"X-CSRF-Token": _CSRF}
    )


def _run_callback(job_id: str) -> None:
    queue = app_main._job_queue  # noqa: SLF001
    assert queue is not None
    callback = queue._callbacks[job_id]  # noqa: SLF001
    queue.jobs_dir.mkdir(parents=True, exist_ok=True)
    asyncio.run(
        callback(
            JobContext(
                job=queue.get_job(job_id),
                log_path=queue.jobs_dir / f"{job_id}.log",
            )
        )
    )


# ---------------------------------------------------------------------------
# the restore-point list markup
# ---------------------------------------------------------------------------


def test_the_selection_checkbox_binding_is_well_formed(client: TestClient) -> None:
    """`{{ p.id | tojson }}` emits its own double quotes and is marked safe, so
    inside a double-quoted `:checked` / `@change` it closes the attribute early
    and the checkbox never wires up to Alpine -- which silently disables the
    bulk-delete bar. The id must be single-quoted instead."""
    html = _admin(client).get("/partials/backup/restore-points").text
    assert 'sel.includes("' not in html
    assert f":checked=\"sel.includes('{_POINTS[0]}')\"" in html
    assert f"@change.prevent=\"toggle('{_POINTS[0]}')\"" in html


def test_the_backup_page_carries_the_bulk_delete_scaffolding(client: TestClient) -> None:
    html = _admin(client).get("/backup").text
    assert 'id="backup-selection"' in html
    assert 'x-data="backupSelection()"' in html
    assert 'x-show="sel.length"' in html
    assert 'id="delete-backup-modal"' in html


# ---------------------------------------------------------------------------
# the page script (T-UI-03): one module, no inline script, no event attribute
# ---------------------------------------------------------------------------

sys.path.insert(0, str(Path(__file__).resolve().parent))

import csp_scan  # noqa: E402


def _scan(markup: str) -> dict[str, int]:
    return csp_scan.count_markup(markup)


_CLEAN = {
    "inline_scripts": 0,
    "on_attributes": 0,
    "alpine_unsupported": 0,
    "style_blocks": 0,
    "style_attributes": 0,
}


def test_the_backup_page_runs_on_the_csp_build_with_its_module_first(
    client: TestClient,
) -> None:
    html = _admin(client).get("/backup").text
    assert html.count('<meta name="papaia-csp" content="strict">') == 1
    assert "/static/alpine.min.js" not in html
    module = html.index('<script type="module" src="/static/js/pages/backup.js')
    # Deferred and module scripts run in document order: the page module registers its
    # Alpine components before Alpine starts.
    assert html.index("/static/js/core/main.js") < module
    assert module < html.index("/static/htmx.min.js")
    assert module < html.index("/static/alpine-csp.min.js")
    assert _scan(html) == _CLEAN


def test_the_backup_texts_reach_the_module_as_a_data_island(client: TestClient) -> None:
    html = _admin(client).get("/backup").text
    start = html.index('<script type="application/json" id="backup-texts">')
    body = html[html.index(">", start) + 1 : html.index("</script>", start)]
    texts = json.loads(body)
    assert texts["busyTitle"] == "A job is already running"
    assert texts["selectedOther"] == "{count} restore points selected"
    assert texts["backupFailedLog"] == (
        'Backup failed. <a href="/jobs/{job_id}" class="link">View log</a>'
    )
    assert all(isinstance(v, str) and v for v in texts.values())


def test_the_header_cluster_takes_its_state_from_data_attributes(client: TestClient) -> None:
    html = _admin(client).get("/backup").text
    assert 'x-data="backupActions"' in html
    assert 'data-busy="false"' in html
    assert '@papaia-job-state.window="onJobState($event)"' in html
    assert "x-cloak" in html


def test_a_restore_point_row_names_its_actions_and_values(client: TestClient) -> None:
    html = _admin(client).get("/partials/backup/restore-points").text
    point = _POINTS[0]
    assert f'data-backup-action="open-detail" data-restore-point="{point}"' in html
    assert f'data-backup-action="open-restore" data-restore-point="{point}"' in html
    assert 'data-artifacts="3" data-result="ok"' in html
    assert "data-scope='[]'" in html
    assert f'data-backup-action="delete-one" data-restore-point="{point}"' in html
    assert _scan(html) == _CLEAN


def test_the_job_strip_announces_through_data_attributes(client: TestClient) -> None:
    html = _admin(client).get("/partials/backup/job-status").text
    assert 'data-job-active="false"' in html
    assert 'data-job-id=""' in html
    assert "<script" not in html
    assert _scan(html) == _CLEAN


def test_the_restore_status_panel_dismisses_through_the_page_module(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _find(kind: object = None) -> api_maintenance.runner.RunnerStatus:
        return api_maintenance.runner.RunnerStatus(
            name="papaia-restore-" + _POINTS[0],
            target=_POINTS[0],
            status="exited",
            exit_code=0,
            started_at="",
            finished_at="",
        )

    async def _log(name: str, **_: object) -> str:
        return "[ok] restore finished"

    monkeypatch.setattr(api_maintenance.runner, "find_runner", _find)
    monkeypatch.setattr(api_maintenance.runner, "runner_log", _log)
    html = _admin(client).get("/partials/backup/restore-status").text
    assert 'data-backup-action="acknowledge-restore"' in html
    assert _scan(html) == _CLEAN


# ---------------------------------------------------------------------------
# happy path + argv
# ---------------------------------------------------------------------------


def test_deleting_one_point_is_queued_as_a_job(client: TestClient) -> None:
    response = _delete(client, [_POINTS[0]])
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "queued"

    queue = app_main._job_queue  # noqa: SLF001
    assert queue is not None
    job = queue.get_job(body["job_id"])
    assert job is not None
    assert job.action == "backup-delete"
    assert job.target == _POINTS[0]
    assert job.params["restore_points"] == [_POINTS[0]]


def test_the_built_command_is_backup_delete_with_one_flag_per_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    async def _fake_run_core_verb(**kwargs: Any) -> AsyncGenerator[str, None]:
        seen.update(kwargs)

        async def _lines() -> AsyncGenerator[str, None]:
            yield f"[ok] Deleted 2 restore point(s) from {_BACKUP_DIR}"

        return _lines()

    monkeypatch.setattr(api_maintenance, "run_core_verb", _fake_run_core_verb)

    body = _delete(client, [_POINTS[1], _POINTS[0]]).json()
    _run_callback(body["job_id"])

    assert seen["verb"] == "backup-delete"
    flags = seen["extra_flags"]
    assert f"--backup-dir={_BACKUP_DIR}" in flags
    # De-duplicated and order-preserving: the ids reach papaia-ctl as sent.
    assert flags.count("--restore-point=" + _POINTS[1]) == 1
    assert f"--restore-point={_POINTS[0]}" in flags
    assert flags[-1] == "-y"


def test_deleting_several_points_records_them_all_on_the_job(client: TestClient) -> None:
    body = _delete(client, [_POINTS[0], _POINTS[2], _POINTS[0]]).json()
    queue = app_main._job_queue  # noqa: SLF001
    assert queue is not None
    job = queue.get_job(body["job_id"])
    assert job is not None
    assert job.params["restore_points"] == [_POINTS[0], _POINTS[2]]


# ---------------------------------------------------------------------------
# refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", ["../etc", "nope", "2026-07-30", "2026-7-1_1-1-1", "--restart-clean"]
)
def test_a_malformed_id_is_a_400_and_never_reaches_the_queue(
    client: TestClient, bad: str
) -> None:
    response = _delete(client, [bad])
    assert response.status_code == 400
    queue = app_main._job_queue  # noqa: SLF001
    assert queue is not None
    assert queue.active_job() is None


def test_a_well_formed_unknown_id_is_a_404(client: TestClient) -> None:
    response = _delete(client, ["2020-01-01_00-00-00"])
    assert response.status_code == 404


def test_a_mix_of_known_and_unknown_ids_is_a_404(client: TestClient) -> None:
    response = _delete(client, [_POINTS[0], "2020-01-01_00-00-00"])
    assert response.status_code == 404
    assert "2020-01-01_00-00-00" in response.json()["detail"]


def test_an_empty_list_is_rejected_by_the_schema(client: TestClient) -> None:
    response = _admin(client).post(
        _URL, json={"restore_points": []}, headers={"X-CSRF-Token": _CSRF}
    )
    assert response.status_code == 422


def test_too_many_ids_are_rejected_by_the_schema(client: TestClient) -> None:
    many = [f"2026-07-30_10-19-{i:02d}" for i in range(api_maintenance.ctl.MAX_SELECTORS + 1)]
    response = _admin(client).post(
        _URL, json={"restore_points": many}, headers={"X-CSRF-Token": _CSRF}
    )
    assert response.status_code == 422


def test_delete_needs_a_csrf_token(client: TestClient) -> None:
    response = _admin(client).post(_URL, json={"restore_points": [_POINTS[0]]})
    assert response.status_code == 403


def test_delete_needs_an_admin(client: TestClient) -> None:
    client.cookies.clear()
    response = client.post(
        _URL, json={"restore_points": [_POINTS[0]]}, headers={"X-CSRF-Token": _CSRF}
    )
    assert response.status_code in (401, 403)


def test_delete_is_refused_while_a_job_runs(client: TestClient) -> None:
    admin = _admin(client)
    assert _delete(client, [_POINTS[0]]).status_code == 202
    # The first job is still queued; a queued job holds the lock like a running
    # one, exactly as a second backup would be refused.
    second = admin.post(
        _URL, json={"restore_points": [_POINTS[1]]}, headers={"X-CSRF-Token": _CSRF}
    )
    assert second.status_code == 409


def test_delete_is_refused_while_a_restore_runner_is_active(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Runner:
        is_running = True
        target = "2026-01-01_00-00-00"

    async def _restore_running(kind: object = None) -> object:
        return _Runner() if kind == api_maintenance.runner.RESTORE_KIND else None

    monkeypatch.setattr(api_maintenance.runner, "find_runner", _restore_running)
    response = _delete(client, [_POINTS[0]])
    assert response.status_code == 409


# ---------------------------------------------------------------------------
# restore -- scoped restore points
# ---------------------------------------------------------------------------


def test_a_scoped_restore_point_cannot_be_restored_as_a_whole(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalogue = Path(_BACKUP_DIR, "backup.yaml")
    data = yaml.safe_load(catalogue.read_text(encoding="utf-8"))
    data["backups"][0]["scope"] = ["addon:paperless"]
    catalogue.write_text(yaml.safe_dump(data), encoding="utf-8")

    started: list[object] = []

    async def _fake_start_restore(**kwargs: Any) -> None:
        started.append(kwargs)

    monkeypatch.setattr(api_maintenance.runner, "start_restore", _fake_start_restore)

    response = _admin(client).post(
        "/api/v1/maintenance/restore",
        json={"restore_point": _POINTS[0]},
        headers={"X-CSRF-Token": _CSRF},
    )
    assert response.status_code == 409
    assert "addon:paperless" in response.json()["detail"]
    assert "restore/scoped" in response.json()["detail"]
    # Refused before the detached runner container is started.
    assert started == []


def test_the_restore_point_list_marks_a_scoped_point_and_hands_its_scope_to_the_wizard(
    client: TestClient,
) -> None:
    catalogue = Path(_BACKUP_DIR, "backup.yaml")
    data = yaml.safe_load(catalogue.read_text(encoding="utf-8"))
    data["backups"][0]["scope"] = ["addon:paperless"]
    catalogue.write_text(yaml.safe_dump(data), encoding="utf-8")

    response = _admin(client).get("/partials/backup/restore-points")

    assert response.status_code == 200
    html = response.text
    assert "only addon:paperless" in html
    assert html.count("data-scope='[\"addon:paperless\"]'") == 1
    # The other two points are whole-stack backups and keep an empty scope.
    assert html.count("data-scope='[]'") == 2


# ---------------------------------------------------------------------------
# restore -- audit trail
# ---------------------------------------------------------------------------


def _audit_entries() -> list[dict[str, Any]]:
    path = Path(_CONFIG_DIR, "manager", "audit.log")
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_starting_a_restore_is_audited_as_started(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fake_start_restore(**kwargs: Any) -> api_maintenance.runner.RunnerStatus:
        return api_maintenance.runner.RunnerStatus(
            name="papaia-restore-x",
            target=kwargs["restore_point"],
            status="running",
            exit_code=None,
            started_at="",
            finished_at="",
        )

    monkeypatch.setattr(api_maintenance.runner, "start_restore", _fake_start_restore)

    response = _admin(client).post(
        "/api/v1/maintenance/restore",
        json={"restore_point": _POINTS[0]},
        headers={"X-CSRF-Token": _CSRF},
    )
    assert response.status_code == 202, response.text

    (entry,) = [e for e in _audit_entries() if e["action"] == "restore"]
    assert entry["result"] == "started"


def test_clearing_a_restore_runner_is_audited(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _find(kind: object = None) -> api_maintenance.runner.RunnerStatus:
        return api_maintenance.runner.RunnerStatus(
            name="papaia-restore-" + _POINTS[0],
            target=_POINTS[0],
            status="exited",
            exit_code=0,
            started_at="",
            finished_at="",
        )

    cleared: list[str] = []

    async def _clear(name: str, kind: object = None) -> None:
        cleared.append(name)

    monkeypatch.setattr(api_maintenance.runner, "find_runner", _find)
    monkeypatch.setattr(api_maintenance.runner, "clear_runner", _clear)

    response = _admin(client).delete(
        "/api/v1/maintenance/restore", headers={"X-CSRF-Token": _CSRF}
    )
    assert response.status_code == 204
    assert cleared == ["papaia-restore-" + _POINTS[0]]

    (entry,) = [e for e in _audit_entries() if e["action"] == "restore-clear"]
    assert entry["target"] == _POINTS[0]


# ---------------------------------------------------------------------------
# restore -- encrypted restore points
# ---------------------------------------------------------------------------


def _mark_encrypted(*, catalogue: bool = True, manifest: bool = True, **fields: Any) -> None:
    """The first point as papaia-ctl writes it with backup recipients configured."""
    recipients = [{"name": "operations", "key": "age1abc"}]
    if catalogue:
        path = Path(_BACKUP_DIR, "backup.yaml")
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["backups"][0].update({"recipients": recipients, **fields})
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
    if manifest:
        Path(_BACKUP_DIR, _POINTS[0], "manifest.yaml").write_text(
            yaml.safe_dump({
                "id": _POINTS[0],
                "artifacts": [],
                "encryption": {"format": "age-encryption.org/v1", "recipients": recipients},
            }),
            encoding="utf-8",
        )


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[object]]:
    """The restore runners that were started; the manifest of the first point goes afterwards."""
    calls: list[object] = []

    async def _fake_start_restore(**kwargs: Any) -> api_maintenance.runner.RunnerStatus:
        calls.append(kwargs)
        return api_maintenance.runner.RunnerStatus(
            name="papaia-restore-x", target=kwargs["restore_point"], status="running",
            exit_code=None, started_at="", finished_at="",
        )  # fmt: skip

    monkeypatch.setattr(api_maintenance.runner, "start_restore", _fake_start_restore)
    yield calls
    Path(_BACKUP_DIR, _POINTS[0], "manifest.yaml").unlink(missing_ok=True)


def _restore(client: TestClient, point: str = _POINTS[0]) -> Any:
    return _admin(client).post(
        "/api/v1/maintenance/restore",
        json={"restore_point": point, "restart_clean": True},
        headers={"X-CSRF-Token": _CSRF},
    )


@pytest.mark.parametrize(
    "where", [{}, {"manifest": False}, {"catalogue": False}], ids=["both", "catalogue", "manifest"]
)
def test_an_encrypted_point_is_refused_before_a_runner_is_started(
    client: TestClient, started: list[object], where: dict[str, bool]
) -> None:
    _mark_encrypted(**where)
    before = len(_audit_entries())

    response = _restore(client)

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "restore_point_encrypted"
    assert detail["command"].endswith(
        f"/papaia/tools/papaia-ctl restore --config-dir={_CONFIG_DIR} "
        f"--restore-point={_POINTS[0]} --identity=- -y"
    )
    assert detail["command"] in detail["message"]
    assert started == []
    assert len(_audit_entries()) == before, "nothing was started, so nothing is recorded"


def test_an_encrypted_point_of_one_add_on_names_the_scoped_command(
    client: TestClient, started: list[object]
) -> None:
    _mark_encrypted(scope=["addon:paperless"])

    detail = _restore(client).json()["detail"]

    assert detail["code"] == "restore_point_encrypted"
    assert " restore-scoped " in detail["command"]
    assert " --only=addon:paperless " in detail["command"]


def test_a_distributed_installation_has_no_command_for_an_encrypted_point(
    client: TestClient, started: list[object]
) -> None:
    _mark_encrypted()
    deployment = Path(_CONFIG_DIR, "deployment.yaml")
    deployment.write_text(yaml.safe_dump({"topology": {"mode": "distributed"}}), encoding="utf-8")
    try:
        response = _restore(client)
        html = _admin(client).get("/partials/backup/restore-points").text
    finally:
        deployment.unlink()

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "restore_point_encrypted"
    assert response.json()["detail"]["command"] is None
    assert "--identity" not in html and "distributed installation" in html
    assert started == []


def test_an_unencrypted_point_next_to_an_encrypted_one_is_still_restored(
    client: TestClient, started: list[object]
) -> None:
    _mark_encrypted()

    assert _restore(client, _POINTS[1]).status_code == 202
    assert len(started) == 1


def test_the_refusal_is_for_administrators_with_the_csrf_token(
    client: TestClient, started: list[object]
) -> None:
    _mark_encrypted()
    url, body = "/api/v1/maintenance/restore", {"restore_point": _POINTS[0]}

    assert _admin(client).post(url, json=body).status_code == 403
    client.cookies.clear()
    anonymous = client.post(url, json=body, headers={"X-CSRF-Token": _CSRF})
    assert anonymous.status_code == 401 and "papaia-ctl" not in anonymous.text


def test_the_details_of_an_encrypted_point_carry_the_command(
    client: TestClient, started: list[object]
) -> None:
    _mark_encrypted(catalogue=False)
    api = _admin(client)

    encrypted = api.get(f"/api/v1/maintenance/restore-points/{_POINTS[0]}").json()
    plain = api.get(f"/api/v1/maintenance/restore-points/{_POINTS[1]}").json()

    assert encrypted["encrypted"] is True and "--identity=-" in encrypted["host_command"]
    assert plain["encrypted"] is False and plain["host_command"] is None


def test_the_list_marks_an_encrypted_point_and_shows_the_command_instead_of_restore(
    client: TestClient, started: list[object]
) -> None:
    _mark_encrypted()

    html = _admin(client).get("/partials/backup/restore-points").text

    assert f'data-backup-action="open-restore" data-restore-point="{_POINTS[0]}"' not in html
    assert f'data-backup-action="open-restore" data-restore-point="{_POINTS[1]}"' in html
    assert html.count(">encrypted</span>") == 1
    assert "One of these keys opens it: operations." in html
    assert f"--restore-point={_POINTS[0]} --identity=- -y</code>" in html
    # It can still be inspected and deleted.
    assert f'data-backup-action="open-detail" data-restore-point="{_POINTS[0]}"' in html
    assert f'data-backup-action="delete-one" data-restore-point="{_POINTS[0]}"' in html
    assert _scan(html) == _CLEAN
