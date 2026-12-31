"""The jobs behind the Modules and Overlay tabs.

`setup` and `papaia-ctl` are replaced by recorders, so what is checked is the order of the steps,
what is passed to each, what a failure leaves behind, and that no overlay content reaches the job
log or the audit log. The real `setup` is run by `test_config_contract.py`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from app.core import gateway_switch, runner, services
from app.core import knowledge_map as km
from app.core.audit import audit_path
from app.core.config import history, modules, overlay
from app.core.config import service as svc
from app.core.ctl import CtlError, GatewaySetup, ModuleSetup, SmtpSetup
from app.core.jobs import Job, JobContext
from app.core.mail import service as mail_service
from app.core.mail.settings import MailInput, MailSettings
from app.core.services import ServiceGroup, ServiceHealth, StackSnapshot

SECRET = "sk-very-secret-api-key"
OLD = f"endpoints:\n  custom:\n    - apiKey: {SECRET}\n".encode()
NEW = b"memory:\n  personalize: true\n"


class _Run:
    """The two ways out of this module, recorded in order."""

    def __init__(self) -> None:
        self.steps: list[tuple[str, Any]] = []
        self.setup_result: tuple[int, str, str] = (0, "Setup complete.", "")
        self.purge_result: tuple[int, str, str] = (0, "removed volume papaia_x", "")
        # `operator_files` of each purge, in order (the steps keep their old shape).
        self.purge_operator_files: list[bool] = []
        # verb name -> how many of its first calls fail
        self.fail: dict[str, int] = {}
        self.lines: dict[str, list[str]] = {}

    async def setup(self, spec: ModuleSetup | SmtpSetup, **kwargs: Any) -> tuple[int, str, str]:
        self.steps.append(("setup", spec))
        return self.setup_result

    async def purge(self, name: str, **kwargs: Any) -> tuple[int, str, str]:
        self.steps.append(("purge", (name, kwargs["data"], kwargs["config"])))
        self.purge_operator_files.append(kwargs.get("operator_files", False))
        return self.purge_result

    async def verb(self, **kwargs: Any) -> AsyncGenerator[str, None]:
        verb = kwargs["verb"]
        self.steps.append((verb, list(kwargs["extra_flags"])))
        failing = self.fail.get(verb, 0) > 0
        if failing:
            self.fail[verb] -= 1

        async def lines() -> AsyncGenerator[str, None]:
            yield f"running {verb}"
            for line in self.lines.get(verb, []):
                yield line
            if failing:
                raise CtlError(f"{verb} failed", exit_code=3)

        return lines()

    def names(self) -> list[str]:
        return [name for name, _ in self.steps]


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> _Run:
    recorder = _Run()
    monkeypatch.setattr(svc, "run_module_setup", recorder.setup)
    monkeypatch.setattr(svc, "run_smtp_setup", recorder.setup)
    monkeypatch.setattr(svc, "run_module_purge", recorder.purge)
    monkeypatch.setattr(svc, "run_core_verb", recorder.verb)
    monkeypatch.setattr(mail_service, "run_core_verb", recorder.verb)
    return recorder


@pytest.fixture
def health(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What the snapshot says about the group: tests change `state["health"]`."""
    state: dict[str, Any] = {"health": ServiceHealth.HEALTHY, "empty": False}

    def load(config_dir: str, workspace_dir: str) -> StackSnapshot:
        if state["empty"]:
            return StackSnapshot()
        return StackSnapshot(
            groups=[
                ServiceGroup(name=name, modules=(name,), containers=1, health=state["health"])
                for name in (
                    "librechat",
                    "localai",
                    "librechat-websearch",
                    "rag",
                    "voice",
                    "smtp",
                    "knowledge-map",
                )
            ]
        )

    monkeypatch.setattr(services, "load_snapshot", load)
    monkeypatch.setattr(svc, "HEALTH_TIMEOUT_SECONDS", 0.0)
    monkeypatch.setattr(svc, "HEALTH_INTERVAL_SECONDS", 0.0)
    return state


def _config(tmp_path: Path, profiles: str = "nginx,librechat,litellm") -> str:
    config = tmp_path / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / ".env").write_text(f"COMPOSE_PROFILES={profiles}\n", encoding="utf-8")
    return str(config)


def _context(tmp_path: Path, action: str = "x") -> JobContext:
    job = Job(id="job-1", action=action, target="t", user="admin", created_at=None)  # type: ignore[arg-type]
    return JobContext(job=job, log_path=tmp_path / "job.log")


def _log(ctx: JobContext) -> str:
    return ctx.log_path.read_text(encoding="utf-8") if ctx.log_path.exists() else ""


def _audit(config: str) -> list[dict[str, Any]]:
    path = audit_path(config)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _go(callback: Any, ctx: JobContext) -> None:
    asyncio.run(callback(ctx))


def _overlay_job(
    config: str,
    *,
    content: bytes | None = NEW,
    expected: str | None = None,
    event: str = "apply",
    key: str = "librechat",
    version: str | None = None,
) -> Any:
    if expected is None:
        expected = overlay.read(config, key).revision
    return svc.overlay_callback(
        key=key,
        content=content,
        expected_revision=expected,
        event=event,
        user="admin",
        workspace_dir="/w",
        config_dir=config,
        version=version,
    )


def _seed(config: str, data: bytes = OLD, key: str = "librechat") -> None:
    assert overlay.write(config, key, data, expected_revision="") is not None


# -- modules -----------------------------------------------------------------------------------


def test_switching_localai_on_starts_it_and_then_recreates_litellm(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    ctx = _context(tmp_path)
    _go(
        svc.enable_callback(
            module="localai", variant="intel", user="admin", workspace_dir="/w", config_dir=config
        ),
        ctx,
    )
    assert run.steps == [
        ("setup", ModuleSetup("localai", True, "intel")),
        ("start", ["--profiles=localai"]),
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("start", ["--profiles=litellm"]),
    ]
    [entry] = _audit(config)
    assert (entry["action"], entry["target"], entry["result"]) == (
        "config.module.enable",
        "module:localai",
        "ok",
    )
    assert entry["params"]["variant"] == "intel"


def test_a_refusal_by_the_core_stops_before_anything_starts(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    run.setup_result = (3, "", "ERROR: variant 'x' is not known\n")
    config = _config(tmp_path)
    with pytest.raises(svc.SetupRefusedError, match="variant 'x' is not known"):
        _go(
            svc.enable_callback(
                module="web-search",
                variant=None,
                user="admin",
                workspace_dir="/w",
                config_dir=config,
            ),
            _context(tmp_path),
        )
    assert run.names() == ["setup"]
    assert _audit(config) == []


def test_a_module_that_does_not_become_healthy_is_said_so_and_recorded_as_partial(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    health["health"] = ServiceHealth.UNHEALTHY
    config = _config(tmp_path)
    with pytest.raises(svc.NotHealthyError, match="switched on, but the localai containers"):
        _go(
            svc.enable_callback(
                module="localai", variant="cpu", user="admin", workspace_dir="/w", config_dir=config
            ),
            _context(tmp_path),
        )
    assert [e["result"] for e in _audit(config)] == ["partial"]


def _off(
    config: str,
    module: str = "localai",
    scope: str = "keep",
    user: str = "admin",
    *,
    operator_files: bool = False,
) -> Any:
    return svc.disable_callback(
        module=module,
        scope=scope,
        user=user,
        workspace_dir="/w",
        config_dir=config,
        operator_files=operator_files,
    )


def test_switching_a_module_off_stops_it_while_its_profile_is_still_active(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=localai"]),
        ("setup", ModuleSetup("localai", False)),
    ]
    [entry] = _audit(config)
    assert entry["action"] == "config.module.disable"
    assert entry["params"] == {"module": "localai", "scope": "keep"}


def test_switching_off_a_module_that_is_not_active_stops_nothing(tmp_path: Path, run: _Run) -> None:
    config = _config(tmp_path, "nginx")
    _go(_off(config, "web-search"), _context(tmp_path))
    assert run.names() == ["setup"]


def test_a_step_that_fails_names_what_it_complained_about(tmp_path: Path, run: _Run) -> None:
    run.fail["stop"] = 1
    run.lines["stop"] = ["noise", "ERROR: no such container", "more noise"]
    config = _config(tmp_path, "nginx,localai")
    with pytest.raises(svc.StepFailedError, match="no such container"):
        _go(_off(config), _context(tmp_path))
    assert run.names() == ["stop"]


def test_the_cores_whole_refusal_is_shown_not_cut_at_a_sentence_and_a_half() -> None:
    sentence = "The rag profile cannot run next to the add-on(s) qdrant. " * 8
    assert len(sentence) > 300
    assert svc.refusal(3, "", f"ERROR: {sentence}") == sentence.strip()


# -- modules: off, with the data and the settings that go --------------------------------------


def test_deleting_the_data_removes_the_volumes_with_the_containers_and_then_by_name(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config, scope="data"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--volumes", "--profiles=localai"]),
        ("setup", ModuleSetup("localai", False)),
        ("purge", ("localai", True, False)),
    ]
    [entry] = _audit(config)
    assert entry["params"]["scope"] == "data"
    assert entry["result"] == "ok"


def test_deleting_the_data_and_the_settings_asks_the_core_for_both(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config, scope="all"), _context(tmp_path))
    assert run.steps[-1] == ("purge", ("localai", True, True))
    assert run.steps[0] == ("stop", ["--clean-up", "--volumes", "--profiles=localai"])


def test_keeping_everything_deletes_nothing(tmp_path: Path, run: _Run) -> None:
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config, scope="keep"), _context(tmp_path))
    assert "purge" not in run.names()
    assert not any("--volumes" in flags for name, flags in run.steps if name == "stop")


def test_the_purge_runs_after_the_profile_is_gone(tmp_path: Path, run: _Run) -> None:
    # The core refuses to delete a module's data while its profile is still on.
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config, scope="all"), _context(tmp_path))
    assert run.names().index("setup") < run.names().index("purge")


def test_a_purge_the_core_refuses_leaves_the_module_off_and_says_so(
    tmp_path: Path, run: _Run
) -> None:
    run.purge_result = (3, "", "ERROR: could not remove papaia_x: volume is in use\n")
    config = _config(tmp_path, "nginx,localai")
    with pytest.raises(svc.PurgeFailedError, match="LocalAI is off, but its data could not"):
        _go(_off(config, scope="data"), _context(tmp_path))
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_what_the_purge_printed_is_in_the_log(tmp_path: Path, run: _Run) -> None:
    ctx = _context(tmp_path)
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config, scope="data"), ctx)
    assert "removed volume papaia_x" in _log(ctx)


def test_a_removed_directory_of_a_later_core_is_logged_like_a_volume(
    tmp_path: Path, run: _Run
) -> None:
    # papAIa 1.9.0 prints `removed directory <path>` for the folders of a native LocalAI.
    run.purge_result = (
        0,
        "removed directory /Users/operator/workspace/localai/papaia/models\nreset ai/localai\n",
        "",
    )
    ctx = _context(tmp_path)
    config = _config(tmp_path, "nginx,localai")
    _go(_off(config, scope="data"), ctx)
    assert "removed directory /Users/operator/workspace/localai/papaia/models" in _log(ctx)
    assert [e["result"] for e in _audit(config)] == ["ok"]


# -- modules: LocalAI and the models LiteLLM lists for it --------------------------------------


@pytest.mark.parametrize("scope", modules.SCOPES)
def test_switching_localai_off_recreates_litellm_before_any_purge(
    tmp_path: Path, run: _Run, scope: str
) -> None:
    config = _config(tmp_path, "nginx,librechat,litellm,localai")
    _go(_off(config, scope=scope), _context(tmp_path))
    deletes = scope != modules.SCOPE_KEEP
    volumes = ["--volumes"] if deletes else []
    purge = [("purge", ("localai", True, scope == modules.SCOPE_ALL))] if deletes else []
    assert run.steps == [
        ("stop", ["--clean-up", *volumes, "--profiles=localai"]),
        ("setup", ModuleSetup("localai", False)),
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("start", ["--profiles=litellm"]),
        *purge,
    ]


def test_another_localai_variant_recreates_litellm_both_ways(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    # The tab changes the variant by switching LocalAI off and on again with the other one.
    # The recorder stores no profile, so the second job gets the state the first one leaves.
    config = _config(tmp_path, "nginx,librechat,litellm,localai")
    _go(_off(config), _context(tmp_path))
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="localai",
            variant="nvidia-cuda-13",
            user="admin",
            workspace_dir="/w",
            config_dir=config,
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=localai"]),
        ("setup", ModuleSetup("localai", False)),
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("start", ["--profiles=litellm"]),
        ("setup", ModuleSetup("localai", True, "nvidia-cuda-13")),
        ("start", ["--profiles=localai"]),
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("start", ["--profiles=litellm"]),
    ]


def test_switching_localai_on_leaves_a_litellm_that_is_not_switched_on_alone(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path, "nginx,librechat")
    ctx = _context(tmp_path)
    _go(
        svc.enable_callback(
            module="localai", variant="cpu", user="admin", workspace_dir="/w", config_dir=config
        ),
        ctx,
    )
    assert run.names() == ["setup", "start"]
    assert "litellm is not switched on" in _log(ctx)


def test_switching_localai_off_leaves_a_litellm_that_is_not_switched_on_alone(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,localai")
    ctx = _context(tmp_path)
    _go(_off(config), ctx)
    assert run.names() == ["stop", "setup"]
    assert "litellm is not switched on" in _log(ctx)


def test_a_failed_litellm_recreate_ends_switching_localai_on_as_partial(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    run.fail["stop"] = 1  # switching on stops nothing but LiteLLM
    config = _config(tmp_path)
    with pytest.raises(svc.StepFailedError, match="papaia-ctl stop"):
        _go(
            svc.enable_callback(
                module="localai", variant="cpu", user="admin", workspace_dir="/w", config_dir=config
            ),
            _context(tmp_path),
        )
    assert run.names() == ["setup", "start", "stop"]
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_a_failed_litellm_recreate_keeps_the_localai_data_that_was_to_go(
    tmp_path: Path, run: _Run
) -> None:
    run.fail["start"] = 1  # switching off starts nothing but LiteLLM
    config = _config(tmp_path, "nginx,librechat,litellm,localai")
    with pytest.raises(svc.StepFailedError, match="papaia-ctl start"):
        _go(_off(config, scope="data"), _context(tmp_path))
    assert "purge" not in run.names()


# -- modules: the knowledge map and its operator files -----------------------------------------


def _history(config: str) -> Path:
    path = Path(config) / km.HISTORY_DIR / "sources" / "1.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("sources: []\n", encoding="utf-8")
    return Path(config) / km.HISTORY_DIR


def test_switching_the_map_on_recreates_librechat_after_it_started(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="knowledge-map",
            variant=None,
            user="admin",
            workspace_dir="/w",
            config_dir=config,
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", ModuleSetup("knowledge-map", True)),
        ("start", ["--profiles=knowledge-map"]),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
    ]


def test_switching_the_map_off_keeps_its_operator_files_unless_asked(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,knowledge-map")
    history = _history(config)
    _go(_off(config, "knowledge-map", "all"), _context(tmp_path))
    assert run.steps[-1] == ("purge", ("knowledge-map", True, True))
    assert run.purge_operator_files == [False]
    assert history.is_dir()
    [entry] = _audit(config)
    assert "operator_files" not in entry["params"]


def test_the_operator_files_go_alone_with_everything_else_kept(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,knowledge-map")
    history = _history(config)
    ctx = _context(tmp_path)
    _go(_off(config, "knowledge-map", "keep", operator_files=True), ctx)
    # No `--volumes`: the scope keeps the data.
    assert run.steps[0] == ("stop", ["--clean-up", "--profiles=knowledge-map"])
    assert run.steps[-1] == ("purge", ("knowledge-map", False, False))
    assert run.purge_operator_files == [True]
    assert not history.exists()
    assert "removed the edit history of the operator files" in _log(ctx)
    [entry] = _audit(config)
    assert entry["params"] == {"module": "knowledge-map", "scope": "keep", "operator_files": True}


def test_the_operator_files_go_together_with_the_data_and_the_settings(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,knowledge-map")
    ctx = _context(tmp_path)
    _go(_off(config, "knowledge-map", "all", operator_files=True), ctx)
    assert [s for s in run.steps if s[0] == "purge"] == [("purge", ("knowledge-map", True, True))]
    assert run.purge_operator_files == [True]
    assert "deleting its data, settings and operator files" in _log(ctx)


def test_a_refused_purge_keeps_the_history_of_the_operator_files(
    tmp_path: Path, run: _Run
) -> None:
    run.purge_result = (3, "", "ERROR: knowledge-map is still switched on\n")
    config = _config(tmp_path, "nginx,librechat,knowledge-map")
    history = _history(config)
    with pytest.raises(svc.PurgeFailedError, match="its operator files could not be deleted"):
        _go(_off(config, "knowledge-map", "keep", operator_files=True), _context(tmp_path))
    assert history.is_dir()
    assert [e["result"] for e in _audit(config)] == ["partial"]


# -- modules: the RAG system -------------------------------------------------------------------


def test_switching_the_rag_system_on_recreates_librechat_after_it_started(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="rag", variant=None, user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", ModuleSetup("rag", True)),
        ("start", ["--profiles=rag"]),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
    ]
    assert [e["target"] for e in _audit(config)] == ["module:rag"]


def test_switching_the_rag_system_off_recreates_librechat_without_it(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,rag")
    _go(_off(config, "rag", "all"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--volumes", "--profiles=rag"]),
        ("setup", ModuleSetup("rag", False)),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
        ("purge", ("rag", True, True)),
    ]


def test_switching_voice_on_recreates_litellm_and_librechat_after_it_started(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    # LiteLLM holds the routes and the engine key, LibreChat the speech panel; both read
    # their rendered files once at start.
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="voice", variant="cpu", user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", ModuleSetup("voice", True, "cpu")),
        ("start", ["--profiles=voice"]),
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("start", ["--profiles=litellm"]),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
    ]
    assert [e["target"] for e in _audit(config)] == ["module:voice"]


def test_switching_voice_off_recreates_litellm_and_librechat_without_it(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,litellm,voice")
    _go(_off(config, "voice", "all"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--volumes", "--profiles=voice"]),
        ("setup", ModuleSetup("voice", False)),
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("start", ["--profiles=litellm"]),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
        ("purge", ("voice", True, True)),
    ]


def _voice_on(config: str) -> Any:
    return svc.enable_callback(
        module="voice", variant="cpu", user="admin", workspace_dir="/w", config_dir=config
    )


def test_voice_that_is_still_loading_its_models_is_switched_on(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    # The first start downloads the models inside the containers, for far longer than the
    # job waits (the core allows about 25 minutes). Still starting is loading, not failing.
    health["health"] = ServiceHealth.STARTING
    config = _config(tmp_path)
    ctx = _context(tmp_path)
    _go(_voice_on(config), ctx)
    assert "voice: still starting" in _log(ctx)
    assert "Services page" in _log(ctx)
    assert run.names()[-2:] == ["stop", "start"]
    assert [e["result"] for e in _audit(config)] == ["ok"]


@pytest.mark.parametrize(
    "state", [ServiceHealth.UNHEALTHY, ServiceHealth.STOPPED, ServiceHealth.MISSING]
)
def test_voice_that_fails_while_it_loads_is_still_said_so(
    tmp_path: Path, run: _Run, health: dict[str, Any], state: ServiceHealth
) -> None:
    health["health"] = state
    config = _config(tmp_path)
    with pytest.raises(svc.NotHealthyError, match=f"the voice containers are {state.value}"):
        _go(_voice_on(config), _context(tmp_path))
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_a_module_that_starts_quickly_and_is_still_starting_is_said_so(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    health["health"] = ServiceHealth.STARTING
    config = _config(tmp_path)
    with pytest.raises(svc.NotHealthyError, match="the localai containers are starting"):
        _go(
            svc.enable_callback(
                module="localai", variant="cpu", user="admin", workspace_dir="/w", config_dir=config
            ),
            _context(tmp_path),
        )
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_only_voice_and_its_overlay_load_for_longer_than_the_job_waits() -> None:
    assert {m.name for m in modules.MODULES if m.slow_start} == {"voice"}
    assert {t.key for t in overlay.TARGETS if t.slow_start} == {"chatterbox"}


def test_a_core_that_refuses_the_rag_system_stops_before_anything_starts(
    tmp_path: Path, run: _Run
) -> None:
    run.setup_result = (3, "", "ERROR: The rag profile cannot run next to the add-on(s) qdrant\n")
    config = _config(tmp_path)
    with pytest.raises(svc.SetupRefusedError, match="next to the add-on"):
        _go(
            svc.enable_callback(
                module="rag", variant=None, user="admin", workspace_dir="/w", config_dir=config
            ),
            _context(tmp_path),
        )
    assert run.names() == ["setup"]


def test_a_start_that_fails_says_the_module_stays_on_in_the_configuration(
    tmp_path: Path, run: _Run
) -> None:
    run.fail["start"] = 1
    config = _config(tmp_path)
    with pytest.raises(svc.StepFailedError, match="switched on in the configuration"):
        _go(
            svc.enable_callback(
                module="rag", variant=None, user="admin", workspace_dir="/w", config_dir=config
            ),
            _context(tmp_path),
        )
    assert run.names() == ["setup", "start"]
    assert [e["result"] for e in _audit(config)] == ["partial"]


# -- modules: the mail relay -------------------------------------------------------------------


def test_switching_the_relay_on_uses_the_settings_the_core_stored(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="mail", variant=None, user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", SmtpSetup(enable=True)),
        ("start", ["--profiles=smtp"]),
    ]


def test_a_relay_whose_realm_was_not_updated_is_said_so_and_recorded_as_partial(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    run.lines["start"] = [
        "[!] Keycloak role sync failed: realm not reachable. Once Keycloak is healthy, x"
    ]
    config = _config(tmp_path)
    with pytest.raises(mail_service.RealmNotUpdatedError, match="Keycloak was not given"):
        _go(
            svc.enable_callback(
                module="mail", variant=None, user="admin", workspace_dir="/w", config_dir=config
            ),
            _context(tmp_path),
        )
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_switching_the_relay_off_takes_its_mail_server_out_of_the_realm(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,smtp")
    _go(_off(config, "mail"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=smtp"]),
        ("setup", SmtpSetup(enable=False)),
        ("keycloak-role-sync", []),
    ]


def test_switching_the_relay_off_with_its_data_and_settings(tmp_path: Path, run: _Run) -> None:
    config = _config(tmp_path, "nginx,smtp")
    _go(_off(config, "mail", "all"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--volumes", "--profiles=smtp"]),
        ("setup", SmtpSetup(enable=False)),
        ("keycloak-role-sync", []),
        ("purge", ("mail", True, True)),
    ]


# -- modules: the answers to what setup asks -------------------------------------------------


def test_the_public_url_the_dialog_asked_for_goes_to_setup(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="rag",
            variant=None,
            user="admin",
            workspace_dir="/w",
            config_dir=config,
            public_url="https://qdrant.example.org:6333",
        ),
        _context(tmp_path),
    )
    assert run.steps[0] == ("setup", ModuleSetup("rag", True, public_url="https://qdrant.example.org:6333"))
    [entry] = _audit(config)
    assert entry["params"]["public_url"] == "https://qdrant.example.org:6333"


def test_without_an_answer_setup_is_not_told_a_url(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _go(
        svc.enable_callback(
            module="rag", variant=None, user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps[0] == ("setup", ModuleSetup("rag", True))
    assert "public_url" not in _audit(config)[0]["params"]


_MAIL_SECRET = "a-long-password-value"


def _mail_input() -> MailInput:
    return MailInput(
        host="smtp.example.org",
        port=587,
        security="starttls",
        user="mailer",
        from_address="noreply@example.org",
        password=_MAIL_SECRET,
    )


def test_the_mail_server_the_dialog_asked_for_goes_to_setup_in_full_and_then_the_relay_starts(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    ctx = _context(tmp_path)
    _go(
        svc.enable_callback(
            module="mail",
            variant=None,
            user="admin",
            workspace_dir="/w",
            config_dir=config,
            mail=_mail_input(),
            current_mail=MailSettings(False),
        ),
        ctx,
    )
    setup_step, start_step = run.steps
    spec = setup_step[1]
    assert isinstance(spec, SmtpSetup)
    assert (spec.enable, spec.host, spec.user, spec.sender) == (
        True,
        "smtp.example.org",
        "mailer",
        "noreply@example.org",
    )
    assert start_step == ("start", ["--profiles=smtp"])
    [entry] = _audit(config)
    assert entry["params"]["host"] == "smtp.example.org"
    assert entry["params"]["login_change"] == "set"
    assert _MAIL_SECRET not in json.dumps(entry)
    assert _MAIL_SECRET not in _log(ctx)


def test_the_mail_password_is_scrubbed_from_the_log_and_the_refusal(
    tmp_path: Path, run: _Run
) -> None:
    run.setup_result = (3, f"password {_MAIL_SECRET}\n", f"ERROR: login failed for {_MAIL_SECRET}")
    ctx = _context(tmp_path)
    with pytest.raises(svc.SetupRefusedError) as raised:
        _go(
            svc.enable_callback(
                module="mail",
                variant=None,
                user="admin",
                workspace_dir="/w",
                config_dir=_config(tmp_path),
                mail=_mail_input(),
            ),
            ctx,
        )
    assert _MAIL_SECRET not in str(raised.value)
    assert _MAIL_SECRET not in _log(ctx)
    assert "***" in _log(ctx)


# -- modules: the web search with its parts, and the memory ------------------------------------


def _search_core(tmp_path: Path, *profiles: str) -> str:
    """A workspace whose core ships one service per profile."""
    src = tmp_path / "core" / "papaia" / "src"
    (src / "m").mkdir(parents=True)
    (src / "docker-compose.yml").write_text(
        "include:\n  - m/docker-compose.yml\n", encoding="utf-8"
    )
    (src / "m" / "docker-compose.yml").write_text(
        "services:\n"
        + "".join(
            f"  svc-{p}:\n    profiles: [{p}]\n    labels:\n      de.fidonis.module: papaia-{p}\n"
            for p in profiles
        ),
        encoding="utf-8",
    )
    return str(tmp_path / "core")


def _waits(monkeypatch: pytest.MonkeyPatch, unhealthy: str = "") -> list[str]:
    """The groups the job waits for, in order; `unhealthy` names one that does not come up."""
    waited: list[str] = []

    async def wait(ctx: JobContext, profile: str, **kwargs: Any) -> str | None:
        waited.append(profile)
        return f"The {profile} containers are unhealthy." if profile == unhealthy else None

    monkeypatch.setattr(svc, "wait_healthy", wait)
    return waited


def _enable_search(config: str, workspace_dir: str = "/w") -> Any:
    return svc.enable_callback(
        module="web-search",
        variant=None,
        user="admin",
        workspace_dir=workspace_dir,
        config_dir=config,
    )


_ALL_SEARCH = "nginx,librechat,work,web-search,web-search-mcp,librechat-websearch"
_WORK_AGAIN = [
    ("stop", ["--clean-up", "--profiles=work"]),
    ("start", ["--profiles=work"]),
]


def test_switching_the_web_search_on_recreates_the_workplace_and_waits_for_every_part(
    tmp_path: Path, run: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited = _waits(monkeypatch)
    config = _config(tmp_path, _ALL_SEARCH)  # as `setup` leaves it
    _go(_enable_search(config), _context(tmp_path))
    assert run.steps == [
        ("setup", ModuleSetup("web-search", True)),
        ("start", ["--profiles=web-search"]),
        *_WORK_AGAIN,
    ]
    assert waited == ["web-search", "web-search-mcp", "librechat-websearch"]


def test_a_part_of_the_web_search_that_does_not_come_up_is_said_so(
    tmp_path: Path, run: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits(monkeypatch, unhealthy="web-search-mcp")
    config = _config(tmp_path, _ALL_SEARCH)
    with pytest.raises(svc.NotHealthyError, match="web-search-mcp containers"):
        _go(_enable_search(config), _context(tmp_path))
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_a_part_placed_on_another_node_gets_a_start_of_its_own(
    tmp_path: Path, run: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    _waits(monkeypatch)
    monkeypatch.setattr(
        svc.nodes,
        "profile_node",
        lambda config_dir, profile: "controller" if profile == "web-search-mcp" else "search",
    )
    config = _config(tmp_path, _ALL_SEARCH)
    _go(_enable_search(config), _context(tmp_path))
    assert run.steps == [
        ("setup", ModuleSetup("web-search", True)),
        ("start", ["--profiles=web-search"]),
        ("start", ["--profiles=web-search-mcp"]),
        *_WORK_AGAIN,
    ]


@pytest.mark.parametrize(
    ("profiles", "stopped"),
    [
        ("nginx,work,web-search,web-search-mcp", "web-search,web-search-mcp"),
        (_ALL_SEARCH, "web-search,web-search-mcp,librechat-websearch"),
        # Not renamed by the core's `setup` yet: still the name up to core 1.15.
        ("nginx,librechat,work,librechat-websearch", "web-search,librechat-websearch"),
    ],
)
def test_switching_the_web_search_off_stops_every_part_that_is_on(
    tmp_path: Path, run: _Run, profiles: str, stopped: str
) -> None:
    config = _config(tmp_path, profiles)
    _go(_off(config, "web-search"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", f"--profiles={stopped}"]),
        ("setup", ModuleSetup("web-search", False)),
        *_WORK_AGAIN,
    ]


def test_the_web_search_of_a_core_before_1_16_is_switched_under_the_chats_name(
    tmp_path: Path, run: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited = _waits(monkeypatch)
    old = _search_core(tmp_path, "librechat", "librechat-websearch")
    config = _config(tmp_path, "nginx,librechat,work,librechat-websearch")
    _go(_enable_search(config, old), _context(tmp_path))
    _go(
        svc.disable_callback(
            module="web-search",
            scope="keep",
            user="admin",
            workspace_dir=old,
            config_dir=config,
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", ModuleSetup("web-search", True)),
        ("start", ["--profiles=librechat-websearch"]),
        ("stop", ["--clean-up", "--profiles=librechat-websearch"]),
        ("setup", ModuleSetup("web-search", False)),
    ]
    assert waited == ["librechat-websearch"]


@pytest.mark.parametrize(
    ("core", "profile"),
    [(("web-search", "librechat-websearch"), "web-search"),
     (("librechat-websearch",), "librechat-websearch")],
)
def test_the_searxng_overlay_recreates_the_profile_of_the_installed_core(
    tmp_path: Path,
    run: _Run,
    monkeypatch: pytest.MonkeyPatch,
    core: tuple[str, ...],
    profile: str,
) -> None:
    waited = _waits(monkeypatch)
    workspace = _search_core(tmp_path, *core)
    config = _config(tmp_path, "nginx,librechat,librechat-websearch")
    revision = overlay.read(config, "searxng").revision
    _go(
        svc.overlay_callback(
            key="searxng",
            content=NEW,
            expected_revision=revision,
            event="apply",
            user="admin",
            workspace_dir=workspace,
            config_dir=config,
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("stop", ["--clean-up", f"--profiles={profile}"]),
        ("start", [f"--profiles={profile}"]),
    ]
    assert waited == [profile]


def test_switching_the_memory_on_recreates_the_chat(
    tmp_path: Path, run: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited = _waits(monkeypatch)
    config = _config(tmp_path, "nginx,librechat,memory")
    _go(
        svc.enable_callback(
            module="memory", variant=None, user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", ModuleSetup("memory", True)),
        ("start", ["--profiles=memory"]),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
    ]
    assert waited == ["memory"]


def test_switching_the_memory_off_syncs_the_realm_and_deletes_what_was_asked(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,memory")
    _go(_off(config, "memory", scope="all"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--volumes", "--profiles=memory"]),
        ("setup", ModuleSetup("memory", False)),
        ("keycloak-role-sync", []),
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
        ("purge", ("memory", True, True)),
    ]


# -- overlay: apply ------------------------------------------------------------------------------


def test_apply_saves_the_old_file_writes_the_new_one_and_recreates_the_group(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    ctx = _context(tmp_path)
    _go(_overlay_job(config), ctx)

    assert overlay.read(config, "librechat").raw == NEW
    [version] = history.versions(config, "librechat")
    assert version.event == "apply"
    assert history.read(config, "librechat", version.id) == OLD
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("start", ["--profiles=librechat"]),
    ]
    [entry] = _audit(config)
    assert (entry["action"], entry["target"], entry["result"]) == (
        "config.overlay.apply",
        "overlay:librechat",
        "ok",
    )
    assert entry["params"]["restarted"] is True
    assert entry["params"]["version_saved"] == version.id


def test_the_first_overlay_has_nothing_to_save(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    ctx = _context(tmp_path)
    _go(_overlay_job(config), ctx)
    assert history.versions(config, "librechat") == []
    assert "there was no overlay file" in _log(ctx)
    assert overlay.read(config, "librechat").raw == NEW


def test_the_content_is_in_no_log_and_no_audit_entry(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    ctx = _context(tmp_path)
    _go(_overlay_job(config, content=f"apiKey: {SECRET}-new\n".encode()), ctx)
    assert SECRET not in _log(ctx)
    assert SECRET not in audit_path(config).read_text(encoding="utf-8")


def test_a_file_changed_on_the_host_stops_the_job_before_it_touches_anything(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    stale = overlay.read(config, "librechat").revision
    overlay.path_of(config, "librechat").write_bytes(b"edited: on-the-host\n")
    with pytest.raises(svc.ConflictError, match="changed after the page loaded it"):
        _go(_overlay_job(config, expected=stale), _context(tmp_path))
    assert overlay.read(config, "librechat").raw == b"edited: on-the-host\n"
    assert history.versions(config, "librechat") == []
    assert run.steps == []


def test_a_group_that_is_not_switched_on_gets_the_file_and_no_restart(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path, "nginx")
    ctx = _context(tmp_path)
    _go(_overlay_job(config, key="searxng"), ctx)
    assert overlay.read(config, "searxng").raw == NEW
    assert run.steps == []
    assert "applies the next time it starts" in _log(ctx)
    [entry] = _audit(config)
    assert entry["params"]["restarted"] is False


def test_a_start_that_fails_puts_the_previous_file_back_and_starts_the_group_again(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    run.fail["start"] = 1
    run.lines["start"] = ["ERROR: render failed"]
    ctx = _context(tmp_path)
    with pytest.raises(svc.RolledBackError, match="previous version was put back"):
        _go(_overlay_job(config), ctx)
    assert overlay.read(config, "librechat").raw == OLD
    assert run.names() == ["stop", "start", "start"]
    assert "the group was started with the previous overlay" in _log(ctx)
    actions = [(e["action"], e["result"]) for e in _audit(config)]
    assert actions == [("config.overlay.rollback.auto", "error")]
    # The failed attempt is in the history too: the new file is what was lost.
    assert len(history.versions(config, "librechat")) == 1


def test_a_start_that_fails_after_a_first_overlay_removes_it_again(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    run.fail["start"] = 1
    with pytest.raises(svc.RolledBackError):
        _go(_overlay_job(config), _context(tmp_path))
    assert not overlay.path_of(config, "librechat").exists()


def test_a_stop_that_fails_is_rolled_back_as_well(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    run.fail["stop"] = 1
    with pytest.raises(svc.RolledBackError):
        _go(_overlay_job(config), _context(tmp_path))
    assert overlay.read(config, "librechat").raw == OLD
    assert run.names() == ["stop", "start"]


def test_a_second_start_that_fails_too_is_reported_and_the_file_is_still_restored(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    run.fail["start"] = 2
    ctx = _context(tmp_path)
    with pytest.raises(svc.RolledBackError):
        _go(_overlay_job(config), ctx)
    assert overlay.read(config, "librechat").raw == OLD
    assert "did not start again either" in _log(ctx)


def test_a_file_edited_during_the_rollback_window_is_left_alone(
    tmp_path: Path, run: _Run, health: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    _seed(config)
    run.fail["start"] = 1
    original = run.verb

    async def edit_then_run(**kwargs: Any) -> AsyncGenerator[str, None]:
        if kwargs["verb"] == "start" and run.fail["start"] == 1:
            overlay.path_of(config, "librechat").write_bytes(b"hand: edit\n")
        return await original(**kwargs)

    monkeypatch.setattr(svc, "run_core_verb", edit_then_run)
    ctx = _context(tmp_path)
    with pytest.raises(svc.RolledBackError):
        _go(_overlay_job(config), ctx)
    assert overlay.read(config, "librechat").raw == b"hand: edit\n"
    assert "left as it is" in _log(ctx)


def test_a_group_that_starts_but_is_not_healthy_keeps_the_file_and_says_so(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    health["health"] = ServiceHealth.STOPPED
    config = _config(tmp_path)
    _seed(config)
    with pytest.raises(svc.NotHealthyError, match="Versions"):
        _go(_overlay_job(config), _context(tmp_path))
    assert overlay.read(config, "librechat").raw == NEW
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_a_chatterbox_overlay_is_applied_while_the_voice_engines_load_again(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    # Applying recreates the voice profile, whose engines load their models for longer than
    # the job waits.
    health["health"] = ServiceHealth.STARTING
    config = _config(tmp_path, "nginx,litellm,voice")
    ctx = _context(tmp_path)
    _go(_overlay_job(config, key="chatterbox"), ctx)
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=voice"]),
        ("start", ["--profiles=voice"]),
    ]
    assert overlay.read(config, "chatterbox").raw == NEW
    assert "voice: still starting" in _log(ctx)
    assert [e["result"] for e in _audit(config)] == ["ok"]


def test_a_chatterbox_overlay_that_breaks_the_engine_is_still_said_so(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    health["health"] = ServiceHealth.UNHEALTHY
    config = _config(tmp_path, "nginx,litellm,voice")
    with pytest.raises(svc.NotHealthyError, match="Versions"):
        _go(_overlay_job(config, key="chatterbox"), _context(tmp_path))
    assert [e["result"] for e in _audit(config)] == ["partial"]


def test_an_unreadable_docker_does_not_fail_the_job(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    health["empty"] = True
    config = _config(tmp_path)
    ctx = _context(tmp_path)
    _go(_overlay_job(config), ctx)
    assert "health not checked" in _log(ctx)


# -- overlay: discard and rollback ---------------------------------------------------------------


def test_discard_removes_the_file_after_saving_it(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config)
    _go(_overlay_job(config, content=None, event="discard"), _context(tmp_path))
    assert not overlay.path_of(config, "librechat").exists()
    [version] = history.versions(config, "librechat")
    assert version.event == "discard"
    assert history.read(config, "librechat", version.id) == OLD
    assert run.names() == ["stop", "start"]
    assert [e["action"] for e in _audit(config)] == ["config.overlay.discard"]


def test_a_rollback_saves_the_current_file_and_names_the_version_it_restored(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path)
    _seed(config, NEW)
    old_id = history.save(config, "librechat", OLD, "apply")
    _go(
        _overlay_job(config, content=OLD, event="rollback", version=old_id),
        _context(tmp_path),
    )
    assert overlay.read(config, "librechat").raw == OLD
    events = sorted(v.event for v in history.versions(config, "librechat"))
    assert events == ["apply", "rollback"]
    [entry] = _audit(config)
    assert entry["action"] == "config.overlay.rollback"
    assert entry["params"]["version_restored"] == old_id


# -- the health check -----------------------------------------------------------------------------


def test_a_group_that_is_starting_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    states = iter([ServiceHealth.STARTING, ServiceHealth.STARTING, ServiceHealth.HEALTHY])

    def load(config_dir: str, workspace_dir: str) -> StackSnapshot:
        return StackSnapshot(groups=[ServiceGroup("librechat", ("librechat",), 1, next(states))])

    monkeypatch.setattr(services, "load_snapshot", load)
    ctx = _context(tmp_path)
    problem = asyncio.run(
        svc.wait_healthy(
            ctx, "librechat", config_dir="/c", workspace_dir="/w", limit=5.0, interval=0.0
        )
    )
    assert problem is None
    assert _log(ctx).count("waiting") == 2


def test_a_group_that_never_shows_up_is_not_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        services,
        "load_snapshot",
        lambda c, w: StackSnapshot(
            groups=[ServiceGroup("other", ("o",), 1, ServiceHealth.HEALTHY)]
        ),
    )
    problem = asyncio.run(
        svc.wait_healthy(
            _context(tmp_path), "librechat", config_dir="/c", workspace_dir="/w", limit=0.0
        )
    )
    assert problem == "The librechat containers are not reported."


def test_the_core_sentence_is_picked_out_of_setups_output() -> None:
    assert svc.refusal(3, "ok\n", "noise\nERROR: nope\n") == "nope"
    assert svc.refusal(1, "first line\n", "") == "first line"
    assert svc.refusal(2, "", "") == "setup exited with status 2"
    assert svc.last_problem(["a", "", "ERROR: boom", "tail"]) == "boom"
    assert svc.last_problem(["a", "tail"]) == "tail"
    assert svc.last_problem([]) == "the step failed"


def test_switching_the_chat_off_stops_the_web_search_with_it_and_syncs_the_realm(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat,librechat-websearch")
    _go(_off(config, "librechat", "data"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--volumes", "--profiles=librechat,librechat-websearch"]),
        ("setup", ModuleSetup("librechat", False)),
        ("keycloak-role-sync", []),
        ("purge", ("librechat", True, False)),
    ]


def test_switching_the_chat_off_without_the_web_search_stops_the_chat_alone(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,librechat")
    _go(_off(config, "librechat"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=librechat"]),
        ("setup", ModuleSetup("librechat", False)),
        ("keycloak-role-sync", []),
    ]


# -- the model gateway -------------------------------------------------------------------------


class _Stack:
    """The detached stack action the gateway job ends with."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.refuse = ""


@pytest.fixture
def stack(monkeypatch: pytest.MonkeyPatch, run: _Run) -> _Stack:
    state = _Stack()

    async def find_runner(kind: Any = None) -> Any:
        return None

    async def start_stack_action(**kwargs: Any) -> None:
        if state.refuse:
            raise runner.RunnerError(state.refuse)
        state.started.append(kwargs["action"])

    monkeypatch.setattr(runner, "find_runner", find_runner)
    monkeypatch.setattr(runner, "start_stack_action", start_stack_action)

    async def gateway_setup(spec: Any, **kwargs: Any) -> tuple[int, str, str]:
        return await run.setup(spec)

    monkeypatch.setattr(svc, "run_gateway_setup", gateway_setup)
    return state


def _choose(config: str, name: str = "agentgateway") -> Any:
    return svc.gateway_callback(name=name, user="admin", workspace_dir="/w", config_dir=config)


def test_choosing_a_gateway_stores_it_and_starts_the_stack(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    config = _config(tmp_path)
    _go(_choose(config), _context(tmp_path))
    assert run.steps == [("setup", GatewaySetup("agentgateway"))]
    assert stack.started == ["start"]
    [entry] = _audit(config)
    assert (entry["action"], entry["target"], entry["result"]) == (
        "config.gateway.select",
        "gateway:agentgateway",
        "ok",
    )


def test_a_gateway_the_core_refuses_starts_nothing(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    config = _config(tmp_path)
    run.setup_result = (3, "", "ERROR: update the add-on paperless first")
    with pytest.raises(svc.SetupRefusedError, match="update the add-on paperless first"):
        _go(_choose(config), _context(tmp_path))
    assert stack.started == [] and _audit(config) == []


def test_a_stack_that_cannot_be_started_is_said(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    config = _config(tmp_path)
    stack.refuse = "docker is not available"
    with pytest.raises(svc.StepFailedError, match="Start the stack on the Services page"):
        _go(_choose(config), _context(tmp_path))
    [entry] = _audit(config)
    assert entry["result"] == "partial"


def _own_proxy(tmp_path: Path, provider: str = "external_proxy") -> tuple[str, str]:
    """An installation behind the reverse proxy `provider` with a core that has the option for
    the operator's word: (configuration directory, workspace)."""
    config = _config(tmp_path)
    with (Path(config) / ".env").open("a", encoding="utf-8") as env:
        env.write(f"REVERSE_PROXY_PROVIDER={provider}\n")
    lib = tmp_path / "workspace" / "papaia" / "tools" / "lib"
    lib.mkdir(parents=True)
    (lib / "gateway_address.py").write_text(
        'FORWARDS_FLAG = "--gateway-forwards-removed"\n', encoding="utf-8"
    )
    return config, str(tmp_path / "workspace")


def _confirmed(config: str, workspace: str, forwards_removed: bool) -> Any:
    return svc.gateway_callback(
        name="agentgateway", user="admin", workspace_dir=workspace, config_dir=config,
        forwards_removed=forwards_removed,
    )


def test_the_confirmation_about_the_proxy_reaches_setup_and_the_audit_log(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    config, workspace = _own_proxy(tmp_path)
    _go(_confirmed(config, workspace, True), _context(tmp_path))
    assert run.steps == [("setup", GatewaySetup("agentgateway", forwards_removed=True))]
    assert stack.started == ["start"]
    [entry] = _audit(config)
    assert entry["params"] == {"gateway": "agentgateway", "forwards_removed": True}


def test_without_the_confirmation_behind_an_own_proxy_nothing_is_changed(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    """The installation may have changed since the job was queued."""
    config, workspace = _own_proxy(tmp_path)
    with pytest.raises(svc.SetupRefusedError, match="was not changed"):
        _go(_confirmed(config, workspace, False), _context(tmp_path))
    assert run.steps == [] and stack.started == [] and _audit(config) == []
    assert gateway_switch.recorded(config) is None


def test_a_confirmation_nobody_needs_is_not_passed_on(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    config, workspace = _own_proxy(tmp_path, provider="internal_nginx")
    _go(_confirmed(config, workspace, True), _context(tmp_path))
    assert run.steps == [("setup", GatewaySetup("agentgateway"))]
    [entry] = _audit(config)
    assert entry["params"] == {"gateway": "agentgateway"}


def test_switching_litellm_off_recreates_agentgateway(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    config = _config(tmp_path, "nginx,litellm,agentgateway")
    (Path(config) / ".env").write_text(
        "COMPOSE_PROFILES=nginx,litellm,agentgateway\nPAPAIA_MODEL_GATEWAY=agentgateway\n",
        encoding="utf-8",
    )
    _go(
        svc.disable_callback(
            module="litellm", scope="keep", user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=litellm"]),
        ("setup", ModuleSetup("litellm", False)),
        ("stop", ["--clean-up", "--profiles=agentgateway"]),
        ("start", ["--profiles=agentgateway"]),
    ]


def test_litellm_is_not_stopped_while_it_is_the_active_gateway(
    tmp_path: Path, run: _Run, health: dict[str, Any]
) -> None:
    """The gateway can be switched back on the host after the job was queued."""
    config = _config(tmp_path)
    with pytest.raises(svc.SetupRefusedError, match="active model gateway"):
        _go(
            svc.disable_callback(
                module="litellm",
                scope="all",
                user="admin",
                workspace_dir="/w",
                config_dir=config,
            ),
            _context(tmp_path),
        )
    assert run.steps == []


def test_a_waiting_job_keeps_the_stack_from_starting_next_to_it(
    tmp_path: Path, run: _Run, stack: _Stack
) -> None:
    config = _config(tmp_path)
    callback = svc.gateway_callback(
        name="agentgateway", user="admin", workspace_dir="/w", config_dir=config,
        others_waiting=lambda: True,
    )
    with pytest.raises(svc.StepFailedError, match="a job is running"):
        _go(callback, _context(tmp_path))
    assert stack.started == []
    [entry] = _audit(config)
    assert entry["result"] == "partial"


def _stores_the_choice(monkeypatch: pytest.MonkeyPatch, config: str, code: int = 0) -> None:
    """`setup` as the core does it: it writes the choice, or refuses and leaves it."""

    async def gateway_setup(spec: Any, **kwargs: Any) -> tuple[int, str, str]:
        if code:
            return code, "", "ERROR: refused"
        (Path(config) / ".env").write_text(
            "COMPOSE_PROFILES=nginx,litellm,agentgateway\n"
            f"PAPAIA_MODEL_GATEWAY={spec.gateway}\n",
            encoding="utf-8",
        )
        return 0, "", ""

    monkeypatch.setattr(svc, "run_gateway_setup", gateway_setup)


def _switch_litellm_off(config: str) -> Any:
    return svc.disable_callback(
        module="litellm", scope="all", user="admin", workspace_dir="/w", config_dir=config
    )


def test_litellm_stays_on_until_the_stack_was_started_with_the_other_gateway(
    tmp_path: Path, run: _Run, stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The choice is stored, the start fails: consumers still run on LiteLLM."""
    config = _config(tmp_path, "nginx,litellm,agentgateway")
    _stores_the_choice(monkeypatch, config)
    stack.refuse = "docker is not available"
    with pytest.raises(svc.StepFailedError):
        _go(_choose(config), _context(tmp_path))
    with pytest.raises(svc.SetupRefusedError, match="stays on until the change"):
        _go(_switch_litellm_off(config), _context(tmp_path))
    assert run.steps == []

    # A change back that the core refuses says nothing about the one that is still open.
    open_change = gateway_switch.recorded(config)
    _stores_the_choice(monkeypatch, config, code=3)
    with pytest.raises(svc.SetupRefusedError):
        _go(_choose(config, "litellm"), _context(tmp_path))
    assert gateway_switch.recorded(config) == open_change


def test_a_refused_change_leaves_nothing_open(
    tmp_path: Path, run: _Run, stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    _stores_the_choice(monkeypatch, config, code=3)
    with pytest.raises(svc.SetupRefusedError):
        _go(_choose(config), _context(tmp_path))
    assert gateway_switch.recorded(config) is None


def test_a_change_that_cannot_be_recorded_is_not_made(
    tmp_path: Path, run: _Run, stack: _Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)

    def full(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gateway_switch, "record", full)
    with pytest.raises(svc.StepFailedError, match="nothing was changed"):
        _go(_choose(config), _context(tmp_path))
    assert run.steps == [] and stack.started == []


# -- docling -----------------------------------------------------------------------------------


_RAG_AGAIN = [("stop", ["--clean-up", "--profiles=rag"]), ("start", ["--profiles=rag"])]


def test_switching_docling_on_recreates_the_ingester_that_reads_its_address(
    tmp_path: Path, run: _Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    waited = _waits(monkeypatch)
    config = _config(tmp_path, "nginx,rag,rag-docling")  # as `setup` leaves it
    _go(
        svc.enable_callback(
            module="rag-docling", variant=None, user="admin", workspace_dir="/w", config_dir=config
        ),
        _context(tmp_path),
    )
    assert run.steps == [
        ("setup", ModuleSetup("rag-docling", True)),
        ("start", ["--profiles=rag-docling"]),
        *_RAG_AGAIN,
    ]
    assert waited == ["rag-docling"]


def test_switching_docling_off_stops_it_and_recreates_the_ingester(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,rag,rag-docling")
    _go(_off(config, "rag-docling"), _context(tmp_path))
    assert run.steps == [
        ("stop", ["--clean-up", "--profiles=rag-docling"]),
        ("setup", ModuleSetup("rag-docling", False)),
        *_RAG_AGAIN,
    ]


def test_a_job_set_to_docling_after_the_request_keeps_docling_on(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,rag,rag-docling")
    queued = _off(config, "rag-docling")
    catalog = Path(config) / "ai" / "rag" / "catalog" / "jobs.yaml"
    catalog.parent.mkdir(parents=True)
    catalog.write_text("jobs:\n- id: scans\n  extraction: {engine: docling}\n", encoding="utf-8")
    with pytest.raises(svc.SetupRefusedError, match="scans"):
        _go(queued, _context(tmp_path))
    assert run.steps == []


def test_switching_the_rag_system_off_stops_docling_with_it(tmp_path: Path, run: _Run) -> None:
    config = _config(tmp_path, "nginx,rag,rag-docling")
    _go(_off(config, "rag"), _context(tmp_path))
    assert run.steps[:2] == [
        ("stop", ["--clean-up", "--profiles=rag,rag-docling"]),
        ("setup", ModuleSetup("rag", False)),
    ]


def test_deleting_the_data_of_the_rag_system_stops_docling_on_its_own_first(
    tmp_path: Path, run: _Run
) -> None:
    config = _config(tmp_path, "nginx,rag,rag-docling")
    _go(_off(config, "rag", "data"), _context(tmp_path))
    assert run.steps[:3] == [
        ("stop", ["--clean-up", "--profiles=rag-docling"]),
        ("stop", ["--clean-up", "--volumes", "--profiles=rag"]),
        ("setup", ModuleSetup("rag", False)),
    ]
