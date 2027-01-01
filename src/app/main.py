"""FastAPI application factory for papaia-manager."""
from __future__ import annotations

import asyncio
import logging
import logging.config
from urllib.parse import quote

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Match

from app import csp
from app.auth import roles
from app.auth.csrf import get_csrf_token
from app.auth.oidc import OIDCClaims
from app.config import get_settings
from app.core import installation, kit_audit, migrations, prefs
from app.core.catalog_refresh import CatalogRefresher
from app.core.ingest.watcher import IngestWatcher
from app.core.jobs import JobQueue
from app.core.notifications.service import NotificationService
from app.core.papaia_lib import bootstrap
from app.core.rag_collections_file import CollectionsFileWriter
from app.core.rag_tuning_sweep import TuningSweeper
from app.core.scheduler import BackupScheduler
from app.core.vectordb.service import ConnectionService
from app.i18n import gettext as _
from app.i18n.middleware import LocaleMiddleware, settings_for_scope
from app.routers import (
    account,
    api_addon_roles,
    api_addons,
    api_audit,
    api_catalogs,
    api_collections,
    api_config,
    api_connections,
    api_ingest,
    api_ingest_curation,
    api_ingest_jobs,
    api_ingest_sources,
    api_installation,
    api_inventory,
    api_jobs,
    api_knowledge_map,
    api_knowledge_map_draft,
    api_knowledge_map_governance,
    api_mail,
    api_maintenance,
    api_model_config,
    api_models,
    api_modules,
    api_nodes,
    api_notifications,
    api_rag_quality,
    api_rag_tuning,
    api_roles,
    api_service,
    api_settings,
    api_stack,
    api_tiles,
    api_upgrade,
    api_users,
    auth,
    health,
    kit,
    ui,
    ui_access_report,
    ui_config,
    ui_connect_targets,
    ui_idp_console,
    ui_ingest,
    ui_knowledge_map,
    ui_mail,
    ui_memory,
    ui_model_config,
    ui_models,
    ui_module_audit,
    ui_nodes,
    ui_notifications,
    ui_outgoing,
    ui_person_requests,
    ui_rag,
    ui_service_accounts,
    ui_widgets,
)
from app.templating import templates

_job_queue: JobQueue | None = None
_backup_scheduler: BackupScheduler | None = None
_ingest_watcher: IngestWatcher | None = None
_tuning_sweeper: TuningSweeper | None = None
_collections_writer: CollectionsFileWriter | None = None
_notification_service: NotificationService | None = None
_catalog_refresher: CatalogRefresher | None = None
_audit_delivery: kit_audit.Delivery | None = None
_migrations_task: asyncio.Task[None] | None = None


def create_app() -> FastAPI:
    settings = get_settings()

    _configure_logging(settings.log_level)

    app = FastAPI(
        title="papaia manager",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    # Registered before the session middleware, so it runs inside it: the language of a request
    # comes from the account in the session, and the exception handlers below run inside it too.
    app.add_middleware(LocaleMiddleware)
    # Between the two: with Mein Bereich on the platform, the language and the appearance come
    # from the preference service `prefs`, read before the language is chosen (app.core.prefs).
    app.add_middleware(prefs.PreferencesMiddleware, settings=settings_for_scope)
    # Inside the session middleware as well: every papaia.audit/1 row of the request names the
    # signed-in person and the request's correlation id (app.core.kit_audit).
    app.add_middleware(
        kit_audit.AuditContextMiddleware, azp=lambda: settings.manager_oidc_client_id
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.manager_session_secret,
        session_cookie="papaia_manager_session",
        same_site="lax",
        https_only=settings.manager_host.startswith("https://"),
        max_age=28_800,
    )
    # Outermost, so every HTML answer gets the page policy, the error pages of the
    # middleware above included (app/csp.py).
    app.add_middleware(csp.PolicyMiddleware)

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(account.router)
    app.include_router(kit.router)
    app.include_router(ui.router)
    app.include_router(ui_config.router)
    app.include_router(ui_knowledge_map.router)
    app.include_router(ui_ingest.router)
    app.include_router(ui_rag.router)
    app.include_router(ui_mail.router)
    app.include_router(ui_memory.router)
    app.include_router(ui_models.router)
    app.include_router(ui_model_config.router)
    app.include_router(ui_nodes.router)
    app.include_router(ui_outgoing.router)
    app.include_router(ui_notifications.router)
    app.include_router(ui_person_requests.router)
    app.include_router(ui_service_accounts.router)
    app.include_router(ui_connect_targets.router)
    app.include_router(ui_idp_console.router)
    app.include_router(ui_widgets.router)
    app.include_router(api_audit.router)
    app.include_router(api_inventory.router)
    app.include_router(ui_access_report.router)
    app.include_router(ui_module_audit.router)
    app.include_router(api_catalogs.router)
    app.include_router(api_collections.router)
    app.include_router(api_config.router)
    app.include_router(api_connections.router)
    app.include_router(api_ingest.router)
    app.include_router(api_ingest_jobs.router)
    app.include_router(api_ingest_curation.router)
    app.include_router(api_ingest_sources.router)
    app.include_router(api_addon_roles.router)
    app.include_router(api_addons.router)
    app.include_router(api_jobs.router)
    app.include_router(api_knowledge_map.router)
    app.include_router(api_knowledge_map_draft.router)
    app.include_router(api_knowledge_map_governance.router)
    app.include_router(api_mail.router)
    app.include_router(api_maintenance.router)
    app.include_router(api_models.router)
    app.include_router(api_model_config.router)
    app.include_router(api_modules.router)
    app.include_router(api_nodes.router)
    app.include_router(api_rag_quality.router)
    app.include_router(api_rag_tuning.router)
    app.include_router(api_service.router)
    app.include_router(api_notifications.router)
    app.include_router(api_roles.router)
    app.include_router(api_settings.router)
    app.include_router(api_installation.router)
    app.include_router(api_stack.router)
    app.include_router(api_tiles.router)
    app.include_router(api_upgrade.router)
    app.include_router(api_users.router)

    app.mount("/static", StaticFiles(directory="app/static"), name="static")

    @app.exception_handler(401)
    async def _handle_unauthorized(request: Request, exc: Exception) -> Response:
        """Send XHR callers a bare 401; navigations get the login redirect.

        HTMX and fetch() cannot usefully follow a cross-origin redirect to
        Keycloak -- the request dies at the CORS boundary and the caller sees
        nothing. A 401 they can act on (reload, which re-authenticates in the
        top-level context) is the useful answer. Only a real navigation gets
        the 307, and it carries where to return afterwards.

        A 307 keeps the method and the body, so a form sent after the session ended would
        go out again, to the login, with whatever was typed into it. Anything but a
        navigation therefore ends here, on a page that says nothing was saved.
        """
        if request.headers.get("HX-Request") or request.url.path.startswith("/api/"):
            return JSONResponse({"detail": _("session expired")}, status_code=401)
        if request.method not in ("GET", "HEAD"):
            page = {**request.scope, "method": "GET"}
            back = any(route.matches(page)[0] is Match.FULL for route in app.routes)
            return templates.TemplateResponse(
                request,
                "error.html",
                {
                    "status_code": status.HTTP_401_UNAUTHORIZED,
                    "heading": _("Session ended"),
                    "message": _(
                        "Your session has ended. Nothing was saved. Sign in and enter the data "
                        "again."
                    ),
                    "sign_in_href": "/auth/login?next="
                    + quote(request.url.path if back else "/", safe="/"),
                    "csrf_token": "",
                    "user": None,
                    "is_admin": False,
                },
                status_code=status.HTTP_401_UNAUTHORIZED,
                headers={"Cache-Control": "no-store"},
            )
        return RedirectResponse(url="/auth/login?next=" + quote(request.url.path, safe="/"))

    @app.exception_handler(status.HTTP_403_FORBIDDEN)
    async def _forbidden(request: Request, exc: Exception) -> Response:
        """Render a denial as a page for navigations, as JSON under /api/.

        Dashboard-only accounts can now reach the application, so a 403 is a
        state a browser lands on rather than an API-only condition. The path
        split keeps the JSON contract intact for the fetch() callers and for
        CSRF rejections, which surface on the same status code.
        """
        detail = str(getattr(exc, "detail", "") or _("You do not have access to this page."))
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": detail}, status_code=status.HTTP_403_FORBIDDEN)

        claims = _session_claims(request)
        current = request.app.dependency_overrides.get(get_settings, get_settings)()
        return templates.TemplateResponse(
            request,
            "error.html",
            {
                "status_code": status.HTTP_403_FORBIDDEN,
                "heading": _("Access denied"),
                "message": detail,
                # Whom to ask, worded as every module words it (UXA-N04).
                "contact": installation.contact_point(current.papaia_config_dir),
                "show_contact": True,
                "csrf_token": get_csrf_token(request),
                "user": claims,
                "is_admin": claims is not None and roles.is_admin(claims, settings),
            },
            status_code=status.HTTP_403_FORBIDDEN,
        )

    @app.on_event("startup")
    async def _startup() -> None:
        global _job_queue, _backup_scheduler, _ingest_watcher, _notification_service  # noqa: PLW0603
        global _audit_delivery, _migrations_task, _tuning_sweeper, _catalog_refresher  # noqa: PLW0603
        global _collections_writer  # noqa: PLW0603

        logger = logging.getLogger(__name__)

        # Rows wait in the outbox until papaia-audit acknowledges them; without the client
        # certificate of the platform PKI they wait until it is mounted.
        kit_audit.configure(settings)
        transport = kit_audit.ingest_transport(settings)
        if transport is None:
            logger.info("papaia-audit delivery is off: no client certificate; rows stay queued")
        else:
            _audit_delivery = kit_audit.start_delivery(settings.papaia_config_dir, transport)

        try:
            bootstrap(settings.papaia_workspace_dir)
        except RuntimeError as exc:
            logger.warning("papaia workspace bootstrap skipped: %s", exc)

        # Values an older release kept where this one no longer reads them (app.core.migrations).
        # In the background: a migration may ask the core, and the pages must not wait for it.
        _migrations_task = asyncio.create_task(migrations.run_at_start(settings))

        _job_queue = JobQueue(settings.papaia_config_dir)
        _job_queue.start()

        # After the queue: a scheduled run is enqueued onto it. Built here, inside
        # the running event loop, because AsyncIOScheduler binds to the loop it is
        # created in. A scheduler that cannot start costs the schedule, not the
        # manager -- everything else on the panel works without it.
        scheduler: BackupScheduler | None = None
        try:
            scheduler = BackupScheduler(settings, _job_queue)
            scheduler.start()
            _backup_scheduler = scheduler
        except Exception:
            logger.exception("backup scheduler failed to start; continuing without it")
            if scheduler is not None:
                scheduler.shutdown()
            _backup_scheduler = None

        # Cleans up after embedding runs when nobody has the Embedding page open. Built here
        # for the same reason as the scheduler: it needs the running event loop. It does
        # nothing without the RAG profile, and a failure costs the clean-up, not the manager.
        try:
            watcher = IngestWatcher(settings)
            watcher.start()
            _ingest_watcher = watcher
        except Exception:
            logger.exception("the embedding clean-up failed to start; continuing without it")
            _ingest_watcher = None

        # Removes the grants of tuning sessions that were aborted (a closed browser, a restart
        # of the manager): once now and then every few minutes. Same rules as the watcher.
        try:
            sweeper = TuningSweeper(settings)
            sweeper.start()
            _tuning_sweeper = sweeper
        except Exception:
            logger.exception("the tuning clean-up failed to start; continuing without it")
            _tuning_sweeper = None

        # Writes what the knowledge map of the core takes of the RAG collections, shortly
        # after the start and then every hour. It queues a render, so it needs the queue
        # and the running event loop. It does nothing without the RAG profile.
        try:
            writer = CollectionsFileWriter(settings, _job_queue)
            writer.start()
            _collections_writer = writer
        except Exception:
            logger.exception("the collections file failed to start; continuing without it")
            _collections_writer = None

        # Tells the recipients of Mail > Notifications what happened. It listens to the job
        # queue for failed jobs and looks for the rest every few minutes, so it needs the
        # queue and the running event loop. A failure costs the notifications, not the manager.
        try:
            service = NotificationService(settings, _job_queue)
            _job_queue.add_finished_listener(service.on_job_finished)
            service.start()
            _notification_service = service
        except Exception:
            logger.exception("notifications failed to start; continuing without them")
            _notification_service = None

        # Fetches the add-on catalogs every few hours and when the Add-ons page finds them old
        # (app.core.catalog_refresh). It queues its passes, so it needs the queue and the
        # running event loop. A failure costs the automatic refresh; the button still works.
        try:
            refresher = CatalogRefresher(settings, _job_queue)
            refresher.start()
            _catalog_refresher = refresher
        except Exception:
            logger.exception("the catalog refresh failed to start; continuing without it")
            _catalog_refresher = None

        # The ingester needs a connection before anybody opens a page of the manager.
        # `ensure_default` never raises and does nothing without the RAG profile.
        try:
            if ConnectionService(settings).ensure_default() == "seeded":
                logger.info("created the default connection to the integrated Qdrant")
        except Exception:
            logger.exception("the default connection could not be checked; continuing")
        logger.info("papaia-manager started (host=%s)", settings.manager_host)

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        global _catalog_refresher  # noqa: PLW0603
        if _migrations_task is not None and not _migrations_task.done():
            _migrations_task.cancel()
        if _catalog_refresher is not None:
            _catalog_refresher.shutdown()
            _catalog_refresher = None
        if _notification_service is not None:
            _notification_service.shutdown()
        if _ingest_watcher is not None:
            _ingest_watcher.shutdown()
        if _tuning_sweeper is not None:
            _tuning_sweeper.shutdown()
        if _collections_writer is not None:
            _collections_writer.shutdown()
        if _backup_scheduler is not None:
            _backup_scheduler.shutdown()
        if _job_queue is not None:
            _job_queue.stop()
        if _audit_delivery is not None:
            _audit_delivery.stop()

    return app


def _session_claims(request: Request) -> OIDCClaims | None:
    """Best-effort read of the session user, for error pages only.

    Never raises: an error page must render even when the session is the
    thing that is broken.
    """
    raw = request.session.get("user")
    if not raw:
        return None
    try:
        return OIDCClaims.from_dict(raw)
    except (KeyError, ValueError, TypeError):
        return None


def _configure_logging(level: str) -> None:
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {
                    "format": "%(asctime)s %(levelname)-8s %(name)s %(message)s",
                    "datefmt": "%Y-%m-%dT%H:%M:%S",
                }
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "formatter": "default",
                }
            },
            "root": {"level": level.upper(), "handlers": ["console"]},
        }
    )
