"""An agentgateway manager listener that speaks just enough of its API, for the tests.

An in-memory fake behind `httpx.MockTransport`, in the shapes agentgateway 1.8 answers with: the
model resources of `/api/config/resources/llm.model`, the runtime state of `/api/runtime`, the
day buckets of `POST /api/logs/analytics/summary` and the prices the core adds at
`/papaia/prices`. It reproduces what the manager depends on:

* every route answers 401 to any bearer that is not `READ_KEY`;
* the listener serves these routes and nothing else, `/papaia/prices` only while `prices` is
  set (a core before prices, or a stack without any, answers 404);
* a day without requests has no bucket, and a request without a model name is in a bucket whose
  group value is null;
* without a log database the analytics route answers 500 with a sentence as its JSON body.

`requests` records every request as `(method, path, body)`. `down` makes every call fail at the
transport, `no_database` removes the request log, `stale` reports a configuration that was not
applied, `garbage` answers with something that is not JSON.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any

import httpx

READ_KEY = "sk-test-manager-read"
ATTRIBUTE = "agw.ai.original_model"
NO_LOG = "request log storage is not running (disabled, or no database configured)"

# Written into the configuration as text by one model: it must reach no page and no answer.
LITERAL_KEY = "sk-literal-provider-key"


def resource(name: str, provider: Any, **params: Any) -> dict[str, Any]:
    return {
        "kind": "llm.model",
        "id": name,
        "value": {"name": name, "provider": provider, "params": params},
        "source": "file",
    }


def custom(kind: str) -> dict[str, Any]:
    return {"custom": {"formats": [{"type": kind}]}}


def default_models() -> list[dict[str, Any]]:
    return [
        resource("gpt-4o-mini", "openAI", apiKey="$PROVIDER_KEY"),
        resource("chat-large", "gemini", model="vendor-large", apiKey=LITERAL_KEY),
        resource(
            "qwen-local", custom("completions"), model="qwen", baseUrl="http://localai:8080/v1"
        ),
        resource("bge-m3", custom("embeddings"), hostOverride="localai:8080"),
        resource("shared-model", {"reference": "hosted"}, model="gpt-4o"),
        resource("voice-stt", custom("completions"), baseUrl="http://voice:8000/v1"),
    ]


class FakeAgentgateway:
    def __init__(self, models: list[dict[str, Any]] | None = None) -> None:
        self.models = default_models() if models is None else models
        self.buckets: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str, Any]] = []
        self.down = False
        self.no_database = False
        self.stale = False
        self.garbage = False
        self.summary_status = 200
        self.prices: dict[str, dict[str, str]] | None = None
        self.currency = "USD"
        self.prices_status = 200
        self.transport = httpx.MockTransport(self._handle)

    def use(
        self,
        day: date,
        name: str | None,
        *,
        prompt: int = 0,
        completion: int = 0,
        cost: float = 0.0,
        ok: int = 0,
        failed: int = 0,
    ) -> None:
        self.buckets.append(
            {
                "start": f"{day.isoformat()}T00:00:00Z",
                "group": {ATTRIBUTE: name},
                "requests": ok + failed,
                "errors": failed,
                "inputTokens": prompt,
                "outputTokens": completion,
                "totalTokens": prompt + completion,
                "cost": cost,
            }
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.requests.append((request.method, path, body))
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if request.headers.get("authorization") != f"Bearer {READ_KEY}":
            return httpx.Response(401, text="unauthorized")
        if self.garbage:
            return httpx.Response(200, text="<html>")
        if (request.method, path) == ("GET", "/api/runtime"):
            return httpx.Response(
                200,
                json={
                    "build": {"version": "1.8.1"},
                    "configReload": {"synchronized": not self.stale, "lastError": None},
                },
            )
        if (request.method, path) == ("GET", "/api/config/resources/llm.model"):
            return httpx.Response(200, json={"resources": self.models})
        if (request.method, path) == ("GET", "/papaia/prices") and self.prices_status != 200:
            return httpx.Response(self.prices_status)
        if (request.method, path) == ("GET", "/papaia/prices") and self.prices is not None:
            return httpx.Response(
                200,
                json={
                    "format": "papaia.model-prices/1",
                    "currency": self.currency,
                    "models": self.prices,
                },
            )
        if (request.method, path) == ("POST", "/api/logs/analytics/summary"):
            if self.no_database:
                return httpx.Response(500, json=NO_LOG)
            if self.summary_status != 200:
                return httpx.Response(self.summary_status, json={"error": LITERAL_KEY})
            return httpx.Response(200, json=self._summary(body))
        return httpx.Response(404)

    def _summary(self, body: dict[str, Any]) -> dict[str, Any]:
        start, end = body["timeRange"]["from"], body["timeRange"]["to"]
        return {
            "timeRange": body["timeRange"],
            "bucketSeconds": body["bucketSeconds"],
            "buckets": [b for b in self.buckets if start <= b["start"] < end],
        }
