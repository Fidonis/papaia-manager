"""A read-only client for agentgateway's manager listener, and what the pages make of it.

The listener offers these routes behind a read key of its own: the state of the gateway
(`/api/runtime`), its models (`/api/config/resources/llm.model`), the prices of those models
(`/papaia/prices`, which the core adds while a model has a price) and the analytics of its
request log (`/api/logs/analytics/summary`, a query that is sent as a POST and changes
nothing). `ROUTES` is the whole list of what this client will send.

A model resource can carry a provider key that was written into the configuration as text, so
only the fields named in `_entry_of` are ever read from it, and no answer is logged or shown.
The read key goes into one header and nowhere else.

The request log needs a database. Without one the models can be read and the usage cannot: the
reading says so instead of showing zeros. The cost of a request is what agentgateway recorded
for it, at the price of that moment; the manager multiplies nothing.
"""
from __future__ import annotations

import asyncio
import ssl
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlparse

import httpx

from app.core.envfile import load_env_file
from app.core.gateway import (
    SAFE_URL,
    ZERO,
    GatewayError,
    Metrics,
    ModelEntry,
    Problem,
    Snapshot,
)
from app.i18n import N_

DEFAULT_TIMEOUT = 15.0

RUNTIME = "/api/runtime"
MODELS = "/api/config/resources/llm.model"
SUMMARY = "/api/logs/analytics/summary"
PRICES = "/papaia/prices"
ROUTES = frozenset({("GET", RUNTIME), ("GET", MODELS), ("GET", PRICES), ("POST", SUMMARY)})
_PRICES_FORMAT = "papaia.model-prices/1"

# The attribute of a request log record that holds the model name the caller asked for.
_MODEL_ATTRIBUTE = "agw.ai.original_model"
_DAY_SECONDS = 86_400
# What reading a value of an unexpected kind raises (a broken address, an infinite number).
_MALFORMED = (KeyError, TypeError, ValueError, AttributeError, OverflowError)
# What the analytics route answers, with status 500, on a gateway without a log database.
_NO_LOG = "request log storage is not running"

# The core's names for the two speech models; the listener does not say what a speech route is.
_SPEECH_MODES = {"voice-stt": "audio_transcription", "voice-tts": "audio_speech"}
# The provider formats that name a model's type.
_FORMAT_MODES = (("embeddings", "embedding"), ("rerank", "rerank"), ("completions", "chat"))

# The setting that holds the read key; named in the messages through a placeholder.
KEY_SETTING = "AGENTGATEWAY_MANAGER_READ_KEY"
NO_KEY = N_("%(setting)s is not set, so the manager cannot read from agentgateway.")
KEY_REFUSED = N_(
    "agentgateway refused the read key. Check %(setting)s; agentgateway and the manager read "
    "it at start, so both need a restart after a change."
)
NOT_REACHABLE = N_("agentgateway is not reachable at %(where)s (%(error)s).")
REJECTED = N_("agentgateway answered with %(detail)s.")
UNREADABLE = N_("agentgateway sent an answer the manager could not read.")
NO_USAGE_DATA = N_(
    "There are no usage figures: agentgateway is not recording requests in a database."
)


class AgentgatewayError(GatewayError):
    """agentgateway could not be read."""


class AgentgatewayUnavailable(AgentgatewayError):  # noqa: N818 - a state of the gateway
    """agentgateway cannot be used: not reachable, no key, or the key is refused."""


class AgentgatewayRejected(AgentgatewayError):  # noqa: N818 - an answer, not a failure of ours
    """agentgateway answered, but not with something usable."""


class NoUsageData(AgentgatewayError):  # noqa: N818 - a state of the gateway
    """agentgateway keeps no request log."""


def public_ui_url(config_dir: str) -> str:
    """The address of agentgateway's own UI in the browser, or "" when the stack names none."""
    env = load_env_file(Path(config_dir) / ".env")
    value = env.get("AGENTGATEWAY_PUBLIC_URL", "").strip()
    return value.rstrip("/") + "/ui" if SAFE_URL.match(value) else ""


class AgentgatewayClient:
    def __init__(
        self,
        url: str,
        key: str,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        verify: ssl.SSLContext | bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base = url.rstrip("/")
        self._key = key
        self._client = httpx.AsyncClient(
            base_url=self._base, timeout=timeout, verify=verify, transport=transport
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> AgentgatewayClient:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def _send(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        if (method, path) not in ROUTES:
            raise ValueError(f"{method} {path} is not a read route of this client")
        if not self._key:
            raise AgentgatewayUnavailable(NO_KEY, {"setting": KEY_SETTING})
        try:
            response = await self._client.request(
                method, path, json=body, headers={"Authorization": f"Bearer {self._key}"}
            )
        except httpx.HTTPError as exc:
            # The exception text can carry the full URL; the host is enough to act on.
            target = httpx.URL(self._base)
            where = f"{target.host}:{target.port}" if target.port else str(target.host)
            raise AgentgatewayUnavailable(
                NOT_REACHABLE, {"where": where, "error": type(exc).__name__}
            ) from exc
        if response.status_code in (401, 403):
            raise AgentgatewayUnavailable(KEY_REFUSED, {"setting": KEY_SETTING})
        if response.status_code == 500 and path == SUMMARY and _NO_LOG in response.text:
            raise NoUsageData(NO_USAGE_DATA)
        if response.status_code == 404 and path == PRICES:
            return None
        if response.status_code >= 300:
            # The status alone: an error body of this listener may quote its configuration.
            raise AgentgatewayRejected(REJECTED, {"detail": f"HTTP {response.status_code}"})
        try:
            return response.json()
        except ValueError as exc:
            raise AgentgatewayRejected(UNREADABLE) from exc

    async def runtime(self) -> dict[str, Any]:
        """`GET /api/runtime`: the gateway's version and whether it applied its configuration."""
        body = await self._send("GET", RUNTIME)
        if not isinstance(body, dict):
            raise AgentgatewayRejected(UNREADABLE)
        return body

    async def models(self) -> list[Any]:
        """`GET /api/config/resources/llm.model`: one resource per configured model."""
        body = await self._send("GET", MODELS)
        resources = body.get("resources") if isinstance(body, dict) else None
        if not isinstance(resources, list):
            raise AgentgatewayRejected(UNREADABLE)
        return resources

    async def prices(self) -> dict[str, Any] | None:
        """`GET /papaia/prices`: the price per million tokens of every served name that has one.
        None where there is no such route, which is a core before prices or a stack without
        any."""
        body = await self._send("GET", PRICES)
        if body is None:
            return None
        if not isinstance(body, dict) or body.get("format") != _PRICES_FORMAT:
            raise AgentgatewayRejected(UNREADABLE)
        return body

    async def summary(self, start: date, end: date) -> list[Any]:
        """The request log added up per UTC day and requested model, from `start` to `end`,
        both included. Days without a request are left out."""
        body = await self._send(
            "POST",
            SUMMARY,
            {
                "timeRange": {"from": _instant(start), "to": _instant(end + timedelta(days=1))},
                # Buckets count from `from`, so these are whole UTC days.
                "bucketSeconds": _DAY_SECONDS,
                "groupBy": [{"field": "attributes", "key": _MODEL_ATTRIBUTE}],
            },
        )
        buckets = body.get("buckets") if isinstance(body, dict) else None
        if not isinstance(buckets, list):
            raise AgentgatewayRejected(UNREADABLE)
        return buckets


def _instant(day: date) -> str:
    return datetime.combine(day, time(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _host(params: Mapping[str, Any]) -> str:
    """The host a model is served from: of `baseUrl`, else of `hostOverride` (`host:port`)."""
    base = _text(params.get("baseUrl"))
    if base:
        return urlparse(base).hostname or ""
    override = _text(params.get("hostOverride"))
    return (urlparse(f"//{override}").hostname or "") if override else ""


def _entry_of(resource: object) -> ModelEntry | None:
    """One model of the listing. Only these fields are read: `params` can hold the provider's
    key."""
    value = resource.get("value") if isinstance(resource, dict) else None
    if not isinstance(value, dict):
        return None
    name = _text(value.get("name"))
    if not name:
        return None
    params = value.get("params")
    params = params if isinstance(params, dict) else {}
    provider = value.get("provider")
    formats: set[str] = set()
    referenced = False
    if isinstance(provider, str):
        provider_name = provider.lower()
    elif isinstance(provider, dict) and isinstance(provider.get("custom"), dict):
        provider_name = "custom"
        listed = provider["custom"].get("formats")
        formats = {
            _text(item.get("type"))
            for item in (listed if isinstance(listed, list) else [])
            if isinstance(item, dict)
        }
    elif isinstance(provider, dict) and _text(provider.get("reference")):
        # A shared provider, which the listener does not serve.
        provider_name, referenced = _text(provider.get("reference")), True
    else:
        provider_name = ""
    host = _host(params)
    mode = _SPEECH_MODES.get(name) or next(
        (label for kind, label in _FORMAT_MODES if kind in formats), ""
    )
    return ModelEntry(
        name=name,
        provider=provider_name,
        host=host,
        mode=mode,
        address_unknown=referenced and not host,
    )


def parse_models(resources: list[Any]) -> tuple[ModelEntry, ...]:
    """One entry per configured model, by name."""
    found = [entry for entry in map(_entry_of, resources) if entry is not None]
    return tuple(sorted(found, key=lambda entry: entry.name.casefold()))


def _int(value: object) -> int:
    return int(value) if isinstance(value, int | float) else 0


def _amount(value: object) -> float | None:
    """A price of the prices document: a decimal in a string."""
    if not isinstance(value, str | int | float) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if 0 <= number < float("inf") else None


def priced_catalog(
    catalog: tuple[ModelEntry, ...], models: Mapping[str, Any]
) -> tuple[ModelEntry, ...]:
    """The catalog with the prices of the document; a name that is absent has no price, which
    is not the same as a price of 0."""
    found = []
    for entry in catalog:
        price = models.get(entry.name)
        if isinstance(price, dict):
            entry = replace(
                entry,
                input_per_million=_amount(price.get("input")),
                output_per_million=_amount(price.get("output")),
            )
        found.append(entry)
    return tuple(found)


def parse_summary(
    buckets: list[Any], start: date, end: date, served: set[str]
) -> dict[str, dict[date, Metrics]]:
    """Usage per model name and day.

    A request without a model name (a listing of the models, a refused key) is nobody's usage.
    Neither is a name the gateway does not serve and never answered: callers type those.
    """
    usage: dict[str, dict[date, Metrics]] = {}
    answered: set[str] = set()
    for bucket in buckets:
        if not isinstance(bucket, dict):
            continue
        group = bucket.get("group")
        name = _text(group.get(_MODEL_ATTRIBUTE)) if isinstance(group, dict) else ""
        try:
            day = datetime.fromisoformat(str(bucket.get("start"))).astimezone(UTC).date()
        except ValueError:
            continue
        if not name or not start <= day <= end:
            continue
        cost = bucket.get("cost")
        metrics = Metrics(
            prompt_tokens=_int(bucket.get("inputTokens")),
            completion_tokens=_int(bucket.get("outputTokens")),
            spend=float(cost) if isinstance(cost, int | float) else 0.0,
            requests=_int(bucket.get("requests")),
            failed=_int(bucket.get("errors")),
        )
        if metrics.requests > metrics.failed:
            answered.add(name)
        days = usage.setdefault(name, {})
        days[day] = days.get(day, ZERO) + metrics
    return {name: days for name, days in usage.items() if name in served or name in answered}


class AgentgatewayBackend:
    """`ModelBackend` for agentgateway."""

    def __init__(
        self,
        url: str,
        key: str,
        *,
        verify: ssl.SSLContext | bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._url = url
        self._key = key
        self._verify = verify
        self._transport = transport

    def _client(self) -> AgentgatewayClient:
        return AgentgatewayClient(
            self._url, self._key, verify=self._verify, transport=self._transport
        )

    async def snapshot(self, start: date, end: date) -> Snapshot:
        if not self._key:
            # Nothing can be read without the key, so nobody is asked.
            return Snapshot(problem=Problem(NO_KEY, {"setting": KEY_SETTING}))
        async with self._client() as client:
            runtime, models, buckets, prices = await asyncio.gather(
                client.runtime(),
                client.models(),
                client.summary(start, end),
                client.prices(),
                return_exceptions=True,
            )
        for outcome in (models, buckets, runtime, prices):
            if isinstance(outcome, BaseException) and not isinstance(outcome, GatewayError):
                raise outcome
        if isinstance(models, BaseException):
            assert isinstance(models, GatewayError)
            return Snapshot(problem=models.problem)
        assert isinstance(models, list)
        try:
            catalog = parse_models(models)
        except _MALFORMED:
            return Snapshot(problem=Problem(UNREADABLE))
        listed, currency = False, ""
        unread = isinstance(prices, BaseException)
        if isinstance(prices, dict):
            priced = prices.get("models")
            if isinstance(priced, dict):
                catalog, listed = priced_catalog(catalog, priced), True
                currency = _text(prices.get("currency"))
        stale = False
        if isinstance(runtime, dict):
            reload = runtime.get("configReload")
            stale = isinstance(reload, dict) and reload.get("synchronized") is False
        if isinstance(buckets, BaseException):
            assert isinstance(buckets, GatewayError)
            return Snapshot(
                catalog=catalog, usage_problem=buckets.problem, config_stale=stale,
                prices_listed=listed, prices_unread=unread, currency=currency,
            )
        assert isinstance(buckets, list)
        served = {entry.name for entry in catalog}
        try:
            usage = parse_summary(buckets, start, end, served)
        except _MALFORMED:
            return Snapshot(
                catalog=catalog, usage_problem=Problem(UNREADABLE), config_stale=stale,
                prices_listed=listed, prices_unread=unread, currency=currency,
            )
        return Snapshot(
            catalog=catalog, usage=usage, config_stale=stale,
            prices_listed=listed, prices_unread=unread, currency=currency,
        )

    async def deployments(self) -> tuple[ModelEntry, ...]:
        async with self._client() as client:
            resources = await client.models()
        try:
            return parse_models(resources)
        except _MALFORMED as exc:
            raise AgentgatewayRejected(UNREADABLE) from exc
