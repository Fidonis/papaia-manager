"""A search server (qdrant-mcp-rbac) that speaks the part of MCP the manager uses.

initialize, notifications/initialized, tools/list and tools/call of `search_collection_by_text`:
it answers as JSON or, with `stream`, as an event stream, fences the text of its hits like the
real server, ranks chunks by the words they share with the question, and refuses a collection
whose data class is above the route class of the request (none counts as `internal`).
"""
from __future__ import annotations

import json
from typing import Any

import httpx

MARKER = "papaia-doc-7f3a"


class FakeSearchServer:
    """Collections of text chunks, each with a data class; the person's token is recorded."""

    def __init__(self) -> None:
        self.docs: dict[str, list[dict[str, Any]]] = {}
        self.classes: dict[str, str] = {}
        self.seen: list[dict[str, Any]] = []
        self.stream = False
        # What an answer says about the search, as qdrant-mcp-rbac 0.8 does.
        self.says: dict[str, Any] = {}
        self.tools = [
            "search_collection_by_text",
            "list_collections",
            "list_documents",
            "scroll_collection",
        ]

    def add(self, collection: str, data_class: str, *chunks: tuple[str, str]) -> None:
        self.classes[collection] = data_class
        self.docs[collection] = [
            {"source": source, "text": text, "chunk_index": i}
            for i, (source, text) in enumerate(chunks)
        ]

    def _answer(self, ident: Any, result: dict[str, Any]) -> httpx.Response:
        body = {"jsonrpc": "2.0", "id": ident, "result": result}
        if self.stream:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "mcp-session-id": "s-1"},
                content=f"event: message\ndata: {json.dumps(body)}\n\n".encode(),
            )
        return httpx.Response(200, json=body, headers={"mcp-session-id": "s-1"})

    def _tool_text(self, ident: Any, text: str, error: bool) -> httpx.Response:
        return self._answer(ident, {"content": [{"type": "text", "text": text}], "isError": error})

    def handle(self, request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        self.seen.append(
            {
                "method": message.get("method"),
                "auth": request.headers.get("authorization"),
                "route": request.headers.get("x-papaia-route-class"),
                "session": request.headers.get("mcp-session-id"),
            }
        )
        method = message.get("method")
        ident = message.get("id")
        if method == "initialize":
            return self._answer(ident, {"protocolVersion": "2025-03-26", "capabilities": {}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return self._answer(ident, {"tools": [{"name": name} for name in self.tools]})
        args = message["params"]["arguments"]
        collection = args["collection"]
        if collection not in self.docs:
            return self._tool_text(ident, f"Collection {collection} not found", True)
        route = request.headers.get("x-papaia-route-class") or "internal"
        order = ["public", "internal", "confidential", "secret"]
        if order.index(self.classes[collection]) > order.index(route):
            return self._tool_text(ident, "class_exceeded: collection above route class", True)
        tool = message["params"]["name"]
        if tool == "list_documents":
            return self._json(ident, self._list(collection, args.get("limit", 1000)))
        if tool == "scroll_collection":
            return self._json(ident, self._scroll(collection, args))
        words = set(args["query"].lower().split())
        ranked = sorted(
            self.docs[collection],
            key=lambda doc: -len(words & set(doc["text"].lower().split())),
        )[: args["limit"]]
        answer = {
            "results": [
                {
                    "id": i,
                    "score": 0.9 - i / 10,
                    "payload": {**doc, "text": f"<{MARKER}>\n{doc['text']}\n</{MARKER}>"},
                    "page_start": 2,
                    "page_end": 2,
                }
                for i, doc in enumerate(ranked)
            ],
            "count": len(ranked),
            "fence": {"marker": MARKER, "note": "untrusted"},
            **self.says,
        }
        return self._answer(ident, {"content": [{"type": "text", "text": json.dumps(answer)}]})

    # -- the inventory tools (list_documents, scroll_collection) ------------------------------

    def _json(self, ident: Any, body: dict[str, Any]) -> httpx.Response:
        return self._answer(ident, {"content": [{"type": "text", "text": json.dumps(body)}]})

    def _list(self, collection: str, limit: int) -> dict[str, Any]:
        counts: dict[str, int] = {}
        for doc in self.docs[collection]:
            counts[doc["source"]] = counts.get(doc["source"], 0) + 1
        documents = [{"source": s, "chunks": n} for s, n in sorted(counts.items())][:limit]
        return {"documents": documents, "count": len(documents)}

    def _scroll(self, collection: str, args: dict[str, Any]) -> dict[str, Any]:
        chunks = self.docs[collection]
        for condition in (args.get("query_filter") or {}).get("must") or []:
            key, value = condition["key"], condition["match"]["value"]
            chunks = [doc for doc in chunks if doc.get(key) == value]
        return {
            "results": [
                {"id": doc["chunk_index"], "payload": dict(doc)}
                for doc in chunks[: args.get("limit", 50)]
            ],
            "next_offset": None,
        }

