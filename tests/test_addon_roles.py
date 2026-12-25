"""The realm roles an add-on leaves behind (core ADR 0049): what the core is asked, what of its
answer counts, and who holds a role according to Keycloak.

The review step is replaced by a fake that writes the plan file the core writes, so no checkout of
the core is needed; Keycloak is `fake_keycloak`.
"""
from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_keycloak import REALM, TOKEN, FakeKeycloak

from app.core import addon_roles, ctl
from app.core.addon_roles import ROLLBACK, UNINSTALL, UPGRADE, RoleUse
from app.core.ctl import CtlError
from app.core.keycloak_users import AdminEndpoint, KeycloakUsers

# What `addon.sh` of a core with the steps contains; 1.15.0 has only the first.
UNINSTALL_STEP = "_addon_review_roles() {\n}\n"
DROPPED_STEP = "_addon_review_dropped_roles() {\n}\n"


def _core(tmp_path: Path, script: str) -> str:
    path = tmp_path / "workspace" / "papaia" / "tools" / "lib" / "sh" / "addon.sh"
    path.parent.mkdir(parents=True)
    path.write_text(script, encoding="utf-8")
    return str(tmp_path / "workspace")


def _supported(tmp_path: Path, script: str, *, topology: str = "") -> set[str]:
    workspace = _core(tmp_path, script)
    (tmp_path / "deployment.yaml").write_text(topology, encoding="utf-8")
    return {
        action
        for action in (UNINSTALL, UPGRADE, ROLLBACK)
        if addon_roles.core_deletes_roles(
            action, workspace_dir=workspace, config_dir=str(tmp_path)
        )
    }


@pytest.mark.parametrize(
    ("script", "actions"),
    [
        ("cmd_addon_uninstall() {\n}\n", set()),
        (UNINSTALL_STEP, {UNINSTALL}),
        (UNINSTALL_STEP + DROPPED_STEP, {UNINSTALL, UPGRADE, ROLLBACK}),
    ],
)
def test_only_what_the_core_has_a_step_for_is_offered(
    tmp_path: Path, script: str, actions: set[str]
) -> None:
    assert _supported(tmp_path, script) == actions


def test_a_distributed_installation_keeps_the_roles_of_an_upgrade_and_a_rollback(
    tmp_path: Path,
) -> None:
    offered = _supported(
        tmp_path, UNINSTALL_STEP + DROPPED_STEP, topology="topology:\n  mode: distributed\n"
    )

    assert offered == {UNINSTALL}


def test_a_workspace_without_a_core_offers_nothing(tmp_path: Path) -> None:
    assert not addon_roles.core_deletes_roles(
        UNINSTALL, workspace_dir=str(tmp_path), config_dir=str(tmp_path)
    )


# ── What the core is asked ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("new_path", "command", "extra"),
    [
        (None, "addon-roles-review", []),
        (Path("/versions/2"), "addon-dropped-roles-review", [f"--path={Path('/versions/2')}"]),
    ],
)
def test_the_review_is_asked_without_ever_asking_for_a_deletion(
    monkeypatch: pytest.MonkeyPatch, new_path: Path | None, command: str, extra: list[str]
) -> None:
    calls: list[tuple[str, list[str]]] = []

    async def run_py(*, command: str, extra_flags: list[str], **_: Any) -> tuple[int, str, str]:
        calls.append((command, extra_flags))
        return 0, "", ""

    monkeypatch.setattr(ctl, "_run_py", run_py)

    asyncio.run(
        addon_roles.roles_to_delete(
            name="docs", workspace_dir="/workspace", config_dir="/config", new_path=new_path
        )
    )

    ((asked, flags),) = calls
    assert asked == command
    assert flags[0] == "--name=docs"
    assert flags[1].startswith("--plan-file=")
    assert flags[2:] == extra
    assert "--delete-roles" not in flags


def test_a_name_that_is_not_an_add_on_name_reaches_nothing() -> None:
    with pytest.raises(ValueError):
        asyncio.run(
            ctl.review_addon_roles(
                name="--all", workspace_dir="/w", config_dir="/c", plan_file="/p"
            )
        )


def _answer(
    monkeypatch: pytest.MonkeyPatch, code: int, plan: str | None
) -> None:
    def write(plan_file: str) -> None:
        if plan is not None:
            Path(plan_file).write_text(plan, encoding="utf-8")

    async def review(*, plan_file: str, **_: Any) -> tuple[int, str, str]:
        write(plan_file)
        return code, "Realm roles of 'docs': free text that nothing reads\n", ""

    monkeypatch.setattr(addon_roles, "review_addon_roles", review)


def _ask() -> tuple[str, ...] | None:
    return asyncio.run(
        addon_roles.roles_to_delete(name="docs", workspace_dir="/w", config_dir="/c")
    )


@pytest.mark.parametrize(
    ("code", "plan", "roles"),
    [
        (10, json.dumps({"roles": ["docs-user", "docs-admin"]}), ("docs-admin", "docs-user")),
        # The dropped-roles review also lists the candidates.
        (10, json.dumps({"candidates": ["a", "b"], "roles": ["b"]}), ("b",)),
        (0, json.dumps({"roles": []}), ()),
        # Nothing to decide, such as with an external identity provider: no plan at all.
        (0, None, ()),
        # Cannot be listed, refused, or any other failure.
        (11, json.dumps({"candidates": ["a"], "roles": None}), None),
        (11, None, None),
        (2, None, None),
        (1, json.dumps({"roles": ["docs-user"]}), None),
        # Listed, but the plan does not say what.
        (10, None, None),
        (10, "not json", None),
        (10, json.dumps({"roles": None}), None),
        (10, json.dumps({"roles": [{"name": "x"}]}), None),
    ],
)
def test_only_a_listed_answer_names_roles(
    monkeypatch: pytest.MonkeyPatch, code: int, plan: str | None, roles: tuple[str, ...] | None
) -> None:
    _answer(monkeypatch, code, plan)

    assert _ask() == roles


def test_a_review_that_cannot_run_names_no_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    async def review(**_: Any) -> tuple[int, str, str]:
        raise CtlError("timed out", exit_code=ctl.TIMEOUT_EXIT_CODE)

    monkeypatch.setattr(addon_roles, "review_addon_roles", review)

    assert _ask() is None


@pytest.mark.parametrize(
    ("code", "plan"),
    [(10, json.dumps({"roles": ["docs-user", "docs-new"]})), (0, None), (11, None)],
)
def test_a_job_stops_unless_exactly_the_confirmed_roles_would_go(
    monkeypatch: pytest.MonkeyPatch, code: int, plan: str | None
) -> None:
    _answer(monkeypatch, code, plan)

    with pytest.raises(CtlError, match="Nothing was changed"):
        asyncio.run(
            addon_roles.ensure_unchanged(
                ("docs-user",), name="docs", workspace_dir="/w", config_dir="/c"
            )
        )


def test_a_job_goes_on_with_the_confirmed_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    _answer(monkeypatch, 10, json.dumps({"roles": ["docs-user"]}))

    asyncio.run(
        addon_roles.ensure_unchanged(
            ("docs-user",), name="docs", workspace_dir="/w", config_dir="/c"
        )
    )


# ── Who holds a role ─────────────────────────────────────────────────────────


def _describe(keycloak: FakeKeycloak, names: Sequence[str]) -> tuple[RoleUse, ...]:
    async def run() -> tuple[RoleUse, ...]:
        async with KeycloakUsers(
            AdminEndpoint("https://kc.test", REALM), TOKEN, transport=keycloak.transport()
        ) as client:
            return await addon_roles.describe_roles(client, names)

    return asyncio.run(run())


def _realm() -> FakeKeycloak:
    keycloak = FakeKeycloak()
    for name in ("docs-admin", "docs-user", "staff"):
        keycloak.roles[name] = {
            "id": name, "name": name, "composite": name == "staff", "clientRole": False,
        }
    keycloak.composites["staff"] = ["docs-user"]
    keycloak.add_user("zoe", roles=("docs-user",))
    keycloak.add_user("adam", roles=("docs-user", "docs-admin"))
    keycloak.role_groups["docs-user"] = ["/teams/sales", "/office"]
    return keycloak


def test_each_role_is_shown_with_its_users_groups_and_composites() -> None:
    keycloak = _realm()

    admin, user = _describe(keycloak, ["docs-admin", "docs-user"])

    assert admin == RoleUse("docs-admin", ("adam",), False, (), False, ())
    assert user == RoleUse(
        "docs-user", ("adam", "zoe"), False, ("/office", "/teams/sales"), False, ("staff",)
    )
    assert keycloak.wrote() == []


def test_a_role_with_more_holders_than_are_named_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(addon_roles, "MEMBER_LIMIT", 2)

    ((use),) = _describe(_realm(), ["docs-user"])

    assert use.more_users and use.more_groups


def test_the_confirmation_changes_with_the_roles_and_with_who_holds_them() -> None:
    keycloak = _realm()

    def confirm(role: str, action: str = "uninstall", name: str = "docs") -> str:
        return addon_roles.fingerprint(action, name, _describe(keycloak, [role]))

    first = confirm("docs-user")

    assert first.startswith("sha256:") and len(first) == len("sha256:") + 64
    assert first == confirm("docs-user")
    assert first != confirm("docs-user", action="rollback")
    assert first != confirm("docs-user", name="other")
    assert first != confirm("docs-admin")
    keycloak.add_user("late", roles=("docs-user",))
    assert first != confirm("docs-user")


# ── A run that papaia-ctl refused ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("confirmed", "exit_code", "now", "explained", "asked"),
    [
        (("docs-old",), 2, None, True, 1),
        # Refused for another reason: the roles can still be listed.
        (("docs-old",), 2, ("docs-old",), False, 1),
        (("docs-old",), 3, None, False, 0),
        ((), 2, None, False, 0),
    ],
)
def test_a_refusal_is_reported_as_an_unlisted_one_only_when_it_is(
    monkeypatch: pytest.MonkeyPatch, confirmed: tuple[str, ...], exit_code: int,
    now: tuple[str, ...] | None, explained: bool, asked: int,
) -> None:
    calls: list[str] = []

    async def listed(*, name: str, **_: Any) -> tuple[str, ...] | None:
        calls.append(name)
        return now

    monkeypatch.setattr(addon_roles, "roles_to_delete", listed)
    failure = CtlError("papaia-ctl exited", exit_code)

    async def run() -> None:
        async with addon_roles.explaining_role_refusal(
            confirmed, name="docs", workspace_dir="w", config_dir="c"
        ):
            raise failure

    with pytest.raises(CtlError) as raised:
        asyncio.run(run())

    assert (raised.value is not failure) is explained
    assert raised.value.exit_code == exit_code
    assert len(calls) == asked
