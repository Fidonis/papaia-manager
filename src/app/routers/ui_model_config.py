"""The page "Models": what the gateway serves, the default models, a waiting change, and the
form of one of the operator's models. For the role `agentgateway-editor` only.

Everything shown comes from the core's `model-config-show` (`app.core.model_config`); changes go
to `/api/v1/model-config`. A stored key is never read here, only whether there is one.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.auth.deps import ModelEditor
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import charts, data_classes, gateway, model_config
from app.core.config import service
from app.i18n import N_
from app.i18n import gettext as _
from app.routers.ui import _ctx, _no_store
from app.routers.ui_config import _job_ctx
from app.templating import templates as _templates

router = APIRouter()

PAGE = "/models/manage"
JOB_STRIP = "/partials/model-config/job"

_TYPES = {
    "chat": N_("Chat"),
    "embedding": N_("Embedding"),
    "rerank": N_("Reranking"),
    "transcription": N_("Transcription"),
    "speech": N_("Speech"),
}
_ORIGINS = {
    "operator": N_("Own"),
    "overlay": N_("Overlay"),
    "addon": N_("Add-on"),
    "papaia": "papAIa",
}
_ACTIONS = {"add": N_("Add"), "change": N_("Change"), "remove": N_("Remove")}
# (role, label, the type of model it takes, what "not set" means)
_DEFAULTS = (
    ("chat", N_("Chat"), "chat", N_("Not set")),
    ("structured", N_("Structured answers"), "chat", N_("As the chat model")),
    ("embedding", N_("Embeddings"), "embedding", N_("Not set")),
    ("rerank", N_("Reranking"), "rerank", N_("Not set")),
)


def _word(table: dict[str, str], value: object) -> str:
    text = str(value or "")
    msgid = table.get(text)
    return _(msgid) if msgid and msgid != "papAIa" else (msgid or text)


def _price(value: object, currency: str) -> str:
    if not isinstance(value, str):
        return "–"
    try:
        return charts.format_price(float(value), currency)
    except ValueError:
        return value


def _prices(price: object, currency: str) -> dict[str, str] | None:
    """The two prices of an entry as shown; None for no price. 0 is a price."""
    if not isinstance(price, dict) or not price:
        return None
    return {side: _price(price.get(side), currency) for side in ("input", "output")}


def _row(model: dict[str, Any], currency: str, waiting: set[str]) -> dict[str, Any]:
    name = str(model.get("name"))
    data_class = str(model.get("class") or model.get("effective_class") or "")
    key = model.get("key")
    if name in waiting:
        state, badge = _("Change waiting"), "badge-warning"
    elif isinstance(key, dict) and not key.get("set"):
        state, badge = _("Key missing"), "badge-error"
    else:
        state, badge = _("In use"), "badge-ghost"
    return {
        "name": name,
        "model": model.get("model") or name,
        "url": model.get("url"),
        "type": _word(_TYPES, model.get("type") or "chat"),
        "data_class": data_classes.title(data_class) if data_class else "",
        "features": ", ".join(str(f) for f in model.get("features") or []),
        "price": _prices(model.get("price"), currency),
        "state": state,
        "state_badge": badge,
        "origin": _word(_ORIGINS, model.get("origin")),
        "editable": model.get("editable") is True,
        "edit_href": f"{PAGE}/edit?{urlencode({'name': name})}",
    }


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _defaults(shown: dict[str, Any]) -> list[dict[str, Any]]:
    chosen = _mapping(shown.get("defaults"))
    found = []
    for role, label, type_, unset in _DEFAULTS:
        value = str(chosen.get(role) or "")
        options = [
            str(m["name"]) for m in shown["models"] if (m.get("type") or "chat") == type_
        ]
        if value and value not in options:
            options.append(value)
        found.append(
            {"role": role, "label": _(label), "value": value, "options": options,
             "unset": _(unset)}
        )
    return found


def _proposed(item: dict[str, Any], currency: str) -> dict[str, Any]:
    """An entry of a waiting change as the second person reads it. It is the whole entry: what
    it does not name is gone with the change, and is shown as not there. The key is the
    exception: it stays unless `key_removed` says that it goes. Only these fields are taken
    over; a key is never one of them."""
    data_class = str(item.get("class") or "")
    context = item.get("context")
    return {
        "url": str(item.get("url") or ""),
        "model": str(item.get("model") or item.get("name")),
        "type": _word(_TYPES, item.get("type") or "chat"),
        "data_class": data_classes.title(data_class) if data_class else "",
        "context": "" if context is None else str(context),
        "features": ", ".join(str(f) for f in item.get("features") or []),
        "price": _prices(item.get("price"), currency),
        "key_removed": item.get("key_removed") is True,
    }


def _pending(shown: dict[str, Any], user: OIDCClaims) -> dict[str, Any] | None:
    raw = shown.get("pending")
    if not isinstance(raw, dict):
        return None
    try:
        person = model_config.person(user.preferred_username, user.sub)
    except model_config.ModelConfigError:
        person = ""
    defaults = _mapping(raw.get("defaults"))
    labels = {role: _(label) for role, label, _type, _unset in _DEFAULTS}
    currency = str(shown.get("currency") or "USD")
    # A core that does not list the proposed entries leaves names and actions only.
    listed = raw.get("set")
    proposed = {
        str(item.get("name")): _proposed(item, currency)
        for item in (listed if isinstance(listed, list) else [])
        if isinstance(item, dict)
    }
    return {
        "id": raw.get("id"),
        "requested_by": raw.get("requested_by"),
        "requested_at": str(raw.get("requested_at") or "")[:16].replace("T", " "),
        "currency": currency,
        "changes": [
            {
                "name": c.get("name"),
                "action": _word(_ACTIONS, c.get("action")),
                "entry": proposed.get(str(c.get("name"))),
            }
            for c in raw.get("changes") or []
            if isinstance(c, dict)
        ],
        "defaults": [
            (labels.get(str(role), str(role)), str(model) or _("Not set"))
            for role, model in defaults.items()
        ],
        "trust": [str(t) for t in raw.get("trust") or []],
        "new_key": raw.get("new_key") is True,
        "own": raw.get("requested_by") == person,
    }


Show = Callable[[model_config.Paths], Awaitable[dict[str, Any]]]


def get_model_show() -> Show:
    """Where the pages read the models from; the stand-in world of the page checks answers
    with its own."""
    return model_config.show


async def _shown(
    settings: Settings, show: Show
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """What the core shows, else why there is nothing to show."""
    paths = model_config.Paths(settings.papaia_workspace_dir, settings.papaia_config_dir)
    try:
        return await show(paths), {"unsupported": False, "problem": ""}
    except model_config.UnsupportedError:
        return None, {"unsupported": True, "problem": ""}
    except model_config.ModelConfigError as exc:
        return None, {"unsupported": False, "problem": str(exc)}


def _strip() -> dict[str, Any]:
    """The job strip for an editor who need not be an administrator: the log and the outcome of
    the model jobs only, and no link to the list of all jobs."""
    from app.main import _job_queue  # noqa: PLC0415

    found = _job_ctx(_job_queue)
    job = found["job"]
    if job is not None and job.action != service.MODELS_ACTION:
        found.update(
            job=job if found["job_active"] else None, job_is_config=False, job_log_tail=""
        )
    return {**found, "strip_url": JOB_STRIP, "strip_event": "papaia-model-job", "log_link": False}


@router.get(PAGE, response_class=HTMLResponse)
async def model_config_page(
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
    show: Annotated[Show, Depends(get_model_show)],
) -> HTMLResponse:
    shown, context = await _shown(settings, show)
    if shown is not None:
        currency = str(shown.get("currency") or "USD")
        waiting = {
            str(c.get("name"))
            for c in _mapping(shown.get("pending")).get("changes") or []
            if isinstance(c, dict)
        }
        context.update(
            rows=[_row(m, currency, waiting) for m in shown["models"] if isinstance(m, dict)],
            pending=_pending(shown, user),
            defaults=_defaults(shown),
            revision=shown["revision"],
            currency=currency,
            gateway_title=gateway.title(str(shown.get("gateway") or "")),
            **_strip(),
        )
    return _no_store(
        _templates.TemplateResponse(
            request, "model_config.html", _ctx(request, user, shown=shown, **context)
        )
    )


@router.get(f"{PAGE}/edit", response_class=HTMLResponse)
async def model_config_form(
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
    show: Annotated[Show, Depends(get_model_show)],
    name: str = "",
) -> HTMLResponse:
    shown, context = await _shown(settings, show)
    if shown is not None:
        entry: dict[str, Any] = {}
        if name:
            found = next(
                (m for m in shown["models"] if m.get("name") == name and m.get("editable")), None
            )
            if found is None:
                raise HTTPException(status_code=404, detail=_("There is no such model to edit."))
            entry = found
        chosen = [str(f) for f in entry.get("features") or []]
        offered = [str(f) for f in shown.get("features") or []]
        context.update(
            entry=entry,
            new=not name,
            types=[(t, _word(_TYPES, t)) for t in shown.get("types") or model_config.TYPES],
            classes=[
                (c, data_classes.title(c), data_classes.definition(c))
                for c in shown.get("classes") or data_classes.scale()
            ],
            features=[
                (f, f in chosen) for f in offered + [f for f in chosen if f not in offered]
            ],
            currency=str(shown.get("currency") or "USD"),
            revision=shown["revision"],
            four_eyes=shown.get("four_eyes") is True,
        )
    elif name:
        context.update(entry={"name": name})
    return _no_store(
        _templates.TemplateResponse(
            request, "model_config_edit.html", _ctx(request, user, shown=shown, **context)
        )
    )


@router.get(JOB_STRIP, response_class=HTMLResponse)
async def model_config_job(request: Request, user: ModelEditor) -> HTMLResponse:
    return _no_store(
        _templates.TemplateResponse(
            request, "partials/config_job_status.html", _ctx(request, user, **_strip())
        )
    )
