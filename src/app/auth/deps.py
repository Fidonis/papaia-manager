"""FastAPI dependencies for session-based authentication."""
from __future__ import annotations

import asyncio
import hashlib
import time
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status

from app.auth.oidc import OIDCClaims, OIDCError, get_oidc_client
from app.auth.roles import (
    CONNECT_ADMIN_ROLE,
    MEMORY_EDITOR_ROLE,
    MODEL_EDITOR_ROLE,
    has_manager_access,
    is_admin,
    is_auditor,
    is_confirmer,
    is_connect_admin,
    is_identity_admin,
    is_memory_editor,
    is_model_editor,
    may_approve_targets,
)
from app.config import Settings, get_settings
from app.core.audit import write_audit_entry
from app.i18n import gettext

# Renew the session this many seconds before the access token actually expires,
# so a request landing right on the boundary still goes through.
_REFRESH_SKEW_SECONDS = 60

# One in-flight refresh per refresh token (keyed by its SHA-256): a burst of
# concurrent pollers arriving with the same expired cookie makes a single
# Keycloak round-trip instead of racing token rotation.
_refresh_locks: dict[str, asyncio.Lock] = {}

# The outcome of a completed refresh, kept for a short window so the pollers
# that lost the race copy it instead of presenting the now-rotated old token.
_refresh_results: dict[str, tuple[float, dict[str, Any]]] = {}
_REFRESH_RESULT_TTL_SECONDS = 60.0


async def get_current_user(request: Request) -> OIDCClaims:
    """Return the authenticated user from the session or raise 401.

    An access token within ``_REFRESH_SKEW_SECONDS`` of expiry (or already past
    it) is refreshed transparently against Keycloak while its SSO session is
    still alive. Only once the refresh token is gone or rejected does this
    raise, which the 401 handler turns into a login redirect.
    """
    raw = request.session.get("user")
    if raw is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=gettext("not authenticated"),
            headers={"Location": "/auth/login"},
        )
    try:
        claims = OIDCClaims.from_dict(raw)
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=gettext("invalid session"),
        ) from exc

    if claims.exp - time.time() >= _REFRESH_SKEW_SECONDS:
        return claims

    refreshed = await _refresh_session(request)
    if refreshed is not None:
        return refreshed

    if claims.is_expired:
        request.session.clear()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=gettext("session expired"),
            headers={"Location": "/auth/login"},
        )
    # Still valid for a little longer: a transient Keycloak hiccup must not log
    # an active user out on the spot.
    return claims


async def _refresh_session(request: Request) -> OIDCClaims | None:
    """Renew ``request.session`` from the stored refresh token, or return None."""
    oidc_state = request.session.get("oidc")
    if not isinstance(oidc_state, dict):
        return None
    refresh_token = oidc_state.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        return None

    key = hashlib.sha256(refresh_token.encode()).hexdigest()
    lock = _refresh_locks.setdefault(key, asyncio.Lock())
    async with lock:
        now = time.time()
        _prune_refresh_state(now)

        cached = _refresh_results.get(key)
        if cached is not None:
            _apply_session(request, cached[1])
            return OIDCClaims.from_dict(cached[1]["user"])

        try:
            token_set = await get_oidc_client().refresh(
                refresh_token=refresh_token, previous=OIDCClaims.from_session(request.session)
            )
        except OIDCError:
            return None

        payload = {
            "user": token_set.claims.to_dict(),
            "oidc": {"refresh_token": token_set.refresh_token or refresh_token},
        }
        _refresh_results[key] = (now, payload)
        _apply_session(request, payload)
        return token_set.claims


def _apply_session(request: Request, payload: dict[str, Any]) -> None:
    request.session["user"] = payload["user"]
    request.session["oidc"] = payload["oidc"]


def _prune_refresh_state(now: float) -> None:
    for key in [
        k
        for k, (ts, _) in _refresh_results.items()
        if now - ts > _REFRESH_RESULT_TTL_SECONDS
    ]:
        _refresh_results.pop(key, None)
    # Locks are cheap; only sweep them if the map has genuinely run away, and
    # only those with no recent result behind them.
    if len(_refresh_locks) > 512:
        live = set(_refresh_results)
        for key in [k for k in _refresh_locks if k not in live]:
            _refresh_locks.pop(key, None)


def require_admin(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """Raise 403 if the authenticated user does not hold the admin role."""
    if not is_admin(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("admin role required"),
        )
    return claims


def require_identity_admin(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """Raise 403 unless the account holds the role that may manage users and roles."""
    if not is_identity_admin(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                gettext(
                    "the %(manager_identity_admin_role)s role is required to manage users and "
                    "roles"
                ) % {"manager_identity_admin_role": settings.manager_identity_admin_role}
            ),
        )
    return claims


def require_auditor(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """Raise 403 unless the account holds the auditors' role (the inventory, GV-21)."""
    if not is_auditor(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("the %(role)s role is required")
            % {"role": settings.manager_auditor_role},
        )
    return claims


def require_confirmer(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """Raise 403 unless the account may confirm requests for information or erasure."""
    if not is_confirmer(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("the %(role)s role is required")
            % {"role": settings.manager_confirm_role},
        )
    return claims


def require_memory_editor(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
) -> OIDCClaims:
    """Raise 403 unless the account may edit the memory of the company and of teams."""
    if not is_memory_editor(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("the %(role)s role is required") % {"role": MEMORY_EDITOR_ROLE},
        )
    return claims


def require_model_editor(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
) -> OIDCClaims:
    """Raise 403 unless the account may change the models of the gateway."""
    if not is_model_editor(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("the %(role)s role is required") % {"role": MODEL_EDITOR_ROLE},
        )
    return claims


def require_connect_admin(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
) -> OIDCClaims:
    """Raise 403 unless the account may store and delete the credentials of services."""
    if not is_connect_admin(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("the %(role)s role is required") % {"role": CONNECT_ADMIN_ROLE},
        )
    return claims


def require_connect_targets(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
) -> OIDCClaims:
    """Raise 403 unless the account may set up or approve targets of papaia Connect."""
    if not may_approve_targets(claims):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("the %(role)s role is required") % {"role": CONNECT_ADMIN_ROLE},
        )
    return claims


def require_step_up_subject(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """An account with an action that needs a fresh sign-in: an administrator, a confirming
    person, an editor of the shared memory or one who sets up or approves targets of papaia
    Connect. Signing in again grants nothing; each such action checks its own role."""
    if not (
        is_admin(claims, settings)
        or is_confirmer(claims, settings)
        or is_memory_editor(claims)
        or may_approve_targets(claims)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("admin role required"),
        )
    return claims


def require_manager_access(
    claims: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """Raise 403 unless the user holds either the admin or the user role."""
    if not has_manager_access(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("admin or user role required"),
        )
    return claims


# Route annotations. The name states the required tier, so a route's access
# level is readable at its signature instead of hidden in a shared alias.
AdminUser = Annotated[OIDCClaims, Depends(require_admin)]

# Step-up: a sensitive action needs a sign-in moments ago, not just a live session, so a
# stolen cookie or an unattended browser is not enough. See `app.routers.auth.step_up`.
STEP_UP_AT = "step_up_at"
STEP_UP_PENDING = "step_up_pending"
STEP_UP_SECONDS = 300
STEP_UP_SKEW_SECONDS = 5


def stepped_up(request: Request) -> bool:
    """Whether this session signed in again within the last `STEP_UP_SECONDS`."""
    at = request.session.get(STEP_UP_AT)
    return isinstance(at, int) and 0 <= time.time() - at < STEP_UP_SECONDS


async def require_step_up(
    request: Request, user: AdminUser, settings: Annotated[Settings, Depends(get_settings)]
) -> OIDCClaims:
    """An administrator who confirmed their sign-in just now, or 403 and an audit entry."""
    if not stepped_up(request):
        write_audit_entry(
            settings.papaia_config_dir,
            user=user.preferred_username,
            action="step-up.refused",
            target=request.url.path,
            result="failed",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext("Confirm your sign-in first; this action needs a fresh one."),
        )
    return user


SteppedUpAdmin = Annotated[OIDCClaims, Depends(require_step_up)]
AnyUser = Annotated[OIDCClaims, Depends(require_manager_access)]
AuditorUser = Annotated[OIDCClaims, Depends(require_auditor)]
IdentityAdmin = Annotated[OIDCClaims, Depends(require_identity_admin)]
MemoryEditor = Annotated[OIDCClaims, Depends(require_memory_editor)]
ModelEditor = Annotated[OIDCClaims, Depends(require_model_editor)]
ConnectAdmin = Annotated[OIDCClaims, Depends(require_connect_admin)]
ConnectTargetsUser = Annotated[OIDCClaims, Depends(require_connect_targets)]
ConfirmerUser = Annotated[OIDCClaims, Depends(require_confirmer)]
StepUpSubject = Annotated[OIDCClaims, Depends(require_step_up_subject)]


def require_platform_admin(
    claims: Annotated[OIDCClaims, Depends(require_admin)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> OIDCClaims:
    """An administrator of the manager who also holds the platform's administration role: the
    settings of the whole installation (brand, contact point, four eyes, delegation lifetime)
    are that role's (betrieb RE-19, E-18)."""
    if not is_identity_admin(claims, settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=gettext(
                "the %(role)s role is required to change the installation's settings"
            ) % {"role": settings.manager_identity_admin_role},
        )
    return claims


PlatformAdmin = Annotated[OIDCClaims, Depends(require_platform_admin)]
