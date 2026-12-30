"""The signed-in user's own access token, for calls that act with their rights.

The Users page does not use a service account or a credential of its own: it calls
Keycloak's Admin API with the access token of whoever is signed in, so Keycloak applies that
account's rights and nothing more. The session only keeps the refresh token (a cookie has no
room for a second token, and an access token in a cookie would be one more place for it), so
the access token is obtained from it on demand and held in memory for the few minutes it
lives.

The cache assumes one process, like the refresh state in `app.auth.deps`: the image runs a
single uvicorn worker. With more workers each would simply ask Keycloak for its own token.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass, field

from fastapi import Request

from app.auth.oidc import OIDCClaims, OIDCError, get_oidc_client

# Ask for a new token this long before the cached one expires, so a request that is already
# on its way does not arrive with a token that dies in transit.
_SKEW_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class _Entry:
    """What one refresh returned: the access token, and what the session has to hold now."""

    expires_at: float
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    claims: OIDCClaims


# sha256(refresh token) -> the result of its refresh. Keyed by the refresh token the cookie
# holds, which changes when Keycloak rotates it; both the old and the new key are filled so a
# second tab still carrying the old cookie is served from the same entry.
_cache: dict[str, _Entry] = {}
_locks: dict[str, asyncio.Lock] = {}


class UserTokenUnavailable(Exception):  # noqa: N818 - a state of the session, not a failure
    """The session cannot produce an access token: no refresh token, or Keycloak refused it."""


def _key(refresh_token: str) -> str:
    return hashlib.sha256(refresh_token.encode()).hexdigest()


def _prune(now: float) -> None:
    for key in [k for k, entry in _cache.items() if entry.expires_at <= now]:
        _cache.pop(key, None)
    if len(_locks) > 512:
        for key in [k for k in _locks if k not in _cache]:
            _locks.pop(key, None)


def clear() -> None:
    """Forget every cached token (tests)."""
    _cache.clear()
    _locks.clear()


def forget(refresh_token: str) -> None:
    """Drop the access token cached for a session that has ended (sign-out).

    The cache holds the same token under the old and the rotated refresh token, so every
    entry that carries it goes, not only the one for this key.
    """
    key = _key(refresh_token)
    entry = _cache.pop(key, None)
    _locks.pop(key, None)
    if entry is not None:
        for other in [k for k, e in _cache.items() if e.access_token == entry.access_token]:
            _cache.pop(other, None)


def _serve(request: Request, presented: str, entry: _Entry) -> str:
    """The access token of a cached refresh, with the request's session moved along.

    Every response writes the session cookie. A request that still holds the refresh token
    this entry replaced would hand it back to the browser, and Keycloak accepts a refresh token
    only once: the next refresh would end the session. A session that already holds the current
    token keeps its claims, which may be newer than the entry's.
    """
    if presented != entry.refresh_token:
        request.session["user"] = entry.claims.to_dict()
        request.session["oidc"] = {"refresh_token": entry.refresh_token}
    return entry.access_token


async def user_access_token(request: Request) -> str:
    """The access token of the account behind this request's session.

    Raises `UserTokenUnavailable` when the session has no refresh token or Keycloak no longer
    accepts it, which is the normal outcome once the SSO session has ended. The caller turns
    that into a 401, and the browser signs in again.
    """
    oidc_state = request.session.get("oidc")
    refresh_token = oidc_state.get("refresh_token") if isinstance(oidc_state, dict) else None
    if not isinstance(refresh_token, str) or not refresh_token:
        raise UserTokenUnavailable("the session has no refresh token")

    key = _key(refresh_token)
    cached = _cache.get(key)
    if cached is not None and cached.expires_at - time.time() > _SKEW_SECONDS:
        return _serve(request, refresh_token, cached)

    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        now = time.time()
        _prune(now)
        # Another request may have refreshed while this one waited for the lock.
        cached = _cache.get(key)
        if cached is not None and cached.expires_at - now > _SKEW_SECONDS:
            return _serve(request, refresh_token, cached)

        try:
            token_set = await get_oidc_client().refresh(
                refresh_token=refresh_token, previous=OIDCClaims.from_session(request.session)
            )
        except OIDCError as exc:
            raise UserTokenUnavailable("Keycloak no longer accepts the session") from exc
        if token_set.access_token is None:
            raise UserTokenUnavailable("Keycloak answered without an access token")

        rotated = token_set.refresh_token or refresh_token
        # A response without `expires_in` is held for a minute rather than trusted for long.
        expires_at = token_set.access_expires_at or now + 60.0
        entry = _Entry(expires_at, token_set.access_token, rotated, token_set.claims)
        _cache[key] = entry
        _cache[_key(rotated)] = entry

        # Keep the session in step with what Keycloak just issued, like the renewal in
        # `app.auth.deps` does: the next request must present the newest refresh token.
        request.session["user"] = token_set.claims.to_dict()
        request.session["oidc"] = {"refresh_token": rotated}
        return token_set.access_token
