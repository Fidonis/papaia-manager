"""HTML pages — the ingester's jobs, runs, credentials, leftovers and catalog file.

Server-rendered like the other RAG pages: a page is a thin shell that loads its body from a
partial, and a partial polls itself only while something is working (a run), by rendering its
own `hx-trigger` only then, so the polling stops by itself when the run ends. Everything that
changes something goes through the JSON API (`api_ingest_jobs`), not through these routes.

Lives apart from `ui.py` so that file does not grow by another thousand lines; it borrows
`_ctx` and `_templates` from there.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import yaml
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app.config import Settings, get_settings
from app.core import connect_registry
from app.core.ingest import (
    catalog,
    curation,
    filetree,
    job_forms,
    jobspec,
    service_uploads,
)
from app.core.ingest.errors import CatalogRejected, IngestError, InvalidRequest, NotFound
from app.core.ingest.jobs_service import (
    FEATURE_ARCHIVES,
    FEATURE_CHUNK_PREVIEW,
    FEATURE_DELETE_RUNS,
    FEATURE_DOCUMENTS,
    FEATURE_HYBRID,
    FEATURE_PROGRESS,
    FEATURE_SANDBOX,
    FEATURE_SECRETS,
    FEATURE_TABLES,
    FEATURE_TEXT_INDEX,
    FEATURE_VALIDATE,
    IngesterState,
    JobRow,
    JobsService,
)
from app.core.ingest.sources_service import (
    FEATURE_CONNECT_REGISTRY,
    FEATURE_RIGHTS_PROVIDER,
    SourcesService,
)
from app.core.schedule import COMMON_TIMEZONES, WEEKDAY_LABELS
from app.i18n import N_, gettext
from app.routers.rag_deps import JobsServiceDep, RagAdmin
from app.routers.ui import _ctx, _no_store
from app.templating import templates as _templates

router = APIRouter()

# The statuses a run can have in the ingester, in the words of the filter.
RUN_STATUS_CHOICES: tuple[tuple[str, str], ...] = (
    ("running", N_("Running")),
    ("success", N_("Finished")),
    ("failed", N_("Failed")),
    ("interrupted", N_("Stopped")),
    ("aborted_guard", N_("Stopped by a safety check")),
    ("aborted_lock", N_("Gave up waiting for the collection")),
)
FILE_STATUS_TEXT: dict[str, str] = {
    "indexed": N_("Embedded"),
    "skipped_no_text": N_("No text found"),
    "skipped_too_large": N_("Too large"),
    "skipped_unsupported": N_("Not a supported type"),
    "failed_extract": N_("Could not be read"),
    "failed_embed": N_("Could not be embedded"),
    "pending_review": N_("Waiting for review"),
}
FILE_STATUS_HELP: dict[str, str] = {
    "skipped_no_text": N_("No text could be read: a scan, an image or an empty file."),
    "skipped_too_large": N_("Larger than the size limit, so it was left out."),
    "skipped_unsupported": N_("The ingester does not read this type of file."),
    "pending_review": N_(
        "Read and checked, but not searchable until an administrator approves it."
    ),
}
FILES_PAGE = 50


def _section(document: dict[str, Any], name: str) -> dict[str, Any]:
    value = document.get(name)
    return value if isinstance(value, dict) else {}


def _dump(data: Any) -> str:
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, default_flow_style=False)


def _page(request: Request, user: Any, template: str, **extra: Any) -> HTMLResponse:
    return _templates.TemplateResponse(request, template, _ctx(request, user, **extra))


def _partial(request: Request, user: Any, template: str, **extra: Any) -> HTMLResponse:
    return _no_store(_templates.TemplateResponse(request, template, _ctx(request, user, **extra)))


def _run_dialog_payload(row: JobRow, rows: list[JobRow]) -> dict[str, Any]:
    """What the run dialog needs to know about a job, handed over by the row that opens it."""
    return {
        "id": row.id,
        "collection": row.collection,
        "mode": row.mode,
        "mode_label": row.mode_label,
        "full_scope": row.full_scope,
        "remote": row.source_type not in ("", "local"),
        "first_run": row.last_run is None,
        "siblings": sorted(
            other.id
            for other in rows
            if other.id != row.id and other.collection == row.collection and other.enabled
        ),
    }


def _group(row: JobRow) -> str:
    """The filter chip a row belongs to: needs attention, active, or disabled."""
    last = row.last_run
    if row.state != "loaded" or (last is not None and not last.clean and not last.active):
        return "attention"
    return "active" if row.enabled else "disabled"


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------


@router.get("/ingest/jobs", response_class=HTMLResponse)
async def jobs_page(request: Request, user: RagAdmin, service: JobsServiceDep) -> HTMLResponse:
    return _page(request, user, "ingest_jobs.html", tz=service.timezone())


@router.get("/ingest/new", response_class=HTMLResponse)
async def new_job_page(
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    duplicate: Annotated[str, Query(max_length=64)] = "",
) -> HTMLResponse:
    """A blank editor, or a copy of a job (its id and source label cleared)."""
    state, _ = await service.ingester()
    return _editor(request, user, service, None, duplicate, state.features)


@router.get("/ingest/jobs/{job_id}/edit", response_class=HTMLResponse, response_model=None)
async def edit_job_page(
    job_id: str, request: Request, user: RagAdmin, service: JobsServiceDep
) -> Response:
    if catalog.is_managed(job_id):
        # Their next run overwrites a change; the page for a job shows what they are.
        return RedirectResponse(f"/ingest/jobs/{job_id}", status_code=303)
    state, _ = await service.ingester()
    return _editor(request, user, service, job_id, "", state.features)


def _editor(
    request: Request,
    user: Any,
    service: JobsService,
    job_id: str | None,
    duplicate: str,
    features: frozenset[str] = frozenset(),
) -> HTMLResponse:
    problem = ""
    editor: dict[str, Any] = {}
    try:
        editor = service.editor(job_id or (duplicate or None))
        if job_id is None and duplicate:
            editor["state"]["id"] = ""
            editor["state"]["source"]["label"] = ""
            editor["etag"] = ""
    except NotFound:
        problem = gettext("The job %(job)r is not in jobs.yaml.") % {"job": job_id or duplicate}
    except CatalogRejected as exc:
        problem = str(exc)
    boot = {
        "state": editor.get("state", {}),
        "etag": editor.get("etag", ""),
        "isNew": job_id is None,
        "originalId": job_id or "",
        "timezone": editor.get("timezone", service.timezone()),
        "defaults": editor.get("defaults", {}),
        "inherited": editor.get("inherited", {}),
        "sources": jobspec.source_forms(),
        "credentials": service.credential_names(),
        # The named sources of the file a job can refer to, and whether the editor asks the
        # connection registry for accounts (the API says when the ingester cannot read them).
        "named": SourcesService(service.settings, client=service.client).names(),
        "registry": connect_registry.available(service.settings),
        "connections": service.connections(),
        "modes": job_forms.translated_modes(),
        "strategies": job_forms.translated_texts(job_forms.STRATEGY_TEXT),
        "engines": job_forms.translated_texts(job_forms.EXTRACTION_TEXT),
        "minMaxChars": jobspec.MIN_MAX_CHARS,
        # Settings of qdrant-ingest 1.3, offered only to an ingester that reads them: an older
        # one refuses a catalog with keys it does not know. A job keeps them either way.
        "hybrid": FEATURE_HYBRID in features,
        "metadata": FEATURE_TABLES in features,
        # Settings of qdrant-ingest 1.5, offered the same way.
        "archives": FEATURE_ARCHIVES in features,
        "textIndex": FEATURE_TEXT_INDEX in features,
        # Holding documents back is offered together with the tab that releases them.
        "review": curation.offered(IngesterState(features=features)),
        # A list: the data island sorts the keys of an object.
        "reviews": [
            {"value": value, "text": gettext(text)} for value, text in curation.REVIEW_TEXT.items()
        ],
        "startups": job_forms.translated_texts(job_forms.STARTUP_TEXT),
        "presets": [{**p, "title": gettext(p["title"])} for p in job_forms.FILTER_PRESETS],
        "timezones": list(COMMON_TIMEZONES),
        "weekdays": [
            {"key": key, "label": gettext(label)} for key, label in WEEKDAY_LABELS.items()
        ],
    }
    return _page(
        request,
        user,
        "ingest_job_edit.html",
        job_id=job_id,
        problem=problem,
        boot=boot,
        copy_of=duplicate,
        tz=service.timezone(),
    )


@router.get("/ingest/jobs/{job_id}", response_class=HTMLResponse)
async def job_page(
    job_id: str, request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    try:
        row = await service.job_row(job_id)
    except NotFound:
        return _page(
            request, user, "ingest_job.html", job_id=job_id, row=None, tz=service.timezone()
        )
    except IngestError:
        row = None
    view = await service.overview()
    return _page(
        request,
        user,
        "ingest_job.html",
        job_id=job_id,
        row=row,
        view=view,
        run_dialog=_run_dialog_payload(row, list(view.jobs)) if row else None,
        can_delete_runs=view.ingester.has(FEATURE_DELETE_RUNS),
        tuning=bool(row)
        and view.ingester.has(FEATURE_CHUNK_PREVIEW)
        and view.ingester.has(FEATURE_SANDBOX),
        curation=bool(row) and curation.offered(view.ingester),
        tz=service.timezone(),
    )


@router.get("/ingest/runs", response_class=HTMLResponse)
async def runs_page(
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    job: Annotated[str, Query(max_length=64)] = "",
    status: Annotated[str, Query(max_length=40)] = "",
) -> HTMLResponse:
    view = await service.overview()
    return _page(
        request,
        user,
        "ingest_runs.html",
        job_choices=[row.id for row in view.jobs],
        can_delete_runs=view.ingester.has(FEATURE_DELETE_RUNS),
        status_choices=[(key, gettext(label)) for key, label in RUN_STATUS_CHOICES],
        selected_job=job,
        selected_status=status,
        tz=service.timezone(),
    )


@router.get("/ingest/runs/{run_id}", response_class=HTMLResponse)
async def run_page(
    run_id: str, request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    return _page(request, user, "ingest_run.html", run_id=run_id, tz=service.timezone())


@router.get("/ingest/secrets", response_class=HTMLResponse)
async def secrets_page(request: Request, user: RagAdmin, service: JobsServiceDep) -> HTMLResponse:
    return _page(request, user, "ingest_secrets.html", tz=service.timezone())


@router.get("/ingest/orphans", response_class=HTMLResponse)
async def orphans_page(request: Request, user: RagAdmin, service: JobsServiceDep) -> HTMLResponse:
    return _page(request, user, "ingest_orphans.html", tz=service.timezone())


@router.get("/ingest/catalog", response_class=HTMLResponse)
async def catalog_page(request: Request, user: RagAdmin, service: JobsServiceDep) -> HTMLResponse:
    return _page(
        request,
        user,
        "ingest_catalog.html",
        raw=service.raw(),
        defaults=service.defaults(),
        chunk_strategies=list(jobspec.CHUNK_STRATEGIES),
        engines=job_forms.translated_texts(job_forms.EXTRACTION_TEXT),
        min_max_chars=jobspec.MIN_MAX_CHARS,
        timezones=list(COMMON_TIMEZONES),
        tz=service.timezone(),
    )


# ---------------------------------------------------------------------------
# Partials
# ---------------------------------------------------------------------------


@router.get("/partials/ingest/jobs", response_class=HTMLResponse)
async def partial_jobs(
    request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    view = await service.overview()
    rows = list(view.jobs)
    groups = {row.id: _group(row) for row in rows}
    return _partial(
        request,
        user,
        "partials/ingest_job_list.html",
        view=view,
        rows=rows,
        groups=groups,
        counts={
            name: list(groups.values()).count(name)
            for name in ("attention", "active", "disabled")
        },
        dialogs={row.id: _run_dialog_payload(row, rows) for row in rows},
        can_delete_runs=view.ingester.has(FEATURE_DELETE_RUNS),
        active=any(row.active_run for row in rows),
        tz=service.timezone(),
    )


async def _job_rights(service: JobsService, job_id: str) -> dict[str, Any] | None:
    """What the job's rights provider derived at its last run; None without one or an answer."""
    state, _ = await service.ingester()
    if not (state.usable and state.has(FEATURE_RIGHTS_PROVIDER)):
        return None
    try:
        return await service.client.job_rights(job_id)
    except IngestError:
        return None


@router.get("/partials/ingest/collection-rights", response_class=HTMLResponse)
async def partial_collection_rights(
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    collection: Annotated[str, Query(min_length=1, max_length=255)],
    connection: Annotated[str, Query(max_length=128)] = "",
) -> HTMLResponse:
    """The document rights of the jobs writing into a collection (the Collections page)."""
    state, _ = await service.ingester()
    view = await service.overview()
    jobs = [
        row
        for row in view.jobs
        if row.collection == collection and (not connection or row.connection == connection)
    ]
    found = [(row, await _job_rights(service, row.id)) for row in jobs]
    return _partial(
        request,
        user,
        "partials/ingest_collection_rights.html",
        collection=collection,
        jobs=found,
        supported=(state.usable and state.has(FEATURE_RIGHTS_PROVIDER))
        if state.reachable
        else None,
        tz=service.timezone(),
    )


def _file_status() -> dict[str, dict[str, str]]:
    return {
        "status_text": {key: gettext(text) for key, text in FILE_STATUS_TEXT.items()},
        "status_help": {key: gettext(text) for key, text in FILE_STATUS_HELP.items()},
    }


@router.get("/collections/{name}/files", response_class=HTMLResponse)
async def collection_files_page(
    name: str,
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    connection: Annotated[str, Query(max_length=128)] = "default",
) -> HTMLResponse:
    """The files of a collection as the folders of their source, one tree per job."""
    view = await service.overview()
    jobs = [
        row
        for row in view.jobs
        if row.collection == name and row.connection == connection
    ]
    tree = filetree.FileTree(service)
    return _page(
        request,
        user,
        "collection_files.html",
        collection=name,
        connection=connection,
        jobs=[(row, tree.folder_problem(row)) for row in jobs],
        fed_by_jobs=any(not row.managed for row in jobs),
        ingester=view.ingester,
        curation=curation.offered(view.ingester),
        tz=service.timezone(),
    )


@router.get("/partials/ingest/tree/{job_id}", response_class=HTMLResponse)
async def partial_file_tree(
    job_id: str,
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    path: Annotated[str, Query(max_length=1024)] = "",
    q: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    """One folder of a job's tree, or the files a search finds."""
    tree = filetree.FileTree(service)
    level: filetree.Level | None = None
    problem = ""
    folders_editable = False
    state, _ = await service.ingester()
    try:
        row = await service.job_row(job_id)
        folders_editable = not tree.folder_problem(row)
        level = await (tree.search(job_id, q) if q.strip() else tree.level(job_id, path))
    except NotFound:
        problem = gettext("The ingester does not know this job.")
    except (IngestError, InvalidRequest) as exc:
        problem = str(exc)
    return _partial(
        request,
        user,
        "partials/ingest_file_tree.html",
        job_id=job_id,
        level=level,
        problem=problem,
        searching=bool(q.strip()),
        curation=curation.offered(state),
        folders_editable=folders_editable,
        max_matches=filetree.MAX_MATCHES,
        **_file_status(),
    )


@router.get("/ingest/sources", response_class=HTMLResponse)
async def sources_page(request: Request, user: RagAdmin, service: JobsServiceDep) -> HTMLResponse:
    state, _ = await service.ingester()
    boot = {
        "forms": jobspec.source_forms(),
        "credentials": service.credential_names(),
        "rights": state.has(FEATURE_RIGHTS_PROVIDER),
    }
    return _page(request, user, "ingest_sources.html", boot=boot, tz=service.timezone())


@router.get("/partials/ingest/sources", response_class=HTMLResponse)
async def partial_sources(
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
) -> HTMLResponse:
    sources = SourcesService(service.settings, client=service.client)
    view = await sources.overview()
    return _partial(
        request,
        user,
        "partials/ingest_source_list.html",
        view=view,
        rights_feature=view.ingester.has(FEATURE_RIGHTS_PROVIDER),
        tz=service.timezone(),
    )


def _service_uploads(settings: Settings, service: JobsService, job_id: str) -> dict[str, Any]:
    """Documents from other modules: the approved clients, the job's folder and the limits."""
    job = service.effective_job(job_id)
    return {
        "clients": service_uploads.clients_of(settings.papaia_config_dir, job_id),
        "problem": service_uploads.target_problem(job),
        "folder": (service_uploads.job_folder(job) if job is not None else None) or "",
        "max_mb": settings.rag_service_upload_max_mb,
        "types": ", ".join(
            sorted(service_uploads.allowed_types(settings.rag_service_upload_types))
        ),
        "audience": settings.manager_api_audience,
    }


async def _part(read: Awaitable[dict[str, Any]], offset: int) -> dict[str, Any]:
    """One list of the Quality tab: its rows with their flags, or why there are none. A list
    that cannot be read does not take the other two with it."""
    try:
        result = await read
    except NotFound:
        problem = gettext("The ingester does not know this job.")
        return {"items": [], "total": 0, "offset": 0, "problem": problem}
    except (IngestError, InvalidRequest) as exc:
        return {"items": [], "total": 0, "offset": 0, "problem": str(exc)}
    items = [
        {**item, "flag_views": curation.flags(item.get("quality") or item.get("flags"))}
        for item in result["items"]
    ]
    return {"items": items, "total": result["total"], "offset": offset, "problem": ""}


async def _blocked_page(service: curation.Curation, job_id: str, offset: int) -> dict[str, Any]:
    """The ingester answers the block list as a whole; the page shows it in pages."""
    rows = await service.blocked(job_id)
    return {"total": len(rows), "items": rows[offset : offset + FILES_PAGE]}


async def _quality_parts(
    service: JobsService, job_id: str, section: str, offset: int
) -> dict[str, dict[str, Any]]:
    """The lists of the Quality tab: all three from their start, or one of them at `offset`."""
    reader = curation.Curation(service)
    reads: dict[str, Callable[[int], Awaitable[dict[str, Any]]]] = {
        "waiting": lambda at: reader.waiting(job_id, limit=FILES_PAGE, offset=at),
        "flagged": lambda at: reader.flagged(job_id, limit=FILES_PAGE, offset=at),
        "blocked": lambda at: _blocked_page(reader, job_id, at),
    }
    if section in reads:
        return {section: await _part(reads[section](offset), offset)}
    return {name: await _part(read(0), 0) for name, read in reads.items()}


@router.get("/partials/ingest/jobs/{job_id}/{tab}", response_class=HTMLResponse)
async def partial_job_tab(
    job_id: str,
    tab: str,
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    settings: Annotated[Settings, Depends(get_settings)],
    status: Annotated[str, Query(max_length=40)] = "",
    q: Annotated[str, Query(max_length=200)] = "",
    run: Annotated[str, Query(max_length=64)] = "",
    offset: Annotated[int, Query(ge=0)] = 0,
    rows: Annotated[bool, Query()] = False,
    section: Annotated[str, Query(max_length=20)] = "",
) -> HTMLResponse:
    """One tab of a job: overview, runs, files (what happened to each), quality (documents to
    decide about and the block list), configuration and the tuning wizard (whose content the
    browser loads from the tuning API)."""
    tz = service.timezone()
    try:
        row = await service.job_row(job_id)
    except NotFound:
        return _partial(request, user, "partials/ingest_job_gone.html", job_id=job_id)
    if tab == "overview":
        try:
            raw, defaults, _ = service.authored_job(job_id)
        except NotFound:
            raw, defaults = {}, {}  # known to the ingester only
        merged = jobspec.effective(raw, defaults)
        target = _section(merged, "target")
        filters = _section(merged, "filters")
        embedding = _section(merged, "embedding")
        extraction = _section(merged, "extraction")
        rules = target.get("acl_rules")
        rights = await _job_rights(service, job_id)
        return _partial(
            request,
            user,
            "partials/ingest_job_overview.html",
            row=row,
            rights=rights,
            model=embedding.get("model") or "",
            acl_tags=list(target.get("acl_tags") or []),
            acl_users=list(target.get("acl_users") or []),
            acl_groups=list(target.get("acl_groups") or []),
            acl_rule_count=len(rules) if isinstance(rules, list) else 0,
            engine=str(extraction.get("engine") or "tika"),
            include=list(filters.get("include") or []),
            exclude=list(filters.get("exclude") or []),
            mode_text=next(
                (c["text"] for c in job_forms.translated_modes() if c["value"] == row.mode), ""
            ),
            active=row.active_run is not None,
            tz=tz,
            uploads=_service_uploads(settings, service, job_id),
        )
    if tab == "runs":
        runs = await service.runs(job_id=job_id, limit=20)
        return _partial(
            request,
            user,
            "partials/ingest_run_rows.html",
            runs=runs,
            show_job=False,
            active=any(view.active for view in runs),
            poll_url=f"/partials/ingest/jobs/{job_id}/runs",
            tz=tz,
        )
    if tab == "files":
        state, _ = await service.ingester()
        if not state.has(FEATURE_DOCUMENTS):
            return _partial(
                request, user, "partials/ingest_job_files.html", supported=False, row=row, tz=tz
            )
        result = await service.documents(
            job_id,
            status=status or None,
            q=q or None,
            run_id=run or None,
            limit=FILES_PAGE,
            offset=offset,
        )
        for item in (result or {}).get("items", []):
            item["flag_views"] = curation.flags(item.get("quality"))
        return _partial(
            request,
            user,
            "partials/ingest_job_files.html",
            supported=True,
            row=row,
            result=result or {"total": 0, "counts": {}, "items": []},
            status_text={key: gettext(text) for key, text in FILE_STATUS_TEXT.items()},
            status_help={key: gettext(text) for key, text in FILE_STATUS_HELP.items()},
            rows_only=rows,
            curation=curation.offered(state),
            selected_status=status,
            query=q,
            selected_run=run,
            offset=offset,
            page=FILES_PAGE,
            tz=tz,
        )
    if tab == "quality":
        view = await service.overview()
        supported = curation.offered(view.ingester)
        parts = await _quality_parts(service, job_id, section, offset) if supported else {}
        return _partial(
            request,
            user,
            "partials/ingest_job_quality.html",
            supported=supported,
            row=row,
            section=section if section in parts else "",
            run_dialog=_run_dialog_payload(row, list(view.jobs)),
            review_mode=(service.effective_job(job_id) or {}).get("review") or "off",
            status_text={key: gettext(text) for key, text in FILE_STATUS_TEXT.items()},
            page=FILES_PAGE,
            tz=tz,
            **parts,
        )
    if tab == "config":
        try:
            raw, defaults, _ = service.authored_job(job_id)
        except NotFound:
            return _partial(request, user, "partials/ingest_job_gone.html", job_id=job_id)
        inherited = jobspec.known_defaults(defaults)
        return _partial(
            request,
            user,
            "partials/ingest_job_config.html",
            row=row,
            yaml_text=_dump(raw),
            defaults=inherited,
            defaults_text=_dump(inherited),
            tz=tz,
        )
    if tab == "tuning":
        return _partial(request, user, "partials/ingest_job_tuning.html", row=row, tz=tz)
    return _partial(request, user, "partials/ingest_job_gone.html", job_id=job_id)


@router.get("/partials/ingest/preview/{job_id}", response_class=HTMLResponse)
async def partial_preview(
    job_id: str, request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    """What a run would pick up now, for the Files tab."""
    problem = ""
    files: list[dict[str, Any]] = []
    try:
        files = await service.preview_files(job_id, 100)
    except IngestError as exc:
        problem = str(exc)
    return _partial(
        request, user, "partials/ingest_preview.html", files=files, problem=problem, job_id=job_id
    )


@router.get("/partials/ingest/runs", response_class=HTMLResponse)
async def partial_runs(
    request: Request,
    user: RagAdmin,
    service: JobsServiceDep,
    job: Annotated[str, Query(max_length=64)] = "",
    status: Annotated[str, Query(max_length=40)] = "",
) -> HTMLResponse:
    problem = ""
    runs: list[Any] = []
    try:
        runs = await service.runs(job_id=job or None, status=status or None, limit=60)
    except IngestError as exc:
        problem = str(exc)
    query = "&".join(
        part
        for part in (f"job={job}" if job else "", f"status={status}" if status else "")
        if part
    )
    return _partial(
        request,
        user,
        "partials/ingest_run_rows.html",
        runs=runs,
        show_job=True,
        problem=problem,
        active=any(view.active for view in runs),
        poll_url="/partials/ingest/runs" + (f"?{query}" if query else ""),
        tz=service.timezone(),
    )


@router.get("/partials/ingest/runs/{run_id}", response_class=HTMLResponse)
async def partial_run(
    run_id: str, request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    state, _ = await service.ingester()
    problem = ""
    view = None
    try:
        view = await service.run(run_id)
    except NotFound:
        problem = gettext(
            "The ingester does not know this run any more. It keeps the latest 200 per job."
        )
    except IngestError as exc:
        problem = str(exc)
    return _partial(
        request,
        user,
        "partials/ingest_run_detail.html",
        view=view,
        problem=problem,
        progress_supported=state.has(FEATURE_PROGRESS) if state.usable else None,
        tz=service.timezone(),
    )


@router.get("/partials/ingest/secrets", response_class=HTMLResponse)
async def partial_secrets(
    request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    view = await service.credentials()
    registry = connect_registry.available(service.settings) and view.ingester.has(
        FEATURE_CONNECT_REGISTRY
    )
    connected = registry and connect_registry.connected(service.settings)
    return _partial(
        request,
        user,
        "partials/ingest_secret_list.html",
        view=view,
        secrets_feature=FEATURE_SECRETS,
        registry=connected,
        registry_not_connected=registry and not connected,
        tz=service.timezone(),
    )


@router.get("/partials/ingest/orphans", response_class=HTMLResponse)
async def partial_orphans(
    request: Request, user: RagAdmin, service: JobsServiceDep
) -> HTMLResponse:
    problem = ""
    orphans: list[dict[str, Any]] = []
    try:
        orphans = await service.orphans()
    except IngestError as exc:
        problem = str(exc)
    return _partial(
        request,
        user,
        "partials/ingest_orphan_list.html",
        orphans=orphans,
        problem=problem,
        validate_feature=FEATURE_VALIDATE,
    )
