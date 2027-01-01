"""The page "Targets for credentials" (Ziele für Zugangsdaten): the servers papaia Connect may
hand credentials out for, and the forms that propose, approve and withdraw one.

papaia Connect decides everything here (`app.core.connect_registry`):

- a person with the role `connect-admin` proposes a target. While the four-eyes setting of the
  installation is off, Connect approves it at once; while it is on, the target waits;
- a waiting target is approved by another person with `connect-admin` or by one with the
  confirmation role `papaia-confirm`, who therefore opens this page as well and sees the waiting
  targets only. The proposer is refused (`CONNECT-FOUR-EYES`). Once the setting is off, a
  proposer with `connect-admin` may approve an own target that still waits; the audit entries
  of Connect and of the manager mark it (`selbstfreigabe`);
- only `connect-admin` refuses a waiting target or withdraws an approved one, which is the same
  step in Connect. A withdrawn target never comes back; a new one is proposed instead.

The manager checks a form only for what a person can put right without knowing Connect (an
address pasted with `https://`, a missing port); every other refusal is Connect's own. Each
change needs a sign-in of at most five minutes ago and leaves one entry in the audit log.
"""
from __future__ import annotations

import ipaddress
import re
import secrets
import socket
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import anyio
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from papaia_kit.catalog import SELF_APPROVAL_FLAG, four_eyes_required

from app.auth.deps import ConnectAdmin, ConnectTargetsUser, stepped_up
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_connect_admin
from app.config import Settings
from app.core import connect_registry as registry
from app.core import data_classes
from app.core.module_catalog import platform_catalog
from app.i18n import N_
from app.i18n import gettext as _
from app.routers.api_ingest_sources import registry_reason
from app.routers.ui_person_requests import TokenDep
from app.routers.ui_service_accounts import (
    AvailableDep,
    SettingsDep,
    audit,
    correlation,
    read_form,
    render,
    result_of,
    status_of,
)

router = APIRouter()

PAGE = "/connect-targets"
# (protocol, server kind of WebDAV) of Connect -> what the form calls it, the usual port.
KINDS: dict[tuple[str, str], tuple[str, int | None]] = {
    ("rest", ""): (N_("Web service (REST), such as a messaging or cloud service"), 443),
    ("mcp", ""): (N_("Integration (MCP)"), 443),
    ("webdav", "nextcloud"): ("Nextcloud", 443),
    ("webdav", "owncloud"): ("ownCloud", 443),
    ("webdav", "sharepoint"): ("SharePoint", 443),
    ("smb", ""): (N_("Windows share (SMB)"), 445),
    ("s3", ""): (N_("Object storage (S3)"), 443),
    ("sftp", ""): (N_("File server (SFTP)"), 22),
    ("imap", ""): (N_("Mailbox (IMAP)"), 993),
    ("smtp", ""): (N_("Mail server for sending (SMTP)"), 587),
    ("caldav", ""): (N_("Calendar (CalDAV)"), 443),
    ("carddav", ""): (N_("Address book (CardDAV)"), 443),
    ("sql", ""): (N_("Database (SQL)"), None),
}
# Connect demands at least one "group": who is in it may store accounts of their own on the target.
# It compares the names with the realm roles and the full group paths of the person's token, and it
# takes no name with a slash: a group of Keycloak (`/team`) does not match while the token carries
# full paths, only a realm role does.
# The page therefore asks for roles.
# When only services use a target, no person may be in it. The manager cannot tell for every
# person who opens this page which groups and roles exist, so it names one nobody makes by
# accident: this and a random part. Only a name of exactly this form is shown as "no person",
# and nobody can enter one: `services-only-team` may be a group with members.
SERVICES_ONLY = "services-only-"
_NOBODY = re.compile(r"services-only-[0-9a-f]{16}")
EXAMPLE = "api.example.com"
_ORDER = {"proposed": 0, "approved": 1}
_DONE = "connect_target_done"  # in the session: id and state of the target changed last
_FIELDS = ("kind", "host", "port", "max_class", "groups", "unencrypted")


def _kind(target: registry.Target) -> str:
    title, _port = KINDS.get((target.protocol, target.kind), (target.protocol, None))
    return _(title)


async def _targets(settings: Settings, token: str) -> tuple[registry.Target, ...]:
    cid = correlation()
    found = await anyio.to_thread.run_sync(lambda: registry.targets(settings, token, cid))
    return tuple(sorted(found, key=lambda t: (_ORDER.get(t.state, 2), t.host)))


def _self_approval(settings: Settings, user: OIDCClaims) -> bool:
    """Whether a proposer may approve an own target that waits: only `connect-admin`, and only
    while the four-eyes setting is off. Read where Connect reads it (the platform catalog; none
    counts as on). Connect decides, also while it has not seen a change of the setting yet."""
    return is_connect_admin(user) and not four_eyes_required(
        platform_catalog(settings.papaia_config_dir))


def _remember(request: Request, target: registry.Target) -> None:
    request.session[_DONE] = [target.id, target.state]


def _done(
    request: Request, found: tuple[registry.Target, ...], ident: str, admin: bool
) -> dict[str, Any]:
    """What the list says about the last change: only about one this session made, and only
    while the target still has the state it got. `done` in an address alone claims nothing."""
    last = request.session.get(_DONE)
    if not ident or not isinstance(last, list) or last[:1] != [ident]:
        return {}
    target = next((t for t in found if t.id == ident), None)
    if target is not None and last[1:] != [target.state]:
        return {}
    if admin:
        return {"changed": target} if target else {}
    # A confirming person only approves, and Connect no longer lists the target to her then.
    return {"approved": last[1:] == ["approved"]}


def _list_page(
    request: Request, user: OIDCClaims, code: int = 200, **context: Any
) -> HTMLResponse:
    return render(
        request, user, "connect_targets.html", code, kind=_kind, admin=is_connect_admin(user),
        class_title=data_classes.title, **context,
    )


def _listed(
    request: Request, user: OIDCClaims, settings: Settings, found: tuple[registry.Target, ...],
    code: int = 200, **context: Any,
) -> HTMLResponse:
    shown = tuple(t for t in found if t.state in _ORDER)
    if not is_connect_admin(user):
        # The confirming person decides about waiting targets; the others are not hers to use.
        shown = tuple(t for t in shown if t.state == "proposed")
    return _list_page(
        request, user, code, targets=shown, own=user.sub, alone=_self_approval(settings, user),
        ended=len(found) - len(shown), **context)


@router.get(PAGE, response_class=HTMLResponse)
async def targets_page(
    request: Request, user: ConnectTargetsUser, settings: SettingsDep, token: TokenDep,
    available: AvailableDep, done: str = "",
) -> HTMLResponse:
    """The targets as Connect shows them to this person. `done` is the id of the last change;
    what is said about it is the state the list has."""
    if not available:
        return _list_page(request, user, missing=True)
    try:
        found = await _targets(settings, token)
    except registry.ConnectError as exc:
        return _list_page(
            request, user, status_of(exc.reason), problem=registry_reason(exc.reason))
    return _listed(
        request, user, settings, found, **_done(request, found, done, is_connect_admin(user)))


# -- proposing -------------------------------------------------------------------------------


def _new_page(
    request: Request, user: OIDCClaims, values: dict[str, str], *, code: int = 200,
    problem: str | None = None, errors: dict[str, str] | None = None,
) -> HTMLResponse:
    labels = {"kind": _("Kind of server"), "host": _("Address of the server"),
              "port": _("Port"), "max_class": _("Highest data class"),
              "groups": _("Roles of persons (optional)")}
    choose = {"value": "", "label": _("Please choose")}
    return render(
        request, user, "connect_target_new.html", code, here=f"{PAGE}/new", values=values,
        problem=problem, errors=errors or {}, labels=labels, example=EXAMPLE,
        kinds=[choose, *({"value": f"{p}:{k}", "label": _(title)}
                         for (p, k), (title, _port) in KINDS.items())],
        classes=[choose, *({"value": c, "label": data_classes.title(c)}
                           for c in data_classes.scale())],
        meanings=[(data_classes.title(c), data_classes.definition(c))
                  for c in data_classes.scale()],
        summary=[{"id": f"target-{n}", "label": f"{labels[n]}: {t}"}
                 for n, t in (errors or {}).items()],
    )


@router.get(f"{PAGE}/new", response_class=HTMLResponse)
async def new_target(request: Request, user: ConnectAdmin) -> HTMLResponse:
    return _new_page(request, user, dict.fromkeys(_FIELDS, ""))


# Names a hosts file commonly gives the machine itself, beside *.localhost.
_OWN_NAMES = frozenset({
    "localhost", "localhost.localdomain", "localhost6", "localhost6.localdomain6",
    "ip6-localhost", "ip6-loopback",
})


def _own_machine(host: str) -> bool:
    """Whether `host` names the machine papaia Connect runs on, or a neighbour by a link-local
    address (there the metadata of a cloud server answers): never a server to sign in to."""
    name = host.strip("[]").rstrip(".")
    if name in _OWN_NAMES or name.endswith(".localhost"):
        return True
    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    try:
        address = ipaddress.ip_address(name.partition("%")[0])
    except ValueError:
        try:
            # 127.1, 2130706433 and 0x7f.0.0.1 are addresses to the resolver as well.
            address = ipaddress.IPv4Address(socket.inet_aton(name))
        except (OSError, ValueError):
            return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_link_local or address.is_unspecified


def _group_name(groups: tuple[str, ...]) -> str:
    """The groups of a target, which are roles, as a page names them: said to be nobody's only
    in the exact form."""
    names = ", ".join(groups)
    if groups and all(_NOBODY.fullmatch(g) for g in groups):
        return _("No person, services only (%(name)s)") % {"name": names}
    return _("Persons with one of these roles: %(roles)s") % {"roles": names}


def _spec(values: dict[str, str]) -> tuple[dict[str, Any], dict[str, str]]:
    """(the proposal as Connect takes it, errors by field)."""
    errors: dict[str, str] = {}
    protocol, _sep, kind = values["kind"].partition(":")
    usual = KINDS.get((protocol, kind))
    if usual is None:
        errors["kind"] = _("Choose the kind of server.")
    host = values["host"].lower()
    if _own_machine(host):
        errors["host"] = _(
            "This address is the server's own machine or a local one. Enter the address the "
            "service has in the network."
        )
    elif not host or any(c in host for c in "/:@ "):
        errors["host"] = _(
            "Enter the name of the server alone, for example %(example)s: without https, port, "
            "path or spaces."
        ) % {"example": EXAMPLE}
    port = values["port"] or (str(usual[1]) if usual and usual[1] else "")
    if not (port.isascii() and port.isdigit()) or not 0 < int(port) < 65536:
        errors["port"] = _("Enter a number from 1 to 65535.")
    if not data_classes.is_known(values["max_class"]):
        errors["max_class"] = _("Choose the highest data class.")
    groups = values["groups"].replace(",", " ").split()
    if any(g.lower().lstrip("/").startswith(SERVICES_ONLY) for g in groups):
        errors["groups"] = _(
            "Names that start with %(prefix)s are reserved. Leave the field empty when only "
            "services use the server."
        ) % {"prefix": SERVICES_ONLY}
    elif any("/" in g for g in groups):
        errors["groups"] = _(
            "Enter roles, not groups. The name of a role has no slash here."
        )
    if not groups:
        groups = [SERVICES_ONLY + secrets.token_hex(8)]
    if errors:
        return {}, errors
    return {"protocol": protocol, "kind": kind, "host": host, "port": int(port), "groups": groups,
            "max_class": values["max_class"], "tls": not values["unencrypted"]}, {}


@router.post(f"{PAGE}/new", response_class=HTMLResponse)
async def propose_target(
    request: Request, user: ConnectAdmin, settings: SettingsDep, token: TokenDep
) -> Response:
    form = await read_form(request, frozenset(_FIELDS))
    values = {name: str(form.get(name) or "").strip()[:512] for name in _FIELDS}
    if not stepped_up(request):
        audit(settings, user, "target.propose", "-", "refused", reason="not_fresh")
        return _new_page(
            request, user, values, code=status.HTTP_403_FORBIDDEN,
            problem=_("Confirm your sign-in first; this action needs a fresh one."),
        )
    spec, errors = _spec(values)
    if errors:
        return _new_page(
            request, user, values, code=status.HTTP_422_UNPROCESSABLE_CONTENT, errors=errors)
    about = {"protocol": spec["protocol"], "host": f"{spec['host']}:{spec['port']}"}
    cid = correlation()
    try:
        for known in await _targets(settings, token):
            if known.state in _ORDER and (known.protocol, known.kind, known.host, known.port) == (
                spec["protocol"], spec["kind"], spec["host"], spec["port"]
            ):
                return _new_page(
                    request, user, values, code=status.HTTP_409_CONFLICT,
                    problem=_("This target exists already; look at the list."),
                )
        target = await anyio.to_thread.run_sync(
            lambda: registry.propose_target(settings, token, cid, spec))
    except registry.ConnectError as exc:
        audit(settings, user, "target.propose", "-", result_of(exc.reason), **about,
              reason=exc.reason)
        problem = registry_reason(exc.reason)
        if exc.reason == "invalid":
            problem = _(
                "papaia Connect refused the target. Check the address (only letters, digits, "
                "dots and hyphens) and the roles (lower case, no spaces). An installation with "
                "the security profile for critical infrastructure takes encrypted targets only."
            )
        return _new_page(request, user, values, code=status_of(exc.reason), problem=problem)
    audit(settings, user, "target.propose", target.id, "ok", **about, state=target.state,
          **{SELF_APPROVAL_FLAG: target.state == "approved"})
    _remember(request, target)
    return RedirectResponse(
        f"{PAGE}?{urlencode({'done': target.id})}", status_code=status.HTTP_303_SEE_OTHER)


# -- approving and withdrawing ---------------------------------------------------------------


async def _decide_page(
    request: Request, user: OIDCClaims, settings: Settings, token: str, target_id: str,
    step: str, *, code: int = 200, problem: str | None = None,
) -> HTMLResponse:
    try:
        found = await _targets(settings, token)
    except registry.ConnectError as exc:
        return _list_page(
            request, user, status_of(exc.reason), problem=registry_reason(exc.reason))
    target = next((t for t in found if t.id == target_id and t.state in _ORDER), None)
    if target is None or (step == "approve" and target.state != "proposed"):
        # Decided meanwhile: a page with what happened and the list as it is now.
        return _listed(
            request, user, settings, found, code if problem else status.HTTP_404_NOT_FOUND,
            notice=problem or _("This target is no longer waiting, or does not exist."),
        )
    return render(
        request, user, "connect_target_decide.html", code, step=step, target=target,
        kind=_kind(target), own=target.proposed_by == user.sub, problem=problem,
        alone=_self_approval(settings, user),
        data_class=data_classes.title(target.max_class),
        groups=_group_name(target.groups),
    )


async def _decide(
    request: Request, user: OIDCClaims, settings: Settings, token: str, target_id: str, step: str,
    call: Callable[[Settings, str, str, str], registry.Target],
) -> Response:
    await read_form(request, frozenset())
    if not registry.is_account_id(target_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if not stepped_up(request):
        audit(settings, user, f"target.{step}", target_id, "refused", reason="not_fresh")
        return await _decide_page(
            request, user, settings, token, target_id, step, code=status.HTTP_403_FORBIDDEN,
            problem=_("Confirm your sign-in first; this action needs a fresh one."),
        )
    cid = correlation()
    try:
        target = await anyio.to_thread.run_sync(lambda: call(settings, token, cid, target_id))
    except registry.ConnectError as exc:
        audit(settings, user, f"target.{step}", target_id, result_of(exc.reason),
              reason=exc.reason)
        return await _decide_page(
            request, user, settings, token, target_id, step, code=status_of(exc.reason),
            problem=registry_reason(exc.reason),
        )
    # Connect marks the same in its own audit row: the proposer approved.
    alone = step == "approve" and target.proposed_by == user.sub
    audit(settings, user, f"target.{step}", target_id, "ok", **{SELF_APPROVAL_FLAG: alone})
    _remember(request, target)
    return RedirectResponse(
        f"{PAGE}?{urlencode({'done': target_id})}", status_code=status.HTTP_303_SEE_OTHER)


@router.get(f"{PAGE}/{{target_id}}/approve", response_class=HTMLResponse)
async def approve_page(
    request: Request, target_id: str, user: ConnectTargetsUser, settings: SettingsDep,
    token: TokenDep,
) -> HTMLResponse:
    return await _decide_page(request, user, settings, token, target_id, "approve")


@router.post(f"{PAGE}/{{target_id}}/approve", response_class=HTMLResponse)
async def approve_target(
    request: Request, target_id: str, user: ConnectTargetsUser, settings: SettingsDep,
    token: TokenDep,
) -> Response:
    return await _decide(
        request, user, settings, token, target_id, "approve", registry.approve_target)


@router.get(f"{PAGE}/{{target_id}}/withdraw", response_class=HTMLResponse)
async def withdraw_page(
    request: Request, target_id: str, user: ConnectAdmin, settings: SettingsDep, token: TokenDep
) -> HTMLResponse:
    return await _decide_page(request, user, settings, token, target_id, "withdraw")


@router.post(f"{PAGE}/{{target_id}}/withdraw", response_class=HTMLResponse)
async def withdraw_target(
    request: Request, target_id: str, user: ConnectAdmin, settings: SettingsDep, token: TokenDep
) -> Response:
    return await _decide(
        request, user, settings, token, target_id, "withdraw", registry.withdraw_target)
