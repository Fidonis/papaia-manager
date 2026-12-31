"""OIDC Authorization Code Flow client with PKCE (S256)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from app.i18n import gettext as _

logger = logging.getLogger(__name__)

# Only asymmetric algorithms accepted; HS* and 'none' are explicitly excluded
# to prevent algorithm-confusion attacks.
_ALLOWED_ALGS: frozenset[str] = frozenset(
    {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"}
)


class OIDCError(Exception):
    """Raised when an OIDC operation cannot be completed."""


class OIDCClaims:
    """Validated OIDC claims stored in the manager session."""

    __slots__ = ("sub", "preferred_username", "roles", "exp", "auth_time")

    def __init__(
        self,
        *,
        sub: str,
        preferred_username: str,
        roles: list[str],
        exp: int,
        auth_time: int = 0,
    ) -> None:
        self.sub = sub
        self.preferred_username = preferred_username
        self.roles = roles
        self.exp = exp
        # When the user last actually signed in, 0 when the token did not say. A silent
        # sign-in through an open SSO session keeps the old time: step-up relies on that.
        self.auth_time = auth_time

    @property
    def is_expired(self) -> bool:
        return time.time() > self.exp

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "sub": self.sub,
            "preferred_username": self.preferred_username,
            "roles": self.roles,
            "exp": self.exp,
        }
        if self.auth_time:
            data["auth_time"] = self.auth_time
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OIDCClaims:
        return cls(
            sub=str(data["sub"]),
            preferred_username=str(data.get("preferred_username", data["sub"])),
            roles=[str(r) for r in data.get("roles", [])],
            exp=int(data["exp"]),
            auth_time=int(data.get("auth_time") or 0),
        )

    @classmethod
    def from_session(cls, session: Mapping[str, Any]) -> OIDCClaims | None:
        """The claims a session holds, or None when it holds none that can be read."""
        raw = session.get("user")
        if not isinstance(raw, dict):
            return None
        try:
            return cls.from_dict(raw)
        except (KeyError, ValueError, TypeError):
            return None


@dataclass(frozen=True, slots=True)
class TokenSet:
    """Validated claims together with the refresh token that produced them.

    The access token of the same response travels along for the calls that act with the
    user's own rights (see `app.auth.user_token`). It is kept out of `repr`, and it never
    goes into the session cookie: only the refresh token does.
    """

    claims: OIDCClaims
    refresh_token: str | None
    access_token: str | None = field(default=None, repr=False)
    # Epoch seconds at which `access_token` stops being valid; 0 when the response did not say.
    access_expires_at: float = 0.0


class OIDCClient:
    """OIDC Authorization Code + PKCE S256 client for papaia-manager.

    One instance is created at startup and shared across requests.
    JWKS responses are cached with a configurable TTL and refreshed once
    on unknown `kid` to handle key rotation gracefully.
    """

    def __init__(
        self,
        *,
        auth_endpoint: str,
        token_endpoint: str,
        jwks_endpoint: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        role_claim: str = "roles",
        jwks_cache_ttl: int = 300,
        http_timeout: float = 10.0,
        ssl_cert_file: str | None = None,
        logout_endpoint: str | None = None,
    ) -> None:
        self._auth_endpoint = auth_endpoint
        self._token_endpoint = token_endpoint
        self._logout_endpoint = logout_endpoint
        self._jwks_endpoint = jwks_endpoint
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._role_claim = role_claim
        self._jwks_cache_ttl = jwks_cache_ttl
        self._http_timeout = http_timeout
        self._ssl_verify: bool | str = ssl_cert_file if ssl_cert_file else True

        self._jwks: dict[str, Any] | None = None
        self._jwks_fetched_at: float = 0.0
        self._jwks_lock = asyncio.Lock()

    def build_auth_redirect(self) -> tuple[str, str, str]:
        """Return (redirect_url, state, code_verifier) for the login redirect.

        state and code_verifier must be stored in the session until the callback.
        """
        state = secrets.token_urlsafe(32)
        verifier, challenge = _pkce_pair()
        params = {
            "response_type": "code",
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "scope": "openid profile",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        url = f"{self._auth_endpoint}?{urlencode(params)}"
        return url, state, verifier

    def build_auth_url(self, state: str, challenge: str, *, step_up: bool = False) -> str:
        """Return an authorization URL with caller-supplied state and PKCE challenge.

        `step_up` asks the provider for a real sign-in even while its SSO session is open.
        """
        params = {
            "response_type": "code",
            "client_id": self._client_id,
            "redirect_uri": self._redirect_uri,
            "scope": "openid profile",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        if step_up:
            params["prompt"] = "login"
            params["max_age"] = "0"
        return f"{self._auth_endpoint}?{urlencode(params)}"

    async def exchange_code(self, *, code: str, code_verifier: str) -> TokenSet:
        """Exchange an authorization code for a validated token set."""
        token_response = await self._token_request(
            {
                "grant_type": "authorization_code",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "redirect_uri": self._redirect_uri,
                "code": code,
                "code_verifier": code_verifier,
            }
        )
        return await self._token_set_from_response(token_response)

    async def refresh(
        self, *, refresh_token: str, previous: OIDCClaims | None = None
    ) -> TokenSet:
        """Exchange a refresh token for a fresh token set.

        A rejected or expired refresh token surfaces as OIDCError -- the normal
        outcome once the Keycloak SSO session behind it has ended.

        A refresh response "might not contain an id_token" (OpenID Connect Core 1.0,
        section 12.2). With `previous`, the claims the session holds, such an answer still
        renews the session: see `_token_set_without_id_token`. Without it, it is refused
        as before. Either way Keycloak has already rotated the refresh token by then, so
        dropping a successful answer would leave the session with a token it no longer
        accepts.
        """
        token_response = await self._token_request(
            {
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": refresh_token,
            }
        )
        id_token = token_response.get("id_token")
        if previous is not None and (not isinstance(id_token, str) or not id_token):
            token_set = self._token_set_without_id_token(token_response, previous)
        else:
            token_set = await self._token_set_from_response(token_response)
        if token_set.refresh_token is not None:
            return token_set
        # Keycloak normally rotates the token; keep the current one if it did not.
        return replace(token_set, refresh_token=refresh_token)

    async def end_session(self, *, refresh_token: str) -> bool:
        """End the provider's SSO session behind a refresh token.

        Without this, signing out of the manager only drops its own cookie, and the next
        visit to the login page is answered by the still-open SSO session: the user is signed
        in again without being asked for anything. The call is made by the manager itself
        (the logout endpoint accepts a refresh token from its confidential client), so it
        needs no redirect URI registered with the provider.

        Returns False when no logout endpoint is known (a provider that is not a Keycloak
        realm) and True once the session is over. A session that was already over (the
        provider answers 400 `invalid_grant`) counts as over. Any other answer, or an
        unreachable provider, raises OIDCError; its text carries no token.
        """
        if self._logout_endpoint is None:
            return False
        try:
            async with httpx.AsyncClient(
                timeout=self._http_timeout, verify=self._ssl_verify
            ) as client:
                response = await client.post(
                    self._logout_endpoint,
                    data={
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "refresh_token": refresh_token,
                    },
                )
        except httpx.HTTPError as exc:
            raise OIDCError(_(
                "logout request failed: %(__name__)s"
            ) % {"__name__": exc.__class__.__name__}) from exc
        if response.status_code in (200, 204):
            return True
        if response.status_code == 400 and _error_code(response) == "invalid_grant":
            return True
        logger.warning("logout endpoint returned HTTP %d", response.status_code)
        raise OIDCError(_(
            "logout request failed with HTTP %(status_code)s"
        ) % {"status_code": response.status_code})

    async def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        async with httpx.AsyncClient(
            timeout=self._http_timeout, verify=self._ssl_verify
        ) as client:
            response = await client.post(self._token_endpoint, data=data)
        if response.status_code != 200:
            logger.warning("token endpoint returned HTTP %d", response.status_code)
            raise OIDCError(_(
                "token request failed with HTTP %(status_code)s"
            ) % {"status_code": response.status_code})
        result: dict[str, Any] = response.json()
        return result

    async def _token_set_from_response(self, token_response: dict[str, Any]) -> TokenSet:
        id_token = token_response.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise OIDCError(_("Token response missing id_token"))
        access_token: str | None = token_response.get("access_token") or None
        claims = await self._validate_id_token(id_token, access_token=access_token)
        claims = self._apply_role_fallback(claims, access_token)
        refresh_token = token_response.get("refresh_token")
        expires_in = token_response.get("expires_in")
        return TokenSet(
            claims=claims,
            refresh_token=refresh_token
            if isinstance(refresh_token, str) and refresh_token
            else None,
            access_token=access_token,
            access_expires_at=(
                time.time() + float(expires_in)
                if isinstance(expires_in, int | float) and not isinstance(expires_in, bool)
                else 0.0
            ),
        )

    def _token_set_without_id_token(
        self, token_response: dict[str, Any], previous: OIDCClaims
    ) -> TokenSet:
        """The token set of a refresh answer without an ID token.

        The person and the time of the sign-in stay those of the session; the roles and the
        expiry come from the new access token, so a role taken away still ends with the next
        refresh. The access token comes straight from the token endpoint in answer to this
        client's own authenticated request, so, as in the role fallback, its claims are read
        without checking the signature. It has to be issued to this client and to name the
        person of the session; any other answer is refused like a missing ID token.
        """
        refused = OIDCError(_("Token response missing id_token"))
        access_token = token_response.get("access_token")
        expires_in = token_response.get("expires_in")
        if not isinstance(access_token, str) or not access_token:
            raise refused
        if (
            not isinstance(expires_in, int | float)
            or isinstance(expires_in, bool)
            or expires_in <= 0
        ):
            raise refused
        try:
            payload = _unverified_claims(access_token)
        except jwt.PyJWTError as exc:
            raise refused from exc
        if payload.get("sub") != previous.sub or payload.get("azp") != self._client_id:
            raise refused
        access_expires_at = time.time() + float(expires_in)
        refresh_token = token_response.get("refresh_token")
        return TokenSet(
            claims=OIDCClaims(
                sub=previous.sub,
                preferred_username=previous.preferred_username,
                roles=_roles_from_unverified_jwt(
                    access_token, [self._role_claim, "realm_access.roles"]
                ),
                exp=int(access_expires_at),
                auth_time=previous.auth_time,
            ),
            refresh_token=refresh_token
            if isinstance(refresh_token, str) and refresh_token
            else None,
            access_token=access_token,
            access_expires_at=access_expires_at,
        )

    def _apply_role_fallback(
        self, claims: OIDCClaims, access_token: str | None
    ) -> OIDCClaims:
        """Fill roles from the access token when the ID token carried none.

        In a default Keycloak setup roles live in the access token under
        realm_access.roles, not the ID token.
        """
        if claims.roles or not access_token:
            return claims
        roles = _roles_from_unverified_jwt(
            access_token, [self._role_claim, "realm_access.roles"]
        )
        if not roles:
            return claims
        return OIDCClaims(
            sub=claims.sub,
            preferred_username=claims.preferred_username,
            roles=roles,
            exp=claims.exp,
            auth_time=claims.auth_time,
        )

    async def _validate_id_token(
        self, id_token: str, *, access_token: str | None = None
    ) -> OIDCClaims:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise OIDCError(_("malformed id_token header")) from exc

        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise OIDCError(_("id_token header missing kid"))

        key = await self._resolve_key(kid)
        alg = _algorithm_for_key(key)

        try:
            payload = jwt.decode(
                id_token,
                jwt.PyJWK(key, algorithm=alg),
                algorithms=[alg],
                audience=self._client_id,
                # PyJWT refuses an `iat` ahead of this host's clock. The claim decides nothing
                # here, and a provider a second ahead must not lock everybody out.
                options={"verify_iat": False},
            )
            _check_at_hash(payload, alg, access_token)
        except jwt.ExpiredSignatureError as exc:
            raise OIDCError(_("id_token expired")) from exc
        except jwt.PyJWTError as exc:
            logger.warning(
                "id_token validation failed: %s: %s (client_id=%r)",
                exc.__class__.__name__,
                exc,
                self._client_id,
            )
            raise OIDCError(_("id_token validation failed")) from exc

        return _extract_claims(payload, self._role_claim)

    async def _resolve_key(self, kid: str) -> dict[str, Any]:
        jwks = await self._get_jwks()
        key = _find_jwk(jwks, kid)
        if key is None:
            logger.info("unknown kid %s, refreshing JWKS", kid)
            jwks = await self._get_jwks(force_refresh=True)
            key = _find_jwk(jwks, kid)
        if key is None:
            raise OIDCError(_("signing key not found in JWKS"))
        return key

    async def _get_jwks(self, *, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._jwks is not None
            and (now - self._jwks_fetched_at) < self._jwks_cache_ttl
        ):
            return self._jwks

        async with self._jwks_lock:
            if (
                not force_refresh
                and self._jwks is not None
                and (time.monotonic() - self._jwks_fetched_at) < self._jwks_cache_ttl
            ):
                return self._jwks

            async with httpx.AsyncClient(
                timeout=self._http_timeout, verify=self._ssl_verify
            ) as client:
                response = await client.get(self._jwks_endpoint)
                response.raise_for_status()
                self._jwks = response.json()
                self._jwks_fetched_at = time.monotonic()

        assert self._jwks is not None
        return self._jwks


def _error_code(response: httpx.Response) -> str | None:
    """The OAuth `error` of a JSON error response, or None when there is none to read."""
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, str) else None


def _pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, code_challenge) for PKCE S256."""
    raw = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=")
    verifier = raw.decode()
    digest = hashlib.sha256(raw).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _find_jwk(jwks: dict[str, Any], kid: str) -> dict[str, Any] | None:
    for key in jwks.get("keys", []):
        if key.get("kid") != kid:
            continue
        # Skip encryption-only keys; use=None means unspecified (accept as sig).
        if key.get("use") not in (None, "sig"):
            continue
        return key  # type: ignore[no-any-return]
    return None


def _algorithm_for_key(key: dict[str, Any]) -> str:
    """Derive signing algorithm from the JWK, never from the token header."""
    alg = key.get("alg")
    if alg is None:
        kty = key.get("kty")
        if kty == "RSA":
            return "RS256"
        if kty == "EC":
            return "ES256"
        raise OIDCError(_("unsupported JWK key type: %(kty)r") % {"kty": kty})
    if alg not in _ALLOWED_ALGS:
        raise OIDCError(_("JWK algorithm not permitted: %(alg)r") % {"alg": alg})
    return str(alg)


def _check_at_hash(payload: dict[str, Any], alg: str, access_token: str | None) -> None:
    """Refuse an `at_hash` that does not belong to the access token of the same answer.

    PyJWT leaves this claim to its caller. It is optional, so a token without it passes
    (OpenID Connect Core 1.0, section 3.1.3.8). The hash is the one of the signature
    algorithm, and the claim is its left half.
    """
    if "at_hash" not in payload:
        return
    if not access_token:
        raise jwt.InvalidTokenError("No access_token to compare against the at_hash claim.")
    digest = jwt.get_algorithm_by_name(alg).compute_hash_digest(access_token.encode())
    expected = base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=").decode()
    if payload["at_hash"] != expected:
        raise jwt.InvalidTokenError("The at_hash claim does not match the access_token.")


def _unverified_claims(token: str) -> dict[str, Any]:
    """The claims of a token that came straight from the token endpoint, signature unchecked."""
    claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return claims


def _roles_from_unverified_jwt(token: str, claim_paths: list[str]) -> list[str]:
    """Return the first non-empty role list found at any of the given dotted paths."""
    try:
        payload = _unverified_claims(token)
    except jwt.PyJWTError:
        return []
    for path in claim_paths:
        node: Any = payload
        for part in path.split("."):
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(part)
        if isinstance(node, list) and node:
            return [str(r) for r in node if r]
    return []


def _extract_claims(payload: dict[str, Any], role_claim: str) -> OIDCClaims:
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        raise OIDCError(_("id_token missing required sub claim"))

    # Support dotted paths like "realm_access.roles"
    node: Any = payload
    for part in role_claim.split("."):
        if not isinstance(node, dict):
            node = []
            break
        node = node.get(part, [])
    roles: list[str] = [str(r) for r in node] if isinstance(node, list) else []

    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        raise OIDCError(_("id_token missing exp claim"))

    preferred_username = str(payload.get("preferred_username", sub))
    auth_time = payload.get("auth_time")

    return OIDCClaims(
        sub=sub,
        preferred_username=preferred_username,
        roles=roles,
        exp=int(exp),
        auth_time=int(auth_time) if isinstance(auth_time, (int, float)) else 0,
    )


@lru_cache(maxsize=1)
def get_oidc_client() -> OIDCClient:
    """Process-wide OIDC client, so the JWKS cache is shared across requests.

    The login and callback routes and the session-refresh dependency all go
    through this one instance rather than building a client (and re-fetching
    the signing keys) per request.
    """
    from app.config import get_settings
    from app.core.keycloak_users import logout_url

    settings = get_settings()
    return OIDCClient(
        auth_endpoint=settings.oidc_issuer_kc_auth,
        token_endpoint=settings.oidc_issuer_kc_token,
        logout_endpoint=logout_url(settings.oidc_issuer_kc_token),
        jwks_endpoint=settings.oidc_issuer_kc_certs,
        client_id=settings.manager_oidc_client_id,
        client_secret=settings.manager_oidc_client_secret,
        redirect_uri=settings.oidc_redirect_uri,
        role_claim=settings.oidc_role_claim,
        ssl_cert_file=settings.ssl_cert_file,
    )
