"""What is reported about the model gateway beyond the state of its containers."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.core import services
from app.core.notifications import detect

_H = services.ServiceHealth


def _settings(tmp_path: Path, *, active: str = "agentgateway", key: str = "read-key") -> Any:
    (tmp_path / ".env").write_text(f"PAPAIA_MODEL_GATEWAY={active}\n", encoding="utf-8")
    return SimpleNamespace(
        papaia_config_dir=str(tmp_path),
        papaia_model_gateway="",
        agentgateway_admin_url="http://agentgateway:15001",
        agentgateway_manager_read_key=key,
        ssl_cert_file="",
    )


def _container(service: str, health: services.ServiceHealth) -> services.ServiceContainer:
    return services.ServiceContainer(
        name=f"{service}-1", service=service, role="", state="x", status_text="x", health=health
    )


def _stack(
    gateway_health: services.ServiceHealth = _H.HEALTHY,
    guard: services.ServiceHealth = _H.HEALTHY,
) -> services.StackSnapshot:
    module = services.ServiceModule(
        name="agentgateway",
        containers=[_container("agentgateway", gateway_health), _container("model-guard", guard)],
    )
    return services.StackSnapshot(core=[module])


def _asked(
    settings: Any, snapshot: services.StackSnapshot, answer: Any
) -> tuple[tuple[detect.Condition, ...], list[str]]:
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if isinstance(answer, Exception):
            raise answer
        return answer

    found = asyncio.run(
        detect.gateway_conditions(settings, snapshot, transport=httpx.MockTransport(handle))
    )
    return found, asked


def _runtime(synchronized: bool) -> httpx.Response:
    reload = {"synchronized": synchronized, "lastError": "secret detail"}
    return httpx.Response(200, json={"configReload": reload})


def test_a_gateway_that_answers_and_is_up_to_date_says_nothing(tmp_path: Path) -> None:
    found, asked = _asked(_settings(tmp_path), _stack(), _runtime(True))
    assert found == () and asked == ["/api/runtime"]


@pytest.mark.parametrize(
    ("answer", "state", "words"),
    [
        (httpx.ConnectError("refused"), "unreachable", "does not answer"),
        (httpx.Response(500, text="boom"), "unreachable", "does not answer"),
        (_runtime(False), "not synchronized", "has not applied its current configuration"),
    ],
)
def test_a_gateway_that_does_not_answer_or_lags_is_reported(
    tmp_path: Path, answer: Any, state: str, words: str
) -> None:
    (condition,), _ = _asked(_settings(tmp_path), _stack(), answer)
    assert (condition.key, condition.details["state"]) == ("model-gateway", state)
    assert words in condition.message
    assert "secret detail" not in condition.message


def test_a_refused_key_is_not_an_outage(tmp_path: Path) -> None:
    found, _ = _asked(_settings(tmp_path), _stack(), httpx.Response(401))
    assert found == ()


@pytest.mark.parametrize(
    ("active", "key", "health"),
    [
        ("litellm", "read-key", _H.HEALTHY),
        ("agentgateway", "", _H.HEALTHY),
        ("agentgateway", "read-key", _H.UNHEALTHY),
        ("agentgateway", "read-key", _H.STARTING),
        ("agentgateway", "read-key", _H.MISSING),
    ],
    ids=["not-active", "no-key", "already-down", "starting", "not-deployed"],
)
def test_nobody_is_asked_when_there_is_nothing_to_add(
    tmp_path: Path, active: str, key: str, health: services.ServiceHealth
) -> None:
    settings = _settings(tmp_path, active=active, key=key)
    found, asked = _asked(settings, _stack(health), httpx.ConnectError("refused"))
    assert found == () and asked == []


@pytest.mark.parametrize("state", [_H.UNHEALTHY, _H.STOPPED])
def test_a_guard_that_is_down_is_named(state: services.ServiceHealth) -> None:
    (finding,), _ = detect.service_findings(_stack(guard=state), frozenset())
    (condition,) = finding.conditions
    assert condition.key == "agentgateway"
    assert f"The guard of the model gateway (model-guard) is {state.value}." in condition.message


def test_the_stack_as_docker_lists_it_is_recognised(tmp_path: Path) -> None:
    """The module label of the core is `papaia-agentgateway`."""

    def line(service: str, status: str) -> str:
        fields = [
            f"papaia-{service}", "running", status, "papaia", service, "papaia-agentgateway",
            "service", "",
        ]
        return "\t".join(fields)

    def stack(guard: str) -> services.StackSnapshot:
        listing = "\n".join([line("agentgateway", "Up 1 hour"), line("model-guard", guard)])
        return services.StackSnapshot(core=services.parse_ps_output(listing)["papaia"])

    found, asked = _asked(_settings(tmp_path), stack("Up 1 hour (healthy)"), _runtime(False))
    assert asked == ["/api/runtime"] and [c.key for c in found] == ["model-gateway"]
    (finding,), _ = detect.service_findings(stack("Up 1 hour (unhealthy)"), frozenset())
    assert "(model-guard) is unhealthy" in finding.conditions[0].message


def test_a_check_that_fails_keeps_the_findings_of_the_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def idle(queue: Any) -> bool:
        return False

    settings = _settings(tmp_path)
    settings.agentgateway_admin_url = "http://agentgateway:15o01"
    settings.papaia_workspace_dir = str(tmp_path)
    stack = _stack()
    stack.core.append(
        services.ServiceModule(name="keycloak", containers=[_container("keycloak", _H.STOPPED)])
    )
    monkeypatch.setattr(detect, "stack_is_busy", idle)
    monkeypatch.setattr(detect, "read_services", lambda *_: stack)
    detector = detect.build_detectors(settings, None)[detect.Event.SERVICE_UNHEALTHY]
    (finding,) = asyncio.run(detector(None))
    assert [c.key for c in finding.conditions] == ["keycloak"]
