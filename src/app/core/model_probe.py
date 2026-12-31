"""The connection test of a model: one short request with invented text, before saving.

The caller has had the core `check` the same change first, so the address is one the core
accepts for this key. The core judges the address as it is written; what a name stands for is
looked up here, once, and the request goes to what was looked up. Nothing of the answer is shown
or logged: a provider may echo the key in an error body.
"""
from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import socket
import wave
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.qdrant import tls_verify
from app.i18n import gettext as _

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30.0
# Invented text: no data of the installation goes to a server that is only being tried.
_PROMPT = "Reply with the single word OK."
_SENTENCE = "The quick brown fox jumps over the lazy dog."
# Cloud metadata services with a unique local address; the core refuses the same ones.
_METADATA = frozenset(
    ipaddress.ip_address(a) for a in ("fd00:ec2::254", "fd20:ce::254", "fd00:c1::a9fe:a9fe")
)
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class Outcome:
    ok: bool
    message: str
    status: int | None = None


def _silence() -> bytes:
    """Half a second of silence as a WAV file, for a model that transcribes."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(16000)
        sound.writeframes(b"\x00\x00" * 8000)
    return buffer.getvalue()


def _request(type_: str, model: str) -> tuple[str, dict[str, Any]]:
    if type_ == "embedding":
        return "/embeddings", {"json": {"model": model, "input": _SENTENCE}}
    if type_ == "rerank":
        return "/rerank", {
            "json": {"model": model, "query": "fox", "documents": [_SENTENCE, "A grey wall."]}
        }
    if type_ == "speech":
        return "/audio/speech", {"json": {"model": model, "input": "OK.", "voice": "alloy"}}
    if type_ == "transcription":
        return "/audio/transcriptions", {
            "data": {"model": model},
            "files": {"file": ("silence.wav", _silence(), "audio/wav")},
        }
    return "/chat/completions", {
        "json": {"model": model, "messages": [{"role": "user", "content": _PROMPT}]}
    }


def _answered(type_: str, response: httpx.Response) -> bool:
    """Whether a 2xx answer looks like the model API, not a web page on the way to it."""
    if type_ == "speech":
        return "html" not in response.headers.get("content-type", "")
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict)


def _refusal(status: int) -> str:
    if status in (401, 403):
        return _("The server refused the key.")
    if status == 404:
        return _(
            "Nothing was found at this address, or the server does not know this model. "
            "Check the address (often it ends in v1) and the model name."
        )
    if status in (400, 422):
        return _("The server refused the request. Check the model name and the type.")
    if status == 429:
        return _("The provider limits requests at the moment. Try again later.")
    if 300 <= status < 400:
        return _("The server redirects. Enter the address it redirects to.")
    return _("The server failed (HTTP %(status)s).") % {"status": status}


def _as_address(host: str) -> Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        return None


def _no_model_server(address: Address) -> bool:
    """This host, its link, a group or a metadata service: never a model server."""
    mapped = getattr(address, "ipv4_mapped", None)
    return any(
        a.is_loopback or a.is_link_local or a.is_unspecified or a.is_multicast or a in _METADATA
        for a in (address, mapped)
        if a is not None
    )


async def _resolve(host: str) -> list[Address]:
    """The addresses `host` stands for, IPv4 first; none when it cannot be looked up."""
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return []
    addresses = [ipaddress.ip_address(info[4][0]) for info in found]
    return sorted(addresses, key=lambda a: a.version)


async def probe(
    *,
    url: str,
    type_: str,
    model: str,
    key: str,
    cafile: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Outcome:
    path, arguments = _request(type_, model)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    extensions: dict[str, Any] = {}
    try:
        target = httpx.URL(url.rstrip("/") + path)
        host = target.raw_host.decode("ascii")
        addresses = await _resolve(host)
        if not addresses:
            # Never left to the client: it would look the name up again, unchecked.
            return Outcome(False, _("The server could not be reached."))
        if any(map(_no_model_server, addresses)):
            return Outcome(
                False,
                _("This address points into the installation, where no model server can be."),
            )
        if _as_address(host) is None:
            # Looked up once: the name cannot stand for something else when the connection is
            # made. The certificate is still checked against the name.
            headers["Host"] = target.netloc.decode("ascii")
            extensions["sni_hostname"] = host
            target = target.copy_with(host=str(addresses[0]))
        async with httpx.AsyncClient(
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
            trust_env=False,
            verify=tls_verify(cafile),
            transport=transport,
        ) as client:
            response = await client.post(
                target, headers=headers, extensions=extensions, **arguments
            )
    except httpx.TimeoutException:
        return Outcome(False, _("The server did not answer in time."))
    except httpx.ConnectError as exc:
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return Outcome(False, _("The certificate of the server is not trusted."))
        return Outcome(False, _("The server could not be reached."))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, UnicodeError) as exc:
        # The exception's text can quote a header; its type says enough.
        logger.info("connection test of a model failed: %s", type(exc).__name__)
        return Outcome(False, _("The address could not be called."))
    status = response.status_code
    if not 200 <= status < 300:
        return Outcome(False, _refusal(status), status)
    if not _answered(type_, response):
        return Outcome(
            False,
            _(
                "The server answered, but not like a model API. Check the address (often it "
                "ends in v1)."
            ),
            status,
        )
    return Outcome(True, _("The connection works."), status)
