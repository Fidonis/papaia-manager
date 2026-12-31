"""The shared Jinja2 environment.

Page routes and the application-level error handlers both render templates.
Sharing one environment keeps a single template search path and one compiled
template cache, instead of each module standing up its own. The kit's templates
(`pk/shell.html`, the platform's shared frame, and `pk/components.html`, its component
macros) are on the same search path, after the manager's own.

fidonis-brand: 3 -- the asset fingerprinting below is part of the brand layer
(CONTRIBUTING.md, "Brand layer").
"""
from __future__ import annotations

import hashlib
from pathlib import Path

import papaia_kit
from fastapi import Request
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from papaia_kit.ui import extend_environment, shell_context
from papaia_kit.ui.prefs import SIDEBAR_COOKIE

from app import client_texts, csp, shell
from app.auth.csrf import get_csrf_token
from app.auth.oidc import OIDCClaims
from app.auth.roles import (
    is_admin,
    is_auditor,
    is_confirmer,
    is_connect_admin,
    is_identity_admin,
    is_memory_editor,
    is_model_editor,
    may_approve_targets,
)
from app.config import Settings, get_settings
from app.core import connect_registry, model_config, prefs
from app.core.addon_roles import core_deletes_roles
from app.core.ingest import display
from app.core.knowledge_map import active as knowledge_map_active
from app.core.module_catalog import platform_catalog
from app.core.nodes import is_distributed, lock_reason
from app.core.papaia_lib import core_version
from app.core.rag import rag_active
from app.core.settings_store import EffectiveBranding, effective_branding
from app.core.widgets import registry as widget_registry
from app.core.widgets import view as widget_view
from app.i18n import gettext
from app.i18n import runtime as i18n_runtime
from app.i18n.jinja import install as install_i18n

templates = Jinja2Templates(directory="app/templates")
# The kit's loader after the manager's own, and the helpers of its component macros
# (`{% import "pk/components.html" as pk with context %}`); symbols point at the sprite the
# manager serves from the vendored wheel (routers/kit.py).
extend_environment(templates.env, sprite=f"/_kit/{papaia_kit.__version__}/icons/sprite.svg")

# Resolved from this module rather than the working directory: unlike the
# template search path above, this is read at request time, long after
# whatever cwd the process started in.
_STATIC_DIR = Path(__file__).resolve().parent / "static"

# name -> (st_mtime_ns, st_size, url)
_ASSET_URLS: dict[str, tuple[int, int, str]] = {}


def asset_url(name: str) -> str:
    """Return a static asset's URL carrying a fingerprint of its content.

    `app.css` is generated *from the templates* at image build time, so a copy
    left in a browser cache pairs new markup with an older build's styling and
    silently drops whatever that markup relies on. Only a change of URL evicts
    it: the /static mount sends no Cache-Control, so browsers fall back to
    heuristic freshness and reuse the response without revalidating at all --
    an ETag never gets a chance to be checked.

    Keyed on the stat signature so an asset rebuilt under a running process is
    picked up without a restart, and re-hashed only when that signature moves.
    """
    path = _STATIC_DIR / name
    try:
        stat = path.stat()
    except OSError:
        return f"/static/{name}"

    cached = _ASSET_URLS.get(name)
    if cached is not None and (cached[0], cached[1]) == (stat.st_mtime_ns, stat.st_size):
        return cached[2]

    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return f"/static/{name}"

    url = f"/static/{name}?v={digest[:12]}"
    _ASSET_URLS[name] = (stat.st_mtime_ns, stat.st_size, url)
    return url


templates.env.globals["asset_url"] = asset_url

# The page policy (app/csp.py): the ids of data islands and sentences with bound values.
templates.env.globals["island_id"] = csp.island_id
templates.env.globals["bound"] = csp.bound_sentence
templates.env.globals["core_error_texts"] = client_texts.core_error_texts

# `_()`, `{% trans %}` and the language helpers. Not part of the brand layer above.
install_i18n(templates.env)


def _settings(context: dict[str, object]) -> Settings:
    """The settings, honouring a dependency override so tests can point them elsewhere."""
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    return resolver()


@pass_context
def branding(context: dict[str, object]) -> EffectiveBranding:
    """The configured sidebar branding, resolved against the defaults.

    A global rather than a value in each route's context: the error handlers
    render pages without going through the UI router's context builder, and
    every one of them still has to carry the brand. The settings lookup honours
    a dependency override so tests can point it at their own directory.
    """
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    return effective_branding(resolver().papaia_config_dir)


templates.env.globals["branding"] = branding


@pass_context
def rag_enabled(context: dict[str, object]) -> bool:
    """Whether the core runs the RAG system; what the sidebar category hangs off.

    A global for the same reason as `branding`: the sidebar is part of every admin page,
    including the ones rendered by an error handler, which never go through the UI router's
    context builder. The lookup is one small `.env` read.
    """
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    return rag_active(resolver().papaia_config_dir)


templates.env.globals["rag_enabled"] = rag_enabled


@pass_context
def knowledge_map_enabled(context: dict[str, object]) -> bool:
    """Whether the core runs the knowledge map; what its sidebar entry hangs off.

    A global for the same reason as `rag_enabled`."""
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    return knowledge_map_active(resolver().papaia_config_dir)


templates.env.globals["knowledge_map_enabled"] = knowledge_map_enabled


@pass_context
def nodes_enabled(context: dict[str, object]) -> bool:
    """Whether this is a distributed installation; what the Nodes entry hangs off.

    A global for the same reason as `rag_enabled`. It reads `deployment.yaml` and starts
    no process, so a single host pays one small file read and sees no difference.
    """
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    return is_distributed(resolver().papaia_config_dir)


templates.env.globals["nodes_enabled"] = nodes_enabled

# From core 1.11.0 on, `addon uninstall` keeps an add-on's configuration files for a later
# install (Fidonis/papaia#523); older cores delete them with the add-on.
UNINSTALL_KEEPS_SETTINGS = (1, 11, 0)


@pass_context
def uninstall_keeps_settings(context: dict[str, object]) -> bool:
    """Whether the core keeps an add-on's configuration files on uninstall, for the uninstall
    dialog. A core whose version cannot be read counts as one that deletes them: the dialog
    never promises settings that may be gone.

    A global for the same reason as `rag_enabled`; the lookup is one small file read."""
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    version = core_version(resolver().papaia_workspace_dir)
    return version is not None and version >= UNINSTALL_KEEPS_SETTINGS


templates.env.globals["uninstall_keeps_settings"] = uninstall_keeps_settings


@pass_context
def addon_roles_offered(context: dict[str, object], action: str) -> bool:
    """Whether the dialog of `action` (uninstall or rollback) asks which realm roles could go
    with it (core ADR 0049). Without it the dialog is as before."""
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    settings = resolver()
    return settings.is_internal_keycloak and core_deletes_roles(
        action,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
    )


templates.env.globals["addon_roles_offered"] = addon_roles_offered


@pass_context
def nodes_lock(context: dict[str, object]) -> str:
    """Why the installation is locked between releases, for the banner on every admin page."""
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    settings = resolver()
    return lock_reason(settings.papaia_config_dir, settings.papaia_workspace_dir)


templates.env.globals["nodes_lock"] = nodes_lock


@pass_context
def users_nav(context: dict[str, object]) -> bool:
    """Whether the sidebar offers the Users page to the account looking at it.

    A global for the same reason as `rag_enabled`: the sidebar is part of every admin page,
    including the ones an error handler renders. Presentation only -- the routes enforce
    the role themselves. The page exists only where the accounts live in the bundled
    Keycloak.
    """
    claims = context.get("user")
    if not isinstance(claims, OIDCClaims):
        return False
    request = context.get("request")
    resolver = get_settings
    if isinstance(request, Request):
        resolver = request.app.dependency_overrides.get(get_settings, get_settings)
    settings = resolver()
    return settings.is_internal_keycloak and is_identity_admin(claims, settings)


templates.env.globals["users_nav"] = users_nav


@pass_context
def pk_shell(
    context: dict[str, object], title: str, breadcrumb: list[dict[str, str]] | None = None
) -> dict[str, object]:
    """The context of the kit's frame for the page being rendered (`templates/base.html`).

    A global for the same reason as `rag_enabled`: the frame is part of every page, including
    the ones an error handler renders. Everything it shows is presentation; the routes check
    the roles themselves.
    """
    request = context.get("request")
    settings = _settings(context)
    config_dir = settings.papaia_config_dir
    claims = context.get("user")
    user = claims if isinstance(claims, OIDCClaims) else None
    flags = shell.NavFlags(
        admin=user is not None and is_admin(user, settings),
        rag=rag_enabled(context),
        knowledge_map=knowledge_map_enabled(context),
        users=users_nav(context),
        nodes=nodes_enabled(context),
        auditor=user is not None and is_auditor(user, settings),
        confirmer=user is not None and is_confirmer(user, settings),
        memory=user is not None and is_memory_editor(user),
        models=user is not None
        and is_model_editor(user)
        and model_config.supported(settings.papaia_workspace_dir),
        connect=user is not None
        and is_connect_admin(user)
        and connect_registry.available(settings),
        connect_targets=user is not None
        and may_approve_targets(user)
        and connect_registry.available(settings),
    )
    csrf = context.get("csrf_token")
    theme, sidebar, path = "system", "pinned", "/"
    if isinstance(request, Request):
        if not isinstance(csrf, str) or not csrf:
            csrf = get_csrf_token(request)
        view = prefs.view_of(request.scope)
        if view is not None:
            # The platform's preference service is the source (app.core.prefs).
            theme = view.appearance
        else:
            theme = str(request.session.get(shell.APPEARANCE_KEY) or "system")
        sidebar = request.cookies.get(SIDEBAR_COOKIE, "pinned")
        path = request.url.path
    brand = branding(context)
    state = i18n_runtime.locale_state()
    doc = shell.document(
        catalog=platform_catalog(config_dir),
        installation=brand.name,
        suffix=brand.tagline,
        person=user.preferred_username if user is not None else gettext("Not signed in"),
        roles=user.roles if user is not None else [],
        lang=shell.frame_language(state.locale),
        language=shell.language_setting(state.stored),
        theme=theme,
        sidebar=sidebar,
        csrf=str(csrf or ""),
        title=title,
        breadcrumb=breadcrumb or [],
        path=path,
        groups=shell.nav_groups(flags, gettext),
    )
    return shell_context(shell.checked(doc))


templates.env.globals["pk_shell"] = pk_shell


def pk_frame_lang() -> str:
    """The frame's language (de, en) for a partial that uses the kit's macros on its own.

    A full page takes it from the frame (`pk.lang` in base.html); an htmx partial has no
    frame, so it asks for the same value: the interface language of the request.
    """
    return shell.frame_language(i18n_runtime.locale_state().locale)


templates.env.globals["pk_frame_lang"] = pk_frame_lang

# Times, spans and sizes of the ingest pages. The zone is passed in by the page, because it
# is the ingester's and not the manager's.
templates.env.filters["ingest_when"] = display.local_time
templates.env.filters["ingest_ago"] = display.ago
templates.env.filters["ingest_duration"] = display.duration
templates.env.filters["filesize"] = display.size_text
templates.env.filters["short_id"] = display.short_id

# A widget tile's placeholder on the dashboard, and the paths of the closed icon set. Both live
# with the widgets so the dashboard and the editor draw from one table.
templates.env.globals["widget_slot"] = widget_view.slot
templates.env.globals["widget_icon_path"] = widget_registry.ICON_PATHS.get
