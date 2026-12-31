"""REST API: the operator's models of the model gateway (page "Models").

Every route needs the role `agentgateway-editor` and the session's CSRF token. The core owns
the files and the rules (`model-config-*`, `app.core.model_config`): `check` writes nothing and
answers what would change, or which field is wrong; `apply` and `approve` run as a job that
starts the gateway with the change and takes it back when the gateway does not come up.

A provider key is in the body of `check`, `apply` and `test` only. It goes to the core in the
environment of the child process, and `test` sends it to the address the core has accepted. It
is in no answer, no log, no job and no audit entry; a refused body is described without its
values.
"""
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.auth.csrf import verify_csrf
from app.auth.deps import ModelEditor
from app.auth.oidc import OIDCClaims
from app.config import Settings, get_settings
from app.core import model_config, model_probe
from app.core.audit import write_audit_entry
from app.core.config import modules, service
from app.core.envfile import load_env_file
from app.core.jobs import JobQueue
from app.i18n import gettext as _
from app.routers.stack_guard import require_idle_stack

router = APIRouter(prefix="/api/v1/model-config")

Role = Literal["chat", "structured", "embedding", "rerank"]
# The longest provider key the core takes.
_KEY_MAX = 4096


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class EntryBody(_Strict):
    """The form of one model. Texts are checked by the core, which names the field."""

    name: str = Field(max_length=128)
    url: str = Field(max_length=2048)
    model: str = Field(default="", max_length=256)
    type: str = Field(default="", max_length=32)
    data_class: str = Field(default="", max_length=64)
    context: str = Field(default="", max_length=16)
    features: list[str] = Field(default_factory=list, max_length=32)
    price_input: str = Field(default="", max_length=32)
    price_output: str = Field(default="", max_length=32)
    remove_key: bool = False


class ChangeBody(_Strict):
    revision: str = Field(max_length=128)
    entry: EntryBody | None = None
    # `entry` is a model that does not exist yet; an existing name is refused then.
    new: bool = False
    remove: list[str] = Field(default_factory=list, max_length=8)
    defaults: dict[Role, str] | None = None
    # Servers outside the installation the person has confirmed.
    trust: list[str] = Field(default_factory=list, max_length=8)
    # The new provider key of `entry`; empty keeps the stored one.
    key: SecretStr = SecretStr("")


def get_probe_transport() -> httpx.AsyncBaseTransport | None:
    """None: the connection test goes over the network. A test replaces it."""
    return None


ProbeTransport = Annotated[httpx.AsyncBaseTransport | None, Depends(get_probe_transport)]


def _queue() -> JobQueue:
    from app.main import _job_queue  # noqa: PLC0415

    if _job_queue is None:
        raise HTTPException(status_code=503, detail=_("job queue not initialized"))
    return _job_queue


def _paths(settings: Settings) -> model_config.Paths:
    return model_config.Paths(settings.papaia_workspace_dir, settings.papaia_config_dir)


def _user_id(user: OIDCClaims) -> str:
    return user.preferred_username or user.sub


def _refusal(errors: list[dict[str, Any]], code: int = 422) -> HTTPException:
    first = errors[0] if errors else {}
    return HTTPException(
        status_code=code,
        detail={"message": first.get("text") or _("The change was refused."), "errors": errors},
    )


def _failure(exc: model_config.ModelConfigError) -> HTTPException:
    if isinstance(exc, model_config.RefusedError):
        return _refusal(exc.errors)
    return HTTPException(status_code=exc.status, detail=str(exc))


def _issue(code: str, field: str | None = None, entry: str | None = None) -> list[dict[str, Any]]:
    """A refusal of the manager's own, worded like the core's."""
    return model_config.worded([{"code": code, "entry": entry, "field": field, "message": ""}])


async def _body(request: Request) -> ChangeBody:
    """The body, with a refusal that names the field and never repeats a value."""
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=_("The body is not valid JSON.")) from exc
    try:
        return ChangeBody.model_validate(payload)
    except ValidationError as exc:
        errors = []
        for error in exc.errors():
            place = [str(part) for part in error["loc"] if part != "entry"]
            errors += [
                {"code": "invalid_field", "entry": None, "field": ".".join(place) or None,
                 "message": error["msg"], "text": f"{'.'.join(place)}: {error['msg']}"}
            ]
        raise _refusal(errors) from exc


def _entry(body: EntryBody) -> dict[str, Any]:
    return model_config.entry(
        name=body.name, url=body.url, model=body.model, type_=body.type,
        data_class=body.data_class, context=body.context, features=body.features,
        price_input=body.price_input, price_output=body.price_output,
        remove_key=body.remove_key,
    )


async def _prepare(
    settings: Settings, body: ChangeBody
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """(what the core shows now, the change document, the new key or "")."""
    shown = await model_config.show(_paths(settings))
    key = body.key.get_secret_value().strip()
    # What cannot travel in the environment of the core's process is refused as the core would.
    if len(key) > _KEY_MAX or not key.isprintable():
        raise model_config.RefusedError(_issue("invalid_key", "key"))
    items: list[dict[str, Any]] = []
    name = ""
    if body.entry is not None:
        item = _entry(body.entry)
        name = item["name"]
        # The core refuses a query or a fragment, but an empty one passes it and would swallow
        # the route that is appended to the address.
        if "?" in item["url"] or "#" in item["url"]:
            raise model_config.RefusedError(_issue("invalid_field", "url", name))
        # `set` replaces an entry of the same name: a new model must not take over one.
        if body.new and any(
            m.get("name") == name and m.get("editable") for m in shown["models"]
        ):
            raise model_config.RefusedError(_issue("duplicate_name", "name", name))
        items.append(item)
    elif key:
        raise model_config.RefusedError(_issue("key_not_allowed", "key"))
    change = model_config.change(
        body.revision, set_=items, remove=body.remove,
        defaults=None if body.defaults is None else {str(k): v for k, v in body.defaults.items()},
        trust=body.trust, provider_key_for=name if key else "",
    )
    return shown, change, key


@router.post("/check")
async def check(
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """What a change would do, without writing anything."""
    verify_csrf(request)
    body = await _body(request)
    try:
        shown, change, key = await _prepare(settings, body)
        result = await model_config.check(_paths(settings), change, key or None)
    except model_config.ModelConfigError as exc:
        raise _failure(exc) from exc
    chat_on = service.CHAT_PROFILE in modules.active(settings.papaia_config_dir)
    restarts_chat = model_config.chat_models(shown["models"]) != model_config.chat_models(
        model_config.after(shown["models"], change)
    )
    return {
        **result,
        "restart_chat": chat_on and restarts_chat,
        "four_eyes": shown.get("four_eyes") is True,
        "new_key": bool(key),
    }


@router.post("/apply")
async def apply(
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Queue the job that applies a change. It is checked first, so that a wrong field is
    answered here."""
    verify_csrf(request)
    body = await _body(request)
    await require_idle_stack()
    paths = _paths(settings)
    try:
        _shown, change, key = await _prepare(settings, body)
        checked = await model_config.check(paths, change, key or None)
        if checked["status"] == "unchanged":
            return {"status": "unchanged"}
        person = model_config.person(user.preferred_username, user.sub)
    except model_config.ModelConfigError as exc:
        raise _failure(exc) from exc
    job = await _queue().enqueue(
        action=service.MODELS_ACTION,
        target="models:gateway",
        user=_user_id(user),
        params={"models": [item["name"] for item in checked["changes"]]},
        callback=service.models_callback(
            change=partial(model_config.apply, paths, change, person, key or None),
            audit_action=service.MODELS_APPLY,
            person=person,
            user=_user_id(user),
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        ),
    )
    return {"status": "queued", "job_id": job.id}


def _stored_key(settings: Settings, shown: dict[str, Any], body: EntryBody) -> str:
    """The key the model already has, to test it with: only for its unchanged address."""
    current = next(
        (m for m in shown["models"] if m.get("name") == body.name.strip() and m.get("editable")),
        None,
    )
    stored = (current or {}).get("key") or {}
    if current is None or body.remove_key or not stored.get("set"):
        return ""
    if current.get("url") != body.url.strip():
        raise model_config.RefusedError(_issue("key_required", "key", body.name.strip()))
    env = load_env_file(Path(settings.papaia_config_dir) / "ai" / "litellm" / ".env")
    key = env.get(str(stored.get("variable")), "")
    if not key:
        raise model_config.RefusedError(_issue("key_missing", "key", body.name.strip()))
    return key


@router.post("/test")
async def test_connection(
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
    transport: ProbeTransport,
) -> dict[str, Any]:
    """One short request with invented text to the address of the form, after the core has
    accepted the same change. Nothing is saved."""
    verify_csrf(request)
    body = await _body(request)
    if body.entry is None:
        raise _refusal(_issue("invalid_field", "entry"))
    try:
        shown, change, key = await _prepare(settings, body)
        await model_config.check(_paths(settings), change, key or None)
        key = key or _stored_key(settings, shown, body.entry)
    except model_config.ModelConfigError as exc:
        raise _failure(exc) from exc
    item = change["set"][0]
    outcome = await model_probe.probe(
        url=item["url"],
        type_=item.get("type", "chat"),
        model=item.get("model") or item["name"],
        key=key,
        cafile=settings.ssl_cert_file,
        transport=transport,
    )
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="config.models.test",
        target="models",
        params={"model": item["name"], "status": outcome.status},
        result="ok" if outcome.ok else "failed",
    )
    return {"ok": outcome.ok, "message": outcome.message}


async def _pending(settings: Settings, change_id: str) -> dict[str, Any]:
    """The waiting change `change_id`; a 409 when it is no longer waiting."""
    shown = await model_config.show(_paths(settings))
    pending = shown.get("pending")
    if not isinstance(pending, dict) or pending.get("id") != change_id:
        raise _refusal(_issue("no_pending_change"), status.HTTP_409_CONFLICT)
    return pending


@router.post("/changes/{change_id}/approve")
async def approve(
    change_id: str,
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """The second person of the four-eyes rule approves; a job applies the change."""
    verify_csrf(request)
    await require_idle_stack()
    paths = _paths(settings)
    try:
        person = model_config.person(user.preferred_username, user.sub)
        pending = await _pending(settings, change_id)
    except model_config.ModelConfigError as exc:
        raise _failure(exc) from exc
    if pending.get("requested_by") == person:
        raise _refusal(_issue("same_person"))
    job = await _queue().enqueue(
        action=service.MODELS_ACTION,
        target="models:gateway",
        user=_user_id(user),
        params={"change": change_id},
        callback=service.models_callback(
            change=partial(model_config.approve, paths, change_id, person),
            audit_action=service.MODELS_APPROVE,
            person=person,
            user=_user_id(user),
            workspace_dir=settings.papaia_workspace_dir,
            config_dir=settings.papaia_config_dir,
        ),
    )
    return {"status": "queued", "job_id": job.id}


@router.post("/changes/{change_id}/reject")
async def reject(
    change_id: str,
    request: Request,
    user: ModelEditor,
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict[str, Any]:
    """Drop the waiting change; nothing of it was applied."""
    verify_csrf(request)
    try:
        person = model_config.person(user.preferred_username, user.sub)
        pending = await _pending(settings, change_id)
        result = await model_config.reject(_paths(settings), change_id, person)
    except model_config.ModelConfigError as exc:
        raise _failure(exc) from exc
    write_audit_entry(
        settings.papaia_config_dir,
        user=_user_id(user),
        action="config.models.reject",
        target="models",
        params={"models": pending.get("changes") or []},
    )
    return result
