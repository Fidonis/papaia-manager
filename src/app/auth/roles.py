"""Authorization policy: which realm roles grant which level of access.

These predicates are deliberately free of FastAPI types so that the same
rule is applied everywhere it is needed: by the route dependencies in
`app.auth.deps`, by the login callback (which runs before a session
exists), and by the page context that drives navigation rendering.

Keeping the policy in one module is what makes "the API is restricted the
same way the UI is" verifiable rather than a matter of discipline.
"""
from __future__ import annotations

from app.auth.oidc import OIDCClaims
from app.config import Settings


def is_admin(claims: OIDCClaims, settings: Settings) -> bool:
    """True if the account holds the configured admin role."""
    return settings.manager_admin_role in claims.roles


def is_user(claims: OIDCClaims, settings: Settings) -> bool:
    """True if the account holds the configured dashboard-user role."""
    return settings.manager_user_role in claims.roles


def is_identity_admin(claims: OIDCClaims, settings: Settings) -> bool:
    """True if the account may manage the realm's users and roles.

    A tier of its own above the admin role: the Users page acts with the Keycloak rights of
    the signed-in account, which only this role carries, so a plain administrator is denied
    here before Keycloak would have to refuse them.
    """
    return settings.manager_identity_admin_role in claims.roles


def is_auditor(claims: OIDCClaims, settings: Settings) -> bool:
    """True if the account holds the auditors' role (`papaia-auditor`).

    Kept apart from the admin role on purpose (separation of duties): an administrator does
    not see the inventory through being one, and an auditor administers nothing.
    """
    return settings.manager_auditor_role in claims.roles


def is_confirmer(claims: OIDCClaims, settings: Settings) -> bool:
    """True if the account may confirm a request for information or erasure.

    The page "Data subject requests" is where such a request is confirmed.

    The confirmation role (`papaia-confirm`) or the platform's administration role, the two
    roles papaia-audit accepts for it. papaia-audit checks them again on every call, and it
    alone decides whether this person is the one a request names.
    """
    return (
        settings.manager_confirm_role in claims.roles
        or settings.manager_identity_admin_role in claims.roles
    )


# The realm role papaia-memory itself asks for; not a setting, because the service would not
# follow it.
MEMORY_EDITOR_ROLE = "memory-editor"


def is_memory_editor(claims: OIDCClaims) -> bool:
    """True if the account may edit the memory of the company and of teams.

    A right of its own that no administration role implies: what an entry says, every model
    reads. papaia-memory checks the role again on every call.
    """
    return MEMORY_EDITOR_ROLE in claims.roles


# The realm role the core creates for the models of the gateway (core ADR 0056).
MODEL_EDITOR_ROLE = "agentgateway-editor"


def is_model_editor(claims: OIDCClaims) -> bool:
    """True if the account may change the models of the gateway, their prices and keys.

    A right of its own that no administration role implies: a new model is another place
    data is sent to.
    """
    return MODEL_EDITOR_ROLE in claims.roles


# The realm role papaia Connect itself asks for; not a setting, for the same reason.
CONNECT_ADMIN_ROLE = "connect-admin"


def is_connect_admin(claims: OIDCClaims) -> bool:
    """True if the account may store and delete the credentials of services.

    A right of its own: the manager's administration role does not include it. The platform
    role `papaia-admin` does, as a composite of every module's admin role. papaia Connect
    checks the role again on every call.
    """
    return CONNECT_ADMIN_ROLE in claims.roles


# The platform's confirmation role as papaia Connect knows it, for the approval of a target.
CONNECT_CONFIRM_ROLE = "papaia-confirm"


def may_approve_targets(claims: OIDCClaims) -> bool:
    """True if the account may see the targets that wait for a second person."""
    return is_connect_admin(claims) or CONNECT_CONFIRM_ROLE in claims.roles


def has_manager_access(claims: OIDCClaims, settings: Settings) -> bool:
    """True if the account may use the manager at all.

    Admins are a superset of users -- they reach every surface a user
    reaches -- so this is an OR rather than a separate user-only tier. An auditor
    reaches the surfaces of a user too, plus the inventory, which names the role
    itself; so does a confirming person, plus the page "Data subject requests", an
    editor of the shared memory, plus the pages under "Memory", an editor of the
    models, plus the page "Models", and an administrator of papaia Connect, plus the pages
    "Service credentials" and "Targets for credentials"; the role that approves such a target
    is fixed in papaia Connect and need not be the configured confirmation role. An account
    holding none of them has no business getting a session.
    """
    return (
        is_admin(claims, settings)
        or is_user(claims, settings)
        or is_auditor(claims, settings)
        or is_confirmer(claims, settings)
        or is_memory_editor(claims)
        or is_model_editor(claims)
        or may_approve_targets(claims)
    )
