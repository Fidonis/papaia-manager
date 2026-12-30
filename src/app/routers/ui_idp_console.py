"""The tab "Administration console" of the Users page: open Keycloak's console for a short window.

Behind the bundled proxy the edge refuses Keycloak's admin console. The core opens it for a
window with an end time (`papaia-ctl keycloak-console`, core ADR 0038); the proxy refuses it
again by itself when the window ends. This tab shows the window and passes an identity
administrator's request on.

Rules, each checked on the server on every request:

- every route needs the identity administrator role on a deployment with the bundled
  Keycloak (`UsersAdmin`);
- opening needs a sign-in of at most five minutes ago (`stepped_up`); closing does not, since
  it only takes the door away again;
- the forms carry the session's CSRF token and their own fields, nothing else;
- the core checks the installation's maximum, the security profile and the person again and
  writes its own `papaia.audit/1` row; every request, a refused one too, is one entry in the
  manager's audit log as well;
- whether the installation allows windows is no request of this page: the tab shows the command
  that a person with access to the host runs, and nothing here runs it or writes the setting.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse

from app.auth.csrf import get_csrf_token, verify_csrf
from app.auth.deps import stepped_up
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import ctl
from app.core import idp_console as console
from app.core.audit import write_audit_entry
from app.i18n import gettext as _
from app.i18n import runtime as i18n_runtime
from app.routers.ui import _ctx, _no_store
from app.routers.users_deps import UsersAdmin
from app.shell import frame_language
from app.templating import templates as _templates

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]
PAGE = "/users/console"
TARGET = "keycloak-admin-console"
# The lengths the form offers, as far as the installation's maximum allows; the maximum
# itself is always one of them.
LENGTHS = (5, 10, 15, 30, 60, 90, 120)
_FORM_FIELDS = {
    "open": frozenset({"pk_csrf", "minutes", "reason"}),
    "close": frozenset({"pk_csrf"}),
}
_MAX_FORM_VALUE = 512
_PERSON_RE = re.compile(r"^[A-Za-z0-9._@:+-]{1,128}$")
_REALM_RE = re.compile(r"/realms/([^/]+)/")


def _person(user: OIDCClaims) -> str:
    """The account as the core records it: the user name, or the subject where the name has
    characters the core does not take."""
    name = user.preferred_username or ""
    return name if _PERSON_RE.fullmatch(name) else user.sub


def _shown(stamp: str) -> str:
    """`2026-12-10T19:30:00Z` as `2026-12-10 19:30 UTC`."""
    try:
        return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return stamp


def _console_links(settings: Settings) -> list[dict[str, str]]:
    """Where the console is, from the address the browser signs in at."""
    parts = urlsplit(settings.oidc_issuer_kc_auth)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return []
    origin = f"{parts.scheme}://{parts.netloc}"
    links = [{"label": _("Console of the master realm"), "href": f"{origin}/admin/"}]
    realm = _REALM_RE.search(parts.path)
    if realm and realm.group(1) != "master":
        links.append(
            {
                "label": _("Console of the realm %(realm)s") % {"realm": realm.group(1)},
                "href": f"{origin}/admin/{realm.group(1)}/console/",
            }
        )
    return links


def _lengths(max_minutes: int) -> list[dict[str, str]]:
    allowed = [m for m in LENGTHS if m < max_minutes] + [max_minutes]
    return [
        {"value": str(m), "label": _("%(minutes)s minutes") % {"minutes": m}} for m in allowed
    ]


def _host_setting(settings: Settings, state: console.ConsoleState | None) -> dict[str, Any] | None:
    """The command that changes whether windows are allowed; None where the setting does not
    decide it."""
    if state is None or not (state.available or state.off_by_setting):
        return None
    file = console.settings_file(settings.papaia_config_dir)
    minutes = 0 if state.available else console.EXAMPLE_MINUTES
    return {
        "name": console.SETTING,
        "file": file,
        "minutes": minutes,
        "command": console.setting_command(file, minutes),
        "placeholder": console.UNKNOWN_DIRECTORY,
    }


def _audit(
    settings: Settings,
    user: OIDCClaims,
    action: str,
    *,
    result: str = "ok",
    params: dict[str, Any] | None = None,
) -> None:
    write_audit_entry(
        settings.papaia_config_dir,
        user=user.preferred_username or user.sub,
        action=f"idp_console.{action}",
        target=TARGET,
        params=params,
        result=result,
    )


async def _page(
    request: Request,
    user: OIDCClaims,
    settings: Settings,
    *,
    status_code: int = status.HTTP_200_OK,
    message: str | None = None,
    tone: str = "success",
    reason: str = "",
) -> HTMLResponse:
    supported = console.core_supports(settings.papaia_workspace_dir)
    state: console.ConsoleState | None = None
    load_error: str | None = None
    if supported:
        try:
            state = await console.read_state(
                workspace_dir=settings.papaia_workspace_dir,
                config_dir=settings.papaia_config_dir,
            )
        except console.ConsoleError as exc:
            load_error = str(exc)
    window = state.window if state is not None and state.open else None
    context: dict[str, Any] = {
        "supported": supported,
        "min_core": console.MIN_CORE_VERSION,
        "state": state,
        "window": window,
        "until": _shown(window.until) if window else None,
        "opened": _shown(window.opened) if window else None,
        "load_error": load_error,
        "host_setting": _host_setting(settings, state),
        "message": message,
        "message_tone": tone,
        "lengths": _lengths(state.max_minutes) if state and state.available else [],
        "default_length": str(min(15, state.max_minutes)) if state and state.available else "",
        "reason": reason,
        "links": _console_links(settings),
        "stepped_up": stepped_up(request),
        "step_up_href": f"/auth/step-up?next={PAGE}",
        # The kit's macros speak the frame's language and sign their forms (pk/components.html).
        "pk_lang": frame_language(i18n_runtime.locale_state().locale),
        "pk_csrf": get_csrf_token(request),
    }
    return _no_store(
        _templates.TemplateResponse(
            request, "idp_console.html", _ctx(request, user, **context), status_code=status_code
        )
    )


async def _form(request: Request, action: str) -> dict[str, str]:
    """The form's own fields and the session's CSRF token, nothing else."""
    form = await request.form()
    token = form.get("pk_csrf")
    verify_csrf(request, token if isinstance(token, str) else None)
    if (
        set(form.keys()) - _FORM_FIELDS[action]
        or any(not isinstance(v, str) or len(v) > _MAX_FORM_VALUE for _k, v in form.multi_items())
        or any(len(form.getlist(k)) != 1 for k in set(form.keys()))
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_("Invalid value.")
        )
    return {k: str(v) for k, v in form.items()}


@router.get(PAGE, response_class=HTMLResponse)
async def console_page(request: Request, user: UsersAdmin, settings: SettingsDep) -> HTMLResponse:
    """The window as the core records it; reading writes nothing."""
    return await _page(request, user, settings)


@router.post(f"{PAGE}/open", response_class=HTMLResponse)
async def open_console(request: Request, user: UsersAdmin, settings: SettingsDep) -> HTMLResponse:
    """Open the admin console for the chosen length, with the reason; a fresh sign-in first."""
    fields = await _form(request, "open")
    reason_text = fields.get("reason", "")
    if not console.core_supports(settings.papaia_workspace_dir):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if not stepped_up(request):
        _audit(settings, user, "open", result="refused", params={"reason": "not_fresh"})
        return await _page(
            request, user, settings, status_code=status.HTTP_403_FORBIDDEN,
            message=_("Opening the console needs a sign-in of at most five minutes ago. "
                      "Confirm your sign-in and open it again."),
            tone="warning", reason=reason_text,
        )  # fmt: skip
    raw_minutes = fields.get("minutes", "")
    minutes = int(raw_minutes) if raw_minutes.isdigit() and len(raw_minutes) <= 4 else 0
    try:
        reason = ctl.idp_console_reason(reason_text)
    except ValueError as exc:
        _audit(settings, user, "open", result="failed", params={"error": str(exc)})
        return await _page(
            request, user, settings, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            message=str(exc), tone="warning", reason=reason_text,
        )  # fmt: skip
    params = {"minutes": minutes, "reason": reason}
    try:
        await console.open_window(
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
            minutes=minutes,
            reason=reason,
            person=_person(user),
        )
    except ValueError as exc:
        _audit(settings, user, "open", result="failed", params={**params, "error": str(exc)})
        return await _page(
            request, user, settings, status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            message=str(exc), tone="warning", reason=reason,
        )  # fmt: skip
    except console.ConsoleError as exc:
        _audit(
            settings, user, "open", result="refused" if exc.refused else "failed",
            params={**params, "error": str(exc)},
        )  # fmt: skip
        text = (
            _("The core refused to open the console: %(reason)s")
            if exc.refused
            else _("The console could not be opened: %(reason)s")
        ) % {"reason": str(exc)}
        return await _page(
            request, user, settings,
            status_code=status.HTTP_409_CONFLICT if exc.refused else status.HTTP_502_BAD_GATEWAY,
            message=text, tone="error", reason=reason,
        )  # fmt: skip
    _audit(settings, user, "open", params=params)
    return await _page(
        request, user, settings,
        message=_(
            "The administration console is open. It closes by itself at the end of the window."
        ),
    )  # fmt: skip


@router.post(f"{PAGE}/close", response_class=HTMLResponse)
async def close_console(request: Request, user: UsersAdmin, settings: SettingsDep) -> HTMLResponse:
    """End the window now. No fresh sign-in: closing only takes the door away again."""
    await _form(request, "close")
    if not console.core_supports(settings.papaia_workspace_dir):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    try:
        await console.close_window(
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
            person=_person(user),
        )
    except console.ConsoleError as exc:
        _audit(settings, user, "close", result="failed", params={"error": str(exc)})
        return await _page(
            request, user, settings, status_code=status.HTTP_502_BAD_GATEWAY,
            message=_("The console could not be closed: %(reason)s") % {"reason": str(exc)},
            tone="error",
        )  # fmt: skip
    _audit(settings, user, "close")
    return await _page(request, user, settings, message=_("The administration console is closed."))
