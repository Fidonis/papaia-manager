"""Server-rendered HTML pages (Jinja2 + HTMX)."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.auth.csrf import get_csrf_token
from app.auth.deps import AdminUser, AnyUser, get_current_user, require_admin
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_admin, is_identity_admin
from app.config import Settings, get_settings
from app.core import (
    addon_checks,
    backups,
    chat_history,
    core_catalogs,
    data_classes,
    docker_usage,
    host_health,
    images,
    nodes,
    restore_scope,
    runner,
    schedule,
    upgrade,
)
from app.core import requirements as addon_requirements
from app.core.actions import actions_at, last_run
from app.core.addon_upgrades import (
    core_requirement_message,
    core_supports_upgrades,
    outdated_count,
    version_state,
)
from app.core.audit import AuditFilter, build_filter, query_entries
from app.core.catalog_refresh import failing_catalogs
from app.core.catalog_refresh import load_state as load_refresh_state
from app.core.catalogs import catalog_scan_path, load_registry, scan_catalog_addons
from app.core.components import components_for
from app.core.ctl import CtlError, papaia_ctl_path
from app.core.envfile import load_env_file
from app.core.ingest import catalog as ingest_catalog
from app.core.ingest import runs as ingest_runs
from app.core.ingest.errors import IngestError, InvalidRequest, NotFound
from app.core.ingest.uploads import new_store as new_upload_store
from app.core.install_notes import install_notes_at
from app.core.inventory import LINK_PROFILE, SELF_PROFILE
from app.core.jobs import Job, JobQueue
from app.core.module_catalog import module_json, read_catalog, workplace_integrations
from app.core.module_source import SUITE_CATALOG
from app.core.rag import documents_dir, with_rag_tiles
from app.core.rag_collections import CollectionStore
from app.core.resolve import resolve_catalog_addons, update_available
from app.core.services import (
    ServiceHealth,
    StackSnapshot,
    count_by_health,
    load_snapshot,
    modules_by_node,
    overall_health,
    worst,
)
from app.core.settings_store import (
    DEFAULT_CATALOG_HOURS,
    DEFAULT_NAME,
    DEFAULT_REFRESH_SECONDS,
    DEFAULT_TAGLINE,
    MAX_CATALOG_HOURS,
    MAX_REFRESH_SECONDS,
    MIN_CATALOG_HOURS,
    MIN_REFRESH_SECONDS,
    catalog_settings,
    format_interval,
    load_settings,
    refresh_interval,
    settings_revision,
)
from app.core.snapshots import installed_addon_dir, load_installed
from app.core.state import (
    AddonStatus,
    compute_status,
    deployment_addons_by_name,
    load_deployment_yaml,
)
from app.core.tiles import (
    DEFAULT_ICONS,
    TileGroup,
    TilesFileError,
    config_to_json,
    link_placeholder_keys,
    load_tiles,
    tiles_revision,
    visible_groups,
)
from app.core.users_service import MAX_PAGE_SIZE, PAGE_SIZE
from app.core.vectordb.service import DEFAULT_NAME as DEFAULT_CONNECTION
from app.core.widgets import registry as widget_registry
from app.i18n import gettext as _
from app.routers import ui_module_audit
from app.routers.api_connections import state_payload
from app.routers.rag_deps import (
    ConnectionServiceDep,
    EmbeddingServiceDep,
    HttpTransport,
    RagAdmin,
    get_store,
)
from app.routers.users_deps import RolesServiceDep, UsersAdmin, UsersServiceDep, translated
from app.templating import templates as _templates

router = APIRouter()


# How long a finished backup keeps its panel on the backup page. The panel has no
# acknowledge endpoint behind it on purpose -- an operator who was on another page
# while it ran still gets the outcome, and it clears itself instead of leaving a
# dismissible strip on a page nobody has open.
_BACKUP_OUTCOME_GRACE = timedelta(minutes=5)


def _queue() -> JobQueue | None:
    from app.main import _job_queue  # noqa: PLC0415

    return _job_queue


def _next_scheduled_run() -> datetime | None:
    """When the scheduler fires next; None if it is not running or nothing is scheduled."""
    from app.main import _backup_scheduler  # noqa: PLC0415

    return _backup_scheduler.next_run_time() if _backup_scheduler is not None else None


def _backup_panel_ctx(queue: JobQueue | None) -> dict[str, Any]:
    """Context for the backup page's status strip.

    An active job of any action, because any of them blocks a backup from
    starting and the strip is what explains the disabled button. Once the queue
    is idle only a *backup* outcome is worth showing here -- an add-on install
    that just finished belongs on the jobs page, not on this one.

    One helper for the page and its partial, so the state rendered on load and
    the state polled two seconds later are produced by the same code.
    """
    job: Job | None = None
    active = False
    if queue is not None:
        job = queue.active_job()
        active = job is not None
        if job is None:
            cutoff = datetime.now(tz=UTC) - _BACKUP_OUTCOME_GRACE
            job = next(
                (
                    j
                    for j in queue.list_jobs()
                    if j.action == "backup" and j.finished_at and j.finished_at > cutoff
                ),
                None,
            )
    return {
        "job": job,
        "job_active": active,
        # Only the tail: the full log is one click away on the job page, and this
        # strip sits above the restore points rather than replacing them.
        "job_log_tail": (
            "\n".join(queue.read_log(job.id).splitlines()[-8:])
            if queue is not None and job is not None and active
            else ""
        ),
    }


def _ctx(request: Request, user: OIDCClaims, **extra: Any) -> dict[str, Any]:
    # `is_admin` drives which navigation entries render. It is presentation
    # only -- every restricted route enforces its own tier via AdminUser.
    return {
        "request": request,
        "user": user,
        "csrf_token": get_csrf_token(request),
        "is_admin": is_admin(user, get_settings()),
        **extra,
    }


# ---------------------------------------------------------------------------
# Full pages
# ---------------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    user: AnyUser,
) -> HTMLResponse:
    """Application tiles -- the landing page for every authenticated role."""
    return _templates.TemplateResponse(request, "dashboard.html", _ctx(request, user))


@router.get("/addons", response_class=HTMLResponse)
async def addons_page(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    # Catalogs last fetched over an hour ago are fetched in the background; the page does not
    # wait for it and shows the catalogs as they are (app.core.catalog_refresh).
    from app.main import _catalog_refresher  # noqa: PLC0415

    if _catalog_refresher is not None:
        _catalog_refresher.request_if_stale()
    return _templates.TemplateResponse(request, "addons.html", _ctx(request, user))


@router.get("/modules", response_class=HTMLResponse)
async def modules_page(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The module catalog; for an identity administrator also the delegations per module."""
    view = read_catalog(settings.papaia_workspace_dir, settings.papaia_config_dir)
    return _templates.TemplateResponse(
        request,
        "modules.html",
        _ctx(
            request,
            user,
            bom=view.bom,
            catalog_error=view.catalog_error,
            modules=[module_json(m) for m in view.modules],
            show_delegations=settings.is_internal_keycloak and is_identity_admin(user, settings),
        ),
    )


@router.get("/addons/{name}/upgrade", response_class=HTMLResponse)
async def addon_upgrade_page(
    request: Request,
    name: str,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The review of an upgrade: the plan is fetched by the page, nothing is staged here."""
    supported = core_supports_upgrades(settings.papaia_workspace_dir)
    return _templates.TemplateResponse(
        request,
        "addon_upgrade.html",
        _ctx(
            request,
            user,
            addon_name=name,
            upgrades_supported=supported,
            core_requirement="" if supported else core_requirement_message(),
        ),
    )


@router.get("/addons/{name}", response_class=HTMLResponse)
async def addon_detail(
    name: str,
    request: Request,
    user: AdminUser,
    catalog: str | None = None,
) -> HTMLResponse:
    return _templates.TemplateResponse(
        request, "addon_detail.html", _ctx(request, user, addon_name=name, catalog=catalog)
    )


@router.get("/services", response_class=HTMLResponse)
async def services_page(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """What this deployment is configured to run, against what is up."""
    return _templates.TemplateResponse(request, "services.html", _ctx(request, user))


@router.get("/host", response_class=HTMLResponse)
async def host_page(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Resources, disk space and certificates of the machine the deployment runs on.

    The poll interval is rendered into the shell's markup: the polling element is
    never swapped, so an open page keeps the interval it was loaded with until it
    is reloaded. That is acceptable for a value changed on another page.
    """
    return _templates.TemplateResponse(
        request,
        "host.html",
        _ctx(
            request,
            user,
            refresh_seconds=refresh_interval(settings.papaia_config_dir),
            node_names=[
                node.name
                for node in nodes.registry(settings.papaia_config_dir).values()
                if node.remote
            ],
        ),
    )


@router.get("/catalogs", response_class=HTMLResponse)
async def catalogs_page(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    return _templates.TemplateResponse(request, "catalogs.html", _ctx(request, user))


@router.get("/connections", response_class=HTMLResponse)
async def connections_page(
    request: Request,
    user: RagAdmin,
) -> HTMLResponse:
    """The vector database connections of the RAG system."""
    return _templates.TemplateResponse(request, "connections.html", _ctx(request, user))


@router.get("/collections", response_class=HTMLResponse)
async def collections_page(
    request: Request,
    user: RagAdmin,
    service: ConnectionServiceDep,
    connection: Annotated[str, Query(max_length=64)] = DEFAULT_CONNECTION,
) -> HTMLResponse:
    """Qdrant collections of the RAG system and the roles that may use them.

    The page works on one connection at a time, the default one unless the address names
    another that exists and can hold collections.
    """
    service.ensure_default()
    state = service.state()
    options = [view.name for view in state.connections if view.collections]
    if DEFAULT_CONNECTION not in options:
        # Not stored yet (or the file cannot be read): the stack's own settings answer.
        options.insert(0, DEFAULT_CONNECTION)
    selected = connection if connection in options else DEFAULT_CONNECTION
    return _templates.TemplateResponse(
        request,
        "collections.html",
        _ctx(
            request,
            user,
            connection_options=options,
            selected_connection=selected,
            default_connection=DEFAULT_CONNECTION,
        ),
    )


@router.get("/embedding", response_class=HTMLResponse)
async def embedding_page(
    request: Request,
    user: RagAdmin,
    service: ConnectionServiceDep,
    connection: Annotated[str, Query(max_length=64)] = DEFAULT_CONNECTION,
    collection: Annotated[str, Query(max_length=255)] = "",
) -> HTMLResponse:
    """Put files into a collection: upload them or pick them in the documents folder.

    Like the Collections page it works on one connection at a time, the default one unless
    the address names another that exists and can hold collections.
    """
    service.ensure_default()
    state = service.state()
    options = [view.name for view in state.connections if view.collections]
    if DEFAULT_CONNECTION not in options:
        options.insert(0, DEFAULT_CONNECTION)
    selected = connection if connection in options else DEFAULT_CONNECTION
    return _templates.TemplateResponse(
        request,
        "embedding.html",
        _ctx(
            request,
            user,
            connection_options=options,
            selected_connection=selected,
            default_connection=DEFAULT_CONNECTION,
            selected_collection=collection,
        ),
    )


@router.get("/backup", response_class=HTMLResponse)
async def backup_page(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Stack-level operations: backup and restore."""
    backup_dir = backups.resolve_backup_dir(settings.papaia_config_dir)
    # Rendered into the page rather than fetched after load: the primary action
    # has to come up already disabled when a job is in flight. Discovering that a
    # moment later would show an enabled button first, which is the state this
    # page is being fixed for.
    return _templates.TemplateResponse(
        request,
        "backup.html",
        _ctx(
            request,
            user,
            backup_dir=str(backup_dir) if backup_dir else None,
            backup_dir_reachable=backups.is_reachable(backup_dir),
            backup_nodes=list(nodes.registry(settings.papaia_config_dir)),
            common_timezones=schedule.COMMON_TIMEZONES,
            weekdays=[(day, _(schedule.WEEKDAY_SHORT[day])) for day in schedule.WEEKDAYS],
            hourly_choices=schedule.HOURLY_CHOICES,
            **_backup_panel_ctx(_queue()),
        ),
    )


@router.get("/upgrade", response_class=HTMLResponse)
async def upgrade_page(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """Upgrade this deployment to a newer papAIa release.

    The shell and nothing else: every subprocess this page needs -- git, the
    core's Python entry point, docker -- lives in a partial or an API call. So
    the page renders whether or not any of them are reachable, and the primary
    action ships disabled until `/partials/upgrade/status` says the checkout can
    actually be moved.
    """
    return _templates.TemplateResponse(request, "upgrade.html", _ctx(request, user))


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Manager settings: one card per section, each saved on its own."""
    return _templates.TemplateResponse(
        request,
        "settings.html",
        _ctx(
            request,
            user,
            revision=settings_revision(settings.papaia_config_dir),
            stored=load_settings(settings.papaia_config_dir),
            default_name=DEFAULT_NAME,
            default_tagline=DEFAULT_TAGLINE,
            refresh_min=MIN_REFRESH_SECONDS,
            refresh_max=MAX_REFRESH_SECONDS,
            refresh_default=DEFAULT_REFRESH_SECONDS,
            catalog_hours_min=MIN_CATALOG_HOURS,
            catalog_hours_max=MAX_CATALOG_HOURS,
            catalog_hours_default=DEFAULT_CATALOG_HOURS,
        ),
    )


@router.get("/jobs", response_class=HTMLResponse)
async def jobs_page(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """Every job this manager process has run, newest first."""
    return _templates.TemplateResponse(request, "jobs.html", _ctx(request, user))


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_log_page(
    job_id: str,
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    return _templates.TemplateResponse(
        request, "job_log.html", _ctx(request, user, job_id=job_id)
    )


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(
    request: Request,
    user: Annotated[OIDCClaims, Depends(get_current_user)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    """Who did what, newest first.

    Filters live in the query string rather than in page-local state, so a
    filtered view is a link an operator can bookmark or hand to someone else.
    The query string is also what seeds the first `/partials/audit` fetch below
    -- the shell renders the filter bar and lets that request bring the rows.

    With `module` (the link of a module's line "Audit log (in Manager)", kit admin
    map) the answer leads to that module's entries in papaia-audit, a page for
    auditors (`app.routers.ui_module_audit`); without it, the page is the
    manager's own log, for administrators.
    """
    if "module" in request.query_params:
        return ui_module_audit.redirect(request)
    require_admin(user, settings)
    params = request.query_params
    return _templates.TemplateResponse(
        request,
        "audit.html",
        _ctx(
            request,
            user,
            filter_user=params.get("user", ""),
            filter_action=params.get("action", ""),
            filter_result=params.get("result", ""),
            filter_target=params.get("target", ""),
            filter_since=params.get("since", ""),
            filter_before=params.get("before", ""),
            initial_query=request.url.query,
        ),
    )


# ---------------------------------------------------------------------------
# HTMX partials
# ---------------------------------------------------------------------------

@router.get("/partials/tiles", response_class=HTMLResponse)
async def partial_tiles(
    request: Request,
    user: AnyUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    groups, tiles_error = await asyncio.get_running_loop().run_in_executor(
        None, _gather_tiles, settings, is_admin(user, settings)
    )
    resp = _templates.TemplateResponse(
        request,
        "partials/tile_gallery.html",
        _ctx(request, user, groups=groups, tiles_error=tiles_error),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/tiles/edit", response_class=HTMLResponse)
async def partial_tiles_edit(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The dashboard, editable. Administrators only -- the gallery is not."""
    editor = await asyncio.get_running_loop().run_in_executor(
        None, _gather_tile_draft, settings
    )
    resp = _templates.TemplateResponse(
        request, "partials/tile_editor.html", _ctx(request, user, **editor)
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/service-status", response_class=HTMLResponse)
async def partial_service_status(
    request: Request,
    user: AnyUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The sidebar status row and its popover, for every authenticated role.

    Deliberately not filtered by visibility. Neither the chip nor the popover
    names a service, only how many are in which state, so a non-admin learns
    that something is wrong without learning what -- which is the point of
    putting it in front of them at all.

    Core and add-ons stay separate rather than being folded into one value: a
    broken add-on out of a customer catalogue would otherwise repaint the stack
    verdict for everyone who is logged in. The chip aggregates the two for its
    one-line summary; the popover keeps them apart.

    `*_running` counts COMPLETED alongside HEALTHY, the same way the services
    page does: a one-shot init container that exited 0 did its job.
    """
    snapshot = await _load_stack_snapshot(settings)
    core_counts = count_by_health(snapshot.core)
    addon_counts = count_by_health(snapshot.addons)
    core_running = core_counts[ServiceHealth.HEALTHY] + core_counts[ServiceHealth.COMPLETED]
    addon_running = addon_counts[ServiceHealth.HEALTHY] + addon_counts[ServiceHealth.COMPLETED]

    # The host reading comes from the cache and never from a `doctor` of its own:
    # this partial renders on every page for every role, every 30 s. The refresh
    # runs in the background, so a cold cache shows no Host row for one poll.
    host_health.ensure_fresh(
        config_dir=settings.papaia_config_dir, workspace_dir=settings.papaia_workspace_dir
    )
    reading = host_health.cached_host_health()
    # Only a reading with something judged counts: an unavailable one, or one
    # whose every certificate was unreadable, has no severity and no checks.
    host = reading if reading is not None and reading.severity is not None else None

    # The chip's one-line verdict. `worst()` is reused rather than reimplemented
    # in the template: the severity order it walks is the single place that
    # decides what wins when two things are wrong at once, and a second copy of
    # that order in Jinja would drift.
    core_overall = overall_health(snapshot.core)
    addon_overall = overall_health(snapshot.addons)
    # An empty add-on section reports UNKNOWN, which must not drag the chip down
    # to "status unknown" on a deployment that simply has no add-ons. The host
    # is left out on the same terms: no reading, or nothing it could judge, is
    # not a verdict.
    sections = [core_overall] + ([addon_overall] if snapshot.addons else [])
    if host is not None and host.severity is not None:
        sections.append(host.severity)

    resp = _templates.TemplateResponse(
        request,
        "partials/service_status_chip.html",
        _ctx(
            request,
            user,
            overall=worst(sections),
            issues=(len(snapshot.core) - core_running)
            + (len(snapshot.addons) - addon_running)
            + (host.issue_count if host is not None else 0),
            core_overall=core_overall,
            core_running=core_running,
            core_total=len(snapshot.core),
            addon_overall=addon_overall,
            addon_running=addon_running,
            addon_total=len(snapshot.addons),
            # Counts and a severity, nothing else: no path, no host name. Same
            # rule as for services -- a non-admin learns that something is wrong,
            # not what.
            host_overall=host.severity if host is not None else None,
            host_ok=host.ok_count if host is not None else 0,
            host_total=host.total if host is not None else 0,
            # Rendered as a local wall-clock time in the popover. Absolute
            # rather than relative on purpose: if the poll dies -- backgrounded
            # tab, manager restarted underneath -- a frozen clock says so,
            # where "a moment ago" would keep claiming to be fresh.
            checked_at=datetime.now(UTC).isoformat(),
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/services", response_class=HTMLResponse)
async def partial_services(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    snapshot = await _load_stack_snapshot(settings)
    # The tiles count the page as a whole -- an operator wants to know how many
    # modules are in trouble, not how the trouble splits across two sections.
    counts = count_by_health(snapshot.core + snapshot.addons)
    resp = _templates.TemplateResponse(
        request,
        "partials/service_list.html",
        _ctx(
            request,
            user,
            core_modules=snapshot.core,
            addon_modules=snapshot.addons,
            node_sections=modules_by_node(snapshot) if snapshot.nodes else [],
            link_profile=LINK_PROFILE,
            unreachable_nodes=snapshot.unreachable_nodes,
            docker_problem=snapshot.docker_problem,
            total=len(snapshot.core) + len(snapshot.addons),
            cnt_running=counts[ServiceHealth.HEALTHY] + counts[ServiceHealth.COMPLETED],
            cnt_degraded=counts[ServiceHealth.UNHEALTHY] + counts[ServiceHealth.STARTING],
            cnt_stopped=counts[ServiceHealth.STOPPED],
            cnt_missing=counts[ServiceHealth.MISSING],
            group_count=len(snapshot.groups),
            # Only the selectable groups: the page pushes this into its Alpine
            # scope and prunes the selection against it, so a locked group in
            # here would make `manager` selectable by the back door.
            group_map={
                g.name: list(g.modules) for g in snapshot.groups if g.selectable
            },
            self_profile=SELF_PROFILE,
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/host", response_class=HTMLResponse)
async def partial_host(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
    fresh: bool = False,
    node: str = "",
) -> HTMLResponse:
    """The host page's body: resources, disk space and certificates, or why none.

    `node` is the selector of a distributed installation: another node's own `doctor`,
    for which Docker's disk use has no reading here.

    `fresh` is the "Re-check" button. It asks for a new run instead of the cached
    one, and `load_host_health` still folds it into a run that is under way or
    finished a few seconds ago, so the button cannot be used to hammer `doctor`.
    """
    known = nodes.registry(settings.papaia_config_dir)
    if node and node not in known:
        raise HTTPException(status_code=404)
    if node and known[node].remote:
        reading = await host_health.load_node_health(
            node,
            config_dir=settings.papaia_config_dir,
            workspace_dir=settings.papaia_workspace_dir,
            force=fresh,
        )
        return _no_store(
            _templates.TemplateResponse(
                request,
                "partials/host_list.html",
                _ctx(
                    request,
                    user,
                    host=reading,
                    usage=None,
                    refresh_text=format_interval(refresh_interval(settings.papaia_config_dir)),
                ),
            )
        )
    # Two readings, side by side. Docker's disk use is the slow one and has its own
    # cache: it is served as it stands when it is stale, and neither its cost nor its
    # failure can hold up or take rows from the host reading.
    health, usage = await asyncio.gather(
        host_health.load_host_health(
            config_dir=settings.papaia_config_dir,
            workspace_dir=settings.papaia_workspace_dir,
            force=fresh,
        ),
        docker_usage.load_docker_usage(
            config_dir=settings.papaia_config_dir,
            workspace_dir=settings.papaia_workspace_dir,
            force=fresh,
        ),
    )
    resp = _templates.TemplateResponse(
        request,
        "partials/host_list.html",
        _ctx(
            request,
            user,
            host=health,
            usage=usage,
            cluster_checks=host_health.load_cluster_checks(
                config_dir=settings.papaia_config_dir,
                workspace_dir=settings.papaia_workspace_dir,
                force=fresh,
            ),
            refresh_text=format_interval(refresh_interval(settings.papaia_config_dir)),
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/collections", response_class=HTMLResponse)
async def partial_collections(
    request: Request,
    user: RagAdmin,
    store: Annotated[CollectionStore, Depends(get_store)],
) -> HTMLResponse:
    """The Collections page's body: the collections with their roles, or why none.

    Read on every load and never cached: the list is what an administrator just
    changed, and the grants it shows are what the MCP server will enforce.
    """
    view = await store.snapshot()
    resp = _templates.TemplateResponse(
        request,
        "partials/collection_list.html",
        _ctx(
            request,
            user,
            view=view,
            data_classes=[
                {"value": name, "title": data_classes.title(name)}
                for name in data_classes.scale()
            ],
            default_class=data_classes.DEFAULT,
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/connections", response_class=HTMLResponse)
async def partial_connections(
    request: Request,
    user: RagAdmin,
    service: ConnectionServiceDep,
) -> HTMLResponse:
    """The Connections page's body: the connections of the store and what is wrong with it.

    Read on every load and never cached: the ingester's own interface writes the same
    file, so what is on disk is the only truth.
    """
    service.ensure_default()
    state = service.state()
    resp = _templates.TemplateResponse(
        request,
        "partials/connection_list.html",
        _ctx(
            request,
            user,
            state=state,
            types=state_payload(state)["types"],
            default_connection=DEFAULT_CONNECTION,
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/users", response_class=HTMLResponse)
async def users_page(request: Request, user: UsersAdmin) -> HTMLResponse:
    """The accounts of the realm: who can sign in, with which roles and from where.

    The page itself asks Keycloak for nothing; its list is a partial, so a Keycloak that is
    down or a missing right is a message in the page rather than an error instead of it.
    """
    return _templates.TemplateResponse(request, "users.html", _ctx(request, user))


@router.get("/partials/users", response_class=HTMLResponse)
async def partial_users(
    request: Request,
    user: UsersAdmin,
    service: UsersServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    search: Annotated[str, Query(max_length=100)] = "",
    first: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = PAGE_SIZE,
) -> HTMLResponse:
    """The Users page's body: a page of accounts, or why there is none.

    Read on every load and never cached: the list is what an administrator just changed.
    """
    with translated():
        view = await service.snapshot(search=search, first=first, limit=limit)
        # "Clear chats" needs `librechat clear-history` in the core (1.9.0) and a running chat
        # (it can be switched off since core 1.11.0); otherwise the entry is disabled with the
        # reason, and nothing else changes.
        chat_off = chat_history.chat_switched_off(
            settings.papaia_workspace_dir, settings.papaia_config_dir
        )
        requirement = (
            chat_history.chat_off_message()
            if chat_off
            else chat_history.core_requirement_message()
        )
    resp = _templates.TemplateResponse(
        request,
        "partials/user_list.html",
        _ctx(
            request,
            user,
            view=view,
            chat_history_supported=not chat_off and chat_history.core_supports_clear_history(
                settings.papaia_workspace_dir
            ),
            chat_history_requirement=requirement,
            # The workplace's history is offered on its own (core 1.16.0); a core without
            # `work clear-history` leaves the page as it was.
            work_history_supported=not chat_history.work_switched_off(settings.papaia_config_dir)
            and chat_history.core_supports_clear_work_history(settings.papaia_workspace_dir),
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/users/roles", response_class=HTMLResponse)
async def roles_page(request: Request, user: UsersAdmin) -> HTMLResponse:
    """The realm's roles: what an account may use, and the roles an operator adds to that."""
    return _templates.TemplateResponse(request, "roles.html", _ctx(request, user))


@router.get("/partials/roles", response_class=HTMLResponse)
async def partial_roles(
    request: Request,
    user: UsersAdmin,
    service: RolesServiceDep,
) -> HTMLResponse:
    """The Roles page's body: every role with what it contains, or why there is none.

    Read on every load and never cached: the list is what an administrator just changed.
    """
    with translated():
        view = await service.snapshot()
    resp = _templates.TemplateResponse(
        request,
        "partials/role_list.html",
        _ctx(request, user, view=view, identity_role=get_settings().manager_identity_admin_role),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _no_store(response: HTMLResponse) -> HTMLResponse:
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/partials/embedding", response_class=HTMLResponse)
async def partial_embedding(
    request: Request,
    user: RagAdmin,
    service: EmbeddingServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    collection: Annotated[str, Query(max_length=255)] = "",
) -> HTMLResponse:
    """The Embedding page's body: the chooser, the sources, the options and the run.

    Read on every load and never cached. The Alpine scope that holds the selection lives
    outside this element, so reloading it (a new collection) starts a fresh selection.
    """
    view = await service.collections()
    chosen = next((c for c in view.collections if c.name == collection), None)
    if chosen is None and view.collections:
        chosen = view.collections[0]
    state = await service.status()
    batches: list[Any] = []
    if state.documents.path is not None:
        batches = service.upload_store().batches()
    history: list[Any] = []
    if chosen is not None and state.ready:
        try:
            history = await service.history(chosen.name)
        except IngestError:
            history = []
    active = next((run for run in history if run.active), None)
    return _no_store(
        _templates.TemplateResponse(
            request,
            "partials/embedding_body.html",
            _ctx(
                request,
                user,
                view=view,
                chosen=chosen,
                usable=bool(chosen and ingest_catalog.COLLECTION_PATTERN.fullmatch(chosen.name)),
                state=state,
                batches=batches,
                history=history,
                active=active,
                other_jobs=service.other_jobs(chosen.name) if chosen else [],
                connection=service.connection,
                ttl_hours=settings.ingest_upload_ttl_hours,
                max_upload_mb=settings.ingest_max_upload_mb,
                max_batch_mb=settings.ingest_max_batch_mb,
            ),
        )
    )


@router.get("/partials/embedding/tree", response_class=HTMLResponse)
async def partial_embedding_tree(
    request: Request,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
    source: Annotated[str, Query(pattern="^(folder|upload)$")] = "folder",
    upload: Annotated[str, Query(max_length=64)] = "",
    path: Annotated[str, Query(max_length=1024)] = "",
) -> HTMLResponse:
    """One level of a tree, a row with a checkbox each, loaded as the page opens folders."""
    reason = ""
    listing = None
    try:
        listing = ingest_runs.browse_root(settings, source, upload or None).list_dir(path)
    except InvalidRequest as exc:
        reason = str(exc)
    except NotFound:
        reason = _("That folder is gone.")
    except IngestError as exc:
        reason = str(exc)
    return _no_store(
        _templates.TemplateResponse(
            request,
            "partials/embedding_tree.html",
            _ctx(request, user, listing=listing, reason=reason, source=source, upload=upload),
        )
    )


@router.get("/partials/embedding/uploads", response_class=HTMLResponse)
async def partial_embedding_uploads(
    request: Request,
    user: RagAdmin,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The uploads, with their owner and what is left of their time."""
    folder = documents_dir(settings.papaia_config_dir, settings.papaia_workspace_dir)
    batches = (
        new_upload_store(settings, folder.path).batches()
        if folder.path is not None
        else []
    )
    return _no_store(
        _templates.TemplateResponse(
            request,
            "partials/embedding_uploads.html",
            _ctx(
                request,
                user,
                batches=batches,
                ttl_hours=settings.ingest_upload_ttl_hours,
                reason=folder.reason,
            ),
        )
    )


@router.get("/partials/embedding/status", response_class=HTMLResponse)
async def partial_embedding_status(
    request: Request,
    user: RagAdmin,
    service: EmbeddingServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    transport: HttpTransport,
    collection: Annotated[str, Query(max_length=255)] = "",
    run: Annotated[str, Query(max_length=64)] = "",
) -> HTMLResponse:
    """The run strip: what is happening, then what happened, and the latest runs.

    Polled every two seconds while the run works; a finished run is rendered without a
    trigger, so the polling stops by itself. The pass that sees the end also applies the
    clean-up, so the upload is gone by the time the page reloads its list.
    """
    view = None
    problem = ""
    try:
        if run:
            view = await service.run_view(run, collection=collection or None)
            if not view.active:
                await ingest_runs.reconcile(settings, transport=transport)
    except NotFound:
        problem = _("The ingester no longer has this run.")
    except IngestError as exc:
        problem = str(exc)
    history: list[Any] = []
    if collection and not problem:
        try:
            latest = await service.history(collection)
            history = [r for r in latest if view is None or r.run_id != view.run_id]
        except IngestError:
            history = []
    return _no_store(
        _templates.TemplateResponse(
            request,
            "partials/embedding_status.html",
            _ctx(
                request,
                user,
                view=view,
                problem=problem,
                history=history,
                collection=collection,
                connection=service.connection,
            ),
        )
    )


@router.get("/partials/nav/host-indicator", response_class=HTMLResponse)
async def partial_nav_host_indicator(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """The dot on the Host nav entry.

    Reads the cache and nothing else, like the Upgrade dot: it renders in the
    sidebar of every admin page, so anything more would put a subprocess behind
    every navigation. The status row's poll is what keeps the cache warm.
    """
    health = host_health.cached_host_health()
    resp = _templates.TemplateResponse(
        request,
        "partials/nav_host_indicator.html",
        _ctx(request, user, state=str(health.overall) if health is not None else ""),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/stack-runner", response_class=HTMLResponse)
async def partial_stack_runner(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """State of the detached stack runner, or nothing at all when there is none.

    Polled from the services page. An unreachable Docker socket renders as empty
    rather than as an error: the page around it is still perfectly informative,
    and the operator has a bigger problem than this strip.
    """
    try:
        status_obj = await runner.find_runner(runner.STACK_KIND)
    except runner.RunnerError:
        status_obj = None
    log = await runner.runner_log(status_obj.name) if status_obj is not None else ""
    resp = _templates.TemplateResponse(
        request,
        "partials/stack_runner.html",
        _ctx(request, user, stack=runner.status_to_dict(status_obj, log, target_key="action")),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/addons", response_class=HTMLResponse)
async def partial_addons(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    addons = await _gather_addons(settings)
    stale = failing_catalogs(settings.papaia_config_dir)
    resp = _templates.TemplateResponse(
        request,
        "partials/addon_gallery.html",
        _ctx(request, user, addons=addons, failing_catalogs=stale),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/addons/{name}", response_class=HTMLResponse)
async def partial_addon_detail(
    name: str,
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
    catalog: str | None = None,
) -> HTMLResponse:
    addon = await _get_addon(name, settings, catalog=catalog)
    workplace = workplace_integrations(settings.papaia_config_dir, name)
    checks = addon_checks.addon_checks(settings.papaia_config_dir, name)
    resp = _templates.TemplateResponse(
        request,
        "partials/addon_detail_content.html",
        _ctx(request, user, addon=addon, workplace=workplace, checks=checks),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/jobs", response_class=HTMLResponse)
async def partial_jobs(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    queue = _queue()
    resp = _templates.TemplateResponse(
        request,
        "partials/job_list.html",
        _ctx(request, user, jobs=queue.list_jobs() if queue else []),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/audit", response_class=HTMLResponse)
async def partial_audit(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
    user_filter: Annotated[str | None, Query(alias="user")] = None,
    action: str | None = None,
    result: str | None = None,
    target: str | None = None,
    since: str | None = None,
    before: str | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> HTMLResponse:
    flt: AuditFilter
    try:
        flt = build_filter(
            user=user_filter, action=action, result=result, target=target,
            since=since, before=before,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    page = query_entries(settings.papaia_config_dir, flt, limit=limit, offset=offset)
    resp = _templates.TemplateResponse(
        request,
        "partials/audit_list.html",
        _ctx(
            request,
            user,
            entries=page.entries,
            total=page.total,
            corrupt_lines=page.corrupt_lines,
            facets=page.facets,
            limit=limit,
            offset=offset,
            filter_user=user_filter,
            filter_action=action,
            filter_result=result,
            filter_target=target,
            filter_since=since,
            filter_before=before,
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/nav/job-indicator", response_class=HTMLResponse)
async def partial_nav_job_indicator(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """The dot on the Jobs nav entry -- the only cross-page sign of a running job.

    Rendered from the sidebar of every admin page, which is what makes a backup
    started on one page still visible from another.
    """
    queue = _queue()
    resp = _templates.TemplateResponse(
        request,
        "partials/nav_job_indicator.html",
        _ctx(request, user, active=queue.active_job() if queue else None),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/jobs/{job_id}", response_class=HTMLResponse)
async def partial_job_status(
    job_id: str,
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    queue = _queue()
    job = queue.get_job(job_id) if queue else None
    terminal = job is not None and job.status.value in ("succeeded", "failed")
    return _templates.TemplateResponse(
        request,
        "partials/job_status.html",
        _ctx(request, user, job=job, terminal=terminal),
    )


@router.get("/partials/jobs/{job_id}/log", response_class=HTMLResponse)
async def partial_job_log(
    job_id: str,
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """The log as text.

    The JSON route this replaces on the log page answers ``{"log": ...}``, and
    htmx swaps a response body verbatim -- the envelope was being rendered along
    with the log. Jinja escapes the text on the way in; it is command output, not
    markup.
    """
    queue = _queue()
    job = queue.get_job(job_id) if queue else None
    terminal = job is not None and job.status.value in ("succeeded", "failed")
    raw = queue.read_log(job_id) if queue else ""
    # A scoped restore reports per-step state through the same log. Rendering
    # those lines as a checklist is what lets the job model stay unchanged --
    # `Job` gains no progress field to keep in sync. Every other job's log
    # carries no markers and comes through untouched.
    steps = restore_scope.parse_steps(raw)
    resp = _templates.TemplateResponse(
        request,
        "partials/job_log_text.html",
        _ctx(
            request,
            user,
            job_id=job_id,
            log=restore_scope.strip_steps(raw) if steps else raw,
            steps=steps,
            terminal=terminal,
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/catalogs", response_class=HTMLResponse)
async def partial_catalogs(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    await core_catalogs.sync_attached(settings.papaia_config_dir, settings.papaia_workspace_dir)
    registry = load_registry(settings.papaia_config_dir)
    installed_map = load_installed(settings.papaia_config_dir)
    # Scanned on every render so the count reflects the catalog directory as it
    # is right now — this is what makes Re-scan meaningful for local catalogs.
    addon_counts = {
        c.name: len(
            scan_catalog_addons(catalog_scan_path(c, settings.papaia_workspace_dir))
        )
        for c in registry.catalogs
    }
    # How many of this catalog's add-ons are shadowed by an identical-version
    # entry from another catalog earlier in registry order (dashboard-hidden).
    shadowed_counts: dict[str, int] = {c.name: 0 for c in registry.catalogs}
    for resolved in resolve_catalog_addons(registry, settings.papaia_workspace_dir, installed_map):
        for shadowed_catalog in resolved.shadowed_by:
            shadowed_counts[shadowed_catalog] = shadowed_counts.get(shadowed_catalog, 0) + 1
    return _templates.TemplateResponse(
        request,
        "partials/catalog_list.html",
        _ctx(
            request,
            user,
            catalogs=registry.catalogs,
            addon_counts=addon_counts,
            shadowed_counts=shadowed_counts,
            refresh_states=load_refresh_state(settings.papaia_config_dir),
            auto_refresh=catalog_settings(settings.papaia_config_dir),
            core_catalogs=core_catalogs.core_supports_catalogs(settings.papaia_workspace_dir),
            module_catalog=SUITE_CATALOG,
        ),
    )


@router.get("/partials/backup/restore-points", response_class=HTMLResponse)
async def partial_restore_points(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    backup_dir = backups.resolve_backup_dir(settings.papaia_config_dir)
    points = await asyncio.get_running_loop().run_in_executor(
        None, backups.load_restore_points, backup_dir
    )
    resp = _templates.TemplateResponse(
        request,
        "partials/restore_point_list.html",
        _ctx(
            request,
            user,
            restore_points=points,
            distributed=nodes.is_distributed(settings.papaia_config_dir),
            host_commands={
                p.id: backups.host_restore_command(
                    papaia_ctl_path(settings.papaia_workspace_dir), settings.papaia_config_dir, p
                )
                for p in points
                if p.encrypted
            },
            backup_dir=str(backup_dir) if backup_dir else None,
            backup_dir_reachable=backups.is_reachable(backup_dir),
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/backup/job-status", response_class=HTMLResponse)
async def partial_backup_job_status(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """The running/last-outcome strip above the restore points.

    Also the page's only source of truth for whether the primary action is
    disabled -- the strip announces its state and the header button follows, so
    the two cannot disagree.
    """
    resp = _templates.TemplateResponse(
        request,
        "partials/backup_job_status.html",
        _ctx(request, user, **_backup_panel_ctx(_queue())),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/backup/schedule", response_class=HTMLResponse)
async def partial_backup_schedule(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The schedule and last-backup strip above the restore points.

    Shown with or without a schedule: the age of the newest backup is worth
    seeing either way, and only a schedule can make it a warning.
    """
    next_run = _next_scheduled_run()
    state = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: schedule.read_state(settings.papaia_config_dir, next_run=next_run),
    )
    resp = _templates.TemplateResponse(
        request,
        "partials/backup_schedule.html",
        _ctx(request, user, state=state, scheduler_running=next_run is not None),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _schedule_preview(
    config_dir: str,
    *,
    mode: str,
    time: str,
    minute: str,
    weekdays: list[str],
    every_hours: int,
    cron: str,
    timezone: str,
    retention_days: str,
) -> dict[str, Any]:
    """Validate what the editor holds right now and say what it would do.

    Runs the same validation as saving, so a form that previews cleanly is a form
    that saves -- the preview is the editor's live validation, and nothing is
    written or scheduled by it.
    """
    try:
        if mode == "hourly":
            # The hourly preset has no time of day, only a minute past the hour.
            if not minute.strip().isdigit() or int(minute) > 59:
                raise schedule.ScheduleError(_("The minute must be between 0 and 59."))
            time = f"00:{int(minute):02d}"
        expression = schedule.compile_preset(
            mode, time=time, weekdays=weekdays, every_hours=every_hours, cron=cron
        )
        raw_retention = retention_days.strip()
        if raw_retention and not raw_retention.isdigit():
            raise schedule.ScheduleError(_("The retention must be a whole number of days."))
        retention = int(raw_retention) if raw_retention else None
        chosen = schedule.build_schedule(
            cron=expression,
            timezone=timezone.strip() or schedule.default_timezone(),
            retention_days=retention,
        )
    except schedule.ScheduleError as exc:
        return {"error": str(exc)}

    cadence = schedule.cadence_of(chosen.cron, chosen.timezone)
    now = datetime.now(tz=UTC)
    points = backups.load_restore_points(backups.resolve_backup_dir(config_dir))
    runs = schedule.next_runs(chosen.cron, chosen.timezone, now=now)
    return {
        "cron": chosen.cron,
        "timezone": chosen.timezone,
        "description": schedule.describe(chosen.cron),
        "runs": [schedule.format_moment(run, chosen.timezone) for run in runs],
        "longest_gap": schedule.humanize(cadence.longest),
        "min_retention": schedule.min_retention_days(cadence),
        "would_delete": (
            backups.count_older_than(points, chosen.retention_days, now=now)
            if chosen.retention_days is not None
            else None
        ),
        "retention_days": chosen.retention_days,
    }


@router.get("/partials/backup/schedule/preview", response_class=HTMLResponse)
async def partial_backup_schedule_preview(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
    mode: str = "daily",
    time: str = "03:00",
    minute: str = "0",
    weekdays: Annotated[list[str] | None, Query()] = None,
    every_hours: int = 6,
    cron: str = "",
    timezone: str = "",
    retention_days: str = "",
) -> HTMLResponse:
    """Live validation and the next runs for the schedule editor's current input.

    A GET with the form in the query string: it changes nothing, so it needs no
    CSRF token, and htmx re-issues it as the form is edited.
    """
    preview = await asyncio.get_running_loop().run_in_executor(
        None,
        lambda: _schedule_preview(
            settings.papaia_config_dir,
            mode=mode,
            time=time,
            minute=minute,
            weekdays=weekdays or [],
            every_hours=every_hours,
            cron=cron,
            timezone=timezone,
            retention_days=retention_days,
        ),
    )
    resp = _templates.TemplateResponse(
        request,
        "partials/backup_schedule_preview.html",
        _ctx(request, user, preview=preview),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/backup/restore-status", response_class=HTMLResponse)
async def partial_restore_status(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """Polled while a restore runs, and once more after the manager is back.

    A Docker error is rendered as the absence of a runner plus a message: the
    manager container is recreated during a restore, so a transient failure to
    reach the daemon is an expected state here, not a fault.
    """
    error = ""
    try:
        status_obj = await runner.find_runner()
    except runner.RunnerError as exc:
        status_obj, error = None, str(exc)
    log = await runner.runner_log(status_obj.name) if status_obj is not None else ""
    resp = _templates.TemplateResponse(
        request,
        "partials/restore_status.html",
        _ctx(request, user, restore=status_obj, restore_log=log, restore_error=error),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------------
# Upgrade
# ---------------------------------------------------------------------------
#
# `/partials/upgrade/runner` is a frozen path. A browser tab open while the
# upgrade runs keeps polling the URL baked into the markup the *previous* image
# rendered, and that is the one moment where the page outlives the build that
# served it. Renaming it would leave every such tab polling a 404 for the whole
# outage -- which is exactly the failure the legacy /partials/maintenance/*
# redirects below were added for. If it ever has to move, the old path stays.


@router.get("/partials/upgrade/status", response_class=HTMLResponse)
async def partial_upgrade_status(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Version, checkout state and backup location -- the offline half.

    Not polled. It answers questions that only change when someone changes them,
    and it is what the header button reads its enabled state from.
    """
    version = upgrade.current_version(settings.papaia_config_dir, settings.papaia_workspace_dir)
    state = await upgrade.checkout_state(settings.papaia_workspace_dir)
    backup_dir = backups.resolve_backup_dir(settings.papaia_config_dir)
    resp = _templates.TemplateResponse(
        request,
        "partials/upgrade_status.html",
        _ctx(
            request,
            user,
            version=version,
            checkout=state,
            backup_dir=str(backup_dir) if backup_dir else None,
            backup_dir_reachable=backups.is_reachable(backup_dir),
            check=upgrade.cached_check(),
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/upgrade/check", response_class=HTMLResponse)
async def partial_upgrade_check(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """The last check's verdict. Renders the "not checked yet" state on its own.

    Deliberately does not run a check: this is a GET, and the check fetches from
    the remote and materialises a worktree. The page asks for one explicitly on
    load, through the API.
    """
    resp = _templates.TemplateResponse(
        request,
        "partials/upgrade_check.html",
        _ctx(request, user, check=upgrade.cached_check()),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/upgrade/runner", response_class=HTMLResponse)
async def partial_upgrade_runner(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Polled while an upgrade runs, and once more after the manager is back.

    An unreachable Docker socket is rendered as the absence of a runner plus a
    message, for the same reason the restore partial does it: the manager
    container is recreated during the operation this element is following.
    """
    error = ""
    try:
        status_obj = await runner.find_runner(runner.UPGRADE_KIND)
    except runner.RunnerError as exc:
        status_obj, error = None, str(exc)
    log = (
        await runner.runner_log(status_obj.name, tail=runner.UPGRADE_LOG_TAIL_LINES)
        if status_obj is not None
        else ""
    )
    # Prefer the block papaia-ctl printed itself. It is missing for the one
    # failure it cannot narrate: the hand-off between phases replaces the shell,
    # so a run that dies there (a non-executable entrypoint in the target
    # release, exit 126) leaves the checkout moved, the config behind and no way
    # back on screen. Rebuild one from the recorded versions for that case.
    recovery = upgrade.recovery_from_log(log)
    recovery_generated = False
    if (
        not recovery
        and status_obj is not None
        and not status_obj.is_running
        and not status_obj.succeeded
    ):
        version = upgrade.current_version(
            settings.papaia_config_dir, settings.papaia_workspace_dir
        )
        last = upgrade.read_upgrade_log(settings.papaia_config_dir, limit=1)
        recovery = upgrade.synthetic_recovery(
            version,
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
            target=status_obj.target,
            restore_point=last[0].restore_point if last else "",
            exit_code=status_obj.exit_code,
        )
        recovery_generated = bool(recovery)
    resp = _templates.TemplateResponse(
        request,
        "partials/upgrade_runner.html",
        _ctx(
            request,
            user,
            upgrade_runner=status_obj,
            upgrade_log=log,
            upgrade_error=error,
            phases=upgrade.phases_from_log(
                log,
                running=status_obj.is_running if status_obj else False,
                prune_images=status_obj.prune_images if status_obj else False,
                tail=runner.UPGRADE_LOG_TAIL_LINES,
                no_backup=status_obj.no_backup if status_obj else False,
            ),
            recovery=recovery,
            recovery_generated=recovery_generated,
            # Only once the run is over and succeeded: a failed run has its own block.
            provisioning=(
                upgrade.provisioning_problems(
                    log,
                    workspace_dir=settings.papaia_workspace_dir,
                    config_dir=settings.papaia_config_dir,
                    tail=runner.UPGRADE_LOG_TAIL_LINES,
                )
                if status_obj is not None and status_obj.succeeded
                else []
            ),
            node_progress=upgrade.node_progress(log),
        ),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/upgrade/nodes", response_class=HTMLResponse)
async def partial_upgrade_nodes(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The release each node runs. Only the upgrade page of a distributed installation asks."""
    if not nodes.is_distributed(settings.papaia_config_dir):
        raise HTTPException(status_code=404)
    error = ""
    rows: list[nodes.NodeState] = []
    try:
        rows = await nodes.overview(
            workspace_dir=settings.papaia_workspace_dir, config_dir=settings.papaia_config_dir
        )
    except (nodes.NodeError, CtlError) as exc:
        error = str(exc)
    return _no_store(
        _templates.TemplateResponse(
            request, "partials/upgrade_nodes.html", _ctx(request, user, rows=rows, error=error)
        )
    )


@router.get("/partials/upgrade/images", response_class=HTMLResponse)
async def partial_upgrade_images(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Images the stack no longer needs, with the reason when none can be offered.

    Not part of the page shell and not polled: it runs `docker compose config`
    for the core and every installed add-on, which costs seconds. The page asks
    for it on load, and again after every removal.
    """
    report = await images.gather_report_within(
        settings.papaia_config_dir, settings.papaia_workspace_dir
    )
    resp = _templates.TemplateResponse(
        request,
        "partials/upgrade_images.html",
        _ctx(request, user, report=report),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/upgrade/log", response_class=HTMLResponse)
async def partial_upgrade_log(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """Every upgrade this installation has recorded, newest first."""
    resp = _templates.TemplateResponse(
        request,
        "partials/upgrade_log.html",
        _ctx(request, user, entries=upgrade.read_upgrade_log(settings.papaia_config_dir)),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/nav/addon-upgrades", response_class=HTMLResponse)
async def partial_nav_addon_upgrades(
    request: Request,
    user: AdminUser,
    settings: Annotated[Settings, Depends(get_settings)],
) -> HTMLResponse:
    """The dot on the Add-Ons nav entry: whether a catalog on disk offers a higher version.

    No git and no network, only the catalogs as they are, and a minute of cache, because it
    renders in the sidebar of every admin page."""
    count = await asyncio.get_running_loop().run_in_executor(
        None, outdated_count, settings.papaia_config_dir, settings.papaia_workspace_dir
    )
    resp = _templates.TemplateResponse(
        request, "partials/nav_addon_upgrades.html", _ctx(request, user, count=count)
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/partials/nav/upgrade-indicator", response_class=HTMLResponse)
async def partial_nav_upgrade_indicator(
    request: Request,
    user: AdminUser,
) -> HTMLResponse:
    """The dot on the Upgrade nav entry.

    Reads the cached check and nothing else -- no git, no network, no Docker.
    It renders in the sidebar of every admin page, so anything more expensive
    would put a subprocess behind every navigation. The consequence is that the
    dot appears once a check has run in this process, which is what the page
    does on open.
    """
    check = upgrade.cached_check()
    resp = _templates.TemplateResponse(
        request,
        "partials/nav_upgrade_indicator.html",
        _ctx(request, user, available=check is not None and not check.up_to_date, check=check),
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------------
# Legacy paths -- the section was called "Maintenance" up to 0.2.0
# ---------------------------------------------------------------------------
#
# The page redirect is for bookmarks. The two partial redirects matter for one
# specific case: `partials/restore_status.html` renders its polling path into
# the markup and keeps polling across the manager's own restart. Upgrading the
# manager while a restore is in flight would otherwise leave that open page
# polling a path that no longer exists, stuck on "reconnecting" until someone
# reloads by hand. Droppable once 0.2.0 is out of circulation.

@router.get("/maintenance", include_in_schema=False)
async def legacy_maintenance_page() -> RedirectResponse:
    return RedirectResponse("/backup", status_code=308)


@router.get("/partials/maintenance/restore-points", include_in_schema=False)
async def legacy_partial_restore_points() -> RedirectResponse:
    return RedirectResponse("/partials/backup/restore-points", status_code=308)


@router.get("/partials/maintenance/restore-status", include_in_schema=False)
async def legacy_partial_restore_status() -> RedirectResponse:
    return RedirectResponse("/partials/backup/restore-status", status_code=308)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

async def _load_stack_snapshot(settings: Settings) -> StackSnapshot:
    """Core, add-ons and running projects in one reading.

    Blocking (the gate's container list plus a YAML scan of the Compose files), so
    off-thread.
    Cheap to call more than once per request: `load_snapshot` caches for five
    seconds, which is what lets the add-on views share this reading instead of
    running a second query.
    """
    return await asyncio.get_running_loop().run_in_executor(
        None,
        load_snapshot,
        settings.papaia_config_dir,
        settings.papaia_workspace_dir,
    )


def _gather_tiles(
    settings: Settings, is_admin_user: bool
) -> tuple[list[TileGroup], str | None]:
    """Load the dashboard tiles a caller may see. Synchronous file I/O.

    A broken file is reported rather than raised: the dashboard is the landing
    page for every role, and answering it with a 500 hides the one piece of
    information that would let an administrator fix it.
    """
    try:
        config = load_tiles(settings.papaia_config_dir)
    except TilesFileError as exc:
        return [], str(exc)
    core_env = load_env_file(Path(settings.papaia_config_dir) / ".env")
    groups = visible_groups(config, is_admin=is_admin_user, env=core_env)
    if is_admin_user:
        # Computed, not stored: see app.core.rag. Administrator-only, so the
        # other roles never get them.
        groups = with_rag_tiles(groups, core_env)
    return groups, None


def _gather_tile_draft(settings: Settings) -> dict[str, Any]:
    """The editor's starting state: the config as written, not as rendered.

    Unfiltered on purpose. `visible_groups` drops restricted tiles and empty
    groups, and an editor that could not show a group it had just created
    would be unusable.
    """
    # What the editor draws its cards from. The widget types the gallery offers, and the closed
    # icon set they are drawn with; the live data comes from the preview route. And the icons a
    # link tile without one of its own gets on the dashboard, so a card shows what the page shows.
    lookups = {
        "widget_types": widget_registry.describe(settings),
        "widget_icons": widget_registry.ICON_PATHS,
        "default_icons": DEFAULT_ICONS,
    }
    try:
        config = load_tiles(settings.papaia_config_dir)
    except TilesFileError as exc:
        return {
            "error": str(exc),
            "revision": "",
            "draft": {"version": 1, "groups": []},
            "link_keys": [],
            **lookups,
        }

    core_env = load_env_file(Path(settings.papaia_config_dir) / ".env")
    return {
        "error": None,
        "revision": tiles_revision(settings.papaia_config_dir),
        "draft": config_to_json(config),
        "link_keys": link_placeholder_keys(core_env),
        **lookups,
    }


async def _gather_addons(settings: Settings) -> list[dict[str, Any]]:
    registry = load_registry(settings.papaia_config_dir)
    deployment = load_deployment_yaml(settings.papaia_config_dir)
    installed_map = load_installed(settings.papaia_config_dir)
    running = (await _load_stack_snapshot(settings)).running_projects

    deployment_addons = deployment_addons_by_name(deployment)
    required_by = addon_requirements.dependents_by_name(
        deployment_addons, settings.papaia_workspace_dir
    )

    addons: dict[str, dict[str, Any]] = {}
    seen_names: set[str] = set()
    for resolved in resolve_catalog_addons(
        registry, settings.papaia_workspace_dir, installed_map
    ):
        seen_names.add(resolved.name)
        inst = installed_map.get(resolved.name)
        # installed.yaml/deployment.yaml are keyed by name only; a version
        # variant that isn't the installed catalog carries no install state.
        applies_here = (
            not resolved.is_variant or inst is None or inst.catalog == resolved.catalog
        )
        variant_inst = inst if applies_here else None
        deploy_entry = deployment_addons.get(resolved.name) if applies_here else None

        st = compute_status(
            name=resolved.name,
            deployment_entry=deploy_entry,
            installed=variant_inst,
            catalog_version=resolved.manifest.get("version"),
            running_projects=running,
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        )
        addons[resolved.key] = {
            "key": resolved.key,
            "name": resolved.name,
            "status": st,
            "description": resolved.manifest.get("description", ""),
            "catalog": resolved.catalog,
            "catalog_version": resolved.manifest.get("version"),
            "installed_version": variant_inst.manifest_version if variant_inst else None,
            "shadowed_by": resolved.shadowed_by,
            "is_variant": resolved.is_variant,
            "update_available": update_available(variant_inst, resolved.manifest.get("version")),
            "managed": variant_inst.managed if variant_inst else True,
            "components": components_for(
                settings.papaia_config_dir,
                settings.papaia_workspace_dir,
                resolved.name,
                resolved.manifest,
                variant_inst,
                deploy_entry,
            ),
            "env_fields": _build_env_fields(
                resolved.name,
                installed_addon_dir(
                    deploy_entry,
                    settings.papaia_workspace_dir,
                    variant_inst.catalog,
                    resolved.name,
                )
                if variant_inst
                else resolved.clone / resolved.name,
                settings,
            )
            if st in (AddonStatus.AVAILABLE, AddonStatus.INACTIVE)
            else [],
            **addon_requirements.view(
                resolved.manifest,
                deployment_addons,
                installed_map,
                settings.papaia_workspace_dir,
                deployment,
                name=resolved.name,
                required_by=required_by.get(resolved.name, []),
            ),
        }

    for addon_name, deploy_entry in deployment_addons.items():
        if addon_name in seen_names:
            continue
        inst = installed_map.get(addon_name)
        st = compute_status(
            name=addon_name,
            deployment_entry=deploy_entry,
            installed=inst,
            catalog_version=None,
            running_projects=running,
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        )
        addons[addon_name] = {
            "key": addon_name,
            "name": addon_name,
            "status": st,
            "description": "",
            "catalog": inst.catalog if inst else None,
            "catalog_version": None,
            "installed_version": inst.manifest_version if inst else None,
            "shadowed_by": [],
            "is_variant": False,
            "update_available": False,
            "managed": inst.managed if inst else False,
            "components": components_for(
                settings.papaia_config_dir,
                settings.papaia_workspace_dir,
                addon_name,
                {},
                inst,
                deploy_entry,
            ),
            "env_fields": _build_env_fields(
                addon_name,
                installed_addon_dir(
                    deploy_entry, settings.papaia_workspace_dir, inst.catalog, addon_name
                )
                if inst
                else None,
                settings,
            )
            if st == AddonStatus.INACTIVE
            else [],
            "requirements": [],
            "requirements_met": True,
            "requirements_enforced": True,
            "required_by": required_by.get(addon_name, []),
        }

    return list(addons.values())


async def _get_addon(
    name: str, settings: Settings, catalog: str | None = None
) -> dict[str, Any]:
    registry = load_registry(settings.papaia_config_dir)
    deployment = load_deployment_yaml(settings.papaia_config_dir)
    installed_map = load_installed(settings.papaia_config_dir)
    running = (await _load_stack_snapshot(settings)).running_projects

    matches = [
        r
        for r in resolve_catalog_addons(
            registry, settings.papaia_workspace_dir, installed_map
        )
        if r.name == name
    ]
    resolved = None
    if catalog is not None:
        resolved = next((r for r in matches if r.catalog == catalog), None)
    if resolved is None:
        resolved = next((r for r in matches if not r.is_variant), None)
        if resolved is None and matches:
            resolved = matches[0]

    manifest: dict[str, Any] = resolved.manifest if resolved else {}
    catalog_name = resolved.catalog if resolved else None
    catalog_addon_dir: Path | None = (resolved.clone / name) if resolved else None

    inst = installed_map.get(name)
    applies_here = (
        resolved is None
        or not resolved.is_variant
        or inst is None
        or inst.catalog == resolved.catalog
    )
    variant_inst = inst if applies_here else None
    deploy_entry = (
        deployment_addons_by_name(deployment).get(name) if applies_here else None
    )
    st = compute_status(
        name=name,
        deployment_entry=deploy_entry,
        installed=variant_inst,
        catalog_version=manifest.get("version"),
        running_projects=running,
        workspace_dir=settings.papaia_workspace_dir,
        config_dir=settings.papaia_config_dir,
    )

    addon_path = None
    if variant_inst:
        addon_path = installed_addon_dir(
            deploy_entry, settings.papaia_workspace_dir, variant_inst.catalog, name
        )
    elif catalog_addon_dir:
        addon_path = catalog_addon_dir

    env_fields = _build_env_fields(name, addon_path, settings)

    return {
        "key": resolved.key if resolved else name,
        "name": name,
        "status": st,
        "description": manifest.get("description", ""),
        "catalog": catalog_name or (inst.catalog if inst else None),
        "catalog_version": manifest.get("version"),
        "installed_version": variant_inst.manifest_version if variant_inst else None,
        "shadowed_by": resolved.shadowed_by if resolved else [],
        "is_variant": resolved.is_variant if resolved else False,
        "update_available": update_available(variant_inst, manifest.get("version")),
        "managed": variant_inst.managed if variant_inst else True,
        "manifest": manifest,
        "components": components_for(
            settings.papaia_config_dir,
            settings.papaia_workspace_dir,
            name,
            manifest,
            variant_inst,
            deploy_entry,
        ),
        "env_fields": env_fields,
        # What the installed version leaves to the operator after installing it.
        "install_notes": install_notes_at(addon_path) if variant_inst else [],
        # Declared maintenance actions, offered while the add-on is installed and active, and
        # not in a distributed installation, where `papaia-ctl addon run` refuses them.
        "actions": actions_at(addon_path)
        if variant_inst
        and st in (AddonStatus.INSTALLED, AddonStatus.RUNNING)
        and not nodes.is_distributed(settings.papaia_config_dir)
        else [],
        # The outcome of the last of them, so a run that ended while nobody watched, or whose
        # notice was missed, is still on the page with its exit status and output.
        "last_action": last_run(_queue(), name) if variant_inst else None,
        **addon_requirements.view(
            manifest,
            deployment_addons_by_name(deployment),
            installed_map,
            settings.papaia_workspace_dir,
            deployment,
            name=name,
        ),
        **version_state(
            settings.papaia_config_dir, settings.papaia_workspace_dir, variant_inst, deploy_entry
        ),
    }


def _build_env_fields(
    name: str, addon_path: Path | None, settings: Settings
) -> list[dict[str, Any]]:
    if addon_path is None or not addon_path.exists():
        return []
    from app.core.envforms import build_form, field_to_dict  # noqa: PLC0415

    # build_form distinguishes "file absent" (None) from "file empty" ({}),
    # so keep the None when the bundle or core env has not been written yet.
    bundle_env_file = Path(settings.papaia_config_dir) / "addons" / name / ".env"
    bundle_env = load_env_file(bundle_env_file) if bundle_env_file.exists() else None
    core_env_file = Path(settings.papaia_config_dir) / ".env"
    core_env = load_env_file(core_env_file) if core_env_file.exists() else None
    fields = build_form(addon_path, bundle_env=bundle_env, core_env=core_env)
    return [field_to_dict(f) for f in fields]
