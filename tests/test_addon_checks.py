"""The add-on page shows the last results of the add-on's checks from the core's
`platform/checks.json` (format `papaia.checks/1`, `papaia-ctl checks run`)."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/realms/papaia/protocol/openid-connect/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-addon-checks-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-addon-checks-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from bs4 import BeautifulSoup  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.core import addon_checks, module_catalog  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import ui  # noqa: E402

NOW = datetime(2026, 12, 13, 12, 10, tzinfo=UTC)


def _row(addon: str, check_id: str, status: str, **extra: Any) -> dict[str, Any]:
    row = {
        "addon": addon, "id": check_id, "status": status, "reason": "",
        "last_run": "2026-12-13T12:00:00Z", "since": None, "severity": "high",
        "every_seconds": 3600,
    }
    row.update(extra)
    return row


def _write(config: Path, rows: list[dict[str, Any]], *, generated: str = "2026-12-13T12:05:00Z",
           fmt: str = "papaia.checks/1") -> None:
    path = config / "platform" / "checks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": fmt, "generated_at": generated, "checks": rows}),
                    encoding="utf-8")


ROWS = [
    _row("core", "disk", "ok"),
    _row("paperless", "inbox-age", "warn", severity="low", every_seconds=86400,
         reason="12 documents wait longer than a day", since="2026-12-12T08:00:00Z"),
    _row("paperless", "mail-fetch-failures", "fail", reason="3 mails could not be archived",
         since="2026-12-13T11:00:00Z"),
    _row("paperless", "gotenberg-smoke", "ok"),
    _row("flow", "queue", "skip", reason="the service 'flow' does not run"),
]


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    return directory


# ── the reader ────────────────────────────────────────────────────────────────


def test_the_rows_of_one_add_on_in_the_order_of_the_file(config_dir: Path) -> None:
    _write(config_dir, ROWS)
    found = addon_checks.addon_checks(config_dir, "paperless", now=NOW)
    assert found is not None
    assert [row.id for row in found.rows] == ["inbox-age", "mail-fetch-failures",
                                              "gotenberg-smoke"]
    assert found.failing == 1 and found.warnings == 1 and found.stale is False
    assert found.rows[0].severity == "low" and found.rows[0].every_seconds == 86400
    assert found.rows[1].since == "2026-12-13T11:00:00Z"
    assert found.generated_at == "2026-12-13T12:05:00Z"


def test_no_results_without_a_file_or_rows_of_the_add_on(config_dir: Path) -> None:
    assert addon_checks.addon_checks(config_dir, "paperless", now=NOW) is None
    _write(config_dir, ROWS)
    assert addon_checks.addon_checks(config_dir, "nextcloud", now=NOW) is None
    assert addon_checks.addon_checks(config_dir, "../core", now=NOW) is None


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps([]),
        json.dumps({"format": "papaia.checks/2", "generated_at": "2026-12-13T12:05:00Z",
                    "checks": []}),
        json.dumps({"format": "papaia.checks/1", "generated_at": "yesterday", "checks": []}),
        json.dumps({"format": "papaia.checks/1", "generated_at": "2026-12-13T12:05:00Z",
                    "checks": {}}),
    ],
)
def test_a_file_that_is_not_the_format_shows_nothing(config_dir: Path, content: str) -> None:
    path = config_dir / "platform" / "checks.json"
    path.parent.mkdir(parents=True)
    path.write_text(content, encoding="utf-8")
    assert addon_checks.read_results(config_dir) is None
    assert addon_checks.addon_checks(config_dir, "paperless", now=NOW) is None


def test_a_file_too_large_is_not_read(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(config_dir, ROWS)
    monkeypatch.setattr(addon_checks, "MAX_BYTES", 100)
    assert addon_checks.read_results(config_dir) is None


def test_rows_that_are_not_of_the_format_are_left_out(config_dir: Path) -> None:
    _write(config_dir, [
        _row("paperless", "Bad Id", "fail"),
        _row("paperless", "unknown-status", "broken"),
        "not a row",
        _row("paperless", "kept", "ok", last_run="today", since=5, severity="urgent",
             every_seconds=True),
    ])
    found = addon_checks.addon_checks(config_dir, "paperless", now=NOW)
    assert found is not None
    assert [row.id for row in found.rows] == ["kept"]
    row = found.rows[0]
    assert (row.last_run, row.since, row.severity, row.every_seconds) == (None, None, "high", None)


def test_a_reason_keeps_line_feeds_and_at_most_1_kib(config_dir: Path) -> None:
    _write(config_dir, [
        _row("paperless", "a", "fail", reason="first\nsecond\x1b[31m‮"),
        _row("paperless", "b", "fail", reason="x" * 3000),
    ])
    found = addon_checks.addon_checks(config_dir, "paperless", now=NOW)
    assert found is not None
    assert found.rows[0].reason == "first\nsecond[31m"
    assert len(found.rows[1].reason.encode()) == addon_checks.REASON_LIMIT


def test_results_older_than_half_an_hour_are_stale(config_dir: Path) -> None:
    _write(config_dir, ROWS)
    late = datetime(2026, 12, 13, 12, 5, tzinfo=UTC) + timedelta(minutes=31)
    found = addon_checks.addon_checks(config_dir, "paperless", now=late)
    assert found is not None and found.stale is True


# ── the page ──────────────────────────────────────────────────────────────────


@pytest.fixture
def client(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    get_settings.cache_clear()
    module_catalog.reset_readers()
    settings = get_settings().model_copy(update={"papaia_config_dir": str(config_dir)})

    async def addon(name: str, settings: Any, catalog: str | None = None) -> dict[str, Any]:
        return {"name": name, "status": "running", "description": "", "actions": []}

    monkeypatch.setattr(ui, "_get_addon", addon)
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()
    module_catalog.reset_readers()


def _as_admin(client: TestClient, language: str) -> TestClient:
    session: dict[str, Any] = {
        "user": {"sub": "u-1", "preferred_username": "ada", "roles": ["admin"],
                 "exp": int(time.time()) + 3600},
        "_csrf_token": "test-csrf-token-value",
    }
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.set("papaia_manager_session", signed)
    client.headers["Accept-Language"] = language
    return client


def _fresh(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows with stamps of a run that has just ended."""
    moment = datetime.now(UTC).replace(microsecond=0)
    stamp = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    return [{**row, "last_run": stamp} for row in rows]


def test_the_add_on_page_shows_its_checks(client: TestClient, config_dir: Path) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(config_dir, _fresh(ROWS), generated=now)
    response = _as_admin(client, "en").get("/partials/addons/paperless")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    card = soup.select_one("#addon-checks")
    assert card is not None
    title = card.select_one("h3").get_text(" ", strip=True)
    assert "1 failing" in title and "1 warning" in title
    assert soup.select_one("#addon-checks-stale") is None
    failing = soup.select_one("#addon-check-mail-fetch-failures")
    assert failing is not None
    assert "Failing" in failing.get_text(" ", strip=True)
    assert "every hour" in failing.get_text(" ", strip=True)
    assert "warning only" in soup.select_one("#addon-check-inbox-age").get_text(" ")
    assert "every day" in soup.select_one("#addon-check-inbox-age").get_text(" ")
    reasons = [pre.get_text() for pre in card.select("pre")]
    assert reasons == ["12 documents wait longer than a day", "3 mails could not be archived"]
    assert soup.select_one("#addon-check-gotenberg-smoke") is not None
    assert "queue" not in card.get_text(" ")


def test_what_a_check_printed_is_escaped(client: TestClient, config_dir: Path) -> None:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write(config_dir, _fresh([_row("paperless", "a", "fail",
                                    reason="<script>alert(1)</script>")]), generated=now)
    response = _as_admin(client, "en").get("/partials/addons/paperless")
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in response.text


def test_old_results_say_so_in_german(client: TestClient, config_dir: Path) -> None:
    _write(config_dir, ROWS, generated="2026-12-13T08:00:00Z")
    response = _as_admin(client, "de").get("/partials/addons/paperless")
    soup = BeautifulSoup(response.text, "html.parser")
    stale = soup.select_one("#addon-checks-stale")
    assert stale is not None
    assert "Der letzte Prüflauf war vor" in stale.get_text(" ")
    assert "papaia-ctl checks timer status" in stale.get_text(" ")
    assert "Schlägt fehl" in soup.select_one("#addon-check-mail-fetch-failures").get_text(" ")


def test_no_card_without_results(client: TestClient, config_dir: Path) -> None:
    response = _as_admin(client, "en").get("/partials/addons/paperless")
    assert response.status_code == 200
    assert "addon-checks" not in response.text
