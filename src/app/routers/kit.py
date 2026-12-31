"""Routes the platform's shared frame expects of every module (papaia-kit shell contract 2, 4, 7).

- `GET /_kit/<kit version>/{css,js,icons,fonts}/<file>`: stylesheet, script, symbols and
  fonts, served from the vendored kit wheel; no copy of them lives in this repository.
- `GET /_kit/brand/logo`: the installation's logo `platform/brand-logo` next to the platform
  catalog, only while its SHA-256 equals `branding.logo_sha256` of the catalog.
- `GET /favicon.ico`: the manager's symbol in the browser tab. The frame's <head> is the kit's
  and links none, so a browser asks for this path by itself.
- `POST /_kit/sidebar`, `/_kit/appearance`, `/_kit/language`: the footer and account menu
  forms. Each needs the session and its CSRF token (`pk_csrf`), accepts exactly its one field
  with one of its values, writes one audit entry and answers `303` back to the page it came
  from, if that page is on this origin, else to the overview. With Mein Bereich on the
  platform, appearance and language are stored in the preference service `prefs`
  (`app.core.prefs`); without it, in the session and the manager's language file.
- `GET /help` and `GET /me`: the account menu's "Help", and "My area" for a manager that runs
  without a platform catalog (with one, the entry leads to Mein Bereich).
- `GET /_kit/specimen`: the kit's specimen page in the manager's frame, the page the kit's
  interface conformance measures (contract/specimen.md).
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import papaia_kit
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from papaia_kit import ui_dist_dir
from papaia_kit.ui.glossary import load_glossary
from papaia_kit.ui.prefs import COOKIE_NAME as UI_COOKIE
from papaia_kit.ui.prefs import SIDEBAR_COOKIE, sidebar_set_cookie
from papaia_kit.ui.specimen import TEXTS as SPECIMEN_TEXTS
from papaia_kit.ui.specimen import specimen_body

from app import shell
from app.auth.csrf import get_csrf_token, verify_csrf
from app.auth.deps import AnyUser
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_admin
from app.config import Settings, get_settings
from app.core import installation, prefs, user_prefs
from app.core.audit import write_audit_entry, write_audit_row
from app.core.module_catalog import platform_catalog, surface_address
from app.i18n import gettext as _
from app.i18n import runtime as i18n_runtime
from app.routers.auth import _safe_next
from app.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter()

KIT_VERSION = papaia_kit.__version__
# The core takes a logo of at most 1 MiB (`papaia-ctl settings set branding.logo`).
MAX_LOGO_BYTES = 1024 * 1024
MAX_FIELD = 64
FAVICON = Path(__file__).resolve().parents[1] / "static" / "favicon.ico"
# Folders of the kit's dist directory a page may load, and the file types in each.
ASSETS: dict[str, dict[str, str]] = {
    "css": {".css": "text/css"},
    "js": {".js": "text/javascript"},
    "icons": {".svg": "image/svg+xml"},
    "fonts": {".woff2": "font/woff2"},
}
Kind = Literal["sidebar", "appearance", "language"]
# The terms of the help page, in this order; the texts are the kit's glossary.
HELP_TERMS = (
    "kernfunktion",
    "add_on",
    "add_on_katalog",
    "dienst",
    "job",
    "ki_landkarte",
    "vektordatenbank",
    "backup",
    "upgrade",
    "audit_log",
    "benutzer",
    "rolle",
)


def _asset(version: str, folder: str, name: str) -> tuple[Path, str] | None:
    types = ASSETS.get(folder)
    if version != KIT_VERSION or types is None:
        return None
    if "/" in name or "\\" in name or name.startswith(".") or Path(name).suffix not in types:
        return None
    path = ui_dist_dir() / folder / name
    return (path, types[path.suffix]) if path.is_file() else None


@router.get("/_kit/{version}/{folder}/{name}", include_in_schema=False)
async def kit_asset(version: str, folder: str, name: str) -> Response:
    found = _asset(version, folder, name)
    if found is None:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    path, media = found
    # The path names the kit version: the bytes never change under it.
    return Response(
        path.read_bytes(),
        media_type=media,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


def _logo_type(data: bytes) -> str | None:
    """PNG, JPEG and WebP as the core stores them; SVG as the kit's reference inputs carry it,
    served under a policy that lets no script in it run."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:256].lstrip().startswith((b"<svg", b"<?xml")):
        return "image/svg+xml"
    return None


@router.get("/_kit/brand/logo", include_in_schema=False)
async def brand_logo(settings: Annotated[Settings, Depends(get_settings)]) -> Response:
    catalog = platform_catalog(settings.papaia_config_dir)
    branding = catalog.branding if catalog is not None else None
    digest = str((branding or {}).get("logo_sha256") or "").removeprefix("sha256:")
    if not digest:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    path = Path(settings.papaia_config_dir) / "platform" / "brand-logo"
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_LOGO_BYTES + 1)
    except OSError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    media = _logo_type(data)
    if len(data) > MAX_LOGO_BYTES or media is None or hashlib.sha256(data).hexdigest() != digest:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    # A logo is shown, never run: no script in an SVG gets to execute.
    return Response(
        data,
        media_type=media,
        headers={
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    """`static/favicon.ico`, drawn after `static/favicon.svg` (16, 32 and 48 px)."""
    return Response(
        FAVICON.read_bytes(),
        media_type="image/x-icon",
        headers={"Cache-Control": "public, max-age=86400"},
    )


def _back(request: Request) -> str:
    """The page the form was sent from, if it is a page of this origin; else the overview."""
    parts = urlsplit(request.headers.get("referer") or "")
    origins = {(request.url.scheme, request.url.netloc)}
    own = urlsplit(request.app.dependency_overrides.get(get_settings, get_settings)().manager_host)
    origins.add((own.scheme, own.netloc))
    if (parts.scheme, parts.netloc) not in origins:
        return "/"
    return _safe_next(parts.path + (f"?{parts.query}" if parts.query else "")) or "/"


async def _choice(request: Request, kind: Kind, allowed: tuple[str, ...]) -> str:
    """The one value of a frame form, after the session's CSRF token; 400 for anything else."""
    form = await request.form()
    token = form.get("pk_csrf")
    verify_csrf(request, token if isinstance(token, str) else None)
    values = form.getlist(kind)
    value = values[0] if len(values) == 1 else None
    if (
        set(form.keys()) - {"pk_csrf", kind}
        or not isinstance(value, str)
        or len(value) > MAX_FIELD
        or value not in allowed
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_("Invalid value."))
    return value


def _audit(settings: Settings, user: OIDCClaims, kind: Kind) -> None:
    # The value is a choice of presentation, not content; the entry records that it changed.
    write_audit_entry(
        settings.papaia_config_dir,
        user=user.preferred_username,
        action=f"kit.{kind}",
        target=f"/_kit/{kind}",
    )


def _drop_host_cookie(
    response: Response, settings: Settings, name: str, *, secure: bool, httponly: bool
) -> None:
    """Remove the frame cookie `name` kept for the manager's own host only.

    A cookie without `Domain` is another one than the shared cookie of `PREFS_COOKIE_DOMAIN`:
    the browser sends both, and one from before the setting could hide the shared one (shell
    contract 7). Goes into the answer ahead of the shared cookie; without the setting the
    manager's cookie is host-only itself and nothing is removed."""
    if settings.prefs_cookie_domain is not None:
        response.delete_cookie(name, path="/", secure=secure, httponly=httponly, samesite="lax")


@router.post("/_kit/sidebar", include_in_schema=False)
async def sidebar(
    request: Request, user: AnyUser, settings: Annotated[Settings, Depends(get_settings)]
) -> Response:
    value = await _choice(request, "sidebar", shell.SIDEBARS)
    _audit(settings, user, "sidebar")
    response = RedirectResponse(_back(request), status_code=status.HTTP_303_SEE_OTHER)
    secure = settings.manager_host.startswith("https://")
    _drop_host_cookie(response, settings, SIDEBAR_COOKIE, secure=secure, httponly=True)
    # For the domain of `pk_ui`: every module opens the sidebar the way the person left it.
    response.headers.append(
        "set-cookie",
        sidebar_set_cookie(value, domain=settings.prefs_cookie_domain, secure=secure),
    )
    return response


async def to_prefs(
    request: Request, settings: Settings, user: OIDCClaims, kind: prefs.Kind, value: str
) -> Response:
    """Store a choice in the platform's preference service and set the shared `pk_ui`."""

    def audit(row: Mapping[str, Any]) -> None:
        write_audit_row(
            settings.papaia_config_dir,
            user=user.preferred_username,
            action=f"kit.{kind}",
            target=f"/_kit/{kind}",
            row=row,
        )

    try:
        cookie = await prefs.write(
            request, settings, sub=user.sub, kind=kind, value=value, audit=audit
        )
    except prefs.WriteFailed as exc:
        raise HTTPException(
            status_code=exc.status,
            detail=_("The setting could not be saved. Try again in a moment."),
        ) from exc
    # The manager's own copies are no source any more (app.core.prefs).
    request.session.pop(shell.APPEARANCE_KEY, None)
    response = RedirectResponse(_back(request), status_code=status.HTTP_303_SEE_OTHER)
    # `pk_ui` is always `Secure` and readable by scripts (the kit's `ui_set_cookie`).
    _drop_host_cookie(response, settings, UI_COOKIE, secure=True, httponly=False)
    response.headers.append("set-cookie", cookie)
    return response


@router.post("/_kit/appearance", include_in_schema=False)
async def appearance(
    request: Request, user: AnyUser, settings: Annotated[Settings, Depends(get_settings)]
) -> Response:
    value = await _choice(request, "appearance", shell.APPEARANCES)
    if prefs.active(settings):
        return await to_prefs(request, settings, user, "appearance", value)
    # Without Mein Bereich there is no preference service: the signed session keeps it.
    request.session[shell.APPEARANCE_KEY] = value
    _audit(settings, user, "appearance")
    return RedirectResponse(_back(request), status_code=status.HTTP_303_SEE_OTHER)


@router.post("/_kit/language", include_in_schema=False)
async def language(
    request: Request, user: AnyUser, settings: Annotated[Settings, Depends(get_settings)]
) -> Response:
    value = await _choice(request, "language", shell.LANGUAGE_SETTINGS)
    if prefs.active(settings):
        return await to_prefs(request, settings, user, "language", value)
    try:
        user_prefs.set_locale(
            settings.papaia_config_dir, user.sub, None if value == "browser" else value
        )
    except user_prefs.PreferencesError as exc:
        logger.warning("language not saved: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=_("The language could not be saved. Check the manager's log."),
        ) from exc
    _audit(settings, user, "language")
    return RedirectResponse(_back(request), status_code=status.HTTP_303_SEE_OTHER)


def _page(request: Request, user: OIDCClaims, name: str, **extra: object) -> HTMLResponse:
    settings = request.app.dependency_overrides.get(get_settings, get_settings)()
    return templates.TemplateResponse(
        request,
        name,
        {
            "user": user,
            "csrf_token": get_csrf_token(request),
            "is_admin": is_admin(user, settings),
            **extra,
        },
    )


@router.get("/help", response_class=HTMLResponse, include_in_schema=False)
async def help_page(
    request: Request, user: AnyUser, settings: Annotated[Settings, Depends(get_settings)]
) -> HTMLResponse:
    """The manager's terms from the kit's glossary, and whom to ask at this installation."""
    lang = shell.frame_language(i18n_runtime.current_locale())
    glossary = load_glossary()
    terms = [glossary.by_id[term].lang(lang) for term in HELP_TERMS]
    contact = installation.contact_point(settings.papaia_config_dir)
    return _page(request, user, "help.html", terms=terms, contact=contact)


@router.get("/me", response_class=HTMLResponse, include_in_schema=False)
async def my_area(
    request: Request, user: AnyUser, settings: Annotated[Settings, Depends(get_settings)]
) -> Response:
    """The account as the manager knows it; with Mein Bereich on the platform, that is the place."""
    config_dir = settings.papaia_config_dir
    address = surface_address(platform_catalog(config_dir), "me", config_dir)
    if address is not None:
        return RedirectResponse(address, status_code=status.HTTP_303_SEE_OTHER)
    return _page(request, user, "me.html", roles=shell.roles_of(user.roles))


@router.get("/_kit/specimen", response_class=HTMLResponse, include_in_schema=False)
async def specimen(request: Request, user: AnyUser) -> HTMLResponse:
    """The reference content of the vendored kit, rendered by the kit in the page language.

    Behind the sign-in like every other page: the kit's conformance run signs in first.
    """
    lang = shell.frame_language(i18n_runtime.current_locale())
    return _page(
        request,
        user,
        "kit_specimen.html",
        specimen=specimen_body(lang),
        specimen_title=SPECIMEN_TEXTS[lang]["title"],
    )
