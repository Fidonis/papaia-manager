"""The audit rows of one module for auditors: `/audit?module=<id>` (kit admin map, `audit_log`).

`app.routers.ui.audit_page` hands a request with `module` to `render` here; without it the
page stays the manager's own log for administrators. This view needs the realm role
`papaia-auditor` (`MANAGER_AUDITOR_ROLE`), the role the kit's admin map names for the task
"audit log", checked before anything else: without it the answer is 403 with no token
exchange and no call to papaia-audit, and the refusal is recorded in the manager's log.

With the role, papaia-audit answers for the auditor's own exchanged token
(`app.core.module_audit`); the page shows that answer and keeps no copy.
"""
from __future__ import annotations

import asyncio
import functools
import threading
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from papaia_kit.correlation import new_correlation_id
from papaia_kit.exchange import ClientSecret, ExchangeClient

from app.auth.csrf import get_csrf_token
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_admin, is_auditor
from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core import access_report, kit_audit, module_audit
from app.core.audit import write_audit_entry
from app.core.module_catalog import localized, platform_catalog
from app.i18n import gettext as _
from app.i18n import runtime as i18n_runtime
from app.routers.ui_access_report import SubjectToken
from app.shell import frame_language
from app.templating import templates as _templates

_ACTION = "audit.module_view"
_EXCHANGE_TIMEOUT = 10.0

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


def _query(request: Request) -> tuple[str, str | None]:
    """`module` (a known module id) and an optional `page_token`, each at most once."""
    values: dict[str, str] = {}
    for name, value in request.query_params.multi_items():
        if name not in ("module", "page_token") or name in values:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_("invalid parameter: %(name)s") % {"name": name[:32]},
            )
        values[name] = value
    module = values.get("module", "")
    if module_audit.source_of(module) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("invalid parameter: %(name)s") % {"name": "module"},
        )
    token = values.get("page_token")
    if token is not None and not module_audit.PAGE_TOKEN.match(token):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("invalid parameter: %(name)s") % {"name": "page_token"},
        )
    return module, token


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


async def render(
    request: Request,
    user: OIDCClaims,
    settings: Settings,
    service: module_audit.ModuleAuditService,
    subject_token: SubjectToken,
) -> HTMLResponse:
    """The page of the module named in the query; 403 without the auditors' role."""
    if not is_auditor(user, settings):
        write_audit_entry(
            settings.papaia_config_dir,
            user=user.preferred_username or user.sub,
            action=_ACTION,
            target=request.query_params.get("module", "")[:64],
            result="denied",
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("the %(role)s role is required") % {"role": settings.manager_auditor_role},
        )
    module, page_token = _query(request)
    source = module_audit.source_of(module)
    assert source is not None  # noqa: S101 - checked by _query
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
