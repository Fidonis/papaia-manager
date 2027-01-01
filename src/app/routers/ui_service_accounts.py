"""The page "Service credentials" (Zugangsdaten für Dienste): the accounts papaia Connect keeps
for the services of the platform and of add-ons, and the forms that add and delete one.

An account belongs to a service account (`service:<service account>`), sits on an approved
target and holds a credential that only this service account gets, sealed for one call. Connect
decides with the person's realm role `connect-admin` (`app.core.connect_registry`), the only
role that opens this page. A changed credential is a new account: it is added here, the service
is switched to its id, and the old one is deleted.

What a person enters as a credential

- comes in the body of one POST of at most `_MAX_FORM` bytes and goes on in one call to Connect;
- is never part of a page, an address, a message, a log line, an audit entry or the session. A
  form that is refused comes back without it, and it is entered again;
- answers with a redirect once it is stored, so neither a reload nor "Back" sends it again.

Adding and deleting need a sign-in of at most five minutes ago (`stepped_up`). No second person
confirms them: with four eyes on, one approves the target an account sits on (Connect, ADR 0003).
Every attempt to add or delete, a refused one too, is one entry in the audit log with the reason
of a failure: an addition with the service account, the target and the names of the fields, a
deletion with the account id; never the label or user name, where a credential may have been
pasted by mistake. A form sent back for a mistake in a field is no attempt and leaves none.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Annotated, Any
from urllib.parse import quote, urlencode

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from papaia_kit.correlation import new_correlation_id
from starlette.datastructures import FormData, UploadFile

from app.auth.csrf import get_csrf_token, verify_csrf
from app.auth.deps import ConnectAdmin, stepped_up
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import connect_registry as registry
from app.core import data_classes, kit_audit
from app.core.audit import write_audit_entry
from app.i18n import N_
from app.i18n import gettext as _
from app.i18n import runtime as i18n_runtime
from app.routers.api_ingest_sources import registry_reason
from app.routers.ui import _ctx, _no_store
from app.routers.ui_person_requests import TokenDep
from app.shell import frame_language
from app.templating import templates as _templates

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]
PAGE = "/service-accounts"

# Limits of Connect: 4096 characters a field, 16 KiB a request.
_MAX_VALUE = 4096
_MAX_FORM = 16 * 1024
_MAX_LABEL = 80
_MAX_USERNAME = 254
_PATH = re.compile(r"(/[A-Za-z0-9._~%@+-]+)*/?")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

# The credential fields of Connect: what the page calls them.
FIELDS: dict[str, str] = {
    "password": N_("Password"),
    "token": N_("Access key"),
    "client_secret": N_("Client secret"),
    "api_key": N_("API key"),
    "secret_access_key": N_("Secret access key"),
    "private_key": N_("Private key (file)"),
    "passphrase": N_("Passphrase of the private key"),
}
# Which of them the form offers for a target. Connect takes every field for every protocol.
_OFFERED: dict[str, tuple[str, ...]] = {
    "rest": ("token", "client_secret", "api_key", "password"),
    "mcp": ("token", "client_secret", "api_key", "password"),
    "webdav": ("password", "token", "client_secret"),
    "smb": ("password",),
    "s3": ("secret_access_key",),
    "sftp": ("password", "private_key", "passphrase"),
}
_OFFERED_ELSE = ("password", "token")
_PLAIN = ("label", "username", "path")
# After these the registry may have stored the account all the same.
_UNSURE = frozenset({"closed", "unavailable"})


def get_available(settings: SettingsDep) -> bool:
    """Whether the platform runs papaia Connect; the page checks answer for themselves."""
    return registry.available(settings)


AvailableDep = Annotated[bool, Depends(get_available)]


def correlation() -> str:
    return kit_audit.current_binding().correlation_id or new_correlation_id()


# What the audit log calls a failure that is a refusal, of the registry or of the sign-in.
_REFUSALS = {"no_role": "denied", "four_eyes": "denied", "unauthenticated": "refused"}


def result_of(reason: str) -> str:
    return _REFUSALS.get(reason, "failed")


def status_of(reason: str) -> int:
    if reason in ("no_role", "unauthenticated", "four_eyes"):
        return status.HTTP_403_FORBIDDEN
    if reason == "not_found":
        return status.HTTP_404_NOT_FOUND
    if reason == "state":
        return status.HTTP_409_CONFLICT
    if reason in ("invalid", "target_not_approved"):
        return status.HTTP_422_UNPROCESSABLE_CONTENT
    return status.HTTP_503_SERVICE_UNAVAILABLE


def _choice_label(target: registry.Target) -> str:
    """A target in a choice: with what tells two of them for one server apart."""
    parts = [_place(target), data_classes.title(target.max_class)]
    return " · ".join(parts if target.tls else [*parts, _("Not encrypted")])


def _place(target: registry.Target | None) -> str:
    if target is None:
        return "–"
    host = f"{target.host}:{target.port}" if target.port else target.host
    kind = f"{target.protocol}, {target.kind}" if target.kind else target.protocol
    return f"{host} ({kind})"


def render(
    request: Request, user: OIDCClaims, name: str, code: int = 200, here: str = "", **context: Any
) -> HTMLResponse:
    """`here`: where a fresh sign-in leads back to, when that is not the path of the request."""
    return _no_store(
        _templates.TemplateResponse(
            request,
            name,
            _ctx(
                request,
                user,
                **{"problem": None, **context},
                place=_place,
                choice_label=_choice_label,
                stepped_up=stepped_up(request),
                step_up_href=f"/auth/step-up?next={quote(here or request.url.path, safe='')}",
                pk_lang=frame_language(i18n_runtime.locale_state().locale),
                pk_csrf=get_csrf_token(request),
            ),
            status_code=code,
        )
    )


async def _owned(settings: Settings, token: str, cid: str) -> registry.ServiceOwned:
    return await anyio.to_thread.run_sync(lambda: registry.service_owned(settings, token, cid))


async def _approved(settings: Settings, token: str, cid: str) -> tuple[registry.Target, ...]:
    found = await anyio.to_thread.run_sync(lambda: registry.targets(settings, token, cid))
    return tuple(sorted((t for t in found if t.state == "approved"), key=lambda t: t.host))


def _find(owned: registry.ServiceOwned, account_id: str) -> registry.Account | None:
    return next((a for a in owned.accounts if a.id == account_id), None)


def audit(
    settings: Settings, user: OIDCClaims, action: str, target: str, result: str, **params: Any
) -> None:
    write_audit_entry(
        settings.papaia_config_dir,
        user=user.preferred_username,
        action=f"connect.{action}",
        target=target,
        params={k: v for k, v in params.items() if v} or None,
        result=result,
    )


async def read_form(request: Request, allowed: frozenset[str]) -> FormData:
    """The form of one POST: checked for its size before it is read, for the session's token and
    for fields it may hold, each once. A message never names a value."""
    length = request.headers.get("content-length", "")
    if not length.isdigit() or int(length) > _MAX_FORM:
        raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=_("Too large."))
    form = await request.form(max_files=1, max_fields=16, max_part_size=_MAX_FORM)
    token = form.get("pk_csrf")
    verify_csrf(request, token if isinstance(token, str) else None)
    names = [name for name, _value in form.multi_items()]
    if set(names) - allowed - {"pk_csrf"} or len(names) != len(set(names)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_("Invalid value.")
        )
    return form


# -- the list --------------------------------------------------------------------------------


@router.get(PAGE, response_class=HTMLResponse)
async def service_accounts_page(
    request: Request,
    user: ConnectAdmin,
    settings: SettingsDep,
    token: TokenDep,
    available: AvailableDep,
    added: str = "",
    replaces: str = "",
    deleted: str = "",
) -> HTMLResponse:
    """The accounts of services; reading writes nothing. `added`, `replaces` and `deleted` are
    ids of the last action, shown only as far as the list bears them out."""
    if not available:
        return render(request, user, "service_accounts.html", missing=True)
    cid = correlation()
    try:
        owned = await _owned(settings, token, cid)
        targets = await _approved(settings, token, cid)
    except registry.ConnectError as exc:
        return render(
            request, user, "service_accounts.html", status_of(exc.reason),
            problem=registry_reason(exc.reason),
        )
    new, old = _find(owned, added), _find(owned, replaces)
    # Only what a replacement leaves: a second account of the same service on the same target.
    if not (new and old and old.id != new.id and old.service_account == new.service_account
            and old.target == new.target):
        old = None
    return render(
        request, user, "service_accounts.html",
        accounts=sorted(owned.accounts, key=lambda a: (a.service_account, a.label)),
        service_accounts=owned.service_accounts,
        targets=targets,
        added=new,
        replaced=old,
        deleted=bool(deleted) and _find(owned, deleted) is None,
    )


# -- adding ----------------------------------------------------------------------------------


def _choice(
    owned: registry.ServiceOwned, targets: tuple[registry.Target, ...], values: dict[str, str]
) -> tuple[registry.Target | None, registry.Account | None]:
    """The target the form is for and the account it replaces, from what the registry lists."""
    replaced = _find(owned, values["replace"])
    target = next((t for t in targets if t.id == values["target"]), None)
    if values["service_account"] not in owned.service_accounts:
        target = None
    return target, replaced


def _new_page(
    request: Request,
    user: OIDCClaims,
    values: dict[str, str],
    target: registry.Target,
    replaced: registry.Account | None,
    *,
    code: int = 200,
    problem: str | None = None,
    errors: dict[str, str] | None = None,
) -> HTMLResponse:
    offered = _OFFERED.get(target.protocol, _OFFERED_ELSE)
    labels = {"label": _("Label"), "username": _("User name or id"), "path": _("Path")}
    labels |= {name: _(FIELDS[name]) for name in offered}
    chosen = {name: values[name] for name in ("service_account", "target", "replace")}
    return render(
        request, user, "service_account_new.html", code, here=f"{PAGE}/new?{urlencode(chosen)}",
        values=values, target=target, replaced=replaced, problem=problem, errors=errors or {},
        fields=[(name, labels[name]) for name in offered],
        summary=[{"id": f"account-{n}", "label": f"{labels[n]}: {t}"}
                 for n, t in (errors or {}).items()],
    )


def _choose_again(request: Request, user: OIDCClaims, *, code: int) -> HTMLResponse:
    return render(request, user, "service_account_new.html", code, target=None, replaced=None)


@router.get(f"{PAGE}/new", response_class=HTMLResponse)
async def new_service_account(
    request: Request,
    user: ConnectAdmin,
    settings: SettingsDep,
    token: TokenDep,
    service_account: str = "",
    target: str = "",
    replace: str = "",
) -> Response:
    cid = correlation()
    try:
        owned = await _owned(settings, token, cid)
        targets = await _approved(settings, token, cid)
    except registry.ConnectError as exc:
        return render(
            request, user, "service_accounts.html", status_of(exc.reason),
            problem=registry_reason(exc.reason),
        )
    values = {"service_account": service_account, "target": target, "replace": replace,
              **dict.fromkeys(_PLAIN, "")}
    old = _find(owned, replace)
    if old is not None and old.target is not None:
        values |= {"service_account": old.service_account, "target": old.target.id,
                   "label": old.label, "username": old.username, "path": old.path}
    chosen, replaced = _choice(owned, targets, values)
    if chosen is None:
        nothing = not (service_account or target or replace)
        return _choose_again(request, user, code=200 if nothing else status.HTTP_404_NOT_FOUND)
    return _new_page(request, user, values, chosen, replaced)


def _check_plain(values: dict[str, str]) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not values["label"] or len(values["label"]) > _MAX_LABEL:
        errors["label"] = _("Enter 1 to %(max)d characters.") % {"max": _MAX_LABEL}
    if not values["username"] or len(values["username"]) > _MAX_USERNAME:
        errors["username"] = _("Enter 1 to %(max)d characters.") % {"max": _MAX_USERNAME}
    path = values["path"]
    if len(path) > 512 or not _PATH.fullmatch(path) or ".." in path.split("/"):
        errors["path"] = _(
            "Enter a path that starts with / and holds no spaces, or leave it empty."
        )
    for name in _PLAIN:
        if _CONTROL.search(values[name]):
            errors.setdefault(name, _("Invalid value."))
    return errors


async def _secrets(
    form: FormData, offered: tuple[str, ...]
) -> tuple[dict[str, str], dict[str, str]]:
    """(the credential fields that hold something, errors by field). No error names a value."""
    secret: dict[str, str] = {}
    errors: dict[str, str] = {}
    for name in offered:
        raw = form.get(name)
        if isinstance(raw, UploadFile):
            try:
                value = (await raw.read()).decode("utf-8")
            except UnicodeDecodeError:
                value = "?"  # not a text file: refused below
        else:
            value = raw or ""
        if not value:
            continue
        if len(value) > _MAX_VALUE:
            errors[name] = _("At most %(max)d characters.") % {"max": _MAX_VALUE}
        elif name == "private_key" and "PRIVATE KEY-----" not in value:
            errors[name] = _("This file is no private key in text form (PEM or OpenSSH).")
        elif name not in ("private_key", "password", "passphrase") and value != value.strip():
            errors[name] = _("The value starts or ends with a space. Copy it again without it.")
        secret[name] = value
    if not secret:
        errors[offered[0]] = _("Fill in at least one of the secret fields.")
    elif set(secret) == {"passphrase"}:
        errors["private_key"] = _("A passphrase needs the private key it belongs to.")
    return secret, errors


@router.post(f"{PAGE}/new", response_class=HTMLResponse)
async def add_service_account(
    request: Request, user: ConnectAdmin, settings: SettingsDep, token: TokenDep
) -> Response:
    form = await read_form(
        request, frozenset({"service_account", "target", "replace", *_PLAIN, *FIELDS})
    )
    values = {
        name: str(form.get(name) or "").strip()
        for name in ("service_account", "target", "replace", *_PLAIN)
    }
    cid = correlation()
    try:
        owned = await _owned(settings, token, cid)
        targets = await _approved(settings, token, cid)
    except registry.ConnectError as exc:
        audit(settings, user, "service_account.add", "-",
              _REFUSALS.get(exc.reason, "failed"), reason=exc.reason)
        return render(
            request, user, "service_accounts.html", status_of(exc.reason),
            problem=registry_reason(exc.reason),
        )
    target, replaced = _choice(owned, targets, values)
    if target is None:
        audit(settings, user, "service_account.add", "-", "failed", reason="not_offered")
        return _choose_again(request, user, code=status.HTTP_404_NOT_FOUND)
    about = {"service_account": values["service_account"], "connect_target": target.id}
    if not stepped_up(request):
        audit(settings, user, "service_account.add", "-", "refused", **about, reason="not_fresh")
        return _new_page(
            request, user, values, target, replaced, code=status.HTTP_403_FORBIDDEN,
            problem=_("Confirm your sign-in first; this action needs a fresh one."),
        )
    secret, wrong = await _secrets(form, _OFFERED.get(target.protocol, _OFFERED_ELSE))
    errors = _check_plain(values) | wrong
    if errors:
        return _new_page(
            request, user, values, target, replaced,
            code=status.HTTP_422_UNPROCESSABLE_CONTENT, errors=errors,
        )
    about["fields"] = ", ".join(secret)
    add: Callable[[], registry.Account] = lambda: registry.add_service_owned(  # noqa: E731
        settings, token, cid, service_account=values["service_account"], target=target.id,
        label=values["label"], username=values["username"], secret=secret, path=values["path"],
    )
    try:
        account = await anyio.to_thread.run_sync(add)
    except registry.ConnectError as exc:
        audit(settings, user, "service_account.add", "-",
              _REFUSALS.get(exc.reason, "failed"), **about, reason=exc.reason)
        problem = registry_reason(exc.reason)
        if exc.reason in _UNSURE:
            problem += " " + _("The account may be stored all the same: look at the list before "
                               "you enter it again.")
        return _new_page(
            request, user, values, target, replaced, code=status_of(exc.reason), problem=problem
        )
    audit(settings, user, "service_account.add", account.id, "ok", **about)
    query = {"added": account.id} | ({"replaces": replaced.id} if replaced else {})
    return RedirectResponse(f"{PAGE}?{urlencode(query)}", status_code=status.HTTP_303_SEE_OTHER)


# -- deleting --------------------------------------------------------------------------------


async def _delete_page(
    request: Request, user: OIDCClaims, settings: Settings, token: str, account_id: str,
    *, code: int = 200, problem: str | None = None,
) -> HTMLResponse:
    try:
        found = _find(await _owned(settings, token, correlation()), account_id)
    except registry.ConnectError as exc:
        return render(
            request, user, "service_accounts.html", status_of(exc.reason),
            problem=registry_reason(exc.reason),
        )
    if found is None:  # deleted meanwhile: a page, not a bare answer
        return render(
            request, user, "service_accounts.html", status.HTTP_404_NOT_FOUND,
            problem=_("There is no such account."),
        )
    return render(
        request, user, "service_account_delete.html", code, account=found, problem=problem
    )


@router.get(f"{PAGE}/{{account_id}}/delete", response_class=HTMLResponse)
async def confirm_delete(
    request: Request, account_id: str, user: ConnectAdmin, settings: SettingsDep, token: TokenDep
) -> HTMLResponse:
    return await _delete_page(request, user, settings, token, account_id)


@router.post(f"{PAGE}/{{account_id}}/delete", response_class=HTMLResponse)
async def delete_service_account(
    request: Request, account_id: str, user: ConnectAdmin, settings: SettingsDep, token: TokenDep
) -> Response:
    await read_form(request, frozenset())
    if not registry.is_account_id(account_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=_("There is no such account.")
        )
    if not stepped_up(request):
        audit(settings, user, "service_account.delete", account_id, "refused", reason="not_fresh")
        return await _delete_page(
            request, user, settings, token, account_id, code=status.HTTP_403_FORBIDDEN,
            problem=_("Confirm your sign-in first; this action needs a fresh one."),
        )
    cid = correlation()
    try:
        await anyio.to_thread.run_sync(
            lambda: registry.delete_service_owned(settings, token, cid, account_id)
        )
    except registry.ConnectError as exc:
        audit(settings, user, "service_account.delete", account_id,
              _REFUSALS.get(exc.reason, "failed"), reason=exc.reason)
        return await _delete_page(
            request, user, settings, token, account_id, code=status_of(exc.reason),
            problem=registry_reason(exc.reason),
        )
    audit(settings, user, "service_account.delete", account_id, "ok")
    return RedirectResponse(
        f"{PAGE}?{urlencode({'deleted': account_id})}", status_code=status.HTTP_303_SEE_OTHER
    )
