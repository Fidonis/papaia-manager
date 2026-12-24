"""The realm roles an add-on leaves behind, and the confirmation of their deletion.

`papaia-ctl addon uninstall` deletes an add-on's realm roles only with `--delete-roles`, and so
do `addon upgrade` and `addon rollback` for the roles the other version no longer declares (core
ADR 0049). The manager runs papaia-ctl without a terminal, so it asks the core's own review step
which roles that would be, shows them with who holds them, and passes the flag only for a
confirmation of exactly that list. A core without the review step, an external identity provider
and a list that cannot be read all come to the same: the roles stay.
"""
from __future__ import annotations

import hashlib
import json
import logging
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from app.core.ctl import CtlError, review_addon_roles
from app.core.keycloak_users import KeycloakUsers
from app.core.nodes import is_distributed
from app.i18n import gettext

log = logging.getLogger(__name__)

UNINSTALL = "uninstall"
UPGRADE = "upgrade"
ROLLBACK = "rollback"

# The review step in the core's tools/lib/sh/addon.sh that an action runs ahead of
# `--delete-roles`. A core without it refuses the flag or does not have it yet.
_REVIEW_STEPS = {
    UNINSTALL: "_addon_review_roles()",
    UPGRADE: "_addon_review_dropped_roles()",
    ROLLBACK: "_addon_review_dropped_roles()",
}

# The exit statuses of the review commands that answer the question.
_NOTHING_TO_DELETE = 0
_LISTED = 10
# The exit status with which papaia-ctl refuses a verb.
_REFUSED = 2

# How many users and groups are named per role; the core counts up to as many.
MEMBER_LIMIT = 1000


@dataclass(frozen=True)
class RoleUse:
    """One role that would be deleted, and who would lose it."""

    name: str
    users: tuple[str, ...]
    more_users: bool
    groups: tuple[str, ...]
    more_groups: bool
    # The composite roles that contain it: their holders have it through those.
    included_in: tuple[str, ...]


def core_deletes_roles(action: str, *, workspace_dir: str, config_dir: str) -> bool:
    """Whether papaia-ctl of this installation can delete the roles for `action`.

    The script is read on every call, as for the upgrade verbs: a core is upgraded in place."""
    script = Path(workspace_dir) / "papaia" / "tools" / "lib" / "sh" / "addon.sh"
    try:
        known = _REVIEW_STEPS[action] in script.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    # In a distributed installation the core refuses the flag for an upgrade and a rollback:
    # the containers on the node are not recreated here and may still use the roles.
    return known and (action == UNINSTALL or not is_distributed(config_dir))


async def roles_to_delete(
    *, name: str, workspace_dir: str, config_dir: str, new_path: Path | None = None
) -> tuple[str, ...] | None:
    """The roles `--delete-roles` would delete now, sorted: empty when there are none, None when
    the core cannot say. `new_path` is the directory of the version an upgrade or a rollback
    moves to; without it the question is about an uninstall."""
    with tempfile.TemporaryDirectory(prefix="addon-roles-") as folder:
        plan = Path(folder) / "plan.json"
        try:
            code, _out, err = await review_addon_roles(
                name=name,
                workspace_dir=workspace_dir,
                config_dir=config_dir,
                plan_file=str(plan),
                new_path=None if new_path is None else str(new_path),
            )
        except CtlError as exc:
            log.warning("the realm roles of %s cannot be listed: %s", name, exc)
            return None
        if code == _NOTHING_TO_DELETE:
            return ()
        if code == _LISTED:
            try:
                roles = json.loads(plan.read_text(encoding="utf-8"))["roles"]
            except (OSError, ValueError, KeyError, TypeError):
                roles = None
            if isinstance(roles, list) and all(isinstance(r, str) and r for r in roles):
                return tuple(sorted(set(roles)))
    log.warning(
        "the realm roles of %s cannot be listed (exit %s): %s", name, code, err.strip()[-500:]
    )
    return None


async def describe_roles(keycloak: KeycloakUsers, names: Sequence[str]) -> tuple[RoleUse, ...]:
    """Who holds each of the roles `names`."""
    parents: dict[str, list[str]] = {}
    for role in await keycloak.list_roles():
        parent = role.get("name")
        if role.get("composite") and isinstance(parent, str):
            for child in await keycloak.role_composites(parent):
                if not child.get("clientRole"):
                    parents.setdefault(str(child.get("name")), []).append(parent)
    uses = []
    for name in names:
        users = await keycloak.role_users(name, limit=MEMBER_LIMIT)
        groups = await keycloak.role_groups(name, limit=MEMBER_LIMIT)
        uses.append(
            RoleUse(
                name=name,
                users=tuple(sorted(str(u.get("username") or u.get("id")) for u in users)),
                more_users=len(users) >= MEMBER_LIMIT,
                groups=tuple(sorted(str(g.get("path") or g.get("name")) for g in groups)),
                more_groups=len(groups) >= MEMBER_LIMIT,
                included_in=tuple(sorted(parents.get(name, []))),
            )
        )
    return tuple(uses)


async def ensure_unchanged(
    confirmed: tuple[str, ...],
    *,
    name: str,
    workspace_dir: str,
    config_dir: str,
    new_path: Path | None = None,
) -> None:
    """In the job, before papaia-ctl changes anything: fail it unless `--delete-roles` would
    delete exactly the confirmed roles."""
    now = await roles_to_delete(
        name=name, workspace_dir=workspace_dir, config_dir=config_dir, new_path=new_path
    )
    if now != confirmed:
        raise CtlError(
            gettext(
                "The realm roles to delete changed since they were confirmed, or cannot be listed "
                "now. Nothing was changed."
            ),
            exit_code=1,
        )


@asynccontextmanager
async def explaining_role_refusal(
    confirmed: tuple[str, ...],
    *,
    name: str,
    workspace_dir: str,
    config_dir: str,
    new_path: Path | None = None,
) -> AsyncIterator[None]:
    """Around the run of papaia-ctl in a job. With `--delete-roles` (`confirmed` not empty) it
    refuses before changing anything when it cannot list the roles. It exits the same way for
    other reasons, so the core is asked again before the failure is reported as that one."""
    try:
        yield
    except CtlError as exc:
        if (
            confirmed
            and exc.exit_code == _REFUSED
            and await roles_to_delete(
                name=name, workspace_dir=workspace_dir, config_dir=config_dir, new_path=new_path
            )
            is None
        ):
            raise CtlError(
                "papaia-ctl refused, and the realm roles cannot be listed now. Try again later, "
                "or repeat the action without deleting them.",
                exit_code=exc.exit_code,
            ) from exc
        raise


def fingerprint(action: str, name: str, uses: Sequence[RoleUse]) -> str:
    """What a person confirms: the hash of `action` on add-on `name` with exactly the roles and
    holders that were shown, so the confirmation counts for nothing else."""
    canonical = json.dumps(
        [action, name, [asdict(use) for use in uses]], sort_keys=True, separators=(",", ":")
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
