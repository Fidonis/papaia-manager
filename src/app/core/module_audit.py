"""The audit rows of one module, read from papaia-audit for auditors (`/audit/modules/<id>`).

A module links its line "Audit log (in Manager)" to `/audit?module=<id>` (kit admin map,
entry `audit_log`, `filter: module`), which leads to that page. The rows are the
`papaia.audit/1` events papaia-audit holds for the module's audit source -- not the
manager's own log, which records only what the manager did. The manager only shows what
papaia-audit answers to the signed-in auditor:

* The person's session token is exchanged for exactly the audience `papaia-audit` with the
  manager's client (as for the permission report, `app.core.access_report`). The exchanged
  token serves the one call and is dropped right after it.
* The call is `GET /v1/events?source=<source>` over mutual TLS with the manager's platform
  client certificate. Without a ticket papaia-audit answers pseudonymously: every person
  as `P-XXXXXXXX`, no client address. No person filter is offered here.
* An answer is used only when it is what was asked for: JSON of `papaia.audit/1`, at most
  one page, every row of the requested source. Anything else is `Unavailable` and nothing
  of it is shown. A refusal (403) is `Refused` with papaia-audit's own message and hint.
"""
from __future__ import annotations

import json
import logging
import re
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from papaia_kit.exchange import ExchangeError

from app.core.access_report import Exchanger, Refused, Unavailable, problem_of

logger = logging.getLogger(__name__)

AUDIENCE = "papaia-audit"
EVENTS_PATH = "/v1/events"
FORMAT = "papaia.audit/1"
# Module id (as the kit's admin map passes it) -> audit source of its rows.
MODULE_SOURCES: Mapping[str, str] = {
    "work": "papaia-work",
    "studio": "papaia-studio",
    "flow": "papaia-flow",
    "assistant": "papaia-assist",
    "data": "papaia-data",
}
PAGE_SIZE = 50
MAX_ANSWER_BYTES = 4 * 1024 * 1024
TIMEOUT_SECONDS = 15.0
DEADLINE_SECONDS = 30.0
# The fields shown; every other field of a row is left out.
FIELDS = (
    "time", "event", "operation", "effect", "result", "error_code", "sub", "identity_kind",
    "azp", "catalog_id", "correlation_id",
)  # fmt: skip
_MAX_FIELD = 256
PAGE_TOKEN = re.compile(r"\A[0-9]{1,16}\.[a-z0-9][a-z0-9-]{0,62}\.[0-9]{1,19}\Z")

# One GET: (url, headers) -> (status, content type, body). Raises OSError, ssl.SSLError or
# httpx.HTTPError when there is no complete answer.
Get = Callable[[str, Mapping[str, str]], tuple[int, str, bytes]]


@dataclass(frozen=True)
class Page:
    """One page of rows, newest first, and the token of the next page (None: the last)."""

    source: str
    rows: tuple[dict[str, str | None], ...]
    next_page_token: str | None


def source_of(module: str) -> str | None:
    """The audit source of a module id, None for an unknown one."""
    return MODULE_SOURCES.get(module)


def _row(raw: object, source: str) -> dict[str, str | None]:
    if not isinstance(raw, dict) or raw.get("source") != source:
        raise ValueError("row of another source")
    row: dict[str, str | None] = {}
    for name in FIELDS:
        value = raw.get(name)
        if value is not None and not (isinstance(value, str) and len(value) <= _MAX_FIELD):
            raise ValueError(f"field {name}")
        row[name] = value
    return row


def parse_page(body: bytes, source: str) -> Page:
    """The answer of `GET /v1/events`, or ValueError when it is not one page of `source`."""
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ValueError("not json") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise ValueError("not papaia.audit/1")
    events, token = doc.get("events"), doc.get("next_page_token")
    if not isinstance(events, list) or len(events) > PAGE_SIZE:
        raise ValueError("events")
    if token is not None and not (isinstance(token, str) and PAGE_TOKEN.match(token)):
        raise ValueError("page token")
    if doc.get("pseudonymous") is not True:
        raise ValueError("not pseudonymous")
    return Page(source, tuple(_row(e, source) for e in events), token)


def _media(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


class ModuleAuditService:
    """Reads one page per call with the auditor's own exchanged token."""

    def __init__(self, *, exchange: Exchanger, get: Get, base_url: str) -> None:
        self._exchange = exchange
        self._get = get
        self._url = base_url.rstrip("/") + EVENTS_PATH

    def page(
        self, subject_token: str, source: str, page_token: str | None, correlation_id: str
    ) -> Page:
        """The newest rows of `source` (after `page_token`); raises Refused or Unavailable."""
        if source not in MODULE_SOURCES.values():
            raise ValueError("unknown source")
        if page_token is not None and not PAGE_TOKEN.match(page_token):
            raise ValueError("page token")
        query = {"source": source, "limit": str(PAGE_SIZE)}
        if page_token is not None:
            query["page_token"] = page_token
        try:
            token = self._exchange.exchange(subject_token, AUDIENCE, correlation_id=correlation_id)
        except ExchangeError as exc:
            logger.warning(
                "module audit: token exchange failed (%s), correlation id %s",
                exc.reason,
                correlation_id,
            )
            raise Unavailable("exchange") from None
        headers = {**token.headers(), "Accept": "application/json, application/problem+json"}
        try:
            status, content_type, raw = self._get(f"{self._url}?{urlencode(query)}", headers)
        except (OSError, ssl.SSLError, httpx.HTTPError):
            logger.warning(
                "module audit: papaia-audit not reachable, correlation id %s", correlation_id
            )
            raise Unavailable("unreachable") from None
        finally:
            # The exchanged token serves this one call; nothing keeps it for the next one.
            self._exchange.forget(token.sub)
            del token, headers
        return self._answer(status, content_type, raw, source, correlation_id)

    @staticmethod
    def _answer(status: int, content_type: str, raw: bytes, source: str, cid: str) -> Page:
        if status == 403:  # noqa: PLR2004 - the refusal of papaia-audit
            found = problem_of(raw)
            if found is None:
                raise Unavailable("answer")
            raise Refused(*found)
        if status != 200:  # noqa: PLR2004
            logger.warning("module audit: papaia-audit answered %s, correlation id %s", status, cid)
            found = problem_of(raw)
            message, hint = (found[0], found[1]) if found else (None, None)
            raise Unavailable("status", message=message, hint=hint)
        if _media(content_type) != "application/json" or len(raw) > MAX_ANSWER_BYTES:
            raise Unavailable("answer")
        try:
            return parse_page(raw, source)
        except ValueError as exc:
            logger.warning(
                "module audit: unusable answer of papaia-audit (%s), correlation id %s", exc, cid
            )
            raise Unavailable("answer") from None


def get_with(
    client: Callable[[], httpx.Client],
    *,
    deadline_seconds: float = DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Get:
    """`GET` with a client from `client`: no redirect, size-limited, with a total deadline."""

    def get(url: str, headers: Mapping[str, str]) -> tuple[int, str, bytes]:
        give_up = clock() + deadline_seconds
        with (
            client() as http,
            http.stream("GET", url, headers=dict(headers), follow_redirects=False) as response,
        ):
            received = bytearray()
            for chunk in response.iter_bytes():
                received.extend(chunk)
                if len(received) > MAX_ANSWER_BYTES or clock() > give_up:
                    raise OSError("answer too large or too slow")
            return response.status_code, response.headers.get("content-type", ""), bytes(received)

    return get


def mtls_get(*, ca_file: str, cert_file: str, key_file: str) -> Get:
    """`get_with` over mutual TLS with the manager's platform client certificate."""

    def client() -> httpx.Client:
        context = ssl.create_default_context(cafile=ca_file)
        context.load_cert_chain(cert_file, key_file)
        return httpx.Client(
            verify=context, timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=False
        )

    return get_with(client)


def row_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row for the page: the time without its milliseconds and zone, the tone of its
    result's badge (`allowed` is a success, any other result an error), the rest as given."""
    shown = dict(row)
    moment = row.get("time")
    if isinstance(moment, str) and len(moment) >= 19:  # noqa: PLR2004
        shown["time"] = moment[:10] + " " + moment[11:19]
    shown["result_tone"] = "success" if row.get("result") == "allowed" else "error"
    return shown
