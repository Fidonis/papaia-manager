"""The operator's models of the model gateway, through the core's `model-config-*` commands.

The core owns `overlay/ai/model-gateway/models.yaml`, the provider keys and the rules of its
render. The manager builds the change document (`papaia.model-change/1`), hands it over, and shows
what the core answers: `show` and `check` write nothing, `apply`, `approve`, `reject` and `revert`
write. The manager never edits those files itself.

A provider key travels in the environment of the child process only, never in the request file or
the arguments (`app.core.ctl.run_model_config`); the request file holds no secret.

A core that does not have the commands is recognised from its source, and from the `invalid choice`
it answers, so the page offers no editing there.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core import ctl
from app.i18n import N_
from app.i18n import gettext as _

logger = logging.getLogger(__name__)

CHANGE_FORMAT = "papaia.model-change/1"
SHOW_COMMAND = "model-config-show"
# What `check` and `show` render; far under the time a person waits for an answer. The commands
# that write get the time of a setup run: killed between two files, a change would be left half
# made and without the id to take it back.
TIMEOUT_SECONDS = 60.0
# The core refuses a request file above this.
MAX_REQUEST_BYTES = 64 * 1024

TYPES = ("chat", "embedding", "rerank", "transcription", "speech")
DEFAULT_ROLES = ("chat", "structured", "embedding", "rerank")

# What a code of the core means, in the reader's language; the core's own English sentence is
# shown as detail. A code this list does not know keeps the core's sentence only.
_ERRORS = {
    "invalid_field": N_("This value is not accepted."),
    "bad_request": N_("The core did not accept the request."),
    "duplicate_name": N_("This name is used twice."),
    "name_taken": N_(
        "Another layer (an overlay, an add-on or papAIa) has a model of this name."
    ),
    "not_found": N_("There is no entry of your own with this name."),
    "not_editable": N_("This model is not one of your own and can't be changed here."),
    "untrusted_endpoint": N_("This server is outside the installation and not yet confirmed."),
    "too_many_endpoints": N_("No further server can be confirmed."),
    "key_not_allowed": N_("This key can't be sent to this address."),
    "key_required": N_(
        "The stored key serves another address. Enter the key again to send it to this one."
    ),
    "key_missing": N_("Enter the key of the provider."),
    "invalid_key": N_("The key must be one word of printable characters, without quotes or $."),
    "not_served": N_("The active model gateway would leave this model out."),
    "used_by_module": N_("A module names this model. Change the module first."),
    "revision_conflict": N_("The models were changed meanwhile. Reload the page and try again."),
    "change_pending": N_("Another change waits for a second person."),
    "same_person": N_("The person who asked for a change can't approve it."),
    "no_pending_change": N_("No change is waiting."),
    "not_revertible": N_("This change can't be taken back any more."),
    "audit_failed": N_("The change could not be recorded, so nothing was changed."),
    "class_not_allowed": N_("The route to this address does not take data of this class."),
    "inside_installation": N_(
        "This address points into the installation, where no model server can be."
    ),
    "render_refused": N_("The configuration can't be rendered with this change."),
}
_WARNINGS = {
    "price_one_sided": N_("Only one price is set: the other direction is counted as free."),
    "default_missing": N_("A default names no model of the gateway."),
    "comments_lost": N_("Comments in the model file are dropped."),
}
_UNSUPPORTED = re.compile(r"invalid choice", re.IGNORECASE)


@dataclass(frozen=True)
class Paths:
    workspace_dir: str
    config_dir: str


class ModelConfigError(Exception):
    """The core could not be asked, or answered with something unusable. `status` is the HTTP
    status the API gives it."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


class UnsupportedError(ModelConfigError):
    """The core of this installation cannot manage models."""

    def __init__(self) -> None:
        super().__init__(
            _("This version of the core can't manage models in the browser."), status=409
        )


class RefusedError(ModelConfigError):
    """The core refused and wrote nothing; `errors` are its own, ready to show."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__(errors[0]["message"] if errors else _("The change was refused."), 422)
        self.errors = errors


def supported(workspace_dir: str) -> bool:
    """Whether the core in the workspace has the commands. Read on every call: a core can be
    upgraded in place."""
    source = Path(workspace_dir) / "papaia" / "tools" / "lib" / "cli.py"
    try:
        return SHOW_COMMAND in source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _issue(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    message = str(raw.get("message") or "")
    code = str(raw.get("code") or "")
    found: dict[str, Any] = {
        "code": code,
        "entry": raw.get("entry") if isinstance(raw.get("entry"), str) else None,
        "field": raw.get("field") if isinstance(raw.get("field"), str) else None,
        "message": message,
    }
    if isinstance(raw.get("origin"), str):
        found["origin"] = raw["origin"]
    return found


def _issues(raw: object) -> list[dict[str, Any]]:
    return [i for i in map(_issue, raw if isinstance(raw, list) else []) if i is not None]


def worded(issues: Sequence[Mapping[str, Any]], *, warnings: bool = False) -> list[dict[str, Any]]:
    """The errors or warnings with `text`, a sentence in the reader's language: the code's, or
    the core's own message for a code this manager does not know."""
    table = _WARNINGS if warnings else _ERRORS
    found = []
    for issue in issues:
        msgid = table.get(str(issue.get("code") or ""))
        text = _(msgid) if msgid else str(issue.get("message") or "")
        found.append({**issue, "text": text})
    return found


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


async def _run(
    action: str,
    paths: Paths,
    *,
    request: Mapping[str, Any] | None = None,
    change_id: str | None = None,
    person: str | None = None,
    key: str | None = None,
) -> dict[str, Any]:
    """One `model-config-*` command. The JSON answer; `RefusedError` for exit 3."""
    request_file: Path | None = None
    try:
        if request is not None:
            request_file = _write_request(paths.config_dir, request)
        try:
            code, out, err = await ctl.run_model_config(
                action,
                workspace_dir=paths.workspace_dir,
                config_dir=paths.config_dir,
                request_file=None if request_file is None else str(request_file),
                change_id=change_id,
                person=person,
                provider_key=key,
                limit=TIMEOUT_SECONDS if action in ("show", "check")
                else ctl.SETUP_TIMEOUT_SECONDS,
            )
        except ctl.CtlError as exc:
            raise ModelConfigError(_("The core didn't answer in time.")) from exc
    finally:
        if request_file is not None:
            with contextlib.suppress(OSError):
                request_file.unlink(missing_ok=True)
    if code == 2 and _UNSUPPORTED.search(err):
        raise UnsupportedError()
    answer: Any = None
    with contextlib.suppress(ValueError):
        answer = json.loads(out)
    if code == 3 and isinstance(answer, dict):
        raise RefusedError(worded(_issues(answer.get("errors"))))
    if code != 0 or not isinstance(answer, dict):
        sentence = _first_line(err).removeprefix("ERROR:").strip()
        if key:
            # Before the cut: half a key would no longer be recognised.
            sentence = sentence.replace(key, "***")
        sentence = sentence[:300]
        logger.warning("model-config-%s exited with %s: %s", action, code, sentence)
        raise ModelConfigError(sentence or _("The core's answer was not understood."))
    return answer


def _write_request(config_dir: str, request: Mapping[str, Any]) -> Path:
    """The request as a file of mode 0600 under `manager/tmp/`, removed by the caller."""
    body = json.dumps(request, ensure_ascii=False).encode("utf-8")
    if len(body) > MAX_REQUEST_BYTES:
        raise ModelConfigError(_("The change is too large for one request."), status=422)
    scratch = Path(config_dir) / "manager" / "tmp"
    target = scratch / f"model-change-{uuid.uuid4().hex}.json"
    try:
        scratch.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
    except OSError as exc:
        raise ModelConfigError(
            _("The change can't be handed to the core (%(value)s).")
            % {"value": exc.strerror or type(exc).__name__}
        ) from exc
    return target


async def show(paths: Paths) -> dict[str, Any]:
    """What the gateway serves, the default models, a waiting change and what the form may
    offer (`papaia.model-config/1`)."""
    if not supported(paths.workspace_dir):
        raise UnsupportedError()
    answer = await _run("show", paths)
    if not isinstance(answer.get("models"), list) or not isinstance(answer.get("revision"), str):
        raise ModelConfigError(_("The core's answer was not understood."))
    return answer


def result(answer: Mapping[str, Any]) -> dict[str, Any]:
    """A `papaia.model-change-result/1` as the manager passes it on."""
    return {
        "status": str(answer.get("status") or ""),
        "id": answer.get("id") if isinstance(answer.get("id"), str) else None,
        "changes": [
            {"name": str(c.get("name")), "action": str(c.get("action"))}
            for c in answer.get("changes") or []
            if isinstance(c, dict)
        ],
        "defaults_changed": [str(d) for d in answer.get("defaults_changed") or []],
        "trust_added": [str(t) for t in answer.get("trust_added") or []],
        "reindex": answer.get("reindex") is True,
        "comments_lost": [str(n) for n in answer.get("comments_lost") or []],
        "warnings": worded(_issues(answer.get("warnings")), warnings=True),
    }


async def check(paths: Paths, request: Mapping[str, Any], key: str | None) -> dict[str, Any]:
    return result(await _run("check", paths, request=request, key=key))


async def apply(
    paths: Paths, request: Mapping[str, Any], person: str, key: str | None
) -> dict[str, Any]:
    return result(await _run("apply", paths, request=request, person=person, key=key))


async def approve(paths: Paths, change_id: str, person: str) -> dict[str, Any]:
    return result(await _run("approve", paths, change_id=change_id, person=person))


async def reject(paths: Paths, change_id: str, person: str) -> dict[str, Any]:
    return result(await _run("reject", paths, change_id=change_id, person=person))


async def revert(paths: Paths, change_id: str, person: str) -> dict[str, Any]:
    return result(await _run("revert", paths, change_id=change_id, person=person))


def person(preferred_username: str, sub: str) -> str:
    """How the core names the person who acts: the sign-in name, else the subject. The same
    person gets the same name every time, so the core can tell the second person from the
    first."""
    for value in (preferred_username, sub):
        if value and ctl.MODEL_PERSON_RE.fullmatch(value):
            return value
    raise ModelConfigError(_("The account that asks cannot be named to the core."), status=422)


# ── the change document ─────────────────────────────────────────────────────────────────────

_DECIMAL_COMMA = re.compile(r"^\s*\d+,\d+\s*$")
_WHOLE = re.compile(r"^\s*\d{1,12}\s*$")


def _price(value: str) -> str:
    """A price as typed; a decimal comma is a decimal point. Anything else is the core's to
    refuse, so that the field is named."""
    return value.strip().replace(",", ".") if _DECIMAL_COMMA.match(value) else value.strip()


def entry(
    *,
    name: str,
    url: str,
    model: str = "",
    type_: str = "",
    data_class: str = "",
    context: str = "",
    features: Sequence[str] = (),
    price_input: str = "",
    price_output: str = "",
    remove_key: bool = False,
) -> dict[str, Any]:
    """An entry of `set`. It is the whole entry: what is empty here is not in models.yaml
    afterwards, except the key, which stays unless `remove_key` takes it away."""
    item: dict[str, Any] = {"name": name.strip(), "url": url.strip()}
    if model.strip():
        item["model"] = model.strip()
    if type_:
        item["type"] = type_
    if data_class:
        item["class"] = data_class
    if context.strip():
        item["context"] = int(context) if _WHOLE.match(context) else context.strip()
    if features:
        item["features"] = list(features)
    price = {
        side: _price(value)
        for side, value in (("input", price_input), ("output", price_output))
        if value.strip()
    }
    if price:
        item["price"] = price
    if remove_key:
        item["key"] = None
    return item


def change(
    revision: str,
    *,
    set_: Sequence[Mapping[str, Any]] = (),
    remove: Sequence[str] = (),
    defaults: Mapping[str, str] | None = None,
    trust: Sequence[str] = (),
    provider_key_for: str = "",
) -> dict[str, Any]:
    document: dict[str, Any] = {"format": CHANGE_FORMAT, "revision": revision}
    if set_:
        document["set"] = [dict(item) for item in set_]
    if remove:
        document["remove"] = list(remove)
    if defaults:
        document["defaults"] = dict(defaults)
    if trust:
        document["trust"] = list(trust)
    if provider_key_for:
        document["provider_key_for"] = provider_key_for
    return document


def chat_models(models: Sequence[Mapping[str, Any]]) -> frozenset[tuple[str, str, str]]:
    """The models the chat offers, with what of them its configuration depends on: the name, the
    data class and the address. A change of this set means the chat has to start again."""
    return frozenset(
        (str(m.get("name")), str(m.get("class") or ""), str(m.get("url") or ""))
        for m in models
        if (m.get("type") or "chat") == "chat"
    )


def after(
    models: Sequence[Mapping[str, Any]], request: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """The models as a request would leave them, for what the page says before it is applied."""
    gone = set(request.get("remove") or [])
    changed = {str(item["name"]): item for item in request.get("set") or []}
    kept = [m for m in models if m.get("name") not in gone and m.get("name") not in changed]
    return [*kept, *changed.values()]


# ── currency and prices for the usage page ──────────────────────────────────────────────────


async def currency(paths: Paths) -> str:
    """The currency of the installation (`settings-show`), "" where the core keeps none or
    cannot say."""
    if not supported(paths.workspace_dir):
        return ""
    try:
        code, out, _err = await ctl.run_py_cli(
            command="settings-show",
            workspace_dir=paths.workspace_dir,
            config_dir=paths.config_dir,
            extra_flags=["--json"],
            limit=TIMEOUT_SECONDS,
        )
        shown = json.loads(out) if code == 0 else {}
    except (ctl.CtlError, ValueError):
        return ""
    models = shown.get("models") if isinstance(shown, dict) else None
    value = models.get("currency") if isinstance(models, dict) else None
    return value if isinstance(value, str) else ""


async def prices(paths: Paths) -> dict[str, dict[str, str] | None] | None:
    """For every model the core shows: its price per million tokens, None for no price. None
    when the core cannot say (no commands, or it refused to read its files)."""
    try:
        answer = await show(paths)
    except ModelConfigError:
        return None
    found: dict[str, dict[str, str] | None] = {}
    for model in answer["models"]:
        if isinstance(model, dict) and isinstance(model.get("name"), str):
            price = model.get("price")
            found[model["name"]] = price if isinstance(price, dict) else None
    return found
