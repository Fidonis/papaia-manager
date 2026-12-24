"""REST API: the realm roles an add-on leaves behind (core ADR 0049).

Two reads answer what deleting them would remove, one for the uninstall and one for the rollback
dialog; the upgrade review gets the same answer with its plan. The deletion itself is no route of
its own: the verbs of `api_addons` take the confirmation, check it here and pass
`--delete-roles` on.

Who may confirm is who may manage roles on the Users page, and the holders are read from
Keycloak with that account's own token.
"""
from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth.deps import AdminUser
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_identity_admin
from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core.addon_roles import (
    ROLLBACK,
    UNINSTALL,
    core_deletes_roles,
    describe_roles,
    fingerprint,
    roles_to_delete,
)
from app.core.addon_upgrades import deployment_entry, previous_version
from app.core.ctl import is_addon_name
from app.core.keycloak_users import (
    KeycloakError,
    KeycloakUnauthorizedError,
    KeycloakUsers,
    admin_endpoint,
)
from app.core.qdrant import tls_verify
from app.i18n import gettext
from app.routers.users_deps import KeycloakTransport

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/addons")


def _session_over() -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, gettext("session expired"))


async def role_preview(
    *,
    action: str,
    name: str,
    request: Request,
    user: OIDCClaims,
    settings: Settings,
    transport: KeycloakTransport,
    new_path: Path | None = None,
) -> dict[str, Any]:
    """What the dialog of `action` shows about the roles. `state`:

    - `none`: there is nothing to decide, or this installation keeps the roles as before;
    - `unlisted`: they cannot be listed now, so nobody can confirm them and they stay;
    - `forbidden`: there are roles (`names`), and the account may not delete them
      (`required_role` may);
    - `listed`: `roles` with their holders, and `confirm`, what a request sends to delete them."""
    if not settings.is_internal_keycloak or not core_deletes_roles(
        action,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
    ):
        return {"state": "none"}
    names = await roles_to_delete(
        name=name,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
        new_path=new_path,
    )
    if names is None:
        return {"state": "unlisted"}
    if not names:
        return {"state": "none"}
    if not is_identity_admin(user, settings):
        return {
            "state": "forbidden",
            "names": list(names),
            "required_role": settings.manager_identity_admin_role,
        }
    endpoint = admin_endpoint(settings.oidc_issuer_kc_token)
    if endpoint is None:
        return {"state": "unlisted"}
    try:
        token = await user_access_token(request)
    except UserTokenUnavailable as exc:
        raise _session_over() from exc
    try:
        async with KeycloakUsers(
            endpoint, token, verify=tls_verify(settings.ssl_cert_file), transport=transport
        ) as keycloak:
            uses = await describe_roles(keycloak, names)
    except KeycloakUnauthorizedError as exc:
        raise _session_over() from exc
    except KeycloakError as exc:
        log.warning("who holds the realm roles of %s cannot be read: %s", name, exc.detail)
        return {"state": "unlisted"}
    return {
        "state": "listed",
        "roles": [asdict(use) for use in uses],
        "confirm": fingerprint(action, name, uses),
    }


async def confirmed_roles(
    confirm: str,
    *,
    action: str,
    name: str,
    request: Request,
    user: OIDCClaims,
    settings: Settings,
    transport: KeycloakTransport,
    new_path: Path | None = None,
) -> tuple[str, ...]:
    """The roles a request confirmed for deletion. Refuses the request unless the account may
    delete them and the list is, right now, the one `confirm` was made from."""
    refusal = HTTPException(status.HTTP_403_FORBIDDEN, gettext(
        "deleting realm roles needs the role that manages users and roles"
    ))
    # Ahead of everything else: a confirmation from another account is refused unread.
    if not is_identity_admin(user, settings):
        raise refusal
    preview = await role_preview(
        action=action,
        name=name,
        request=request,
        user=user,
        settings=settings,
        transport=transport,
        new_path=new_path,
    )
    if preview.get("confirm") != confirm:
        raise HTTPException(status.HTTP_409_CONFLICT, gettext(
            "The realm roles or who holds them changed since they were shown, or they cannot be "
            "listed now. Check the list and confirm again."
        ))
    return tuple(role["name"] for role in preview["roles"])


def _registered(name: str, settings: Settings) -> dict[str, Any]:
    entry = deployment_entry(settings.papaia_config_dir, name) if is_addon_name(name) else None
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, gettext(
            "addon %(name)r is not installed"
        ) % {"name": name})
    return entry


@router.get("/{name}/uninstall-roles")
async def uninstall_roles(
    name: str,
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
    transport: KeycloakTransport,
) -> dict[str, Any]:
    """The realm roles uninstalling `name` could delete as well."""
    _registered(name, settings)
    return await role_preview(
        action=UNINSTALL,
        name=name,
        request=request,
        user=user,
        settings=settings,
        transport=transport,
    )


@router.get("/{name}/rollback-roles")
async def rollback_roles(
    name: str,
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
    transport: KeycloakTransport,
) -> dict[str, Any]:
    """The realm roles the version a rollback goes back to does not declare."""
    entry = _registered(name, settings)
    previous = previous_version(
        settings.papaia_config_dir, settings.papaia_workspace_dir, entry
    )
    if previous is None or not previous.available:
        return {"state": "none"}
    return await role_preview(
        action=ROLLBACK,
        name=name,
        request=request,
        user=user,
        settings=settings,
        transport=transport,
        new_path=previous.path,
    )
