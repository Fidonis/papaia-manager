"""The audit rows of one module for auditors: `/audit/modules/<id>` (kit admin map, `audit_log`).

A module's line "Audit log (in Manager)" links `/audit?module=<id>` (the kit's address with
`filter: module`); `app.routers.ui.audit_page` answers it with `redirect` to the page here,
and without `module` that page stays the manager's own log for administrators. The page
has a path of its own because the page list (ui/pages.yaml) names paths, never queries.

The page needs the realm role `papaia-auditor` (`MANAGER_AUDITOR_ROLE`), the role the kit's
admin map names for the task "audit log", checked before anything else: without it the
answer is 403 with no token exchange and no call to papaia-audit, and the refusal is
recorded in the manager's log.

With the role, papaia-audit answers for the auditor's own exchanged token
(`app.core.module_audit`); the page shows that answer and keeps no copy.
"""
from __future__ import annotations

import asyncio
import functools
import threading
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from papaia_kit.correlation import new_correlation_id
from papaia_kit.exchange import ClientSecret, ExchangeClient

from app.auth.csrf import get_csrf_token
from app.auth.deps import get_current_user
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_admin, is_auditor
from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core import access_report, kit_audit, module_audit
from app.core.audit import write_audit_entry
from app.core.module_catalog import localized, platform_catalog
from app.i18n import N_
from app.i18n import gettext as _
from app.i18n import runtime as i18n_runtime
from app.routers.ui_access_report import SubjectToken
from app.shell import frame_language
from app.templating import templates as _templates

router = APIRouter()

_ACTION = "audit.module_view"
_EXCHANGE_TIMEOUT = 10.0
_NO_SUCH_MODULE = N_("no such module")

_service: module_audit.ModuleAuditService | None = None
_service_lock = threading.Lock()


def _build_service(settings: Settings) -> module_audit.ModuleAuditService:
    # A client of its own: `forget` after each page then drops no other audience's token.
    exchange = ExchangeClient(
        token_endpoint=settings.oidc_issuer_kc_token,
        client_id=settings.manager_oidc_client_id,
        auth=ClientSecret(settings.manager_oidc_client_secret),
        timeout=_EXCHANGE_TIMEOUT,
    )
    get = module_audit.mtls_get(
        ca_file=settings.audit_tls_ca_file,
        cert_file=settings.audit_tls_cert_file,
        key_file=settings.audit_tls_key_file,
    )
    return module_audit.ModuleAuditService(
        exchange=exchange, get=get, base_url=settings.audit_read_url
    )


def get_module_audit_service(
    settings: Annotated[Settings, Depends(get_settings)],
) -> module_audit.ModuleAuditService:
    """The service that asks papaia-audit; built once per process (no token is kept in it)."""
    global _service  # noqa: PLW0603
    with _service_lock:
        if _service is None:
            _service = _build_service(settings)
        return _service


def get_module_audit_subject() -> SubjectToken:
    """How the signed-in person's own access token is obtained (asked only after the role)."""
    return user_access_token


def _bad(name: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=_("invalid parameter: %(name)s") % {"name": name[:32]},
    )


def _only(request: Request, allowed: str) -> str | None:
    """The one value of the query parameter `allowed`; any other or a repeated one is 400."""
    value: str | None = None
    for name, given in request.query_params.multi_items():
        if name != allowed or value is not None:
            raise _bad(name)
        value = given
    return value


def page_path(module: str) -> str:
    """The address of a module's page."""
    return f"/audit/modules/{module}"


def redirect(request: Request) -> RedirectResponse:
    """`/audit?module=<id>`, the kit's link of a module's line, to that module's page.

    Only a known module id and nothing else; the page itself checks the role.
    """
    module = _only(request, "module") or ""
    if module_audit.source_of(module) is None:
        raise _bad("module")
    return RedirectResponse(page_path(module), status_code=status.HTTP_303_SEE_OTHER)


def _module_title(settings: Settings, module: str) -> str:
    """The module's name from the platform catalog, else its id."""
    catalog = platform_catalog(settings.papaia_config_dir)
    surface = catalog.surface(module) if catalog is not None else None
    title = surface.data.get("title") if surface is not None else None
    if isinstance(title, dict):
        return localized({k: v for k, v in title.items() if isinstance(v, str)}) or module
    return module


def _failure_text(failure: access_report.Unavailable) -> str:
    texts = {
        "exchange": _(
            "Your sign-in could not be passed on to the audit log service. Sign out and in "
            "again; if that does not help, the administration runs “papaia-ctl realm sync” "
            "on the host."
        ),
        "unreachable": _(
            "The audit log service does not answer. Check its state under "
            "“Monitor › Services” and reload the page afterwards."
        ),
        "status": _("The audit log service could not read the module's entries."),
        "answer": _(
            "The audit log service answered with something that is not a page of the "
            "requested module's entries. Nothing of it is shown."
        ),
    }
    return texts[failure.reason]


@router.get("/audit/modules/{module}", response_class=HTMLResponse)
async def module_page(
    module: str,
    request: Request,
    user: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    service: Annotated[module_audit.ModuleAuditService, Depends(get_module_audit_service)],
    subject_token: Annotated[SubjectToken, Depends(get_module_audit_subject)],
) -> HTMLResponse:
    """One page of the module's entries (`?page_token=`); 403 without the auditors' role."""
    if not is_auditor(user, settings):
        write_audit_entry(
            settings.papaia_config_dir,
            user=user.preferred_username or user.sub,
            action=_ACTION,
            target=module[:64],
            result="denied",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("the %(role)s role is required") % {"role": settings.manager_auditor_role},
        )
    source = module_audit.source_of(module)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=_(_NO_SUCH_MODULE))
    page_token = _only(request, "page_token")
    if page_token is not None and not module_audit.PAGE_TOKEN.match(page_token):
        raise _bad("page_token")
    cid = kit_audit.current_binding().correlation_id or new_correlation_id()
    try:
        token = await subject_token(request)
    except UserTokenUnavailable:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("session expired"),
            headers={"Location": "/auth/login"},
        ) from None

    page: module_audit.Page | None = None
    refusal: access_report.Refused | None = None
    failure: access_report.Unavailable | None = None
    code = status.HTTP_200_OK
    try:
        page = await asyncio.get_running_loop().run_in_executor(
            None, functools.partial(service.page, token, source, page_token, cid)
        )
    except access_report.Refused as exc:
        refusal, code = exc, status.HTTP_403_FORBIDDEN
    except access_report.Unavailable as exc:
        failure, code = exc, status.HTTP_502_BAD_GATEWAY
    del token

    context: dict[str, Any] = {
        "request": request,
        "user": user,
        "csrf_token": get_csrf_token(request),
        "pk_lang": frame_language(i18n_runtime.locale_state().locale),
        "is_admin": is_admin(user, settings),
        "module": module,
        "page_path": page_path(module),
        "module_title": _module_title(settings, module),
        "source": source,
        "rows": [module_audit.row_view(r) for r in page.rows] if page is not None else [],
        "next_page_token": page.next_page_token if page is not None else None,
        "first_page": page_token is None,
        "refusal": refusal,
        "failure": failure,
        "failure_text": _failure_text(failure) if failure is not None else None,
        "correlation_id": cid,
    }
    response = _templates.TemplateResponse(
        request, "audit_module.html", context, status_code=code
    )
    response.headers["Cache-Control"] = "no-store"
    return response
