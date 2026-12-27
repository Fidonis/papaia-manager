"""The manager's own calls to a language model, for the tuning wizard of a job.

The wizard asks a model twice: to propose typical questions from a sample of a job's documents,
and to explain the ranked result of the variants in plain words. Both calls go through the active
model gateway with the manager's own module key (`MANAGER_MODEL_KEY`), never with the master
key, and name the data class of the collection in the header `x-papaia-data-class`, so the
gateway's class guard judges the request like every other module's.

Before a call the manager checks the platform catalog itself: the alias it uses
(`MANAGER_MODEL_ALIAS`, `papaia-chat-fast` by default) must be listed in the `models` block of
`platform/services.json`, its `max_class` must reach the class of the collection, and it must
not be a test backend. That keeps document text on models the platform runs for that class;
the gateway checks the same again. Without a key, or with an alias the catalog does not allow
for the class, the wizard works without proposals and without an explanation.

The explanation is sent the metrics and the parameters of the variants only, no document text.
"""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import Settings
from app.core import data_classes, gateway
from app.i18n import N_
from app.i18n import gettext as _

DATA_CLASS_HEADER = "x-papaia-data-class"
TIMEOUT = 120.0
MAX_CATALOG_BYTES = 4 * 1024 * 1024
MAX_ANSWER_CHARS = 20_000

REASON_TEXT = {
    "no_key": N_("No model key is set for the manager."),
    "not_listed": N_("The model %(alias)s is not listed in the platform catalog."),
    "class_too_high": N_(
        "The model %(alias)s is not cleared for the data class %(data_class)s."
    ),
    "test_backend": N_("The model %(alias)s is a test backend."),
}


class ModelUnavailable(Exception):  # noqa: N818 - a state of the deployment
    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


@dataclass(frozen=True)
class ModelGate:
    usable: bool
    alias: str
    reason: str = ""


def _catalog_models(config_dir: str) -> list[dict[str, Any]] | None:
    """The `models` block of the platform catalog; None without a readable catalog."""
    path = Path(config_dir) / "platform" / "services.json"
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_CATALOG_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    models = data.get("models") if isinstance(data, dict) else None
    if isinstance(models, dict):
        models = [
            {"alias": alias, **entry} for alias, entry in models.items() if isinstance(entry, dict)
        ]
    if not isinstance(models, list):
        return None
    return [entry for entry in models if isinstance(entry, dict)]


def _reason(key: str) -> str:
    template = REASON_TEXT[key]
    return _(template)


def gate(settings: Settings, data_class: str) -> ModelGate:
    """Whether the manager may send text of this data class to its model."""
    alias = settings.manager_model_alias
    if not settings.manager_model_key:
        return ModelGate(False, alias, _reason("no_key"))
    models = _catalog_models(settings.papaia_config_dir) or []
    entry = next((m for m in models if m.get("alias") == alias), None)
    if entry is None:
        return ModelGate(False, alias, _reason("not_listed") % {"alias": alias})
    if entry.get("test_backend"):
        return ModelGate(False, alias, _reason("test_backend") % {"alias": alias})
    ceiling = entry.get("max_class")
    known = data_classes.is_known(ceiling) and data_classes.is_known(data_class)
    if not known or data_classes.rank(str(ceiling)) < data_classes.rank(data_class):
        return ModelGate(
            False,
            alias,
            _reason("class_too_high")
            % {"alias": alias, "data_class": data_classes.title(data_class)},
        )
    return ModelGate(True, alias)


async def chat(
    settings: Settings,
    data_class: str,
    messages: Sequence[Mapping[str, str]],
    *,
    max_tokens: int = 1200,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """The answer of the manager's model; `ModelUnavailable` when it may not or cannot answer."""
    checked = gate(settings, data_class)
    if not checked.usable:
        raise ModelUnavailable(checked.reason)
    headers = {
        "Authorization": f"Bearer {settings.manager_model_key}",
        DATA_CLASS_HEADER: data_class,
    }
    body = {
        "model": checked.alias,
        "messages": [dict(message) for message in messages],
        "max_tokens": max_tokens,
        "temperature": 0.2,
    }
    url = gateway.chat_url(settings).rstrip("/") + "/v1/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
            response = await client.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise ModelUnavailable(
            _("The model gateway is not reachable (%(error)s).") % {"error": type(exc).__name__}
        ) from exc
    if response.status_code >= 400:
        raise ModelUnavailable(
            _("The model gateway refused the request (HTTP %(status)s).")
            % {"status": response.status_code}
        )
    try:
        choice = response.json()["choices"][0]["message"]
        content = choice.get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise ModelUnavailable(_("The model gateway sent an unreadable answer.")) from None
    return str(content)[:MAX_ANSWER_CHARS].strip()

