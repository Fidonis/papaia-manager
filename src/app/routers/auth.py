"""OIDC Authorization Code Flow routes: login, callback, logout."""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse, Response

from app.auth import user_token
from app.auth.csrf import verify_csrf
from app.auth.deps import STEP_UP_AT, STEP_UP_PENDING, STEP_UP_SKEW_SECONDS, StepUpSubject
from app.auth.oidc import OIDCClaims, OIDCError, _pkce_pair, get_oidc_client
from app.auth.roles import has_manager_access
from app.config import Settings, get_settings
from app.core import prefs
from app.i18n import gettext as _

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth")


def _safe_next(raw: str) -> str | None:
    """Return `raw` if it is a safe same-origin path to redirect back to.

    Only absolute paths on this origin: no scheme, no host, no
    protocol-relative "//host" form, no backslash or control-character tricks.
    """
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return None
    if any(ch in raw for ch in ("\\", "\x00", "\n", "\r", "\t")):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc:
        return None
    return raw


def _make_state(secret: str, verifier: str) -> str:
    """Embed the PKCE verifier in an HMAC-signed state token.

    Format: <sha256_hex_64chars>.<verifier_43chars>
    The verifier uses only [A-Za-z0-9-_] so the single dot is an unambiguous
    separator. Signing prevents state forgery without relying on the session cookie.
    """
    mac = hmac.new(secret.encode(), verifier.encode(), hashlib.sha256).hexdigest()
    return f"{mac}.{verifier}"


def _parse_state(secret: str, state: str) -> str | None:
    """Verify state signature and return the embedded verifier, or None on failure."""
    if "." not in state:
        return None
    mac_part, verifier = state.split(".", 1)
    expected = hmac.new(secret.encode(), verifier.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(mac_part, expected):
        return None
    return verifier


@router.get("/login")
async def login(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    next_: Annotated[str, Query(alias="next")] = "",
) -> RedirectResponse:
    """Redirect the browser to Keycloak with a PKCE challenge.

    A safe same-origin `next` path is remembered in the session so the
    callback can return the browser to where it was sent away from.
    """
    dest = _safe_next(next_)
    if dest is not None:
        request.session["post_login_redirect"] = dest

    client = get_oidc_client()
    verifier, challenge = _pkce_pair()
    state = _make_state(settings.manager_session_secret, verifier)
    auth_url = client.build_auth_url(state, challenge)
    logger.info("auth/login: redirecting, state=%s...", state[:8])
    return RedirectResponse(auth_url, status_code=status.HTTP_302_FOUND)


@router.get("/step-up")
async def step_up(
    request: Request,
    user: StepUpSubject,
    settings: Annotated[Settings, Depends(get_settings)],
    next_: Annotated[str, Query(alias="next")] = "/",
) -> RedirectResponse:
    """Send an administrator, a confirming person or an editor of the shared memory to
    Keycloak to sign in again before a sensitive action (a change of the nodes, the
    confirmation of a person request, naming who may edit a team's memory).

    The pending entry ties the callback to this redirect through the PKCE verifier: an
    ordinary login in another tab is not mistaken for the step-up, and one the provider
    answered without asking for the password is refused by the `auth_time` check.
    """
    verifier, challenge = _pkce_pair()
    request.session[STEP_UP_PENDING] = {
        "verifier": hashlib.sha256(verifier.encode()).hexdigest(),
        "sub": user.sub,
        "at": int(time.time()),
        "auth_time": user.auth_time,
        "next": _safe_next(next_) or "/",
    }
    state = _make_state(settings.manager_session_secret, verifier)
    url = get_oidc_client().build_auth_url(state, challenge, step_up=True)
    return RedirectResponse(url, status_code=status.HTTP_302_FOUND)


def _finish_step_up(request: Request, verifier: str, claims: OIDCClaims) -> str | None:
    """The path to return to when this callback ends a step-up, else None."""
    pending = request.session.get(STEP_UP_PENDING)
    digest = hashlib.sha256(verifier.encode()).hexdigest()
    if not isinstance(pending, dict) or pending.get("verifier") != digest:
        request.session.pop(STEP_UP_AT, None)
        return None
    request.session.pop(STEP_UP_PENDING, None)
    # A provider that ignored `prompt=login` keeps the old `auth_time`; one that signed in
    # another account is not this administrator confirming anything. Compared with the
    # provider's own earlier answer, since it may run on another machine with another clock.
    # A session from before `auth_time` was kept has only this machine's clock to go by.
    previous = int(pending.get("auth_time") or 0)
    if previous:
        fresh = claims.auth_time > previous
    else:
        fresh = claims.auth_time >= int(pending["at"]) - STEP_UP_SKEW_SECONDS
    if claims.sub != pending["sub"] or not fresh:
        logger.warning("auth/step-up: refused for %s", claims.preferred_username)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("The sign-in could not be confirmed. Sign in again and retry."),
        )
    request.session[STEP_UP_AT] = int(time.time())
    return str(pending["next"])


@router.get("/callback")
async def callback(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    code: str = "",
    state: str = "",
    error: str = "",
) -> Response:
    """Handle the Keycloak redirect; validate state, exchange code, set session."""
    if error:
        logger.warning("OIDC error from provider: %s", error)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("authentication error: %(error)s") % {"error": error},
        )

    code_verifier = _parse_state(settings.manager_session_secret, state)
    if not code_verifier:
        logger.warning("auth/callback: invalid or missing state parameter")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("missing OIDC session state — please start login again"),
        )
    if not code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("missing authorization code"),
        )

    client = get_oidc_client()
    try:
        token_set = await client.exchange_code(code=code, code_verifier=code_verifier)
    except OIDCError as exc:
        logger.warning("OIDC token exchange failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("authentication failed"),
        ) from exc

    claims = token_set.claims
    # Gate the session on holding *any* known role. Per-surface authorization
    # happens in the route dependencies; rejecting non-admins here would lock
    # dashboard users out of the application entirely.
    if not has_manager_access(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("your account does not have a role granting access to this application"),
        )

    stepped_up_to = _finish_step_up(request, code_verifier, claims)
    request.session["user"] = claims.to_dict()
    if token_set.refresh_token:
        # Lets the session be renewed on its own until the Keycloak SSO session
        # itself ends -- see app.auth.deps._refresh_session.
        request.session["oidc"] = {"refresh_token": token_set.refresh_token}
    logger.info("user %s authenticated successfully", claims.preferred_username)
    # With Mein Bereich, language and appearance come from the platform's preference service.
    await prefs.load_on_sign_in(request, settings, token_set.access_token)

    if stepped_up_to is not None:
        return RedirectResponse(stepped_up_to, status_code=status.HTTP_302_FOUND)
    dest = request.session.pop("post_login_redirect", "/")
    if not isinstance(dest, str) or not dest.startswith("/"):
        dest = "/"
    return RedirectResponse(dest, status_code=status.HTTP_302_FOUND)


@router.post("/logout")
async def logout(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    pk_csrf: Annotated[str, Form()] = "",
) -> Response:
    """End the Keycloak session, clear the manager's own and show the login page.

    The account menu's sign-out is a plain HTML form, so the CSRF token arrives as a form
    field: `pk_csrf` from the platform's shared frame, `csrf_token` from older forms. There is
    deliberately no GET variant: it would end the SSO session shared with the rest of the
    stack for anyone who can make a browser load a link.

    The login page is the one the Keycloak realm shows: with its SSO session over, the
    redirect to `/auth/login` is answered with the login form instead of a silent sign-in.
    A Keycloak that cannot be reached must not keep the user signed in to the manager, so
    that failure is logged and the local session is cleared regardless.
    """
    session = request.session
    refresh_token = _refresh_token(session)
    if not session.get("user") and refresh_token is None:
        # An expired session in a stale tab: nothing to end and nothing to protect.
        session.clear()
        return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)

    verify_csrf(request, pk_csrf or csrf_token)

    username = _username(session)
    if refresh_token is not None:
        try:
            if not await get_oidc_client().end_session(refresh_token=refresh_token):
                logger.info("auth/logout: the provider has no logout endpoint; local only")
        except OIDCError as exc:
            logger.warning("auth/logout: could not end the Keycloak session: %s", exc)
        user_token.forget(refresh_token)

    session.clear()
    logger.info("user %s signed out", username)
    return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)


def _refresh_token(session: dict[str, Any]) -> str | None:
    oidc_state = session.get("oidc")
    token = oidc_state.get("refresh_token") if isinstance(oidc_state, dict) else None
    return token if isinstance(token, str) and token else None


def _username(session: dict[str, Any]) -> str:
    user = session.get("user")
    name = user.get("preferred_username") if isinstance(user, dict) else None
    return name if isinstance(name, str) and name else "unknown"
