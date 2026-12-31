"""Which model gateway the stack runs, and what the manager asks of either one.

The core puts `PAPAIA_MODEL_GATEWAY` into the stack's root `.env`: `litellm` or `agentgateway`.
A core that knows LiteLLM only writes nothing, and nothing means LiteLLM. Every module that
needs the gateway reads this at request time, so switching it on the host takes effect with the
next page, not with the next start of the manager.

This module also holds what both gateways are read into: the models (`ModelEntry`), their usage
(`Metrics`), why a reading is missing (`Problem`, `GatewayError`) and the interface of a backend
(`ModelBackend`). The two implementations are `app.core.model_usage.LitellmBackend` and
`app.core.agentgateway.AgentgatewayBackend`.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Protocol

from app.config import Settings
from app.core.envfile import load_env_file
from app.i18n import gettext

SETTING = "PAPAIA_MODEL_GATEWAY"
LITELLM = "litellm"
AGENTGATEWAY = "agentgateway"
# The product names, as the pages write them.
TITLES = {LITELLM: "LiteLLM", AGENTGATEWAY: "agentgateway"}

# An address the manager is willing to put into a link.
SAFE_URL = re.compile(r"^https?://[^\s\"'<>]+$")


def active_gateway(config_dir: str, fallback: str = "") -> str:
    """The gateway the stack runs: the root `.env`, else `fallback` (the manager's own
    environment), else LiteLLM."""
    value = load_env_file(Path(config_dir) / ".env").get(SETTING, "").strip() or fallback.strip()
    return AGENTGATEWAY if value.lower() == AGENTGATEWAY else LITELLM


def active(settings: Settings) -> str:
    return active_gateway(settings.papaia_config_dir, settings.papaia_model_gateway)


def title(gateway: str) -> str:
    return TITLES.get(gateway, gateway)


def chat_url(settings: Settings) -> str:
    """Where the manager's own model calls go: the active gateway."""
    if active(settings) == AGENTGATEWAY:
        return settings.papaia_model_gateway_url
    return settings.litellm_url


@dataclass(frozen=True)
class Problem:
    """Why a reading is missing, as a msgid and its parameters. Never a secret, never a URL."""

    msgid: str
    params: Mapping[str, object] = field(default_factory=dict)

    def text(self) -> str:
        message = gettext(self.msgid)
        return message % dict(self.params) if self.params else message


class GatewayError(Exception):
    """A gateway could not be read."""

    def __init__(self, msgid: str, params: Mapping[str, object] | None = None) -> None:
        super().__init__(msgid)
        self.problem = Problem(msgid, dict(params or {}))

    def __str__(self) -> str:
        return self.problem.text()


@dataclass(frozen=True)
class ModelEntry:
    """A model the gateway serves, as users name it."""

    name: str
    provider: str = ""  # `openai`, `ollama`, ... ; what the deployment's model id starts with
    host: str = ""  # the host of its `api_base`, when it has one
    mode: str = ""  # `chat`, `embedding`, ... ; empty when the gateway does not say
    input_per_million: float | None = None
    output_per_million: float | None = None
    deployments: int = 1
    # The gateway does not say where this model is served from, so it counts as not internal.
    address_unknown: bool = False

    @property
    def priced(self) -> bool:
        """Whether it has a price; 0 is one (a model that costs nothing), no price is not."""
        return self.input_per_million is not None or self.output_per_million is not None


@dataclass(frozen=True)
class Metrics:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    spend: float = 0.0
    requests: int = 0
    failed: int = 0

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def __add__(self, other: Metrics) -> Metrics:
        return Metrics(
            self.prompt_tokens + other.prompt_tokens,
            self.completion_tokens + other.completion_tokens,
            self.spend + other.spend,
            self.requests + other.requests,
            self.failed + other.failed,
        )


ZERO = Metrics()


@dataclass(frozen=True)
class Snapshot:
    """What one reading of a gateway found for a window of days.

    Without the model list there is nothing to show (`problem`). With it, the usage may still
    be missing (`usage_problem`): the list is shown, and no figure is made up for the rest.
    """

    catalog: tuple[ModelEntry, ...] = ()
    usage: Mapping[str, Mapping[date, Metrics]] = field(default_factory=dict)
    problem: Problem | None = None
    usage_problem: Problem | None = None
    database: str = ""  # LiteLLM's word for its database, when it said one
    complete: bool = True  # False when the gateway had more than the manager reads
    config_stale: bool = False  # the gateway has not applied its newest configuration
    prices_listed: bool = False  # the catalog says what each model costs, or that it has none
    prices_unread: bool = False  # it has prices to ask for, and they could not be read
    currency: str = ""  # of its amounts, "" when the gateway does not say


class ModelBackend(Protocol):
    """What the manager reads from a gateway. A backend is built for one request and closed by
    the call it makes."""

    async def snapshot(self, start: date, end: date) -> Snapshot:
        """The models and their usage from `start` to `end`, both included, in UTC days. Never
        raises for a gateway that cannot be read: the snapshot says why."""
        ...

    async def deployments(self) -> tuple[ModelEntry, ...]:
        """One entry per deployment the gateway serves. Raises `GatewayError`."""
        ...
