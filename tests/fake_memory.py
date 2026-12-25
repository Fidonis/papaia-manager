"""A stand-in for the shared routes of papaia-memory, for the pages under "Memory".

It behaves as the core's docs/memory.md describes them: an etag per version, `If-Match` and
`428`/`412`, an `Idempotency-Key` that answers the first result again and `409` when it comes
back with another request, four eyes, the limits per level, the topics that are not kept,
`404` for a scope that is off or unknown, errors as `application/problem+json`. Synthetic
persons and texts only.

`send` is the transport of `app.core.shared_memory.Wiring`; `exchange` stands for the token
exchange and answers a token that names the person, which is how the stand-in knows who asks.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

BASE = "http://papaia-memory.test:8080"
TOPICS = {"Diagnose": "health", "Passwort:": "secret", "faul": "other_person"}
_HIDDEN = re.compile("[\x00-\x1f\u200b\u202e]")
_KEY = re.compile(r'"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"')
_NOW = "2026-12-23T08:15:00Z"


class Problem(Exception):  # noqa: N818
    def __init__(self, status: int, code: str, **more: Any) -> None:
        super().__init__(code)
        self.status, self.document = status, {"status": status, "code": code, **more}


def ident(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


class FakeMemory:
    def __init__(self, *, four_eyes: bool = False) -> None:
        self.four_eyes = four_eyes
        self.company_on = self.teams_on = True
        self.judge_down = False
        # The person whose token the manager holds; her role as the service sees it.
        self.me = "u-mira"
        self.role = True
        # Who wrote the entries a test does not say it of.
        self.author = "u-anna"
        self.teams: list[dict[str, Any]] = []
        self.editors: dict[str, list[str]] = {}
        # (scope, entry id) -> versions, the oldest first.
        self.versions: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.suggestions: list[dict[str, Any]] = []
        self.limits = {"entries": 100}
        self.keys: dict[tuple[str, str], tuple[str, bytes, dict[str, Any]]] = {}
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []
        self.exchanged: list[tuple[str, str]] = []
        # An answer to give instead: a transport error, or (status, body).
        self.fail: Exception | tuple[int, bytes] | None = None
        # Do the change, but lose the answer (a timeout after the commit).
        self.lose_answer = False
        self._next = 1

    # -- seeding ---------------------------------------------------------------------------

    def new_id(self) -> str:
        self._next += 1
        return ident(self._next)

    def add_team(self, team: str, name: str, path: str, editors: tuple[str, ...] = ()) -> str:
        self.teams.append({"id": team, "name": name, "path": path, "depth": path.count("/")})
        self.editors[team] = list(editors)
        return team

    def add_entry(
        self, scope: str, text: str, *, kind: str = "rule", binding: bool = False,
        data_class: str = "internal", author: str | None = "",
        approved_by: str | None = None, expires: str | None = None,
    ) -> str:  # fmt: skip
        entry = self.new_id()
        values = {"text": text, "kind": kind, "binding": binding, "data_class": data_class}
        self._version(scope, entry, values, self.author if author == "" else author, approved_by,
                      expires=expires)
        return entry

    def suggest(
        self, scope: str, text: str, *, sub: str | None = "u-ben", source: str = "member",
        kind: str = "rule", binding: bool = False, data_class: str = "internal",
        entry: str | None = None, withdraws: bool = False, contested: bool = False,
    ) -> str:  # fmt: skip
        found = self.new_id()
        base = len(self.versions[(scope, entry)]) if entry else None
        self.suggestions.append({
            "scope": scope, "base": base, "id": found, "source": source, "from": sub,
            "text": text, "kind": kind, "binding": binding, "data_class": data_class,
            "entry_id": entry, "withdraws": withdraws, "created_at": _NOW,
            "contested": contested,
        })  # fmt: skip
        return found

    def current(self, scope: str) -> list[dict[str, Any]]:
        rows = [v[-1] for (s, _e), v in self.versions.items() if s == scope]
        return [r for r in rows if not r["withdrawn"]]

    def texts(self, scope: str) -> list[str]:
        return [r["text"] for r in self.current(scope)]

    # -- the manager's side ----------------------------------------------------------------

    def exchange(self, token: str, cid: str) -> str:
        self.exchanged.append((token, cid))
        return f"memory-token-of-{self.me}"

    def send(
        self, method: str, url: str, headers: Mapping[str, str], body: bytes | None,
        timeout: float,
    ) -> tuple[int, bytes]:  # fmt: skip
        self.calls.append((method, url, dict(headers), body))
        assert url.startswith(BASE + "/api/shared/"), url
        if isinstance(self.fail, Exception):
            raise self.fail
        if self.fail is not None:
            return self.fail
        try:
            status, document = self._answer(method, url[len(BASE):], headers, body)
        except Problem as problem:
            status, document = problem.status, {**problem.document, "correlation_id": "c-1"}
        if self.lose_answer and method != "GET":
            raise TimeoutError("the answer came too late")
        return status, json.dumps(document, ensure_ascii=False).encode()

    def writes(self) -> list[tuple[str, str, dict[str, str], Any]]:
        return [
            (m, u[len(BASE):], h, json.loads(b) if b else None)
            for m, u, h, b in self.calls if m != "GET"
        ]  # fmt: skip

    # -- the routes ------------------------------------------------------------------------

    def _answer(
        self, method: str, path: str, headers: Mapping[str, str], body: bytes | None
    ) -> tuple[int, dict[str, Any]]:
        if headers.get("Authorization") != f"Bearer memory-token-of-{self.me}":
            raise Problem(401, "unauthorized")
        if not self.role:
            raise Problem(403, "forbidden")
        rest = path.removeprefix("/api/shared/scopes").strip("/").split("/")
        if rest == [""]:
            return 200, self._scopes()
        scope = rest[0]
        if (scope == "company" and not self.company_on) or (
            scope != "company" and (scope not in self.editors or not self.teams_on)
        ):
            raise Problem(404, "unknown_group")
        if method == "GET":
            if len(rest) == 1:
                return 200, self._read(scope)
            versions = self.versions.get((scope, rest[2]))
            if not versions:
                raise Problem(404, "unknown_item")
            return 200, {"versions": [self._entry(v) | {
                "withdrawn": v["withdrawn"], "author": v["author"],
                "approved_by": v["approved_by"],
            } for v in reversed(versions)]}  # fmt: skip
        fields = json.loads(body or b"null") or {}
        if "text" in fields:
            self._judge(fields["text"])
        key = headers.get("Idempotency-Key", "")
        if not _KEY.fullmatch(key):
            raise Problem(400, "malformed_request")
        first = self.keys.get((self.me, key))
        if first is not None:
            if first[0] != f"{method} {path}" or first[1] != (body or b""):
                raise Problem(409, "conflict")
            return 200, {
                "operation_id": first[2]["operation_id"], "repeated": True,
                "id": first[2].get("id"),
            }  # fmt: skip
        answer = self._write(method, scope, rest[1:], headers.get("If-Match"), fields)
        answer = {"operation_id": str(uuid.uuid4()), **answer}
        self.keys[(self.me, key)] = (f"{method} {path}", body or b"", answer)
        return 201 if rest[1:] == ["entries"] else 200, answer

    def _judge(self, text: Any) -> None:
        if not isinstance(text, str) or not text.strip() or len(text) > 500:
            code = "too_long" if isinstance(text, str) and text.strip() else "required"
            raise Problem(422, "invalid", errors=[{"pointer": "/text", "code": code}])
        if self.judge_down:
            raise Problem(503, "maintenance", module_code="memory.check_unavailable")
        for word, topic in TOPICS.items():
            if word in text:
                raise Problem(422, "invalid", module_code=f"memory.topic.{topic}",
                              errors=[{"pointer": "/text", "code": "not_allowed"}])  # fmt: skip
        if _HIDDEN.search(text):
            raise Problem(422, "invalid", errors=[{"pointer": "/text", "code": "pattern_mismatch"}])

    def _scopes(self) -> dict[str, Any]:
        def count(scope: str) -> int:
            return sum(1 for s in self.suggestions if s["scope"] == scope)

        return {
            "four_eyes": self.four_eyes, "teams_on": self.teams_on,
            "company": {"on": self.company_on, "can_edit": True, "waiting": count("company")},
            "teams": [
                {**t, "waiting": count(t["id"]), "editors": sorted(self.editors[t["id"]])}
                for t in sorted(self.teams, key=lambda t: t["path"]) if self.teams_on
            ],
        }

    @staticmethod
    def _entry(row: Mapping[str, Any]) -> dict[str, Any]:
        keys = ("id", "version", "text", "kind", "binding", "data_class", "changed_at")
        return {**{k: row[k] for k in keys}, "gathered": bool(row.get("expires")),
                "expires": row.get("expires"), "etag": f'"{row["id"]}-{row["version"]}"'}

    def _stale(self, suggestion: Mapping[str, Any]) -> bool:
        entry = suggestion["entry_id"]
        rows = self.versions.get((suggestion["scope"], entry), []) if entry else []
        return bool(entry) and (len(rows) != suggestion["base"] or rows[-1]["withdrawn"])

    def _read(self, scope: str) -> dict[str, Any]:
        entries = [self._entry(r) for r in self.current(scope)]
        entries.sort(key=lambda e: (not e["binding"], e["kind"] == "fact"))
        return {
            "scope": scope, "four_eyes": self.four_eyes, "entries": entries,
            "suggestions": [
                {k: v for k, v in s.items() if k not in ("scope", "base")}
                | {"mine": s["from"] == self.me, "stale": self._stale(s)}
                for s in self.suggestions if s["scope"] == scope
            ],
            "characters": sum(len(e["text"]) for e in entries),
            "limits": {
                "entries": self.limits["entries"],
                "characters": 6000 if scope == "company" else 3000,
            },
        }  # fmt: skip

    def _version(
        self, scope: str, entry: str, values: Mapping[str, Any], author: str | None,
        approved_by: str | None, withdrawn: bool = False, expires: str | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        rows = self.versions.get((scope, entry), [])
        others = [r for r in self.current(scope) if r["id"] != entry]
        room = 6000 if scope == "company" else 3000
        if not withdrawn and (
            len(others) >= self.limits["entries"]
            or sum(len(r["text"]) for r in others) + len(values["text"]) > room
        ):
            raise Problem(422, "invalid", module_code="memory.full",
                          errors=[{"pointer": "", "code": "not_allowed"}])  # fmt: skip
        row = {
            **{k: values[k] for k in ("text", "kind", "binding", "data_class")},
            "id": entry, "version": len(rows) + 1, "changed_at": _NOW, "author": author,
            "approved_by": approved_by, "withdrawn": withdrawn, "expires": expires,
        }  # fmt: skip
        self.versions[(scope, entry)] = [*rows, row]
        return row

    def _save(
        self, scope: str, values: Mapping[str, Any], old: Mapping[str, Any] | None,
        withdrawn: bool = False,
    ) -> dict[str, Any]:  # fmt: skip
        if values["binding"] and values["kind"] != "rule":
            raise Problem(422, "invalid", errors=[{"pointer": "/binding", "code": "not_allowed"}])
        if self.four_eyes:
            found = self.suggest(
                scope, values["text"], sub=self.me, source="change", kind=values["kind"],
                binding=values["binding"], data_class=values["data_class"],
                entry=old["id"] if old else None, withdraws=withdrawn,
            )  # fmt: skip
            return {"pending": True, "id": found}
        row = self._version(
            scope, old["id"] if old else self.new_id(), values, self.me, None, withdrawn
        )
        return {"pending": False, "id": row["id"],
                "entry": None if withdrawn else self._entry(row)}  # fmt: skip

    def _write(
        self, method: str, scope: str, rest: list[str], etag: str | None, fields: dict[str, Any]
    ) -> dict[str, Any]:
        if method == "PUT" and rest == ["editors"] and scope != "company":
            self.editors[scope] = sorted(set(fields["editors"]))
            return {"editors": self.editors[scope]}
        if rest == ["entries"]:
            blank = {"kind": "rule", "binding": False, "data_class": "internal"}
            return self._save(scope, {**blank, **fields}, None)
        kind, item, action = rest
        if kind == "entries":
            row = next((r for r in self.current(scope) if r["id"] == item), None)
            if row is None:
                raise Problem(404, "unknown_item")
            if etag is None:
                raise Problem(428, "precondition_required")
            if etag != self._entry(row)["etag"]:
                raise Problem(412, "stale", etag=self._entry(row)["etag"])
            return self._save(scope, {**row, **fields}, row, action == "withdraw")
        found = next(
            (s for s in self.suggestions if s["id"] == item and s["scope"] == scope), None
        )
        if found is None:
            raise Problem(404, "unknown_item")
        if action == "reject":
            self.suggestions.remove(found)
            return {"deleted": 1}
        if found["source"] != "change":
            self.suggestions.remove(found)
            return self._save(scope, {**found, **fields}, None)
        if found["from"] == self.me:
            raise Problem(403, "forbidden", module_code="memory.second_person")
        if fields:
            raise Problem(422, "invalid", errors=[{"pointer": "", "code": "read_only"}])
        entry = found["entry_id"]
        if self._stale(found):
            raise Problem(412, "stale")
        row = self._version(
            scope, entry or self.new_id(), found, found["from"], self.me, found["withdraws"]
        )
        self.suggestions.remove(found)
        return {"pending": False, "id": row["id"]}


# -- a small organisation --------------------------------------------------------------------

SALES, FIELD, OFFICE, SITE = (f"{n:08d}-aaaa-4aaa-8aaa-aaaaaaaaaaaa" for n in range(1, 5))


def organisation(*, four_eyes: bool = True, me: str = "u-mira") -> FakeMemory:
    """A company with a few teams, entries of every kind and something of each that waits."""
    memory = FakeMemory(four_eyes=four_eyes)
    memory.me, memory.author = me, "kc-anna"
    memory.add_team(SALES, "Vertrieb", "/Vertrieb", ("kc-ben",))
    memory.add_team(FIELD, "Außendienst", "/Vertrieb/Außendienst", ("kc-ben", "kc-carla"))
    memory.add_team(OFFICE, "Kundendienst mit Auftragsannahme und Reklamationen",
                    "/Vertrieb/Innendienst/Kundendienst")  # fmt: skip
    memory.add_team(SITE, "Baustelle", "/Baustelle")
    memory.add_entry("company", "Angebote werden nur mit Freigabe der Kalkulation verschickt.",
                     binding=True)  # fmt: skip
    memory.add_entry("company", "Kundendaten nie in öffentliche Dienste kopieren.", binding=True,
                     data_class="public")  # fmt: skip
    greeting = memory.add_entry(
        "company", "In Briefen an Kunden die Sie-Form verwenden und knapp schreiben."
    )
    memory.add_entry("company", "Zimmerei Beispiel, 42 Beschäftigte, Sitz in Musterstadt.",
                     kind="fact", data_class="public")  # fmt: skip
    memory.add_entry("company", "Der Stundensatz für Montage liegt 2026 bei 68 Euro netto.",
                     kind="fact", data_class="confidential")  # fmt: skip
    memory.add_entry(SALES, "Rabatte über 5 Prozent brauchen die Vertriebsleitung.", binding=True)
    offer = memory.add_entry(SALES, "Angebote gelten 20 Tage.")
    memory._version(  # noqa: SLF001
        SALES, offer, {"text": "Angebote gelten 30 Tage.", "kind": "rule", "binding": False,
                       "data_class": "internal"}, "kc-ben", me,
    )  # fmt: skip
    memory.add_entry(SALES, "Die Messe in Nürnberg ist im Februar.", kind="fact")
    memory.suggest("company", "Bei Holzarten immer die Herkunft nennen.", sub="kc-ben")
    memory.suggest("company", "In Briefen an Kunden die Sie-Form verwenden und höflich schreiben.",
                   sub="kc-anna", source="change", entry=greeting)  # fmt: skip
    memory.suggest(SALES, "Angebote gelten 14 Tage.", sub=me, source="change", entry=offer)
    memory.suggest(SALES, "Der Außendienst fährt dienstags.", sub="kc-carla", kind="fact")
    # What came about by itself: one that counts already, one that waits.
    memory.add_entry("company", "Rechnungen gehen über DATEV.", kind="fact",
                     data_class="confidential", author=None, expires="2027-03-24")  # fmt: skip
    memory.suggest(SALES, "Angebote stehen in Pipedrive.", sub=None, source="gathered",
                   kind="fact", data_class="confidential")  # fmt: skip
    return memory
