"""How the manager reaches the connection registry: with files of its own, or not at all (#372).

The registry's certificates come from the platform CA, those of papaia-audit from a separate
ingest CA. Both servers run here on 127.0.0.1 with real certificates of two CAs and ask every
caller for a client certificate of their own CA, as the containers do. The token endpoint is a
small stand-in for Keycloak, so the kit's exchange client is the real one.
"""
from __future__ import annotations

import base64
import datetime
import ipaddress
import json
import logging
import os
import ssl
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

for _key, _value in {
    "OIDC_ISSUER_KC_AUTH": "https://kc.test/auth",
    "OIDC_ISSUER_KC_TOKEN": "https://kc.test/token",
    "OIDC_ISSUER_KC_CERTS": "https://kc.test/certs",
    "MANAGER_ADMIN_ROLE": "admin",
    "MANAGER_USER_ROLE": "user",
    "MANAGER_HOST": "http://localhost:8120",
    "MANAGER_OIDC_CLIENT_SECRET": "client-secret",
    "MANAGER_SESSION_SECRET": "test-session-secret-value",
    "PAPAIA_CONFIG_DIR": tempfile.mkdtemp(prefix="papaia-connect-config-"),
    "PAPAIA_WORKSPACE_DIR": tempfile.mkdtemp(prefix="papaia-connect-workspace-"),
}.items():
    os.environ.setdefault(_key, _value)

from app.config import Settings, get_settings  # noqa: E402
from app.core import connect_registry, person_requests  # noqa: E402

_CREDENTIAL = "the-stored-credential"


def _jwt(claims: Mapping[str, Any]) -> str:
    def part(value: Mapping[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(claims)}.c2lnbmF0dXJl"


# When the person signed in. One value for the token of the person and the exchanged one, as
# Keycloak keeps it: read twice from the clock, the two differ when a second ends in between.
_SIGNED_IN = int(time.time()) - 60


def _person_claims(**changes: Any) -> dict[str, Any]:
    now = int(time.time())
    return {
        "sub": "2f1c1b0e-6a51-4c0e-9d5b-0a4d8f1f2c33", "sid": "session-1", "auth_time": _SIGNED_IN,
        "iat": now - 30, "exp": now + 240, "azp": "papaia-manager", "aud": "papaia-manager",
        "iss": "https://kc.test/realms/papaia", **changes,
    }


# -- two CAs and the servers they belong to ------------------------------------------------


@dataclass(frozen=True)
class Files:
    ca: str
    cert: str
    key: str


class Authority:
    """A CA with one server certificate for 127.0.0.1 and one client certificate."""

    def __init__(self, directory: Path, name: str) -> None:
        self._directory, self._name = directory, name
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        ca = (
            self._builder(self._subject, self._key.public_key())
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=True,
                    crl_sign=True, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .sign(self._key, hashes.SHA256())
        )
        self._ca = directory / f"{name}-ca.pem"
        self._ca.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
        self.server = self._issue("server", ExtendedKeyUsageOID.SERVER_AUTH)
        self.client = self._issue("client", ExtendedKeyUsageOID.CLIENT_AUTH)

    def _builder(self, subject: x509.Name, key: ec.EllipticCurvePublicKey) -> Any:
        now = datetime.datetime.now(datetime.UTC)
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self._subject)
            .public_key(key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
        )

    def _issue(self, role: str, usage: x509.ObjectIdentifier) -> Files:
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"{self._name}-{role}")])
        certificate = (
            self._builder(subject, key.public_key())
            .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .sign(self._key, hashes.SHA256())
        )
        cert_file = self._directory / f"{self._name}-{role}.pem"
        key_file = self._directory / f"{self._name}-{role}.key"
        cert_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        return Files(str(self._ca), str(cert_file), str(key_file))


@dataclass
class Server:
    """An HTTP server that answers every request the same way and keeps what it was sent."""

    status: int = 200
    body: bytes = b"{}"
    url: str = ""
    requests: list[tuple[str, str, dict[str, str], bytes]] = field(default_factory=list)


def _serve(server: Server, files: Files | None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            server.requests.append(
                (self.command, self.path, dict(self.headers), self.rfile.read(length))
            )
            self.send_response(server.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(server.body)))
            self.end_headers()
            self.wfile.write(server.body)

        do_GET = do_POST = do_DELETE = _answer  # noqa: N815 - names of http.server

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if files is not None:
        # As the registry's own port: TLS 1.3 only, a client certificate of its CA required.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(files.cert, files.key)
        context.load_verify_locations(files.ca)
        context.verify_mode = ssl.CERT_REQUIRED
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    scheme = "http" if files is None else "https"
    server.url = f"{scheme}://127.0.0.1:{httpd.server_address[1]}"
    threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True).start()
    return httpd


@dataclass
class World:
    platform: Authority  # the CA of the registry and of the manager's certificate for it
    ingest: Authority  # the CA of papaia-audit and of the manager's certificate for it
    registry: Server
    audit: Server
    keycloak: Server
    settings: Settings
    token: str

    def use(self, **changes: Any) -> Settings:
        self.settings = self.settings.model_copy(update=changes)
        connect_registry.use(None)
        person_requests.use(None)
        return self.settings

    def accounts(self) -> connect_registry.ServiceOwned:
        return connect_registry.service_owned(self.settings, self.token, "cid-1")

    def refused(self) -> str:
        with pytest.raises(connect_registry.ConnectError) as caught:
            self.accounts()
        return caught.value.reason


def _connect(files: Files) -> dict[str, str]:
    return {
        "connect_tls_ca_file": files.ca,
        "connect_tls_cert_file": files.cert,
        "connect_tls_key_file": files.key,
    }


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    platform, ingest = Authority(tmp_path, "platform"), Authority(tmp_path, "ingest")
    registry = Server(body=b'{"accounts": [], "service_accounts": ["svc-rag-ingest"]}')
    audit = Server(body=b'{"requests": []}')
    issued = _jwt(_person_claims(aud="papaia-connect"))
    keycloak = Server(
        body=json.dumps(
            {
                "access_token": issued, "expires_in": 240, "token_type": "Bearer",
                "issued_token_type": "urn:ietf:params:oauth:token-type:access_token",
            }
        ).encode()
    )
    running = [
        _serve(registry, platform.server), _serve(audit, ingest.server), _serve(keycloak, None)
    ]
    get_settings.cache_clear()
    world = World(
        platform, ingest, registry, audit, keycloak, get_settings(), _jwt(_person_claims())
    )
    world.use(
        oidc_issuer_kc_token=f"{keycloak.url}/token",
        manager_oidc_client_id="papaia-manager",
        connect_url=registry.url,
        audit_read_url=audit.url,
        audit_tls_ca_file=ingest.client.ca,
        audit_tls_cert_file=ingest.client.cert,
        audit_tls_key_file=ingest.client.key,
        **_connect(platform.client),
    )
    yield world
    connect_registry.use(None)
    person_requests.use(None)
    for httpd in running:
        httpd.shutdown()
        httpd.server_close()
    get_settings.cache_clear()


# -- the files -----------------------------------------------------------------------------


def test_the_registry_and_the_audit_store_each_get_the_certificate_of_their_own_ca(
    world: World,
) -> None:
    assert world.accounts().service_accounts == ("svc-rag-ingest",)
    [(method, path, headers, _body)] = world.registry.requests
    assert (method, path) == ("GET", connect_registry.ACCOUNTS_PATH)
    assert headers["Authorization"].startswith("Bearer ")
    assert headers["Authorization"] != f"Bearer {world.token}", "only the exchanged token is sent"

    audit = person_requests.Wiring.from_settings(world.settings)
    status, _answer = audit.send("GET", f"{audit.base_url}/v1/person-requests", {})
    assert status == 200 and len(world.audit.requests) == 1


def test_the_audit_certificate_opens_no_connection_to_the_registry(world: World) -> None:
    world.use(**_connect(world.ingest.client))
    assert world.refused() == "tls"  # the registry's certificate is of the other CA

    # Trusting the right CA is not enough: the registry refuses the client certificate. What
    # the client sees of that depends on the platform, an alert or a closed connection.
    world.use(**{**_connect(world.ingest.client), "connect_tls_ca_file": world.platform.client.ca})
    assert world.refused() in ("tls", "closed")
    assert world.registry.requests == []


@pytest.mark.parametrize(
    "missing", ["connect_tls_ca_file", "connect_tls_cert_file", "connect_tls_key_file"]
)
def test_without_all_three_files_nothing_is_sent_and_the_audit_files_do_not_stand_in(
    world: World, tmp_path: Path, missing: str
) -> None:
    for value in ("", str(tmp_path / "not-mounted.pem")):
        world.use(**{**_connect(world.platform.client), missing: value})
        assert connect_registry.connected(world.settings) is False
        assert world.refused() == "not_connected"
    assert world.keycloak.requests == [] and world.registry.requests == []


def test_the_registry_is_not_connected_by_default() -> None:
    assert [
        Settings.model_fields[name].default
        for name in ("connect_tls_ca_file", "connect_tls_cert_file", "connect_tls_key_file")
    ] == ["", "", ""]


def test_a_file_the_manager_may_not_look_at_counts_as_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "stat", refused)
    monkeypatch.setattr(Path, "stat", refused)
    connected = connect_registry.connected(world.settings)
    monkeypatch.undo()
    assert connected is False


def test_files_that_are_mounted_later_count_without_a_restart(
    world: World, tmp_path: Path
) -> None:
    late = tmp_path / "late.key"
    world.use(**{**_connect(world.platform.client), "connect_tls_key_file": str(late)})
    assert world.refused() == "not_connected"
    late.write_bytes(Path(world.platform.client.key).read_bytes())
    assert world.accounts().accounts == ()


def test_a_file_that_is_no_certificate_is_named_as_such(world: World, tmp_path: Path) -> None:
    broken = tmp_path / "broken.pem"
    broken.write_text("not a certificate\n", encoding="utf-8")
    world.use(**{**_connect(world.platform.client), "connect_tls_cert_file": str(broken)})
    assert world.refused() == "certificate"
    assert world.registry.requests == []


# -- the steps of a call -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "error", "reason"),
    [
        (400, "invalid_scope", "not_paired"),
        (400, "invalid_request", "not_paired"),
        (403, "access_denied", "not_paired"),
        (400, "invalid_grant", "unauthenticated"),
        (401, "invalid_token", "unauthenticated"),
        (401, "invalid_client", "exchange"),
        (503, "", "exchange"),
    ],
)
def test_a_refused_exchange_says_whether_signing_in_again_can_help(
    world: World, status: int, error: str, reason: str
) -> None:
    world.keycloak.status = status
    world.keycloak.body = json.dumps({"error": error}).encode()
    assert world.refused() == reason
    assert world.registry.requests == []


def test_an_expired_token_of_the_person_asks_for_a_new_sign_in(world: World) -> None:
    world.token = _jwt(_person_claims(exp=int(time.time()) - 5))
    assert world.refused() == "unauthenticated"


def test_an_address_nobody_listens_on_is_unreachable(world: World) -> None:
    spare = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = spare.server_address[1]
    spare.server_close()
    world.use(connect_url=f"https://127.0.0.1:{port}")
    assert world.refused() == "unreachable"


def test_a_registry_that_refuses_the_exchanged_token_does_not_ask_for_a_new_sign_in(
    world: World,
) -> None:
    world.registry.status, world.registry.body = 401, b'{"code": "CONNECT-AUTH"}'
    assert world.refused() == "not_accepted"


@pytest.mark.parametrize(
    ("raised", "reason"),
    [
        (httpx.ConnectTimeout("timed out"), "unreachable"),
        (httpx.ReadTimeout("timed out"), "unavailable"),
        (httpx.RemoteProtocolError("Server disconnected without sending a response."), "closed"),
        (httpx.RemoteProtocolError("illegal status line"), "unavailable"),
        (ConnectionResetError(104, "reset"), "closed"),
        (ssl.SSLEOFError(8, "EOF occurred in violation of protocol"), "tls"),
    ],
)
def test_each_way_a_request_fails_has_a_reason(
    world: World, raised: Exception, reason: str
) -> None:
    def send(*_args: Any) -> tuple[int, bytes]:
        raise raised

    connect_registry.use(connect_registry.Wiring("https://connect:8080", send, lambda _t, _c: "x"))
    assert world.refused() == reason


def test_the_log_names_the_step_and_no_token_and_no_credential(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    def add() -> None:
        with pytest.raises(connect_registry.ConnectError) as caught:
            connect_registry.add_service_owned(
                world.settings, world.token, "cid-1", service_account="svc-rag-ingest",
                target="t1", label="l", username="u", secret={"password": _CREDENTIAL},
            )
        assert _CREDENTIAL not in repr(caught.value)

    world.registry.status, world.registry.body = 403, b'{"code": "CONNECT-FORBIDDEN"}'
    add()
    world.use(**_connect(world.ingest.client))
    add()
    world.keycloak.status, world.keycloak.body = 400, b'{"error": "invalid_scope"}'
    world.use()
    add()

    own = [r.getMessage() for r in caplog.records if r.name == "app.core.connect_registry"]
    assert own[0] == (
        "connection registry: answered HTTP 403 (CONNECT-FORBIDDEN), correlation id cid-1"
    )
    assert own[1].startswith("connection registry: TLS handshake failed (")
    assert own[2] == (
        "connection registry: token exchange failed (exchange_refused), correlation id cid-1"
    )
    exchanged = world.registry.requests[0][2]["Authorization"].removeprefix("Bearer ")
    for secret in (_CREDENTIAL, world.token, exchanged, "client-secret"):
        assert secret not in caplog.text
