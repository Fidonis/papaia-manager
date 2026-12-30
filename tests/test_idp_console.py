"""The tab "Administration console" of the Users page: open Keycloak's console for a short window.

Core ADR 0038: the core records the window and writes its end into the proxy host. The tab is
for identity administrators only, opening needs a fresh sign-in and the CSRF token, closing
the CSRF token; every request leaves one audit entry, and the core is asked with typed
arguments only. The core is simulated here (`FakeCore`) with the answers of
`keycloak-console --action=open|close|status`.
"""
from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-idp-console-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-idp-console-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

from app import main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import ctl  # noqa: E402
from app.core import idp_console as console  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers import ui_idp_console  # noqa: E402

_CSRF = "test-csrf-token-value"
_AUTH = "https://auth.example.org/realms/papaia/protocol/openid-connect/auth"


class FakeCore:
    """`python3 -m lib.cli keycloak-console`: the window and the arguments it was given."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.available = True
        self.refusal: str | None = None
        self.max_minutes = 30
        self.window: dict[str, str] | None = None
        self.answer: tuple[int, str, str] | None = None

    async def run(
        self, *, command: str, extra_flags: list[str], **_kw: Any
    ) -> tuple[int, str, str]:
        assert command == "keycloak-console"
        self.calls.append(list(extra_flags))
        flags = dict(flag[2:].split("=", 1) for flag in extra_flags)
        if self.answer is not None and flags["action"] != "status":
            return self.answer
        if flags["action"] == "status":
            document = {
                "available": self.available,
                "refusal": self.refusal,
                "max_minutes": self.max_minutes if self.available else 0,
                "open": self.window is not None,
                "window": self.window,
            }
            return 0, json.dumps(document), ""
        if flags["action"] == "open":
            if not self.available:
                return 2, "", f"Refused: {self.refusal}\n"
            self.window = {
                "until": "2026-12-10T20:30:00Z",
                "opened": "2026-12-10T20:00:00Z",
                "by": flags["requested-by"],
                "reason": flags["reason"],
                "correlation_id": "2a1b0c9d-8e7f-4a6b-9c5d-4e3f2a1b0c9d",
            }
            return 0, "The admin console is open until 2026-12-10T20:30:00Z.\n", ""
        self.window = None
        return 0, "The admin console is closed.\n", ""

    def changes(self) -> list[list[str]]:
        return [c for c in self.calls if c[0] != "--action=status"]


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "manager").mkdir(parents=True)
    return directory


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    module = tmp_path / "workspace" / "papaia" / "tools" / "lib" / "idp_console.py"
    module.parent.mkdir(parents=True)
    module.write_text("# the core's module\n", encoding="utf-8")
    return tmp_path / "workspace"


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> FakeCore:
    fake = FakeCore()
    monkeypatch.setattr(ctl, "_run_py", fake.run)
    return fake


@pytest.fixture
def client(config_dir: Path, workspace: Path, core: FakeCore) -> Iterator[TestClient]:
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={
            "papaia_config_dir": str(config_dir),
            "papaia_workspace_dir": str(workspace),
            "oidc_issuer_kc_auth": _AUTH,
            "auth_provider": "internal_keycloak",
        }
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    yield TestClient(app, follow_redirects=False)
    get_settings.cache_clear()
    app_main._job_queue = None  # noqa: SLF001


def _session(
    client: TestClient,
    *,
    roles: tuple[str, ...] = ("admin", "user", "papaia-admin"),
    fresh: bool = False,
    username: str = "anna",
) -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": "5d1c2b3a-0000-4000-8000-00000000000a",
            "preferred_username": username,
            "roles": list(roles),
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    if fresh:
        session["step_up_at"] = int(time.time())
    payload = base64.b64encode(json.dumps(session).encode())
    signed = TimestampSigner(get_settings().manager_session_secret).sign(payload).decode()
    client.cookies.clear()
    client.cookies.set("papaia_manager_session", signed)
    return client


def _entries(config_dir: Path) -> list[dict[str, Any]]:
    path = config_dir / "manager" / "audit.log"
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [e for e in (json.loads(line) for line in lines if line)
            if e["action"].startswith("idp_console.")]  # fmt: skip


def _open(client: TestClient, **form: str) -> Any:
    data = {"pk_csrf": _CSRF, "minutes": "15", "reason": "adjust the login flow", **form}
    return client.post("/users/console/open", data=data)


# -- who sees the tab ------------------------------------------------------------------------


def test_the_tab_is_for_identity_administrators_only(client: TestClient) -> None:
    response = _session(client, roles=("admin", "user")).get("/users/console")
    assert response.status_code == 403


def test_the_users_tabs_link_the_console(client: TestClient) -> None:
    body = _session(client).get("/users/roles").text
    assert 'href="/users/console"' in body


def test_a_closed_console_offers_the_step_up_first(client: TestClient, core: FakeCore) -> None:
    response = _session(client).get("/users/console")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.text
    assert "The administration console is closed; the edge refuses it." in body
    assert "/auth/step-up?next=/users/console" in body
    assert 'action="/users/console/open"' not in body
    assert core.changes() == []


def test_after_a_fresh_sign_in_the_form_offers_lengths_up_to_the_maximum(
    client: TestClient, core: FakeCore
) -> None:
    core.max_minutes = 45
    body = _session(client, fresh=True).get("/users/console").text
    assert 'action="/users/console/open"' in body
    for minutes in ("5", "10", "15", "30", "45"):
        assert f'<option value="{minutes}"' in body
    assert '<option value="60"' not in body


def test_an_installation_without_windows_says_why_and_offers_no_form(
    client: TestClient, core: FakeCore
) -> None:
    core.available = False
    core.refusal = "windows are off (KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES is 0)"
    body = _session(client, fresh=True).get("/users/console").text
    assert "windows are off" in body
    assert "KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES" in body
    assert 'action="/users/console/open"' not in body


# -- the command for the host ----------------------------------------------------------------

_OFF = "windows are off (KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES is 0)"


def _command(body: str) -> str | None:
    found = re.search(r'<pre id="idp-console-command"[^>]*><code>(.*?)</code></pre>', body, re.S)
    return html.unescape(found[1]) if found else None


def test_with_a_maximum_of_zero_the_tab_shows_how_to_allow_windows(
    client: TestClient, core: FakeCore, config_dir: Path
) -> None:
    core.available, core.refusal = False, _OFF
    body = _session(client).get("/users/console").text
    file = console.settings_file(str(config_dir))
    assert _command(body) == console.setting_command(file, 60)
    assert f'<code id="idp-console-setting" class="break-all">{console.SETTING}</code>' in body
    assert f'<code id="idp-console-file" class="break-all">{html.escape(file.path)}</code>' in body
    assert "from 1 to 120. This command sets 60 minutes." in body
    for part in ("setting", "file", "command"):
        assert f'id="idp-console-copy-{part}"' in body
    assert "js/pages/idp-console.js" in body
    assert 'id="idp-console-risk"' in body and 'id="idp-console-no-switch"' in body
    assert "no restart is needed" in body
    assert "idp-console-forbid-title" not in body


def test_a_value_the_core_does_not_take_gets_the_command_too(
    client: TestClient, core: FakeCore
) -> None:
    core.available = False
    core.refusal = "KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES='500': a whole number of minutes"
    assert "-v v=60 " in (_command(_session(client).get("/users/console").text) or "")


@pytest.mark.parametrize("opened", [False, True])
def test_with_windows_allowed_the_tab_shows_how_to_forbid_them(
    client: TestClient, core: FakeCore, config_dir: Path, opened: bool
) -> None:
    if opened:
        _open(_session(client, fresh=True))
    body = _session(client).get("/users/console").text
    file = console.settings_file(str(config_dir))
    assert _command(body) == console.setting_command(file, 0)
    assert "End an open window with Close now first." in body
    assert 'id="idp-console-risk"' in body and 'id="idp-console-no-switch"' in body
    assert "idp-console-allow-title" not in body


@pytest.mark.parametrize(
    "refusal",
    [
        "the security profile kritis refuses the window",
        "the identity provider is not the bundled Keycloak",
        "another proxy than the bundled one serves the edge; it must not route /admin",
        "not available in a distributed installation yet",
    ],
)
def test_another_refusal_is_named_and_gets_no_command(
    client: TestClient, core: FakeCore, refusal: str
) -> None:
    core.available, core.refusal = False, refusal
    body = _session(client, fresh=True).get("/users/console").text
    assert refusal in body
    assert "The setting for the longest window does not change that." in body
    assert _command(body) is None
    assert console.SETTING not in body
    assert "idp-console-copy" not in body


def test_the_tab_is_german_for_a_german_reader(client: TestClient, core: FakeCore) -> None:
    core.available, core.refusal = False, _OFF
    body = _session(client).get("/users/console", headers={"accept-language": "de"}).text
    assert "Verwaltungskonsole erlauben" in body
    assert "Dieser Befehl setzt 60 Minuten." in body
    assert "Der Manager hat dafür bewusst keinen Schalter." in body


def test_no_route_takes_the_setting(client: TestClient, core: FakeCore, config_dir: Path) -> None:
    """The routes of the tab are the page, open and close, and none writes the file."""
    paths = {
        (method, route.path)
        for route in ui_idp_console.router.routes
        for method in route.methods  # type: ignore[attr-defined]
    }
    assert paths == {
        ("GET", "/users/console"), ("POST", "/users/console/open"),
        ("POST", "/users/console/close"),
    }  # fmt: skip
    env = config_dir / ".env"
    env.write_bytes(b"KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=30\n")
    _open(_session(client, fresh=True))
    _session(client).post("/users/console/close", data={"pk_csrf": _CSRF})
    assert env.read_bytes() == b"KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=30\n"


@pytest.mark.parametrize(
    ("config", "path", "known", "wsl"),
    [
        ("/srv/papaia/config", "/srv/papaia/config/.env", True, False),
        ("/srv/papaia/config/", "/srv/papaia/config/.env", True, False),
        ("C:\\papaia\\my config", "/mnt/c/papaia/my config/.env", True, True),
        ("D:/papaia/config", "/mnt/d/papaia/config/.env", True, True),
        ("/mnt/c/papaia/config", "/mnt/c/papaia/config/.env", True, True),
        ("/run/desktop/mnt/host/c/papaia", "/mnt/c/papaia/.env", True, True),
        ("/host_mnt/c/papaia", "/mnt/c/papaia/.env", True, True),
        ("config", "/path/to/papaia-config/.env", False, False),
        ("", "/path/to/papaia-config/.env", False, False),
        ("/srv/a\nb", "/path/to/papaia-config/.env", False, False),
    ],
)
def test_the_file_is_named_as_the_host_names_it(
    config: str, path: str, known: bool, wsl: bool
) -> None:
    assert console.settings_file(config) == console.SettingsFile(path, known=known, wsl=wsl)


@pytest.mark.parametrize(
    ("config", "shown", "hidden"),
    [
        ("config", "idp-console-placeholder", "idp-console-wsl"),
        ("/mnt/c/papaia/config", "idp-console-wsl", "idp-console-placeholder"),
    ],
)
def test_the_tab_marks_a_placeholder_and_names_wsl(
    client: TestClient, core: FakeCore, monkeypatch: pytest.MonkeyPatch,
    config: str, shown: str, hidden: str,
) -> None:  # fmt: skip
    named = console.settings_file(config)
    monkeypatch.setattr(console, "settings_file", lambda _directory: named)
    body = _session(client).get("/users/console").text
    assert f'id="{shown}"' in body
    assert f'id="{hidden}"' not in body


_SH = shutil.which("sh")


@pytest.mark.skipif(_SH is None, reason="sh is not available")
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"A=1\nKEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=0\nB=$x\\n\n",
         b"A=1\nKEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=60\nB=$x\\n\n"),
        (b"# KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=0\nA=1\n",
         b"# KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=0\nA=1\nKEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=60\n"),
        (b"A=1", b"A=1\nKEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=60\n"),
        (b"", b"KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=60\n"),
        (b" KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES = 5\nXKEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=1\n",
         b"KEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=60\nXKEYCLOAK_CONSOLE_WINDOW_MAX_MINUTES=1\n"),
    ],
)  # fmt: skip
def test_the_command_changes_the_one_setting(tmp_path: Path, before: bytes, after: bytes) -> None:
    folder = tmp_path / "it's a config"
    folder.mkdir()
    env = folder / ".env"
    env.write_bytes(before)
    env.chmod(0o640)
    was = env.stat()
    file = console.SettingsFile(env.as_posix(), known=True, wsl=False)
    done = subprocess.run(
        [str(_SH), "-c", console.setting_command(file, 60)], capture_output=True, check=True
    )
    assert env.read_bytes() == after
    assert done.stdout.decode().split() == [f"{console.SETTING}=60"]
    now = env.stat()
    assert (now.st_ino, now.st_uid, now.st_gid) == (was.st_ino, was.st_uid, was.st_gid)
    assert stat.S_IMODE(now.st_mode) == stat.S_IMODE(was.st_mode)


@pytest.mark.skipif(_SH is None, reason="sh is not available")
def test_the_command_creates_no_file(tmp_path: Path) -> None:
    file = console.SettingsFile((tmp_path / ".env").as_posix(), known=True, wsl=False)
    done = subprocess.run(
        [str(_SH), "-c", console.setting_command(file, 60)], capture_output=True, check=False
    )
    assert done.returncode != 0
    assert not (tmp_path / ".env").exists()


def test_an_older_core_is_named(client: TestClient, workspace: Path, core: FakeCore) -> None:
    (workspace / "papaia" / "tools" / "lib" / "idp_console.py").unlink()
    body = _session(client, fresh=True).get("/users/console").text
    assert f"core {console.MIN_CORE_VERSION} or newer" in body
    assert core.calls == []


def test_the_page_carries_no_inline_script_or_style(client: TestClient) -> None:
    body = _session(client, fresh=True).get("/users/console").text
    main = body.split("<main", 1)[1]
    assert " onclick=" not in main and " onsubmit=" not in main
    assert " style=" not in main


# -- open and close --------------------------------------------------------------------------


def test_opening_passes_typed_arguments_and_records_who_and_why(
    client: TestClient, core: FakeCore, config_dir: Path
) -> None:
    response = _open(_session(client, fresh=True))
    assert response.status_code == 200
    assert core.changes() == [[
        "--action=open", "--minutes=15", "--reason=adjust the login flow",
        "--requested-by=anna",
    ]]  # fmt: skip
    body = response.text
    assert "The administration console is open. It closes by itself" in body
    assert "2026-12-10 20:30 UTC" in body
    assert 'href="https://auth.example.org/admin/"' in body
    assert 'href="https://auth.example.org/admin/papaia/console/"' in body
    assert 'action="/users/console/close"' in body
    [entry] = _entries(config_dir)
    assert entry["action"] == "idp_console.open" and entry["result"] == "ok"
    assert entry["user"] == "anna"
    assert entry["params"] == {"minutes": 15, "reason": "adjust the login flow"}


def test_opening_without_a_fresh_sign_in_is_refused_and_recorded(
    client: TestClient, core: FakeCore, config_dir: Path
) -> None:
    response = _open(_session(client))
    assert response.status_code == 403
    assert "at most five minutes ago" in response.text
    assert core.changes() == []
    assert [(e["action"], e["result"]) for e in _entries(config_dir)] == [
        ("idp_console.open", "refused")
    ]


def test_opening_without_the_csrf_token_is_refused(client: TestClient, core: FakeCore) -> None:
    response = _open(_session(client, fresh=True), pk_csrf="wrong")
    assert response.status_code == 403
    assert core.changes() == []


def test_an_unknown_field_is_refused(client: TestClient, core: FakeCore) -> None:
    response = _open(_session(client, fresh=True), requested_by="someone-else")
    assert response.status_code == 422
    assert core.changes() == []


@pytest.mark.parametrize(
    ("form", "text"),
    [
        ({"reason": "   "}, "Say why the console is opened."),
        ({"reason": "x" * 201}, "at most 200 characters"),
        ({"minutes": "0"}, "A window lasts 1 to 120 minutes."),
        ({"minutes": "many"}, "A window lasts 1 to 120 minutes."),
        ({"minutes": "121"}, "A window lasts 1 to 120 minutes."),
    ],
)
def test_bad_values_never_reach_the_core(
    client: TestClient, core: FakeCore, config_dir: Path, form: dict[str, str], text: str
) -> None:
    response = _open(_session(client, fresh=True), **form)
    assert response.status_code == 422
    assert text in response.text
    assert core.changes() == []
    assert _entries(config_dir)[-1]["result"] == "failed"


def test_a_refusal_of_the_core_is_shown_and_recorded(
    client: TestClient, core: FakeCore, config_dir: Path
) -> None:
    core.answer = (2, "", "Refused: the security profile kritis refuses the window\n")
    response = _open(_session(client, fresh=True))
    assert response.status_code == 409
    assert "The core refused to open the console: the security profile kritis" in response.text
    entry = _entries(config_dir)[-1]
    assert entry["result"] == "refused"
    assert "kritis" in entry["params"]["error"]


def test_a_proxy_the_core_could_not_correct_is_an_error(
    client: TestClient, core: FakeCore
) -> None:
    core.answer = (1, "", "ERROR: the proxy host could not be corrected; no window is open\n")
    response = _open(_session(client, fresh=True))
    assert response.status_code == 502
    assert "could not be opened: the proxy host could not be corrected" in response.text


def test_a_user_name_the_core_does_not_take_is_passed_as_the_subject(
    client: TestClient, core: FakeCore
) -> None:
    _open(_session(client, fresh=True, username="Anna Müller"))
    assert core.changes()[0][-1] == "--requested-by=5d1c2b3a-0000-4000-8000-00000000000a"


def test_closing_needs_no_fresh_sign_in(
    client: TestClient, core: FakeCore, config_dir: Path
) -> None:
    _open(_session(client, fresh=True))
    response = _session(client).post("/users/console/close", data={"pk_csrf": _CSRF})
    assert response.status_code == 200
    assert "The administration console is closed." in response.text
    assert core.changes()[-1] == ["--action=close", "--requested-by=anna"]
    assert [e["action"] for e in _entries(config_dir)] == [
        "idp_console.open", "idp_console.close"
    ]


def test_closing_without_the_csrf_token_is_refused(client: TestClient, core: FakeCore) -> None:
    response = _session(client).post("/users/console/close", data={"pk_csrf": "wrong"})
    assert response.status_code == 403
    assert core.changes() == []


# -- the typed runner ------------------------------------------------------------------------


def test_the_console_command_is_in_no_allowlist() -> None:
    # `--action=open` makes the edge forward /admin: reachable only through run_idp_console.
    for allowed in (
        ctl.ALLOWED_PY_COMMANDS, ctl.ALLOWED_PY_WRITE_COMMANDS, ctl.ALLOWED_CORE_VERBS,
        ctl.ALLOWED_VERBS,
    ):  # fmt: skip
        assert ctl.IDP_CONSOLE_COMMAND not in allowed


async def test_the_runner_refuses_anything_but_its_typed_arguments(core: FakeCore) -> None:
    kwargs = {"workspace_dir": "/w", "config_dir": "/c"}
    with pytest.raises(ValueError, match="not in the allowed set"):
        await ctl.run_idp_console(action="extend", **kwargs)
    with pytest.raises(ValueError, match="takes minutes and a reason"):
        await ctl.run_idp_console(action="close", minutes=5, requested_by="anna", **kwargs)
    with pytest.raises(ValueError, match="cannot be named"):
        await ctl.run_idp_console(action="close", requested_by="anna --minutes=9", **kwargs)
    with pytest.raises(ValueError, match="1 to 120"):
        await ctl.run_idp_console(
            action="open", minutes=True, reason="x", requested_by="anna", **kwargs
        )
    with pytest.raises(ValueError, match="one line"):
        await ctl.run_idp_console(
            action="open", minutes=5, reason="a\x00b", requested_by="anna", **kwargs
        )
    with pytest.raises(ValueError, match="takes no account"):
        await ctl.run_idp_console(action="status", requested_by="anna", **kwargs)
    assert core.calls == []


async def test_the_state_of_another_shape_is_an_error(core: FakeCore) -> None:
    core.answer = None

    async def odd(**_kw: Any) -> tuple[int, str, str]:
        return 0, json.dumps({"available": "yes"}), ""

    ctl_run = ctl._run_py  # noqa: SLF001
    try:
        ctl._run_py = odd  # type: ignore[assignment]  # noqa: SLF001
        with pytest.raises(console.ConsoleError, match="cannot be read"):
            await console.read_state(workspace_dir="/w", config_dir="/c")
    finally:
        ctl._run_py = ctl_run  # type: ignore[assignment]  # noqa: SLF001
