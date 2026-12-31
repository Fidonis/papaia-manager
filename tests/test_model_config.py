"""The page "Models" and its API: who may use it, what goes to the core and how, that a key is
nowhere it should not be, and the job that applies a change or takes it back.

The core is `FakeModelCore`, standing where the core's python entry point would be started. No
model gateway, no Docker and no provider is involved: the gateway verbs, the health check and
the connection test's server are replaced.
"""

from __future__ import annotations

import base64
import html
import ipaddress
import json
import os
import re
import tempfile
import time
from collections.abc import AsyncGenerator, Iterator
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
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-models-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-models-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

import app.main as app_main  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core import ctl, model_config, model_probe, runner  # noqa: E402
from app.core.audit import audit_path  # noqa: E402
from app.core.config import service  # noqa: E402
from app.core.jobs import Job, JobContext, JobQueue  # noqa: E402
from app.main import create_app  # noqa: E402
from app.routers.api_model_config import get_probe_transport  # noqa: E402
from tests.fake_model_core import FakeModelCore  # noqa: E402
from tests.shell_nav import nav_groups  # noqa: E402

_CSRF = "test-csrf-token-value"
_HEADER = {"X-CSRF-Token": _CSRF}
_API = "/api/v1/model-config"
_KEY = "sk-provider-key-never-shown"
_STORED = "sk-stored-key-never-shown"
_EDITOR = "agentgateway-editor"


# ── fixtures ──────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def config_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "config"
    (directory / "ai" / "litellm").mkdir(parents=True)
    (directory / ".env").write_text(
        "COMPOSE_PROFILES=nginx,librechat,agentgateway\n"
        "PAPAIA_MODEL_GATEWAY=agentgateway\n",
        encoding="utf-8",
    )
    (directory / "ai" / "litellm" / ".env").write_text(
        f"INFERENCE_HOST_TEAM_CHAT={_STORED}\n", encoding="utf-8"
    )
    return directory


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> FakeModelCore:
    fake = FakeModelCore()
    fake.install(monkeypatch)
    return fake


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return FakeModelCore.workspace(tmp_path / "workspace")


@pytest.fixture(autouse=True)
def _idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(kind: Any = None) -> None:
        return None

    monkeypatch.setattr(runner, "find_runner", nothing)


@pytest.fixture(autouse=True)
def names(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """The addresses a host name stands for in the connection test; a documentation address
    without an entry, so that no test looks a name up."""
    found: dict[str, list[str]] = {}

    async def resolve(host: str) -> list[model_probe.Address]:
        literal = [host] if host.replace(".", "").isdigit() or ":" in host else ["192.0.2.7"]
        return [ipaddress.ip_address(a) for a in found.get(host, literal)]

    monkeypatch.setattr(model_probe, "_resolve", resolve)
    return found


@pytest.fixture
def queue(config_dir: Path) -> Iterator[JobQueue]:
    # Not started: the tests run a queued job's callback themselves.
    app_main._job_queue = JobQueue(config_dir=str(config_dir))  # noqa: SLF001
    yield app_main._job_queue  # noqa: SLF001
    app_main._job_queue = None  # noqa: SLF001


class _Gateway:
    """The verbs of papaia-ctl and the health of the containers."""

    def __init__(self) -> None:
        self.verbs: list[str] = []
        self.unhealthy: set[str] = set()
        self.fail: set[str] = set()


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch) -> _Gateway:
    state = _Gateway()

    async def run_core_verb(
        *, verb: str, extra_flags: list[str] | None = None, **_: Any
    ) -> AsyncGenerator[str, None]:
        command = " ".join([verb, *(extra_flags or [])])
        state.verbs.append(command)

        async def lines() -> AsyncGenerator[str, None]:
            yield f"ran {command}"
            if command in state.fail:
                state.fail.discard(command)
                raise service.CtlError("exit 1", 1)

        return lines()

    async def wait_healthy(_ctx: Any, profile: str, **_: Any) -> str | None:
        if profile in state.unhealthy:
            state.unhealthy.discard(profile)
            return f"The {profile} containers are unhealthy."
        return None

    monkeypatch.setattr(service, "run_core_verb", run_core_verb)
    monkeypatch.setattr(service, "wait_healthy", wait_healthy)
    return state


@pytest.fixture
def client(
    config_dir: Path, workspace: Path, core: FakeModelCore, queue: JobQueue
) -> Iterator[TestClient]:
    get_settings.cache_clear()
    settings = get_settings().model_copy(
        update={"papaia_config_dir": str(config_dir), "papaia_workspace_dir": str(workspace)}
    )
    application = create_app()
    application.dependency_overrides[get_settings] = lambda: settings
    yield TestClient(application, follow_redirects=False)
    get_settings.cache_clear()


def _as(client: TestClient, *roles: str, name: str = "erika") -> TestClient:
    session: dict[str, Any] = {
        "user": {
            "sub": f"sub-{name}",
            "preferred_username": name,
            "roles": list(roles),
            "exp": int(time.time()) + 3600,
        },
        "_csrf_token": _CSRF,
    }
    cookie = TimestampSigner(get_settings().manager_session_secret).sign(
        base64.b64encode(json.dumps(session).encode())
    )
    client.cookies.set("papaia_manager_session", cookie.decode())
    return client


def _editor(client: TestClient, name: str = "erika") -> TestClient:
    return _as(client, _EDITOR, name=name)


def _post(client: TestClient, path: str, body: Any = None) -> Any:
    return client.post(f"{_API}{path}", json=body, headers=_HEADER)


def _entry(**changes: Any) -> dict[str, Any]:
    entry = {
        "name": "new-chat",
        "url": "https://inference.example.test/v1",
        "model": "org/small",
        "type": "chat",
        "data_class": "internal",
        "context": "32768",
        "features": ["chat", "tools"],
        "price_input": "0,15",
        "price_output": "0.6",
    }
    return {**entry, **changes}


def _body(core: FakeModelCore, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "revision": f"sha256:{core.revision}", "entry": _entry(), "new": True, "key": _KEY,
    }
    body.update(changes)
    return body


async def _run(queue: JobQueue, job_id: str) -> tuple[Job, Exception | None]:
    """Run a queued job as the worker would."""
    job = queue.get_job(job_id)
    assert job is not None
    callback = queue._callbacks.pop(job_id)  # noqa: SLF001
    queue.jobs_dir.mkdir(parents=True, exist_ok=True)
    context = JobContext(job=job, log_path=queue.jobs_dir / f"{job_id}.log")
    try:
        await callback(context)
    except Exception as exc:  # noqa: BLE001 - the test looks at it
        return job, exc
    return job, None


def _audit(config_dir: Path) -> list[dict[str, Any]]:
    path = audit_path(str(config_dir))
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _everything_written(config_dir: Path) -> str:
    """Every file the manager wrote below the configuration directory, but the key file."""
    return "\n".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in (config_dir / "manager").rglob("*")
        if path.is_file()
    )


# ── who may use it ────────────────────────────────────────────────────────────────────────


def test_the_page_and_the_api_need_the_role_and_the_admin_role_is_not_it(
    client: TestClient, core: FakeModelCore
) -> None:
    admin = _as(client, "admin", "papaia-admin")
    for path in ("/models/manage", "/models/manage/edit", "/partials/model-config/job"):
        assert admin.get(path).status_code == 403, path
    for path in ("/check", "/apply", "/test", "/changes/chg-1/approve", "/changes/chg-1/reject"):
        assert _post(admin, path, _body(core)).status_code == 403, path
    assert core.calls == []


def test_an_editor_who_is_no_administrator_signs_in_and_sees_only_the_models_row(
    client: TestClient,
) -> None:
    page = _editor(client).get("/models/manage")
    assert page.status_code == 200, page.text
    assert nav_groups(page.text) == {"": ["Overview"], "Modules and add-ons": ["Models"]}
    assert _editor(client).get("/partials/model-config/job").status_code == 200


def test_an_administrator_without_the_role_has_no_models_row(client: TestClient) -> None:
    rows = nav_groups(_as(client, "admin").get("/services").text)
    assert "Models" not in rows["Modules and add-ons"]
    assert "Manage models" not in _as(client, "admin").get("/models").text
    assert "Manage models" in _as(client, "admin", _EDITOR).get("/models").text


def test_a_write_needs_the_csrf_token(client: TestClient, core: FakeModelCore) -> None:
    response = _editor(client).post(f"{_API}/apply", json=_body(core))
    assert response.status_code == 403
    assert core.calls == []


# ── a core without the commands ───────────────────────────────────────────────────────────


def test_a_core_without_the_commands_offers_no_editing(
    client: TestClient, core: FakeModelCore, workspace: Path
) -> None:
    (workspace / "papaia" / "tools" / "lib" / "cli.py").write_text("'setup'\n", encoding="utf-8")
    page = _editor(client).get("/models/manage")
    assert page.status_code == 200
    assert "manage models in the browser" in page.text
    assert "Add model" not in page.text
    assert nav_groups(page.text) == {"": ["Overview"]}
    refused = _post(client, "/check", _body(core))
    assert refused.status_code == 409 and core.calls == []


def test_a_core_that_answers_invalid_choice_offers_no_editing(
    client: TestClient, core: FakeModelCore
) -> None:
    core.unsupported = True
    page = _editor(client).get("/models/manage")
    assert "manage models in the browser" in page.text and "Add model" not in page.text
    assert _post(client, "/check", _body(core)).status_code == 409


# ── the list and the form ─────────────────────────────────────────────────────────────────


def test_the_list_shows_every_model_and_edits_only_the_operators(
    client: TestClient, core: FakeModelCore
) -> None:
    page = _editor(client).get("/models/manage").text
    for name in ("team-chat", "own-free", "from-addon", "qwen-local"):
        assert name in page
    for origin in (">Own<", ">Add-on<", ">papAIa<"):
        assert origin in page
    assert 'data-name="team-chat"' in page and 'data-name="own-free"' in page
    assert 'data-name="from-addon"' not in page and 'data-name="qwen-local"' not in page
    assert "$0.15 / $0.60" in page and "$0 / $0" in page
    assert page.count("no price") == 2  # the add-on's and papAIa's model; neither is free
    assert "Confidential" in page
    assert _STORED not in page


def test_the_form_of_a_model_says_that_a_key_is_stored_and_never_shows_it(
    client: TestClient,
) -> None:
    page = _editor(client).get("/models/manage/edit?name=team-chat")
    assert page.status_code == 200, page.text
    assert "A key is stored." in page.text and _STORED not in page.text
    assert 'value="0.15"' in page.text and 'value="org/large"' in page.text
    assert 'readonly' in page.text
    assert 'Price per 1M tokens (in / out) <span class="font-mono">USD</span>' in page.text
    assert "Information for use within the organisation" in page.text  # what a class means


@pytest.mark.parametrize("name", ["from-addon", "no-such"])
def test_only_the_operators_own_models_have_a_form(client: TestClient, name: str) -> None:
    assert _editor(client).get(f"/models/manage/edit?name={name}").status_code == 404


def test_the_form_of_a_new_model_has_no_readonly_name(client: TestClient) -> None:
    page = _editor(client).get("/models/manage/edit").text
    assert 'data-new="true"' in page and "readonly" not in page
    assert "model-remove-key" not in page


# ── check and apply ───────────────────────────────────────────────────────────────────────


def test_the_key_goes_to_the_core_in_the_environment_only(
    client: TestClient, core: FakeModelCore, config_dir: Path
) -> None:
    answer = _post(_editor(client), "/check", _body(core))
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "checked" and answer.json()["new_key"] is True
    command, _flags, request, key = core.calls[-1]
    assert command == "model-config-check" and key == _KEY
    assert _KEY not in json.dumps(request) and _KEY not in json.dumps(core.argv)
    assert request is not None and request["provider_key_for"] == "new-chat"
    assert request["set"] == [{
        "name": "new-chat", "url": "https://inference.example.test/v1", "model": "org/small",
        "type": "chat", "class": "internal", "context": 32768, "features": ["chat", "tools"],
        "price": {"input": "0.15", "output": "0.6"},
    }]
    assert all(not path.exists() for path in core.request_files)
    assert _KEY not in answer.text


async def test_a_new_model_is_applied_by_a_job_that_starts_the_gateway_and_the_chat(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway,
    config_dir: Path,
) -> None:
    answer = _post(_editor(client), "/apply", _body(core))
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "queued"
    assert "new-chat" not in [m["name"] for m in core.models]  # nothing yet

    job, problem = await _run(queue, answer.json()["job_id"])

    assert problem is None
    assert core.keys == {"new-chat": _KEY}
    assert [c for c in core.commands() if c == "model-config-apply"] == ["model-config-apply"]
    apply = next(c for c in core.calls if c[0] == "model-config-apply")
    assert apply[1]["requested-by"] == "erika"
    assert stack.verbs == [
        "stop --clean-up --profiles=agentgateway", "start --profiles=agentgateway",
        "stop --clean-up --profiles=librechat", "start --profiles=librechat",
    ]
    [entry] = _audit(config_dir)
    assert (entry["user"], entry["action"], entry["result"]) == (
        "erika", "config.models.apply", "ok"
    )
    assert entry["params"]["models"] == [{"name": "new-chat", "action": "add"}]
    log = queue.read_log(job.id)
    assert "add: new-chat" in log
    for text in (answer.text, log, _everything_written(config_dir), json.dumps(job.params)):
        assert _KEY not in text and _STORED not in text


async def test_a_price_alone_starts_the_gateway_but_not_the_chat(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway
) -> None:
    entry = _entry(
        name="team-chat", model="org/large", data_class="confidential", context="",
        features=[], price_input="1", price_output="2",
    )
    answer = _post(_editor(client), "/check", _body(core, entry=entry, new=False, key=""))
    assert answer.json()["restart_chat"] is False, answer.text
    job = _post(client, "/apply", _body(core, entry=entry, new=False, key=""))
    _job, problem = await _run(queue, job.json()["job_id"])
    assert problem is None
    assert stack.verbs == [
        "stop --clean-up --profiles=agentgateway", "start --profiles=agentgateway"
    ]
    team = next(m for m in core.models if m["name"] == "team-chat")
    assert team["price"] == {"input": "1", "output": "2"}
    assert team["key"] == {"variable": "INFERENCE_HOST_TEAM_CHAT", "set": True}  # kept


async def test_a_price_can_be_removed_and_a_free_model_is_not_a_model_without_price(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway
) -> None:
    entry = _entry(
        name="team-chat", model="org/large", data_class="confidential", context="",
        features=[], price_input="", price_output="",
    )
    job = _post(_editor(client), "/apply", _body(core, entry=entry, new=False, key=""))
    await _run(queue, job.json()["job_id"])
    assert next(m for m in core.models if m["name"] == "team-chat")["price"] is None
    zero = {**entry, "price_input": "0", "price_output": "0"}
    job = _post(client, "/apply", _body(core, entry=zero, new=False, key=""))
    await _run(queue, job.json()["job_id"])
    assert next(m for m in core.models if m["name"] == "team-chat")["price"] == {
        "input": "0", "output": "0",
    }


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"price_input": "-1"}, "price.input"),
        ({"price_output": "abc"}, "price.output"),
        ({"context": "many"}, "context"),
        ({"name": "from-addon"}, "name"),
        ({"name": "team-chat"}, "name"),  # a new model must not take over an existing one
    ],
)
def test_a_wrong_entry_is_refused_at_its_field_before_anything_is_written(
    client: TestClient, core: FakeModelCore, queue: JobQueue, changes: dict[str, str],
    field: str,
) -> None:
    answer = _post(_editor(client), "/apply", _body(core, entry=_entry(**changes)))
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"]["errors"][0]["field"] == field
    assert "model-config-apply" not in core.commands() and queue.list_jobs() == []


def test_an_unknown_field_is_refused_and_named_without_repeating_a_value(
    client: TestClient, core: FakeModelCore
) -> None:
    body = _body(core, entry=_entry(api_base="x"))
    answer = _post(_editor(client), "/check", body)
    assert answer.status_code == 422
    assert answer.json()["detail"]["errors"][0]["field"] == "api_base"
    assert _KEY not in answer.text and core.calls == []


def test_a_key_that_does_not_belong_to_the_new_address_is_asked_again(
    client: TestClient, core: FakeModelCore
) -> None:
    entry = _entry(name="team-chat", url="https://other.example.test/v1")
    body = _body(core, entry=entry, new=False, key="", trust=["https://other.example.test"])
    answer = _post(_editor(client), "/check", body)
    assert answer.status_code == 422
    assert answer.json()["detail"]["errors"][0]["code"] == "key_required"


def test_a_server_outside_the_installation_has_to_be_confirmed(
    client: TestClient, core: FakeModelCore
) -> None:
    entry = _entry(url="https://new.example.test/v1")
    refused = _post(_editor(client), "/check", _body(core, entry=entry))
    [error] = refused.json()["detail"]["errors"]
    assert error["code"] == "untrusted_endpoint"
    assert error["origin"] == "https://new.example.test"
    assert "not yet confirmed" in error["text"]
    confirmed = _post(
        client, "/check", _body(core, entry=entry, trust=["https://new.example.test"])
    )
    assert confirmed.json()["trust_added"] == ["https://new.example.test"]


def test_a_new_embedding_model_is_announced_as_a_reindex(
    client: TestClient, core: FakeModelCore
) -> None:
    body = _body(core, entry=None, key="", defaults={"embedding": "from-addon"})
    answer = _post(_editor(client), "/check", body).json()
    assert answer["reindex"] is True and answer["defaults_changed"] == ["embedding"]
    assert answer["restart_chat"] is False


def test_nothing_to_change_queues_no_job(
    client: TestClient, core: FakeModelCore, queue: JobQueue
) -> None:
    body = _body(core, entry=None, key="", defaults={"chat": "team-chat"})
    answer = _post(_editor(client), "/apply", body)
    assert answer.json() == {"status": "unchanged"} and queue.list_jobs() == []


def test_a_page_that_is_out_of_date_is_refused(
    client: TestClient, core: FakeModelCore
) -> None:
    answer = _post(_editor(client), "/check", _body(core, revision="sha256:0"))
    assert answer.json()["detail"]["errors"][0]["code"] == "revision_conflict"


@pytest.mark.parametrize("state", ["unhealthy", "not starting"])
async def test_a_gateway_that_does_not_come_up_gets_the_previous_models_back(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway,
    config_dir: Path, state: str,
) -> None:
    before = [m["name"] for m in core.models]
    if state == "unhealthy":
        stack.unhealthy.add("agentgateway")
    else:
        stack.fail.add("start --profiles=agentgateway")
    answer = _post(_editor(client), "/apply", _body(core))
    job, problem = await _run(queue, answer.json()["job_id"])

    assert isinstance(problem, service.RolledBackError), problem
    assert "previous models were put back" in str(problem)
    assert [m["name"] for m in core.models] == before
    revert = next(c for c in core.calls if c[0] == "model-config-revert")
    assert revert[1] == {"id": "chg-1", "requested-by": "erika"}
    assert stack.verbs[-1] == "start --profiles=agentgateway"
    assert "stop --clean-up --profiles=librechat" not in stack.verbs
    [entry] = _audit(config_dir)
    assert entry["result"] == "error" and entry["params"]["reverted"] is True
    assert "put the change back" not in queue.read_log(job.id)


async def test_a_revision_that_moved_while_the_job_waited_fails_the_job_and_writes_nothing(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway,
    config_dir: Path,
) -> None:
    answer = _post(_editor(client), "/apply", _body(core))
    core.revision += 1
    _job, problem = await _run(queue, answer.json()["job_id"])
    assert isinstance(problem, service.SetupRefusedError)
    assert stack.verbs == [] and core.changes_made == 0
    assert _audit(config_dir)[0]["result"] == "refused"


# ── four eyes ─────────────────────────────────────────────────────────────────────────────


async def test_with_four_eyes_a_second_person_approves(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway,
    config_dir: Path,
) -> None:
    core.four_eyes = True
    answer = _post(_editor(client), "/apply", _body(core))
    _job, problem = await _run(queue, answer.json()["job_id"])
    assert problem is None and stack.verbs == [] and core.pending is not None
    assert "new-chat" not in [m["name"] for m in core.models]

    own = client.get("/models/manage").text
    assert "waits for a second person" in own and "model-approve" not in own
    assert "Withdraw" in own
    refused = _post(client, "/changes/chg-1/approve")
    assert refused.status_code == 422
    assert refused.json()["detail"]["errors"][0]["code"] == "same_person"

    other = _editor(client, "frieda")
    assert "model-approve" in other.get("/models/manage").text
    approved = _post(other, "/changes/chg-1/approve")
    assert approved.status_code == 200, approved.text
    _job, problem = await _run(queue, approved.json()["job_id"])
    assert problem is None and "new-chat" in [m["name"] for m in core.models]
    assert stack.verbs[:2] == [
        "stop --clean-up --profiles=agentgateway", "start --profiles=agentgateway"
    ]
    assert [(e["user"], e["action"]) for e in _audit(config_dir)] == [
        ("erika", "config.models.apply"), ("frieda", "config.models.approve")
    ]


async def test_a_waiting_change_of_a_default_names_the_model(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway
) -> None:
    core.four_eyes = True
    body = _body(core, entry=None, key="", defaults={"embedding": "from-addon"})
    answer = _post(_editor(client), "/apply", body)
    await _run(queue, answer.json()["job_id"])
    page = client.get("/models/manage").text
    assert "Default model changed: Embeddings" in page
    assert '<span class="font-mono">from-addon</span>' in page


def _waiting(page: str) -> str:
    """The text of the waiting change on the list page, its tags removed."""
    section = page.split('id="model-pending"', 1)[1].split("</section>", 1)[0]
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", section)).split())


async def test_the_approver_sees_the_values_of_a_waiting_change(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway
) -> None:
    core.four_eyes = True
    answer = _post(_editor(client), "/apply", _body(core))
    await _run(queue, answer.json()["job_id"])

    page = _editor(client, "frieda").get("/models/manage").text
    waiting = _waiting(page)
    assert "Add: new-chat" in waiting
    assert "Address: https://inference.example.test/v1" in waiting
    assert "Model of the provider: org/small" in waiting and "Type: Chat" in waiting
    assert "Data class: Internal" in waiting and "Context window: 32768" in waiting
    assert "Features: chat, tools" in waiting
    assert "Price per 1M tokens (in / out) USD : $0.15 / $0.60" in waiting
    assert _KEY not in page and _STORED not in page and "INFERENCE_HOST" not in page


@pytest.mark.parametrize(
    ("price", "words"),
    [
        (None, "no price"),
        ({}, "no price"),
        ({"input": "0", "output": "0"}, "$0 / $0"),
        ({"output": "2"}, "– / $2"),
    ],
)
def test_what_a_proposed_entry_does_not_name_is_shown_as_not_there(
    client: TestClient, core: FakeModelCore, price: dict[str, str] | None, words: str
) -> None:
    entry = {"name": "team-chat", "url": "https://inference.example.test/v2"}
    if price is not None:
        entry["price"] = price  # type: ignore[assignment]
    core.four_eyes = True
    core.pending = {
        "id": "chg-1", "requested_by": "frieda", "requested_at": "2026-12-31T12:00:00Z",
        "changes": [{"name": "team-chat", "action": "change"}], "defaults": {}, "trust": [],
        "new_key": False, "request": {"set": [entry]},
    }
    waiting = _waiting(_editor(client).get("/models/manage").text)
    assert "Address: https://inference.example.test/v2" in waiting
    assert "Model of the provider: team-chat" in waiting and "Type: Chat" in waiting
    assert "Data class: Not named: the installation's default (usually internal)" in waiting
    assert "Context window: –" in waiting and "Features: –" in waiting
    assert f"Price per 1M tokens (in / out) USD : {words}" in waiting


def test_proposed_values_are_shown_as_text(client: TestClient, core: FakeModelCore) -> None:
    hostile = '<img src=x onerror="alert(1)">'
    core.pending = {
        "id": "chg-1", "requested_by": hostile, "requested_at": hostile,
        "changes": [{"name": hostile, "action": "add"}], "defaults": {}, "trust": [hostile],
        "new_key": False,
        "request": {"set": [{
            "name": hostile, "url": hostile, "model": hostile, "class": hostile,
            "context": hostile, "features": [hostile], "key": "SOME_VARIABLE",
            "price": {"input": hostile},
        }]},
    }
    page = _editor(client).get("/models/manage").text
    assert hostile not in page and "<img src=x" not in page
    assert "SOME_VARIABLE" not in page


@pytest.mark.parametrize("remove", [True, False])
async def test_the_approver_sees_whether_a_stored_key_is_removed(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway, remove: bool
) -> None:
    core.four_eyes = True
    entry = _entry(name="team-chat", model="org/other", remove_key=remove)
    answer = _post(_editor(client), "/apply", _body(core, entry=entry, new=False, key=""))
    await _run(queue, answer.json()["job_id"])
    waiting = _waiting(_editor(client, "frieda").get("/models/manage").text)
    assert "Model of the provider: org/other" in waiting
    assert ("The stored provider key is removed" in waiting) is remove


async def test_a_core_without_proposed_entries_shows_names_and_actions(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway
) -> None:
    core.four_eyes, core.lists_proposed = True, False
    answer = _post(_editor(client), "/apply", _body(core))
    await _run(queue, answer.json()["job_id"])
    waiting = _waiting(_editor(client, "frieda").get("/models/manage").text)
    assert "Add: new-chat" in waiting and "A new provider key" in waiting
    assert "Address:" not in waiting and "no price" not in waiting


async def test_a_waiting_change_can_be_rejected(
    client: TestClient, core: FakeModelCore, queue: JobQueue, stack: _Gateway,
    config_dir: Path,
) -> None:
    core.four_eyes = True
    answer = _post(_editor(client), "/apply", _body(core))
    await _run(queue, answer.json()["job_id"])
    rejected = _post(client, "/changes/chg-1/reject")
    assert rejected.status_code == 200 and core.pending is None
    assert _audit(config_dir)[-1]["action"] == "config.models.reject"
    assert _post(client, "/changes/chg-1/reject").status_code == 409


# ── the connection test ───────────────────────────────────────────────────────────────────


class _Provider:
    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.status = 200

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text=request.headers.get("authorization", ""))
        return httpx.Response(200, json={"choices": []})


@pytest.fixture
def provider(client: TestClient) -> _Provider:
    fake = _Provider()
    client.app.dependency_overrides[get_probe_transport] = lambda: httpx.MockTransport(  # type: ignore[attr-defined]
        fake.handle
    )
    return fake


def test_the_connection_test_sends_invented_text_with_the_typed_key(
    client: TestClient, core: FakeModelCore, provider: _Provider, config_dir: Path
) -> None:
    answer = _post(_editor(client), "/test", _body(core))
    assert answer.json() == {"ok": True, "message": "The connection works."}, answer.text
    [sent] = provider.seen
    assert sent.url.path == "/v1/chat/completions"
    assert sent.headers["host"] == "inference.example.test"
    assert sent.headers["authorization"] == f"Bearer {_KEY}"
    assert json.loads(sent.content)["model"] == "org/small"
    assert "model-config-apply" not in core.commands()
    [entry] = _audit(config_dir)
    assert entry["action"] == "config.models.test" and _KEY not in json.dumps(entry)


def test_the_stored_key_is_used_for_the_unchanged_address_only(
    client: TestClient, core: FakeModelCore, provider: _Provider
) -> None:
    entry = _entry(name="team-chat", model="org/large")
    same = _body(core, entry=entry, new=False, key="")
    assert _post(_editor(client), "/test", same).json()["ok"] is True
    assert provider.seen[-1].headers["authorization"] == f"Bearer {_STORED}"

    moved = _body(core, entry={**entry, "url": "https://inference.example.test/v2"},
                  new=False, key="")
    answer = _post(client, "/test", moved)
    assert answer.status_code == 422
    assert answer.json()["detail"]["errors"][0]["code"] == "key_required"
    assert len(provider.seen) == 1


def test_nothing_is_sent_to_an_address_the_core_has_not_accepted(
    client: TestClient, core: FakeModelCore, provider: _Provider
) -> None:
    body = _body(core, entry=_entry(url="https://new.example.test/v1"))
    assert _post(_editor(client), "/test", body).status_code == 422
    assert provider.seen == []


@pytest.mark.parametrize(
    ("status", "words"),
    [
        (401, "refused the key"),
        (404, "Nothing was found"),
        (400, "refused the request"),
        (429, "limits requests"),
        (302, "redirects"),
        (500, "HTTP 500"),
    ],
)
def test_a_failed_test_says_why_and_shows_nothing_of_the_answer(
    client: TestClient, core: FakeModelCore, provider: _Provider, status: int, words: str
) -> None:
    provider.status = status
    answer = _post(_editor(client), "/test", _body(core))
    assert answer.json()["ok"] is False and words in answer.json()["message"], answer.text
    assert _KEY not in answer.text


@pytest.mark.parametrize(
    ("type_", "path"),
    [
        ("chat", "/v1/chat/completions"),
        ("embedding", "/v1/embeddings"),
        ("rerank", "/v1/rerank"),
        ("speech", "/v1/audio/speech"),
        ("transcription", "/v1/audio/transcriptions"),
    ],
)
async def test_every_type_of_model_is_tried_on_its_own_route(type_: str, path: str) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    outcome = await model_probe.probe(
        url="http://localai:8080/v1/", type_=type_, model="m", key="", cafile=None,
        transport=httpx.MockTransport(handle),
    )
    assert outcome.ok, outcome.message
    assert seen[0].url.path == path and "authorization" not in seen[0].headers


async def test_a_web_page_and_a_dead_server_are_not_a_working_connection() -> None:
    def page(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})

    def dead(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    for handler, words in ((page, "not like a model API"), (dead, "could not be reached")):
        outcome = await model_probe.probe(
            url="https://x.example.test/v1", type_="chat", model="m", key="k", cafile=None,
            transport=httpx.MockTransport(handler),
        )
        assert not outcome.ok and words in outcome.message


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "::1", "0.0.0.0", "169.254.169.254", "::ffff:127.0.0.1", "fd00:ec2::254"],
)
def test_a_name_that_leads_to_this_host_is_not_called(
    client: TestClient, core: FakeModelCore, provider: _Provider,
    names: dict[str, list[str]], address: str,
) -> None:
    names["inference.example.test"] = ["192.0.2.7", address]
    answer = _post(_editor(client), "/test", _body(core))
    assert answer.json()["ok"] is False, answer.text
    assert "points into the installation" in answer.json()["message"]
    assert provider.seen == []


def test_the_request_goes_to_the_address_that_was_looked_up(
    client: TestClient, core: FakeModelCore, provider: _Provider, names: dict[str, list[str]]
) -> None:
    names["inference.example.test"] = ["192.168.7.9", "fd12::9"]
    assert _post(_editor(client), "/test", _body(core)).json()["ok"] is True
    [sent] = provider.seen
    assert str(sent.url) == "https://192.168.7.9/v1/chat/completions"
    assert sent.headers["host"] == "inference.example.test"
    assert sent.extensions["sni_hostname"] == "inference.example.test"


def test_a_name_that_cannot_be_looked_up_is_not_handed_on(
    client: TestClient, core: FakeModelCore, provider: _Provider, names: dict[str, list[str]]
) -> None:
    names["inference.example.test"] = []
    answer = _post(_editor(client), "/test", _body(core))
    assert answer.json() == {"ok": False, "message": "The server could not be reached."}
    assert provider.seen == []


async def test_an_address_of_this_host_is_not_called_however_it_is_written() -> None:
    seen: list[httpx.Request] = []
    outcome = await model_probe.probe(
        url="http://[::1]:8080/v1", type_="chat", model="m", key="k", cafile=None,
        transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={})),
    )
    assert not outcome.ok and seen == []


@pytest.mark.parametrize("end", ["?", "#"])
def test_an_address_that_would_swallow_the_route_is_refused(
    client: TestClient, core: FakeModelCore, provider: _Provider, end: str
) -> None:
    entry = _entry(url=f"https://inference.example.test/v1/models/delete{end}")
    for path in ("/check", "/test"):
        answer = _post(_editor(client), path, _body(core, entry=entry))
        assert answer.status_code == 422, answer.text
        [error] = answer.json()["detail"]["errors"]
        assert error["field"] == "url"
    assert provider.seen == [] and "model-config-check" not in core.commands()


@pytest.mark.parametrize("key", ["sk-a\x00b", "sk-\nb", "sk-\ud800", "k" * 4097])
def test_a_key_that_cannot_be_handed_on_is_refused(
    client: TestClient, core: FakeModelCore, key: str
) -> None:
    answer = _editor(client).post(
        f"{_API}/check",
        content=json.dumps(_body(core, key=key)),
        headers={**_HEADER, "content-type": "application/json"},
    )
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"]["errors"][0]["code"] == "invalid_key"
    assert "model-config-check" not in core.commands()


# ── the module itself ─────────────────────────────────────────────────────────────────────


def test_the_price_as_typed_takes_a_decimal_comma_and_nothing_else_is_rewritten() -> None:
    built = model_config.entry(
        name=" m ", url=" http://localai:8080/v1 ", price_input="0,15", price_output=" 1.5 ",
    )
    assert built == {
        "name": "m", "url": "http://localai:8080/v1", "price": {"input": "0.15", "output": "1.5"},
    }
    assert model_config.entry(name="m", url="u", price_input="1,000,5")["price"] == {
        "input": "1,000,5"
    }
    assert "price" not in model_config.entry(name="m", url="u")
    assert model_config.entry(name="m", url="u", remove_key=True)["key"] is None


async def test_the_commands_that_write_are_not_cut_off_like_a_read(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, workspace: Path
) -> None:
    limits: dict[str, float] = {}

    async def run_model_config(action: str, *, limit: float, **_: Any) -> tuple[int, str, str]:
        limits[action] = limit
        return 0, json.dumps({"models": [], "revision": "r"}), ""

    monkeypatch.setattr(ctl, "run_model_config", run_model_config)
    paths = model_config.Paths(str(workspace), str(config_dir))
    await model_config.show(paths)
    await model_config.check(paths, {}, None)
    await model_config.apply(paths, {}, "erika", None)
    await model_config.approve(paths, "chg-1", "erika")
    await model_config.reject(paths, "chg-1", "erika")
    await model_config.revert(paths, "chg-1", "erika")
    short, long = model_config.TIMEOUT_SECONDS, ctl.SETUP_TIMEOUT_SECONDS
    assert limits == {
        "show": short, "check": short, "apply": long, "approve": long, "reject": long,
        "revert": long,
    }


async def test_a_key_is_masked_before_a_message_is_cut(
    monkeypatch: pytest.MonkeyPatch, config_dir: Path, workspace: Path
) -> None:
    async def run_py(**_: Any) -> tuple[int, str, str]:
        return 1, "", "x" * 280 + _KEY

    monkeypatch.setattr(ctl, "_run_py", run_py)
    paths = model_config.Paths(str(workspace), str(config_dir))
    with pytest.raises(model_config.ModelConfigError) as raised:
        await model_config.check(paths, {}, _KEY)
    assert "sk-" not in str(raised.value) and "***" in str(raised.value)


def test_an_address_inside_the_installation_is_told_in_the_readers_words() -> None:
    [error] = model_config.worded([{"code": "inside_installation", "message": "core"}])
    assert error["text"].startswith("This address points into the installation")


def test_a_person_is_named_as_the_core_takes_one() -> None:
    assert model_config.person("erika", "sub-1") == "erika"
    assert model_config.person("Erika Mustermann", "sub-1") == "sub-1"
    with pytest.raises(model_config.ModelConfigError):
        model_config.person("a b", "c d")
