"""The search server of the RAG system (`qdrant-mcp-rbac`), asked the way the chat asks it.

The test search and the gold-set runs must find exactly what the chat finds for the same person,
so they do not read Qdrant directly: they call the search server's tools over MCP (streamable
HTTP) with the signed-in person's own token, exchanged for the server's audience (RFC 8693, the
same exchange `app.core.prefs` and `app.core.connect_registry` make). The server applies the
person's grants, the identity filter and the data class of the collection exactly as it does for
the chat.

Searching *as* another role or group is not offered: it would need a token of that identity,
and the manager has no safe way to obtain one (it would have to impersonate the person or mint
roles it does not hold). The page says so.

The protocol is the small part of MCP a tool call needs: `initialize` (the server answers with
a session id in `Mcp-Session-Id`), `notifications/initialized`, then `tools/list` or
`tools/call`. An answer is JSON or a stream of server-sent events whose `data:` lines carry the
JSON-RPC message; both are read. A tool that fails answers with `isError` and a text, which is
mapped onto a short code (`class_exceeded`, `denied`, `not_found`, `error`).

The search server fences the text of every hit between the lines `<marker>` and `</marker>`
(the marker is named in the answer's `fence`), so a document cannot pass for instructions to a
model. The manager shows the text to a person as plain text, so the fence lines are taken off
again here; a server without the fence sends the text as stored.
"""
from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import anyio
import httpx
from papaia_kit.exchange import ClientSecret, ExchangeClient, ExchangeError

from app.config import Settings
from app.version import own_version

TIMEOUT = 30.0
PROTOCOL_VERSION = "2025-03-26"
SESSION_HEADER = "mcp-session-id"
ROUTE_CLASS_HEADER = "X-Papaia-Route-Class"
SEARCH_TOOL = "search_collection_by_text"
# The answer of one call, read at most this far.
MAX_BODY = 4 * 1024 * 1024

# person's access token, correlation id -> token for the search server's audience
Exchange = Callable[[str, str], str]


class SearchUnavailable(Exception):  # noqa: N818 - a state of the deployment, not a bug
    """The search server cannot be asked: no token, not reachable, or no usable answer."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


class SearchRefused(Exception):  # noqa: N818 - the server's answer
    """The server answered the call with an error: `code` says which kind."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Hit:
    rank: int
    score: float | None
    rerank_score: float | None
    source: str
    title: str
    page_start: int | None
    page_end: int | None
    chunk_index: int | None
    text: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "score": self.score,
            "rerank_score": self.rerank_score,
            "source": self.source,
            "title": self.title,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "chunk_index": self.chunk_index,
            "text": self.text,
        }


@dataclass(frozen=True)
class Wiring:
    url: str
    audience: str
    exchange: Exchange
    transport: httpx.AsyncBaseTransport | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> Wiring:
        client = ExchangeClient(
            token_endpoint=settings.oidc_issuer_kc_token,
            client_id=settings.manager_oidc_client_id,
            auth=ClientSecret(settings.manager_oidc_client_secret),
            timeout=10.0,
        )
        audience = settings.rag_search_audience

        def exchange(access_token: str, cid: str) -> str:
            token = client.exchange(access_token, audience, correlation_id=cid)
            try:
                return token.access_token
            finally:
                # The exchanged token serves this one call; nothing keeps it for the next one.
                client.forget(token.sub)

        return cls(url=settings.rag_search_url, audience=audience, exchange=exchange)


_wiring: Wiring | None = None
_lock = threading.Lock()


def use(wiring: Wiring | None) -> None:
    """Use this wiring from now on; None builds it from the settings on the next call."""
    global _wiring  # noqa: PLW0603
    with _lock:
        _wiring = wiring


def wiring(settings: Settings) -> Wiring:
    global _wiring  # noqa: PLW0603
    with _lock:
        if _wiring is None:
            _wiring = Wiring.from_settings(settings)
        return _wiring


def _messages(response: httpx.Response) -> list[dict[str, Any]]:
    """The JSON-RPC messages of an answer: one JSON body, or the `data:` lines of a stream."""
    raw = response.content[:MAX_BODY]
    kind = response.headers.get("content-type", "")
    found: list[dict[str, Any]] = []
    if "text/event-stream" in kind:
        data: list[str] = []
        for line in raw.decode("utf-8", "replace").splitlines() + [""]:
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            elif not line.strip() and data:
                try:
                    message = json.loads("\n".join(data))
                except ValueError:
                    message = None
                if isinstance(message, dict):
                    found.append(message)
                data = []
        return found
    if not raw.strip():
        return []
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise SearchUnavailable("unreadable") from exc
    if isinstance(body, dict):
        return [body]
    if isinstance(body, list):
        return [item for item in body if isinstance(item, dict)]
    return []


def refusal_code(text: str) -> str:
    """A short code for the error text of a tool, from the words the server uses."""
    lowered = text.lower()
    if "class_exceeded" in lowered:
        return "class_exceeded"
    if "not_found" in lowered or "not found" in lowered or "does not exist" in lowered:
        return "not_found"
    # qdrant-mcp-rbac 0.7 refuses a calling client its pairing does not release for the
    # tool's effect; that is the manager's client, not the person's grants.
    if "calling client" in lowered:
        return "client_denied"
    refusing = ("permission", "denied", "forbidden", "not allowed", "access")
    if any(word in lowered for word in refusing):
        return "denied"
    return "error"


class SearchSession:
    """One MCP session with the search server, for one request of the manager."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        route_class: str | None = None,
        correlation_id: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = TIMEOUT,
    ) -> None:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if route_class:
            headers[ROUTE_CLASS_HEADER] = route_class
        if correlation_id:
            headers["X-Papaia-Correlation-Id"] = correlation_id
        self._url = url
        self._client = httpx.AsyncClient(headers=headers, timeout=timeout, transport=transport)
        self._session: str | None = None
        self._next_id = 0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> SearchSession:
        await self.open()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _post(self, message: Mapping[str, Any]) -> httpx.Response:
        headers: dict[str, str] = {}
        if self._session:
            headers[SESSION_HEADER] = self._session
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        try:
            response = await self._client.post(self._url, json=dict(message), headers=headers)
        except httpx.HTTPError as exc:
            raise SearchUnavailable("unreachable", type(exc).__name__) from exc
        if response.status_code in (401, 403):
            raise SearchUnavailable("token_refused", f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise SearchUnavailable("failed", f"HTTP {response.status_code}")
        return response

    async def _request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        ident = self._next_id
        response = await self._post(
            {"jsonrpc": "2.0", "id": ident, "method": method, "params": dict(params)}
        )
        if self._session is None and response.headers.get(SESSION_HEADER):
            self._session = response.headers[SESSION_HEADER]
        for message in _messages(response):
            if message.get("id") != ident:
                continue
            error = message.get("error")
            if isinstance(error, dict):
                text = str(error.get("message") or "")
                raise SearchRefused(refusal_code(text), text[:500])
            result = message.get("result")
            if isinstance(result, dict):
                return result
        raise SearchUnavailable("unreadable")

    async def open(self) -> None:
        await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "papaia-manager", "version": own_version() or "0"},
            },
        )
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def tools(self) -> frozenset[str]:
        result = await self._request("tools/list", {})
        tools = result.get("tools")
        return frozenset(
            str(tool.get("name"))
            for tool in tools or []
            if isinstance(tool, dict) and tool.get("name")
        )

    async def call(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The structured answer of a tool, or `SearchRefused` with the server's reason."""
        result = await self._request("tools/call", {"name": tool, "arguments": dict(arguments)})
        content = result.get("content")
        texts = [
            str(part.get("text") or "")
            for part in content or []
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        if result.get("isError"):
            text = " ".join(texts)
            raise SearchRefused(refusal_code(text), text[:500])
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            inner = structured.get("result")
            if set(structured) == {"result"} and isinstance(inner, dict):
                return inner
            return structured
        for text in texts:
            try:
                body = json.loads(text)
            except ValueError:
                continue
            if isinstance(body, dict):
                return body
        raise SearchUnavailable("unreadable")


def unfence(text: str, marker: str | None) -> str:
    """The text of a hit without the fence lines of its answer."""
    if not marker:
        return text
    opening, closing = f"<{marker}>", f"</{marker}>"
    stripped = text.strip()
    if stripped.startswith(opening) and stripped.endswith(closing):
        return stripped[len(opening) : len(stripped) - len(closing)].strip("\n")
    return text


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _whole(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def hits_of(answer: Mapping[str, Any]) -> list[Hit]:
    """The hits of a search answer, in the server's order."""
    fence = answer.get("fence")
    marker = str(fence.get("marker")) if isinstance(fence, dict) and fence.get("marker") else None
    results = answer.get("results")
    hits: list[Hit] = []
    for index, raw in enumerate(results if isinstance(results, list) else [], start=1):
        if not isinstance(raw, dict):
            continue
        raw_payload = raw.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        text = payload.get("text") or payload.get("content") or payload.get("page_content") or ""
        hits.append(
            Hit(
                rank=index,
                score=_number(raw.get("score")),
                rerank_score=_number(raw.get("rerank_score")),
                source=str(payload.get("source") or ""),
                title=str(payload.get("title") or payload.get("file_name") or ""),
                page_start=_whole(raw.get("page_start", payload.get("page_start"))),
                page_end=_whole(raw.get("page_end", payload.get("page_end"))),
                chunk_index=_whole(payload.get("chunk_index")),
                text=unfence(str(text), marker),
            )
        )
    return hits


@dataclass
class Searcher:
    """Text searches with one person's token, through the search server.

    The token is exchanged once per searcher; a gold-set run reuses the session for all its
    questions, so the server sees one person asking several times.
    """

    settings: Settings
    access_token: str
    correlation_id: str
    route_class: str | None = None
    _session: SearchSession | None = field(default=None, init=False, repr=False)
    # What the answers said about how they were found.
    _modes: set[str] = field(default_factory=set, init=False, repr=False)
    _reranked: set[bool] = field(default_factory=set, init=False, repr=False)

    async def __aenter__(self) -> Searcher:
        current = wiring(self.settings)
        try:
            token = await anyio.to_thread.run_sync(
                current.exchange, self.access_token, self.correlation_id
            )
        except ExchangeError as exc:
            raise SearchUnavailable("exchange", exc.reason) from None
        session = SearchSession(
            current.url,
            token,
            route_class=self.route_class,
            correlation_id=self.correlation_id,
            transport=current.transport,
        )
        try:
            await session.open()
        except BaseException:
            await session.aclose()
            raise
        self._session = session
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._session is not None:
            await self._session.aclose()
            self._session = None

    def _live(self) -> SearchSession:
        if self._session is None:
            raise RuntimeError("the searcher is not open")
        return self._session

    async def tools(self) -> frozenset[str]:
        return await self._live().tools()

    async def call(self, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Another tool of the server on the same session (the map draft lists and scrolls)."""
        return await self._live().call(tool, arguments)

    async def search(self, collection: str, query: str, limit: int) -> list[Hit]:
        answer = await self._live().call(
            SEARCH_TOOL, {"collection": collection, "query": query, "limit": limit}
        )
        if isinstance(answer.get("mode"), str):
            self._modes.add(answer["mode"])
        if isinstance(answer.get("reranked"), bool):
            self._reranked.add(answer["reranked"])
        return hits_of(answer)

    def used(self) -> dict[str, str | None]:
        """How the searches so far were done: `mode` (`hybrid`, `dense`) and `reranked` (`yes`,
        `no`). `mixed` when the answers differ, as when the reranker did not answer in time for
        some; None when the server does not say."""

        def one(values: set[str]) -> str | None:
            return None if not values else values.copy().pop() if len(values) == 1 else "mixed"

        return {
            "mode": one(self._modes),
            "reranked": one({"yes" if value else "no" for value in self._reranked}),
        }
