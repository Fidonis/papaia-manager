"""The check of the ID token (`OIDCClient._validate_id_token`) with real keys and signatures.

The key set is served over a mocked transport, so the choice of the key, the one refresh on an
unknown `kid` and every refusal run as they do against a provider. The forged tokens are built
by hand: a library that refuses to sign them would hide whether the check refuses them.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.auth.oidc import OIDCClient, OIDCError

_CLIENT_ID = "papaia-manager"
_ACCESS_TOKEN = "the-access-token"
_KID = "key-1"

_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_KEYS: dict[str, Any] = {
    "RS256": _RSA,
    "RS384": _RSA,
    "RS512": _RSA,
    "ES256": ec.generate_private_key(ec.SECP256R1()),
    "ES384": ec.generate_private_key(ec.SECP384R1()),
    "ES512": ec.generate_private_key(ec.SECP521R1()),
}


def _jwk(alg: str | None = "RS256", *, key: Any = None, kid: str = _KID) -> dict[str, Any]:
    key = key or _KEYS[alg or "RS256"]
    family = ECAlgorithm if isinstance(key, ec.EllipticCurvePrivateKey) else RSAAlgorithm
    document: dict[str, Any] = json.loads(family.to_jwk(key.public_key()))
    document.update({"kid": kid, "use": "sig"})
    if alg:
        document["alg"] = alg
    return document


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": "u-1",
        "preferred_username": "alice",
        "roles": ["manager-admin"],
        "aud": _CLIENT_ID,
        "iat": now,
        "exp": now + 300,
        "auth_time": now - 10,
    }
    claims.update(overrides)
    return {name: value for name, value in claims.items() if value is not None}


def _token(
    claims: dict[str, Any], alg: str = "RS256", *, key: Any = None, kid: str | None = _KID
) -> str:
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(claims, key or _KEYS[alg], algorithm=alg, headers=headers)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _by_hand(header: dict[str, Any], claims: dict[str, Any], signature: bytes | None = None,
             *, secret: bytes | None = None) -> str:
    signed = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
    if secret is not None:
        signature = hmac.new(secret, signed.encode(), hashlib.sha256).digest()
    return f"{signed}.{_b64(signature or b'')}"


def _at_hash(access_token: str, alg: str) -> str:
    digest = hashlib.new(f"sha{alg[2:]}", access_token.encode()).digest()
    return _b64(digest[: len(digest) // 2])


class _Provider:
    """The provider's key set; `answers` is what each request for it gets, the last one on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.answers: list[list[dict[str, Any]]] = [[_jwk()]]
        self.requests = 0
        real = httpx.AsyncClient

        def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            return real(*args, transport=httpx.MockTransport(self._serve), **kwargs)

        monkeypatch.setattr("app.auth.oidc.httpx.AsyncClient", factory)

    def _serve(self, _request: httpx.Request) -> httpx.Response:
        keys = self.answers[min(self.requests, len(self.answers) - 1)]
        self.requests += 1
        return httpx.Response(200, json={"keys": keys})


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch) -> _Provider:
    return _Provider(monkeypatch)


def _client() -> OIDCClient:
    return OIDCClient(
        auth_endpoint="https://kc.example/auth",
        token_endpoint="https://kc.example/token",
        jwks_endpoint="https://kc.example/certs",
        client_id=_CLIENT_ID,
        client_secret="secret",
        redirect_uri="https://manager.example/auth/callback",
    )


async def _check(token: str, *, access_token: str | None = _ACCESS_TOKEN) -> Any:
    return await _client()._validate_id_token(token, access_token=access_token)


async def _refusal(token: str, *, access_token: str | None = _ACCESS_TOKEN) -> str:
    with pytest.raises(OIDCError) as excinfo:
        await _check(token, access_token=access_token)
    return str(excinfo.value)


_FAILED = "id_token validation failed"


# -- accepted --------------------------------------------------------------------------


@pytest.mark.parametrize("alg", sorted(_KEYS))
async def test_a_token_of_every_allowed_algorithm_is_accepted_with_its_at_hash(
    provider: _Provider, alg: str
) -> None:
    provider.answers = [[_jwk(alg)]]
    claims = await _check(_token(_claims(at_hash=_at_hash(_ACCESS_TOKEN, alg)), alg))

    assert (claims.sub, claims.preferred_username, claims.roles) == (
        "u-1", "alice", ["manager-admin"],
    )
    assert claims.auth_time > 0


@pytest.mark.parametrize("alg", ["RS256", "ES256"])
async def test_a_key_that_names_no_algorithm_takes_the_one_of_its_type(
    provider: _Provider, alg: str
) -> None:
    provider.answers = [[{k: v for k, v in _jwk(alg).items() if k != "alg"}]]

    assert (await _check(_token(_claims(), alg))).sub == "u-1"


async def test_a_token_without_at_hash_needs_no_access_token(provider: _Provider) -> None:
    assert (await _check(_token(_claims()), access_token=None)).sub == "u-1"


async def test_the_client_may_be_one_of_several_audiences(provider: _Provider) -> None:
    assert (await _check(_token(_claims(aud=["account", _CLIENT_ID])))).sub == "u-1"


async def test_a_token_issued_a_little_ahead_of_this_clock_is_accepted(
    provider: _Provider,
) -> None:
    # A provider whose clock runs a few seconds ahead must not lock everybody out.
    assert (await _check(_token(_claims(iat=int(time.time()) + 30)))).sub == "u-1"


# -- at_hash ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "at_hash",
    [
        _at_hash("another-access-token", "RS256"),
        _at_hash(_ACCESS_TOKEN, "RS512"),
        _at_hash(_ACCESS_TOKEN, "RS256")[:-1],
        "",
        7,
        ["x"],
        "ä",
    ],
)
async def test_an_at_hash_that_does_not_fit_the_access_token_is_refused(
    provider: _Provider, at_hash: Any
) -> None:
    assert await _refusal(_token(_claims(at_hash=at_hash))) == _FAILED


@pytest.mark.parametrize("access_token", [None, ""])
async def test_an_at_hash_without_an_access_token_is_refused(
    provider: _Provider, access_token: str | None
) -> None:
    token = _token(_claims(at_hash=_at_hash(_ACCESS_TOKEN, "RS256")))

    assert await _refusal(token, access_token=access_token) == _FAILED


# -- forged signatures -----------------------------------------------------------------


def _public_bytes(encoding: serialization.Encoding, fmt: serialization.PublicFormat) -> bytes:
    return _RSA.public_key().public_bytes(encoding, fmt)


_PUBLIC_KEY_FORMS = {
    "pem": _public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ),
    "der": _public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ),
    "pkcs1-pem": _public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.PKCS1),
    "pkcs1-der": _public_bytes(serialization.Encoding.DER, serialization.PublicFormat.PKCS1),
}


@pytest.mark.parametrize("names_algorithm", [True, False])
@pytest.mark.parametrize("form", sorted(_PUBLIC_KEY_FORMS))
async def test_an_hs256_token_signed_with_the_public_key_is_refused(
    provider: _Provider, form: str, names_algorithm: bool
) -> None:
    provider.answers = [[_jwk("RS256" if names_algorithm else None)]]
    forged = _by_hand(
        {"alg": "HS256", "typ": "JWT", "kid": _KID}, _claims(), secret=_PUBLIC_KEY_FORMS[form]
    )

    assert await _refusal(forged) == _FAILED


@pytest.mark.parametrize("alg", ["none", "None", "NONE", ""])
@pytest.mark.parametrize("signature", [b"", b"x"])
async def test_an_unsigned_token_is_refused(
    provider: _Provider, alg: str, signature: bytes
) -> None:
    forged = _by_hand({"alg": alg, "kid": _KID}, _claims(), signature)

    assert await _refusal(forged) == _FAILED


@pytest.mark.parametrize(
    ("key_alg", "header_alg"),
    [("RS256", "RS384"), ("RS384", "RS256"), ("RS256", "PS256"), ("ES256", "RS256"),
     ("RS256", "ES256")],
)
async def test_a_header_algorithm_that_differs_from_the_key_is_refused(
    provider: _Provider, key_alg: str, header_alg: str
) -> None:
    provider.answers = [[_jwk(key_alg)]]
    key = _KEYS["ES256"] if header_alg.startswith("ES") else _RSA
    token = jwt.encode(_claims(), key, algorithm=header_alg, headers={"kid": _KID})

    assert await _refusal(token) == _FAILED


async def test_a_signature_of_another_key_is_refused(provider: _Provider) -> None:
    assert await _refusal(_token(_claims(), key=_OTHER_RSA)) == _FAILED


@pytest.mark.parametrize(
    "key",
    [
        {**_jwk("ES256"), "alg": "RS256"},
        {**_jwk("RS256"), "alg": "ES256"},
        {"kid": _KID, "kty": "RSA", "alg": "RS256"},
        {"kid": _KID, "alg": "RS256"},
        {"kid": _KID, "kty": "RSA", "alg": "RS256", "n": "%%%", "e": "AQAB"},
    ],
)
async def test_a_key_that_cannot_be_used_refuses_the_token(
    provider: _Provider, key: dict[str, Any]
) -> None:
    provider.answers = [[key]]

    assert await _refusal(_token(_claims())) == _FAILED


# -- claims ----------------------------------------------------------------------------


async def test_an_expired_token_says_so(provider: _Provider) -> None:
    assert await _refusal(_token(_claims(exp=int(time.time()) - 5))) == "id_token expired"


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "another-client"},
        {"aud": ["account"]},
        {"aud": 7},
        {"nbf": int(time.time()) + 3600},
        {"sub": 7},
    ],
)
async def test_a_claim_that_does_not_fit_is_refused(
    provider: _Provider, overrides: dict[str, Any]
) -> None:
    assert await _refusal(_token(_claims(**overrides))) == _FAILED


async def test_a_token_without_an_audience_is_refused(provider: _Provider) -> None:
    # OpenID Connect Core 1.0, section 2: an ID token has to name its audience.
    assert await _refusal(_token(_claims(aud=None))) == _FAILED


async def test_a_token_without_an_expiry_is_refused(provider: _Provider) -> None:
    assert await _refusal(_token(_claims(exp=None))) == "id_token missing exp claim"


async def test_a_token_without_a_subject_is_refused(provider: _Provider) -> None:
    assert await _refusal(_token(_claims(sub=None))) == "id_token missing required sub claim"


# -- the header and the key set --------------------------------------------------------


@pytest.mark.parametrize("token", ["", "x", "a.b.c", "....", "e30.e30"])
async def test_something_that_is_no_token_is_refused(provider: _Provider, token: str) -> None:
    assert await _refusal(token) == "malformed id_token header"
    assert provider.requests == 0


async def test_a_header_without_a_key_id_is_refused(provider: _Provider) -> None:
    assert await _refusal(_token(_claims(), kid=None)) == "id_token header missing kid"
    assert provider.requests == 0


async def test_an_unknown_key_id_reads_the_key_set_once_more(provider: _Provider) -> None:
    provider.answers = [[_jwk(kid="rotated-away")], [_jwk()]]

    assert (await _check(_token(_claims()))).sub == "u-1"
    assert provider.requests == 2


async def test_a_key_id_the_provider_does_not_have_is_refused_after_one_refresh(
    provider: _Provider,
) -> None:
    assert await _refusal(_token(_claims(), kid="unknown")) == "signing key not found in JWKS"
    assert provider.requests == 2


async def test_an_encryption_key_is_not_used_to_check_a_signature(provider: _Provider) -> None:
    provider.answers = [[{**_jwk(), "use": "enc"}]]

    assert await _refusal(_token(_claims())) == "signing key not found in JWKS"


@pytest.mark.parametrize("alg", ["HS256", "none", "PS256"])
async def test_a_key_set_that_names_another_algorithm_is_refused(
    provider: _Provider, alg: str
) -> None:
    provider.answers = [[{**_jwk(), "alg": alg}]]

    assert await _refusal(_token(_claims())) == f"JWK algorithm not permitted: {alg!r}"


# -- the dependency --------------------------------------------------------------------


@pytest.mark.parametrize("name", ["src/pyproject.toml", "src/uv.lock"])
def test_the_retired_library_is_gone_from_the_project(name: str) -> None:
    text = (Path(__file__).resolve().parents[1] / name).read_text(encoding="utf-8")

    assert "python-jose" not in text
