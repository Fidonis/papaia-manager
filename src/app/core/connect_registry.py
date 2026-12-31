"""The connection registry papaia Connect, as far as the ingest pages and the page "Service
credentials" (`app.routers.ui_service_accounts`) use it.

papaia Connect (core profile `connect`) keeps the credentials of target systems: stored
encrypted, handed over only sealed for one call, every use audited. Since papaia-connect 0.2.0
an administrator can add company accounts owned by a service account
(`service:<service account>`), and qdrant-ingest 1.3 reads its source credentials from there
when a secret field of a job says `${connect:<account>}`. The manager uses three routes of the
administrator API:

    GET    /api/v1/service-owned/accounts        the accounts of services, and the service
                                                 accounts that may own one
    POST   /api/v1/service-owned/accounts        add one (the credential goes in, never out)
    DELETE /api/v1/service-owned/accounts/<id>   remove one

and `GET /api/v1/targets` for the approved targets an account can belong to. The page "Targets
for credentials" (`app.routers.ui_connect_targets`) adds `POST /api/v1/targets` (propose),
`POST /api/v1/targets/<id>/approve` and `.../withdraw`.

Every call carries the signed-in person's own token, exchanged for the audience
`papaia-connect` with the manager's client (RFC 8693), over mutual TLS with the files of
`CONNECT_TLS_CA_FILE`, `CONNECT_TLS_CERT_FILE` and `CONNECT_TLS_KEY_FILE`. The registry's
certificates come from the platform CA, those of the audit rows (`AUDIT_TLS_*`) from the
separate ingest CA of papaia-audit, so neither can stand in for the other. While a file is
missing the manager is not connected with the registry (`connected`) and sends nothing, not
even the token exchange. Connect decides with the person's realm role `connect-admin`; the
manager holds no right of its own there. Keycloak exchanges the token only while the pairing
`papaia-manager` -> `papaia-connect` is active, and Connect accepts a person token only from
clients on its allow list (`CONNECT_PERSON_CLIENTS`), so the manager's client has to be on it.

A call that fails says at which step (`Reason`): the exchange, the connection, the TLS
handshake or the registry's answer. The log names the step and its cause, never a token or a
credential.

No answer of these routes carries a credential, and the one call that sends one (adding an
account) keeps it in memory for that call only: it is not logged, not audited and not part of
an exception.

The registry counts as present when the platform catalog lists its entry `connect`. A registry
that does not know the routes (before 0.2.0) answers 404, which reads as "not supported".
"""
from __future__ import annotations

import json
import logging
import re
import ssl
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx
from papaia_kit.correlation import CORRELATION_HEADER
from papaia_kit.errors import ErrorClass
from papaia_kit.exchange import ClientSecret, ExchangeClient, ExchangeError

from app.core.module_catalog import platform_catalog

if TYPE_CHECKING:
    from app.config import Settings

log = logging.getLogger(__name__)

AUDIENCE = "papaia-connect"
ENTRY = "connect"
ACCOUNTS_PATH = "/api/v1/service-owned/accounts"
TARGETS_PATH = "/api/v1/targets"
TIMEOUT = 10.0
MAX_BODY = 512 * 1024

# The registry's protocol of each source type of the ingester that can use an account.
PROTOCOLS: dict[str, str] = {"webdav": "webdav", "smb": "smb", "s3": "s3", "sftp": "sftp"}
# The registry's credential field each secret field of a source takes (the ingester's
# `catalog/connect.py`, VALUE_NAMES); an S3 access key id is the account's username.
SECRET_FIELDS: dict[str, str] = {
    "pass": "password",
    "key_file": "private_key",
    "secret_access_key": "secret_access_key",
}
# The service account the ingester reads its own accounts with, unless ai/rag/.env names
# another one (`QI_CONNECT_CLIENT_ID`).
DEFAULT_SERVICE_ACCOUNT = "svc-rag-ingest"

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,127}")
_CODE = re.compile(r"[A-Z][A-Z0-9-]{0,63}")

Reason = Literal[
    "not_connected",  # CONNECT_TLS_* not set, or a file is missing: nothing was sent
    "certificate",  # the files are there and cannot be used
    "unauthenticated",  # Keycloak no longer accepts the person's sign-in
    "not_paired",  # Keycloak refuses the exchange for this client and audience
    "exchange",  # the exchange failed for another reason (Keycloak down, client secret)
    "unreachable",  # no connection to the registry's address
    "tls",  # the TLS handshake failed
    "closed",  # the registry closed the connection without an answer
    "not_accepted",  # the registry refused the exchanged token
    # the registry's own refusals
    "no_role", "not_found", "unsupported", "invalid", "target_not_approved",
    "four_eyes", "state",
    "unavailable",  # no answer in time, or one of another shape
]  # fmt: skip
_REASONS: dict[str, Reason] = {
    "CONNECT-FORBIDDEN": "no_role",
    "CONNECT-NOT-ALLOWED": "no_role",
    "CONNECT-NOT-FOUND": "not_found",
    "CONNECT-INVALID": "invalid",
    "CONNECT-TARGET-NOT-APPROVED": "target_not_approved",
    "CONNECT-FOUR-EYES": "four_eyes",
    "CONNECT-STATE": "state",
}


class ConnectError(Exception):
    """The registry refused, could not be reached or answered in another shape."""

    def __init__(self, reason: Reason, code: str | None = None) -> None:
        super().__init__(reason)
        self.reason: Reason = reason
        self.code = code


@dataclass(frozen=True, slots=True)
class Target:
    id: str
    protocol: str
    host: str
    port: int | None
    kind: str
    state: str
    # Only in the list of targets, not in the target of an account.
    max_class: str = ""
    groups: tuple[str, ...] = ()
    tls: bool = True
    proposed_by: str = ""


@dataclass(frozen=True, slots=True)
class Account:
    """An account as the registry describes it: never a credential."""

    id: str
    label: str
    username: str
    path: str
    owner: str
    target: Target | None

    @property
    def service_account(self) -> str:
        return self.owner.removeprefix("service:") if self.owner.startswith("service:") else ""


@dataclass(frozen=True, slots=True)
class ServiceOwned:
    accounts: tuple[Account, ...]
    # The service accounts the registry accepts as owners.
    service_accounts: tuple[str, ...]


# method, url, headers, body -> (status, body)
Send = Callable[[str, str, Mapping[str, str], bytes | None], tuple[int, bytes]]
# person's access token, correlation id -> token for the audience papaia-connect
Exchange = Callable[[str, str], str]


@dataclass(frozen=True, slots=True)
class Wiring:
    base_url: str
    send: Send
    exchange: Exchange
    # Whether the manager holds what the registry asks of a caller; read for every call, so
    # files mounted later count without a restart.
    connected: Callable[[], bool] = lambda: True

    @classmethod
    def from_settings(cls, settings: Settings) -> Wiring:
        client = ExchangeClient(
            token_endpoint=settings.oidc_issuer_kc_token,
            client_id=settings.manager_oidc_client_id,
            auth=ClientSecret(settings.manager_oidc_client_secret),
            timeout=TIMEOUT,
        )

        def exchange(access_token: str, cid: str) -> str:
            return client.exchange(access_token, AUDIENCE, correlation_id=cid).access_token

        files = (
            settings.connect_tls_ca_file,
            settings.connect_tls_cert_file,
            settings.connect_tls_key_file,
        )
        return cls(
            base_url=settings.connect_url.rstrip("/"),
            send=mtls_send(ca_file=files[0], cert_file=files[1], key_file=files[2]),
            exchange=exchange,
            connected=lambda: all(_is_there(name) for name in files),
        )


def _is_there(name: str) -> bool:
    """Whether the file exists; one in a folder the manager may not enter counts as missing."""
    try:
        return bool(name) and Path(name).is_file()
    except OSError:
        return False


def mtls_send(*, ca_file: str, cert_file: str, key_file: str) -> Send:
    """A transport over mutual TLS with the manager's client certificate for the registry."""

    def send(
        method: str, url: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, bytes]:
        try:
            context = ssl.create_default_context(cafile=ca_file)
            context.load_cert_chain(cert_file, key_file)
        except OSError as exc:  # ssl.SSLError is one
            log.warning("connection registry: certificate not usable (%s)", type(exc).__name__)
            raise ConnectError("certificate") from None
        with httpx.Client(verify=context, timeout=TIMEOUT, follow_redirects=False) as client:
            response = client.request(method, url, headers=dict(headers), content=body)
            return response.status_code, response.content[: MAX_BODY + 1]

    return send


_wiring: Wiring | None = None
_lock = threading.Lock()


def use(wiring: Wiring | None) -> None:
    """Use this wiring from now on; None builds it from the settings on the next call."""
    global _wiring  # noqa: PLW0603
    with _lock:
        _wiring = wiring


def _clients(settings: Settings) -> Wiring:
    global _wiring  # noqa: PLW0603
    with _lock:
        if _wiring is None:
            _wiring = Wiring.from_settings(settings)
        return _wiring


def available(settings: Settings) -> bool:
    """Whether the platform runs a connection registry (its catalog lists `connect`)."""
    catalog = platform_catalog(settings.papaia_config_dir)
    return catalog is not None and catalog.entry(ENTRY) is not None


def connected(settings: Settings) -> bool:
    """Whether this installation connects the manager with the registry (`CONNECT_TLS_*`)."""
    return _clients(settings).connected()


def is_account_id(value: str) -> bool:
    """Whether `value` has the shape of an account id."""
    return _ID.fullmatch(value) is not None


def protocol_of(source_type: str) -> str | None:
    """The registry protocol a source type's accounts have, or None when it takes none."""
    return PROTOCOLS.get(source_type)


# -- answers ---------------------------------------------------------------------------------


def _json(body: bytes) -> Any:
    if len(body) > MAX_BODY:
        raise ConnectError("unavailable")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ConnectError("unavailable") from None


def _text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConnectError("unavailable")
    return value


def _target(raw: Any) -> Target | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ConnectError("unavailable")
    port, groups = raw.get("port"), raw.get("groups")
    return Target(
        id=_text(raw, "id"),
        protocol=_text(raw, "protocol"),
        host=_text(raw, "host"),
        port=port if isinstance(port, int) and not isinstance(port, bool) else None,
        kind=_text(raw, "kind"),
        state=_text(raw, "state"),
        max_class=_text(raw, "max_class"),
        groups=tuple(str(g) for g in groups) if isinstance(groups, list) else (),
        tls=raw.get("tls") is not False,
        proposed_by=_text(raw, "proposed_by"),
    )


def _account(raw: Any) -> Account:
    if not isinstance(raw, Mapping):
        raise ConnectError("unavailable")
    account_id = _text(raw, "id")
    if not _ID.fullmatch(account_id):
        raise ConnectError("unavailable")
    return Account(
        id=account_id,
        label=_text(raw, "label"),
        username=_text(raw, "username"),
        path=_text(raw, "path"),
        owner=_text(raw, "owner"),
        target=_target(raw.get("target")),
    )


def parse_service_owned(body: bytes) -> ServiceOwned:
    document = _json(body)
    if not isinstance(document, Mapping):
        raise ConnectError("unavailable")
    accounts, owners = document.get("accounts"), document.get("service_accounts", [])
    if not isinstance(accounts, list) or not isinstance(owners, list):
        raise ConnectError("unavailable")
    return ServiceOwned(
        accounts=tuple(_account(item) for item in accounts),
        service_accounts=tuple(str(item) for item in owners if isinstance(item, str)),
    )


def parse_targets(body: bytes) -> tuple[Target, ...]:
    document = _json(body)
    items = document.get("targets") if isinstance(document, Mapping) else document
    if not isinstance(items, list):
        raise ConnectError("unavailable")
    found = (_target(item) for item in items)
    return tuple(target for target in found if target is not None)


def _refusal(status: int, body: bytes) -> ConnectError:
    """The registry's error envelope as a reason; only its code is kept, never its text."""
    code: str | None = None
    try:
        document = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        document = None
    if isinstance(document, dict):
        value = document.get("code")
        if isinstance(value, str) and _CODE.fullmatch(value):
            code = value
    if code in _REASONS:
        return ConnectError(_REASONS[code], code)
    if status == 401:
        # The token was exchanged for this call, so another sign-in would not change it.
        return ConnectError("not_accepted", code)
    if status == 403:
        return ConnectError("no_role", code)
    if status in (404, 405) and code is None:
        # The route does not exist: a registry before the accounts of services.
        return ConnectError("unsupported", code)
    if status == 404:
        return ConnectError("not_found", code)
    if status in (400, 422):
        return ConnectError("invalid", code)
    return ConnectError("unavailable", code)


# -- calls -----------------------------------------------------------------------------------


def _causes(exc: BaseException) -> list[BaseException]:
    """The exception and what it was raised from; httpx wraps the socket's or OpenSSL's own."""
    found: list[BaseException] = []
    current: BaseException | None = exc
    while current is not None and current not in found:
        found.append(current)
        current = current.__cause__ or current.__context__
    return found


def _exchange_failed(exc: ExchangeError) -> Reason:
    if exc.error_class in (ErrorClass.UNAUTHENTICATED, ErrorClass.IDENTITY_REVOKED):
        return "unauthenticated"
    return "not_paired" if exc.reason == "exchange_refused" else "exchange"


def _send_failed(exc: Exception) -> tuple[Reason, str, str]:
    """(reason, step, cause) of a request that brought no answer.

    With TLS 1.3 the client's side of the handshake ends before the server has checked its
    certificate: a refusal shows only when the answer is read, as an alert or as a connection
    that is simply closed.
    """
    causes = _causes(exc)
    for cause in causes:
        if isinstance(cause, ssl.SSLError):
            detail = getattr(cause, "verify_message", "") or getattr(cause, "reason", "")
            return "tls", "TLS handshake", str(detail or type(cause).__name__)
    cause = causes[-1]
    dropped = any(isinstance(c, ConnectionResetError | ConnectionAbortedError | BrokenPipeError)
                  for c in causes)
    if dropped or (
        isinstance(exc, httpx.RemoteProtocolError) and "disconnected" in str(exc)
    ):
        return "closed", "connection", type(cause).__name__
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
        return "unreachable", "connection", type(cause).__name__
    return "unavailable", "answer", type(cause).__name__


def _call(
    settings: Settings,
    method: str,
    path: str,
    access_token: str,
    cid: str,
    body: Mapping[str, Any] | None = None,
    *,
    expect: tuple[int, ...] = (200,),
) -> bytes:
    wiring = _clients(settings)
    if not wiring.connected():
        raise ConnectError("not_connected")
    try:
        token = wiring.exchange(access_token, cid)
    except ExchangeError as exc:
        log.warning(
            "connection registry: token exchange failed (%s), correlation id %s", exc.reason, cid
        )
        raise ConnectError(_exchange_failed(exc)) from None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        CORRELATION_HEADER: cid,
    }
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(dict(body)).encode("utf-8")
    try:
        status, answer = wiring.send(method, wiring.base_url + path, headers, payload)
    except (httpx.HTTPError, OSError) as exc:
        reason, step, cause = _send_failed(exc)
        log.warning(
            "connection registry: %s failed (%s), correlation id %s", step, cause, cid
        )
        raise ConnectError(reason) from None
    if status not in expect:
        refused = _refusal(status, answer)
        log.info(
            "connection registry: answered HTTP %d (%s), correlation id %s",
            status, refused.code or refused.reason, cid,
        )
        raise refused
    return answer


def service_owned(settings: Settings, access_token: str, cid: str) -> ServiceOwned:
    """The accounts of services and the service accounts that may own one."""
    return parse_service_owned(_call(settings, "GET", ACCOUNTS_PATH, access_token, cid))


def targets(settings: Settings, access_token: str, cid: str) -> tuple[Target, ...]:
    """The targets the registry knows, as the signed-in person may see them."""
    return parse_targets(_call(settings, "GET", TARGETS_PATH, access_token, cid))


def _changed_target(answer: bytes) -> Target:
    target = _target(_json(answer))
    if target is None or not _ID.fullmatch(target.id):
        raise ConnectError("unavailable")
    return target


def propose_target(
    settings: Settings, access_token: str, cid: str, spec: Mapping[str, Any]
) -> Target:
    """Propose a target; approved at once while the four-eyes setting is off."""
    return _changed_target(
        _call(settings, "POST", TARGETS_PATH, access_token, cid, spec, expect=(200, 201))
    )


def approve_target(settings: Settings, access_token: str, cid: str, target_id: str) -> Target:
    return _target_step(settings, access_token, cid, target_id, "approve")


def withdraw_target(settings: Settings, access_token: str, cid: str, target_id: str) -> Target:
    """Refuse a waiting target or end an approved one; the registry has one step for both."""
    return _target_step(settings, access_token, cid, target_id, "withdraw")


def _target_step(
    settings: Settings, access_token: str, cid: str, target_id: str, step: str
) -> Target:
    if not _ID.fullmatch(target_id):
        raise ConnectError("not_found")
    return _changed_target(
        _call(settings, "POST", f"{TARGETS_PATH}/{target_id}/{step}", access_token, cid)
    )


def add_service_owned(
    settings: Settings,
    access_token: str,
    cid: str,
    *,
    service_account: str,
    target: str,
    label: str,
    username: str,
    secret: Mapping[str, str],
    path: str = "",
) -> Account:
    """Add an account owned by `service_account`. `secret` stays in this call."""
    body = {
        "service_account": service_account,
        "target": target,
        "label": label,
        "username": username,
        "secret": dict(secret),
        "path": path,
    }
    answer = _call(
        settings, "POST", ACCOUNTS_PATH, access_token, cid, body, expect=(200, 201)
    )
    return _account(_json(answer))


def delete_service_owned(settings: Settings, access_token: str, cid: str, account_id: str) -> None:
    if not _ID.fullmatch(account_id):
        raise ConnectError("not_found")
    _call(
        settings, "DELETE", f"{ACCOUNTS_PATH}/{account_id}", access_token, cid, expect=(200, 204)
    )


def usable_accounts(
    owned: ServiceOwned, owner: str, source_type: str
) -> tuple[Account, ...]:
    """The accounts a source of `source_type` can use: owned by `owner`, of its protocol."""
    protocol = protocol_of(source_type)
    if protocol is None:
        return ()
    return tuple(
        account
        for account in owned.accounts
        if account.owner == f"service:{owner}"
        and account.target is not None
        and account.target.protocol == protocol
    )
