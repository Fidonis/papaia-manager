"""A core that knows `model-config-*` and `settings-show`, for the tests.

It stands where `app.core.ctl` would start the core's python entry point, so the flags, the
request file and the environment of the call are the real ones. It reproduces what the manager
depends on: the documents of `papaia.model-config/1` and `papaia.model-change-result/1`, exit 3
with errors and nothing written, `invalid choice` with exit 2 for a core without the commands,
a waiting change under the four-eyes rule, and `revert` of the last applied change.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

CLASSES = ["public", "internal", "partner_contact", "personal", "employee", "confidential",
           "special", "professional_secret"]
TYPES = ["chat", "embedding", "rerank", "transcription", "speech"]
FEATURES = ["chat", "tools", "json_schema", "json_object", "stream", "embeddings"]
_FIELDS = {"name", "url", "model", "key", "type", "class", "context", "features", "price"}
_PRICE = re.compile(r"\d+(\.\d{1,6})?")
_LOCAL_HOSTS = {"localai"}


def operator_model(name: str, url: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name, "origin": "operator", "editable": True, "type": "chat", "url": url,
        "model": None, "class": None, "effective_class": "internal", "context": None,
        "features": None, "key": None, "local": False, "price": None, **extra,
    }


def _proposed(item: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """An entry of a waiting request as the core lists it: what it names, never its key, and
    `key_removed` when the key of the entry it replaces goes."""
    shown = {k: v for k, v in item.items() if k != "key" and v is not None}
    if "key" in item and item["key"] is None and current.get("key") is not None:
        shown["key_removed"] = True
    return shown


def _read(path: Path) -> dict[str, Any]:
    document: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return document


def default_models() -> list[dict[str, Any]]:
    return [
        operator_model(
            "team-chat", "https://inference.example.test/v1", model="org/large",
            key={"variable": "INFERENCE_HOST_TEAM_CHAT", "set": True},
            price={"input": "0.15", "output": "0.6"}, **{"class": "confidential"},
        ),
        operator_model("own-free", "http://localai:8080/v1", local=True,
                       price={"input": "0", "output": "0"}),
        {**operator_model("from-addon", "http://addon:8000/v1", type="embedding"),
         "origin": "addon", "editable": False},
        {**operator_model("qwen-local", "http://localai:8080/v1"), "origin": "papaia",
         "editable": False, "local": True},
    ]


class FakeModelCore:
    def __init__(self) -> None:
        self.models = default_models()
        self.defaults = {"chat": "team-chat", "structured": "", "embedding": "", "rerank": ""}
        self.trusted = ["https://inference.example.test"]
        self.four_eyes = False
        self.currency = "USD"
        self.pending: dict[str, Any] | None = None
        # False: a core that shows a waiting change by names and actions only.
        self.lists_proposed = True
        self.unsupported = False
        self.has_comments = False
        self.revision = 1
        self.changes_made = 0
        # (command, flags, request document or None, the key of the environment or None)
        self.calls: list[tuple[str, dict[str, str], dict[str, Any] | None, str | None]] = []
        self.argv: list[list[str]] = []
        self.request_files: list[Path] = []
        self.keys: dict[str, str] = {}
        self._before_last: tuple[list[dict[str, Any]], dict[str, str]] | None = None
        self._last_id = ""

    def install(self, monkeypatch: Any) -> None:
        from app.core import ctl

        monkeypatch.setattr(ctl, "_run_py", self.run_py)

    @staticmethod
    def workspace(root: Path) -> Path:
        """A workspace whose core has the commands."""
        cli = root / "papaia" / "tools" / "lib" / "cli.py"
        cli.parent.mkdir(parents=True, exist_ok=True)
        # The manager looks for the name of the command. Whatever starts the file instead of
        # the stand-in above gets a plain failure, as from a core that is not there.
        cli.write_text(
            'COMMANDS = ("model-config-show",)\nraise SystemExit("a stand-in core")\n',
            encoding="utf-8",
        )
        return root

    def commands(self) -> list[str]:
        return [command for command, *_rest in self.calls]

    async def run_py(
        self, *, command: str, workspace_dir: str, config_dir: str,
        extra_flags: list[str] | None = None, env_extra: dict[str, str] | None = None,
        **_: Any,
    ) -> tuple[int, str, str]:
        flags = dict(f[2:].split("=", 1) for f in extra_flags or [] if "=" in f)
        self.argv.append([command, *(extra_flags or [])])
        key = (env_extra or {}).get("PAPAIA_MODEL_PROVIDER_KEY")
        request = None
        if "request" in flags:
            path = Path(flags["request"])
            self.request_files.append(path)
            request = _read(path)
        self.calls.append((command, flags, request, key))
        if command == "settings-show":
            return 0, json.dumps(
                {"models": {"currency": self.currency, "default": self.currency == "USD"}}
            ), ""
        if self.unsupported:
            return 2, "", (
                f"cli.py: error: argument command: invalid choice: '{command}' (choose from)"
            )
        action = command.removeprefix("model-config-")
        if action == "show":
            return 0, json.dumps(self.document()), ""
        if action in ("check", "apply"):
            assert request is not None
            return self._change(action, request, flags.get("requested-by", ""), key)
        if action == "approve":
            assert self.pending is not None
            if flags["approved-by"] == self.pending["requested_by"]:
                return self._refused([("same_person", None, None)])
            request, person = self.pending["request"], self.pending["requested_by"]
            held = self.pending["held_key"]  # the core keeps it on the host meanwhile
            self.pending = None
            four_eyes, self.four_eyes = self.four_eyes, False
            answer = self._change("apply", request, person, held)
            self.four_eyes = four_eyes
            return answer
        if action == "reject":
            self.pending = None
            return self._result("rejected", flags["id"], [])
        if action == "revert":
            if flags["id"] != self._last_id or self._before_last is None:
                return self._refused([("not_revertible", None, None)])
            self.models, self.defaults = self._before_last
            self._before_last = None
            self.revision += 1
            return self._result("reverted", flags["id"], [])
        raise AssertionError(f"unexpected core command {command}")

    def document(self) -> dict[str, Any]:
        pending = None
        if self.pending is not None:
            pending = {
                k: v for k, v in self.pending.items() if k not in ("request", "held_key")
            }
            if self.lists_proposed and "request" in self.pending:
                current = {m["name"]: m for m in self.models}
                pending["set"] = [
                    _proposed(i, current.get(i["name"], {}))
                    for i in self.pending["request"].get("set", [])
                ]
        return {
            "format": "papaia.model-config/1",
            "gateway": "agentgateway",
            "revision": f"sha256:{self.revision}",
            "four_eyes": self.four_eyes,
            "currency": self.currency,
            "types": TYPES,
            "classes": CLASSES,
            "features": FEATURES,
            "defaults": dict(self.defaults),
            "trusted_endpoints": list(self.trusted),
            "has_comments": self.has_comments,
            "models": copy.deepcopy(self.models),
            "pending": pending,
        }

    # -- check and apply ---------------------------------------------------------------------

    def _result(
        self, status: str, change_id: str | None, changes: list[dict[str, str]], **extra: Any
    ) -> tuple[int, str, str]:
        return 0, json.dumps({
            "format": "papaia.model-change-result/1", "status": status, "id": change_id,
            "changes": changes, "defaults_changed": [], "trust_added": [], "reindex": False,
            "comments_lost": [], "warnings": [], "errors": [], **extra,
        }), ""

    def _refused(
        self, problems: list[tuple[str, str | None, str | None]], origin: str = ""
    ) -> tuple[int, str, str]:
        errors = [
            {"code": code, "entry": entry, "field": field,
             "message": f"core says {code}", **({"origin": origin} if origin else {})}
            for code, entry, field in problems
        ]
        return 3, json.dumps({
            "format": "papaia.model-change-result/1", "status": "refused", "errors": errors,
        }), f"ERROR: {errors[0]['message']}"

    def _change(
        self, action: str, request: dict[str, Any], person: str, key: str | None
    ) -> tuple[int, str, str]:
        assert request["format"] == "papaia.model-change/1"
        if request["revision"] != f"sha256:{self.revision}":
            return self._refused([("revision_conflict", None, None)])
        if self.pending is not None and action == "apply":
            return self._refused([("change_pending", None, None)])
        models = copy.deepcopy(self.models)
        by_name = {m["name"]: m for m in models}
        changes: list[dict[str, str]] = []
        trust = [*self.trusted, *request.get("trust", [])]
        for name in request.get("remove", []):
            if name not in by_name or not by_name[name]["editable"]:
                return self._refused([("not_editable", name, "name")])
            models.remove(by_name.pop(name))
            changes.append({"name": name, "action": "remove"})
        for item in request.get("set", []):
            name = item["name"]
            unknown = set(item) - _FIELDS
            if unknown:
                return self._refused([("invalid_field", name, sorted(unknown)[0])])
            if not item.get("name") or not item.get("url"):
                return self._refused([("invalid_field", name, "url")])
            for side, value in (item.get("price") or {}).items():
                if not _PRICE.fullmatch(str(value)):
                    return self._refused([("invalid_field", name, f"price.{side}")])
            if "context" in item and not isinstance(item["context"], int):
                return self._refused([("invalid_field", name, "context")])
            current = by_name.get(name)
            if current is not None and not current["editable"]:
                return self._refused([("name_taken", name, "name")])
            parts = urlsplit(item["url"])
            origin = f"{parts.scheme}://{parts.netloc}"
            local = parts.hostname in _LOCAL_HOSTS
            if not local and origin not in trust:
                return self._refused([("untrusted_endpoint", name, "url")], origin)
            stored = current.get("key") if current else None
            keep = stored if item.get("key", stored) is not None else None
            if keep and urlsplit(current["url"]).netloc != parts.netloc and not key:
                return self._refused([("key_required", name, "key")])
            if request.get("provider_key_for") == name:
                if not key:
                    return self._refused([("key_missing", name, "key")])
                keep = {"variable": f"INFERENCE_HOST_{name.upper().replace('-', '_')}",
                        "set": True}
            entry = operator_model(name, item["url"], local=local)
            entry.update({k: v for k, v in item.items() if k not in ("key", "price")})
            entry.update(key=keep, price=item.get("price"))
            if current is None:
                models.append(entry)
                changes.append({"name": name, "action": "add"})
            elif entry != current:
                models[models.index(current)] = entry
                changes.append({"name": name, "action": "change"})
        defaults = {**self.defaults, **request.get("defaults", {})}
        roles = [r for r, v in defaults.items() if v != self.defaults[r]]
        extra = {
            "defaults_changed": roles,
            "trust_added": [t for t in request.get("trust", []) if t not in self.trusted],
            "reindex": "embedding" in roles,
            "warnings": [
                {"code": "price_one_sided", "entry": i["name"], "field": "price", "message": "m"}
                for i in request.get("set", []) if len(i.get("price") or {}) == 1
            ],
        }
        if not changes and not roles and not (key and request.get("provider_key_for")):
            return self._result("unchanged", None, [])
        if action == "check":
            return self._result("checked", None, changes, **extra)
        self.changes_made += 1
        change_id = f"chg-{self.changes_made}"
        if self.four_eyes:
            self.pending = {
                "id": change_id, "requested_by": person,
                "requested_at": "2026-12-31T12:00:00Z", "changes": changes,
                "defaults": {r: defaults[r] for r in roles},
                "trust": extra["trust_added"], "new_key": bool(key), "request": request,
                "held_key": key,
            }
            return self._result("pending", change_id, changes, **extra)
        if key:
            self.keys[request["provider_key_for"]] = key
        self._before_last = (self.models, dict(self.defaults))
        self._last_id = change_id
        self.models, self.defaults, self.trusted = models, defaults, list(dict.fromkeys(trust))
        self.revision += 1
        return self._result("applied", change_id, changes, **extra)
