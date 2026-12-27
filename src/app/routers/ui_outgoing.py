"""The page "Outside access": which service may reach what outside the stack.

For administrators, and read only: the lists belong to the core (`app.core.outgoing`), which
renders them from the add-ons, the job catalog and the operator's files.
"""
from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from app.auth.deps import AdminUser
from app.config import Settings, get_settings
from app.core import outgoing
from app.i18n import gettext as _
from app.i18n import runtime as i18n_runtime
from app.routers.ui import _ctx
from app.shell import frame_language
from app.templating import templates as _templates

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]


def _source_titles() -> dict[str, str]:
    """The core's own sources in words; an add-on is shown by its name."""
    return {
        "litellm": _("Model gateway"),
        "agentgateway": _("Model gateway"),
        "papaia-audit": _("Audit log export"),
        "papaia-rag": _("Ingest of documents"),
        "lifecycle": _("Status sync with the directory"),
    }


@router.get("/outgoing", response_class=HTMLResponse)
async def outgoing_page(request: Request, user: AdminUser, settings: SettingsDep) -> HTMLResponse:
    config_dir, workspace_dir = settings.papaia_config_dir, settings.papaia_workspace_dir
    way_out, direct = await asyncio.gather(
        asyncio.to_thread(outgoing.read_exit, config_dir),
        asyncio.to_thread(outgoing.read_direct, config_dir, workspace_dir),
    )
    return _templates.TemplateResponse(
        request,
        "outgoing.html",
        _ctx(
            request,
            user,
            exit=way_out,
            direct=direct,
            titles=_source_titles(),
            # The kit's macros speak the frame's language (pk/components.html).
            pk_lang=frame_language(i18n_runtime.locale_state().locale),
        ),
    )
