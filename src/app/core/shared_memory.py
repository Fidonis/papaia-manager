"""The memory of the company and of teams, as the pages under "Memory" edit it.

The core's `papaia-memory` (core profile `memory`) keeps the entries every model of the
installation may receive: rules and facts of the company, of teams and of persons. The
manager reaches the first two levels only, through these routes:

    GET  /api/shared/scopes                                  company and teams, what waits
    GET  /api/shared/scopes/<scope>                          entries, suggestions, limits
    POST /api/shared/scopes/<scope>/entries                  a new entry
    POST /api/shared/scopes/<scope>/entries/<id>/update      a change
    POST /api/shared/scopes/<scope>/entries/<id>/withdraw    a withdrawal
    GET  /api/shared/scopes/<scope>/entries/<id>/history     every version
    POST /api/shared/scopes/<scope>/suggestions/<id>/accept  take or approve
    POST /api/shared/scopes/<scope>/suggestions/<id>/reject  remove
    PUT  /api/shared/scopes/<team>/editors                   who may edit a team

`<scope>` is `company` or the id of a team. No route of the service answers the manager with
the memory of a person, and this module knows no path that would ask for it.

Every call carries the signed-in person's own token, exchanged for the audience
`papaia-memory` with the manager's client (RFC 8693). The service decides with the person's
realm role `memory-editor`; the manager holds no right of its own there.

What the service answers is data of other people: it is checked field by field, an answer of
another shape counts as an unavailable service, and nothing of it reaches a log or an
exception. A refusal is a `Refusal` with a reason the pages have a sentence for.
"""
from __future__ import annotations

import json
import re
import threading
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import httpx
from papaia_kit.correlation import CORRELATION_HEADER
from papaia_kit.errors import ErrorClass, has_hidden_characters
from papaia_kit.exchange import ClientSecret, ExchangeClient, ExchangeError

from app.core.inventory import active_profiles

if TYPE_CHECKING:
    from app.config import Settings

AUDIENCE = "papaia-memory"
PROFILE = "memory"
COMPANY = "company"
BASE = "/api/shared/scopes"
MAX_TEXT = 500
MAX_EDITORS = 50
CLASSES = ("public", "internal", "confidential")
# What an editor chooses for an entry, and in which order the pages group them: a binding rule,
# a rule, a fact. The service keeps the first two apart with a flag of its own.
GROUPS = ("binding", "rule", "fact")
# A text is checked by a model of the installation before it is stored, for up to 15 seconds;
# giving up earlier would leave the person without knowing whether it was saved.
WRITE_TIMEOUT = 40.0
READ_TIMEOUT = 10.0
MAX_BODY = 2 * 1024 * 1024

Group = Literal["binding", "rule", "fact"]
Reason = Literal[
    "stale", "full", "text", "topic", "invalid", "check_unavailable", "second_person",
    "no_role", "gone", "scope_gone", "repeated_differently", "unauthenticated", "exchange",
    "unavailable",
]  # fmt: skip
TOPICS = (
    "health", "belief", "union", "origin", "sex", "crime", "secret", "other_person", "privilege",
)  # fmt: skip

SCOPE = re.compile(r"[A-Za-z0-9-]{1,64}")
ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
ETAG = re.compile(r'"[A-Za-z0-9._-]{1,128}"')
SUB = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@|+-]{0,254}")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FIELD = re.compile(r"/[a-z_]{1,32}")
_CODE = re.compile(r"[a-z_]{1,32}")
# What an entry may not hold, as papaia-memory decides it (its text.py): characters a page does
# not show but a model reads. Shown as nothing although their category does not say so:
_BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\ufe00-\ufe0f"
    "\uffa0\ufff0-\ufff8\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Zl", "Zp"})
# Joiners and variation selectors of emoji: the service drops them.
_JOINERS = dict.fromkeys((0x200C, 0x200D, 0xFE0E, 0xFE0F))
# Brackets of every form become round ones, as the service does it, so that no entry closes the
# block it stands in. Unicode counts two quotation marks as opening brackets; they stay.
_QUOTES = "\u201a\u201e"
_ROUND = {"Ps": "(", "Pe": ")"}
_BREAKS = re.compile(r"\s*[\r\n\u2028\u2029]+\s*")


class Refusal(Exception):  # noqa: N818 - the outcome a page explains, not a failure
    """Nothing was changed, or the service did not say: `reason` is what the page tells.

    `topic` names the topic of a text that is not kept, `fields` the refused fields as
    (field, code)."""

    def __init__(
        self,
        reason: Reason,
        *,
        topic: str | None = None,
        fields: Sequence[tuple[str, str]] = (),
    ) -> None:
        super().__init__(reason)
        self.reason: Reason = reason
        self.topic = topic
        self.fields = tuple(fields)


@dataclass(frozen=True, slots=True)
class Content:
    """What an entry says: its text, its group and the models it may reach."""

    text: str
    kind: str
    binding: bool
    data_class: str

    @property
    def group(self) -> Group:
        if self.binding:
            return "binding"
        return "fact" if self.kind == "fact" else "rule"


@dataclass(frozen=True, slots=True)
class Entry(Content):
    id: str
    etag: str
    version: int
    changed_at: str
    # The day an entry that came about by itself ends, unless an editor saves it.
    gathered_until: str | None


@dataclass(frozen=True, slots=True)
class Version(Entry):
    withdrawn: bool
    # None: the person was erased.
    author: str | None
    approved_by: str | None


@dataclass(frozen=True, slots=True)
class Suggestion(Content):
    """The idea of a member (`source` `member`), what several persons said (`gathered`, without
    who they were) or a change that waits for a second person."""

    id: str
    source: str
    sub: str | None
    mine: bool
    entry_id: str | None
    withdraws: bool
    # Somebody said otherwise, or an entry does; the memory does not say who or how many.
    contested: bool
    created_at: str
    # The entry changed since: the change can only be rejected or taken back.
    stale: bool


@dataclass(frozen=True, slots=True)
class Team:
    id: str
    name: str
    path: str
    depth: int
    waiting: int
    editors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Overview:
    four_eyes: bool
    teams_on: bool
    company_on: bool
    company_waiting: int
    teams: tuple[Team, ...]

    def team(self, scope: str) -> Team | None:
        return next((t for t in self.teams if t.id == scope), None)

    @property
    def waiting(self) -> int:
        return self.company_waiting + sum(t.waiting for t in self.teams)


@dataclass(frozen=True, slots=True)
class Scope:
    id: str
    four_eyes: bool
    entries: tuple[Entry, ...]
    suggestions: tuple[Suggestion, ...]
    characters: int
    max_entries: int
    max_characters: int

    def entry(self, entry_id: str | None) -> Entry | None:
        return next((e for e in self.entries if e.id == entry_id), None)

    def suggestion(self, suggestion_id: str) -> Suggestion | None:
        return next((s for s in self.suggestions if s.id == suggestion_id), None)


@dataclass(frozen=True, slots=True)
class Written:
    """What became of a change: in effect, waiting for a second person, or done before."""

    pending: bool
    repeated: bool
    id: str | None


# -- text ------------------------------------------------------------------------------------


def one_line(text: str) -> str:
    """The text as it is stored: one line, a line break typed or pasted being a space, and
    without the marks that join emoji. Everything else stays as it is; the service refuses
    characters nobody sees."""
    return unicodedata.normalize("NFC", _BREAKS.sub(" ", text).translate(_JOINERS)).strip()


def visible(text: str) -> bool:
    """Whether the text holds nothing a page would hide from the person reading it."""
    return not _BLANK.search(text) and not any(
        unicodedata.category(c) in _HIDDEN_CATEGORIES for c in text
    )


def shown_name(text: str) -> str:
    """A name for a page: without characters nobody sees, one line, not endless."""
    kept = "".join(" " if has_hidden_characters(c) else c for c in text)
    return " ".join(kept.split())[:120]


def _plain(text: str) -> str:
    shown = "".join(c for c in text if c.isspace() or visible(c))
    return "".join(
        c if c in _QUOTES else _ROUND.get(unicodedata.category(c), c)
        for c in " ".join(shown.split())
    )


def line_source(team: str | None) -> str:
    """How the model is told where an entry comes from; None is the company."""
    if team is None:
        return "organisation"
    name = _plain(unicodedata.normalize("NFKC", team))
    return "team " + "".join(c for c in name if c not in "(),")


def model_line(text: str, team: str | None, *, binding: bool) -> str:
    """The line the model reads for an entry, as papaia-memory writes it."""
    source = line_source(team) + (", binding" if binding else "")
    return f"- ({source}) {_plain(text)}"


# -- calls -----------------------------------------------------------------------------------

# method, url, headers, body, timeout -> (status, body)
Send = Callable[[str, str, Mapping[str, str], bytes | None, float], tuple[int, bytes]]
# person's access token, correlation id -> token for the audience papaia-memory
Exchange = Callable[[str, str], str]


@dataclass(frozen=True, slots=True)
class Wiring:
    """How the manager reaches papaia-memory: the base URL, the transport and the exchange."""

    base_url: str
    send: Send
    exchange: Exchange

    @classmethod
    def from_settings(cls, settings: Settings) -> Wiring:
        client = ExchangeClient(
            token_endpoint=settings.oidc_issuer_kc_token,
            client_id=settings.manager_oidc_client_id,
            auth=ClientSecret(settings.manager_oidc_client_secret),
            timeout=READ_TIMEOUT,
        )

        def exchange(access_token: str, cid: str) -> str:
            return client.exchange(access_token, AUDIENCE, correlation_id=cid).access_token

        return cls(base_url=settings.memory_url, send=http_send, exchange=exchange)


def http_send(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> tuple[int, bytes]:
    """One request on the stack's own network. No proxy of the environment and no redirect:
    the token goes to the configured address or nowhere."""
    with (
        httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False) as client,
        client.stream(method, url, headers=dict(headers), content=body) as response,
    ):
        answer = b""
        for part in response.iter_bytes():
            answer += part
            if len(answer) > MAX_BODY:
                break
        return response.status_code, answer


_wiring: Wiring | None = None
_lock = threading.Lock()


def use(wiring: Wiring | None) -> None:
    """Use this wiring from now on; None builds it from the settings on the next call."""
    global _wiring  # noqa: PLW0603
    with _lock:
        _wiring = wiring


def _clients(settings: Settings) -> Wiring:
    global _wiring  # noqa: PLW0603
    with _lock:
        if _wiring is None:
            _wiring = Wiring.from_settings(settings)
        return _wiring


def active(config_dir: str) -> bool:
    """Whether the core runs papaia-memory (core profile `memory`)."""
    return PROFILE in active_profiles(config_dir)


@dataclass(frozen=True, slots=True)
class Caller:
    """The signed-in person behind a request: her access token and the correlation id."""

    settings: Settings
    token: str
    cid: str


def _exchanged(wiring: Wiring, caller: Caller) -> str:
    try:
        return wiring.exchange(caller.token, caller.cid)
    except ExchangeError as exc:
        if exc.error_class in (ErrorClass.UNAUTHENTICATED, ErrorClass.IDENTITY_REVOKED):
            raise Refusal("unauthenticated") from None
        raise Refusal("unavailable" if exc.retryable else "exchange") from None


def _call(
    caller: Caller,
    method: str,
    path: str,
    *,
    body: Mapping[str, Any] | None = None,
    key: str | None = None,
    etag: str | None = None,
) -> dict[str, Any]:
    wiring = _clients(caller.settings)
    headers = {
        "Authorization": f"Bearer {_exchanged(wiring, caller)}",
        "Accept": "application/json",
        CORRELATION_HEADER: caller.cid,
    }
    payload = None
    if method != "GET":
        if key is None or not ID.fullmatch(key) or (etag is not None and not ETAG.fullmatch(etag)):
            raise Refusal("invalid")
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = f'"{key}"'
        if etag is not None:
            headers["If-Match"] = etag
        # Sorted: a repeated submit has to be the same request, byte for byte.
        payload = json.dumps(dict(body or {}), ensure_ascii=False, sort_keys=True).encode()
    timeout = READ_TIMEOUT if method == "GET" else WRITE_TIMEOUT
    try:
        status, answer = wiring.send(method, wiring.base_url + path, headers, payload, timeout)
    except (httpx.HTTPError, OSError):
        raise Refusal("unavailable") from None
    if status not in (200, 201):
        raise _refusal(status, answer)
    document = _object(_json(answer))
    if method != "GET" and not isinstance(document.get("operation_id"), str):
        # Not an answer of papaia-memory: nobody knows whether anything was saved.
        raise Refusal("unavailable")
    return document


def _refusal(status: int, answer: bytes) -> Refusal:
    """The service's `application/problem+json` as a reason; only its codes are read."""
    try:
        problem = _json(answer)
    except Refusal:
        problem = {}
    if not isinstance(problem, dict):
        problem = {}
    code, module_code = problem.get("code"), problem.get("module_code")
    if module_code == "memory.full":
        return Refusal("full")
    if module_code == "memory.invalid":
        return Refusal("text")
    if module_code == "memory.check_unavailable":
        return Refusal("check_unavailable")
    if module_code == "memory.second_person":
        return Refusal("second_person")
    if isinstance(module_code, str) and module_code.startswith("memory.topic."):
        topic = module_code.removeprefix("memory.topic.")
        return Refusal("topic", topic=topic if topic in TOPICS else None)
    if status in (412, 428):
        return Refusal("stale")
    if status == 404:
        return Refusal("scope_gone" if code == "unknown_group" else "gone")
    if status == 409:
        return Refusal("repeated_differently")
    if status == 401:
        return Refusal("unauthenticated")
    if status == 403:
        return Refusal("no_role")
    if status in (400, 422):
        fields = _problem_fields(problem.get("errors"))
        # A text the service does not take as one visible line.
        unreadable = ("text", "pattern_mismatch") in fields
        return Refusal("text" if unreadable else "invalid", fields=fields)
    return Refusal("unavailable")


def _problem_fields(errors: object) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for error in errors[:8] if isinstance(errors, list) else []:
        if not isinstance(error, dict):
            continue
        pointer, code = error.get("pointer"), error.get("code")
        if isinstance(pointer, str) and isinstance(code, str) and _CODE.fullmatch(code):
            found.append((pointer[1:] if _FIELD.fullmatch(pointer) else "", code))
    return found


# -- answers ---------------------------------------------------------------------------------


def _json(answer: bytes) -> Any:
    if len(answer) > MAX_BODY:
        raise Refusal("unavailable")
    try:
        return json.loads(answer)
    except (ValueError, RecursionError):
        raise Refusal("unavailable") from None


def _object(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise Refusal("unavailable")
    return raw


def _list(raw: dict[str, Any], key: str, limit: int) -> list[dict[str, Any]]:
    value = raw.get(key)
    if not isinstance(value, list) or len(value) > limit:
        raise Refusal("unavailable")
    return [_object(item) for item in value]


def _flag(raw: dict[str, Any], key: str) -> bool:
    value = raw.get(key)
    if not isinstance(value, bool):
        raise Refusal("unavailable")
    return value


def _count(raw: dict[str, Any], key: str) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 1_000_000:
        raise Refusal("unavailable")
    return value


def _match(raw: dict[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise Refusal("unavailable")
    return value


def _person(raw: dict[str, Any], key: str) -> str | None:
    return None if raw.get(key) is None else _match(raw, key, SUB)


def _name(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str):
        raise Refusal("unavailable")
    # The identity provider lets a group be named anything; an entry without a name to click
    # would be one nobody can open.
    return shown_name(value) or "–"


def _content(raw: dict[str, Any]) -> dict[str, Any]:
    text, kind, binding = raw.get("text"), raw.get("kind"), _flag(raw, "binding")
    # What a person reads here is what the model gets, or it is not shown at all.
    if not isinstance(text, str) or not 0 < len(text) <= MAX_TEXT or not visible(text):
        raise Refusal("unavailable")
    if kind not in ("rule", "fact") or raw.get("data_class") not in CLASSES:
        raise Refusal("unavailable")
    return {"text": text, "kind": kind, "binding": binding, "data_class": raw["data_class"]}


def _entry_fields(raw: dict[str, Any]) -> dict[str, Any]:
    return {
        **_content(raw),
        "id": _match(raw, "id", ID),
        "etag": _match(raw, "etag", ETAG),
        "version": _count(raw, "version"),
        "changed_at": _match(raw, "changed_at", _TIME),
        "gathered_until": _match(raw, "expires", _DAY) if raw.get("gathered") else None,
    }


def _suggestion(raw: dict[str, Any]) -> Suggestion:
    # Only what several persons said comes without one.
    if raw.get("source") not in ("member", "change", "gathered") or (
        raw["source"] == "gathered"
    ) != (raw.get("from") is None):
        raise Refusal("unavailable")
    return Suggestion(
        **_content(raw),
        id=_match(raw, "id", ID),
        source=raw["source"],
        sub=_person(raw, "from"),
        mine=_flag(raw, "mine"),
        entry_id=None if raw.get("entry_id") is None else _match(raw, "entry_id", ID),
        withdraws=_flag(raw, "withdraws"),
        contested="contested" in raw and _flag(raw, "contested"),
        created_at=_match(raw, "created_at", _TIME),
        stale=_flag(raw, "stale"),
    )


def _team(raw: dict[str, Any]) -> Team:
    editors = raw.get("editors", [])
    if not isinstance(editors, list) or not all(
        isinstance(sub, str) and SUB.fullmatch(sub) for sub in editors
    ):
        raise Refusal("unavailable")
    path = raw.get("path")
    if not isinstance(path, str):
        raise Refusal("unavailable")
    return Team(
        id=_match(raw, "id", SCOPE),
        name=_name(raw, "name"),
        path=path[:1000],
        depth=_count(raw, "depth"),
        waiting=_count(raw, "waiting"),
        editors=tuple(editors),
    )


def _written(raw: dict[str, Any]) -> Written:
    entry_id = raw.get("id")
    return Written(
        pending=raw.get("pending") is True,
        repeated=raw.get("repeated") is True,
        id=entry_id if isinstance(entry_id, str) and ID.fullmatch(entry_id) else None,
    )


# -- operations ------------------------------------------------------------------------------


def _path(scope: str, *rest: str) -> str:
    if not SCOPE.fullmatch(scope):
        raise Refusal("scope_gone")
    return "/".join((BASE, scope, *rest))


def _item(item_id: str) -> str:
    if not ID.fullmatch(item_id):
        raise Refusal("gone")
    return item_id


def overview(caller: Caller) -> Overview:
    raw = _call(caller, "GET", BASE)
    company = _object(raw.get("company"))
    return Overview(
        four_eyes=_flag(raw, "four_eyes"),
        teams_on=_flag(raw, "teams_on"),
        company_on=_flag(company, "on"),
        company_waiting=_count(company, "waiting"),
        teams=tuple(_team(t) for t in _list(raw, "teams", 10_000)),
    )


def read(caller: Caller, scope: str) -> Scope:
    raw = _call(caller, "GET", _path(scope))
    limits = _object(raw.get("limits"))
    return Scope(
        id=scope,
        four_eyes=_flag(raw, "four_eyes"),
        entries=tuple(Entry(**_entry_fields(e)) for e in _list(raw, "entries", 1000)),
        suggestions=tuple(_suggestion(s) for s in _list(raw, "suggestions", 1000)),
        characters=_count(raw, "characters"),
        max_entries=_count(limits, "entries"),
        max_characters=_count(limits, "characters"),
    )


def history(caller: Caller, scope: str, entry_id: str) -> tuple[Version, ...]:
    """Every version of an entry, the newest first."""
    raw = _call(caller, "GET", _path(scope, "entries", _item(entry_id), "history"))
    return tuple(
        Version(
            **_entry_fields(v),
            withdrawn=_flag(v, "withdrawn"),
            author=_person(v, "author"),
            approved_by=_person(v, "approved_by"),
        )
        for v in _list(raw, "versions", 10_000)
    )


def fields_of(group: str, data_class: str) -> dict[str, Any]:
    """The service's fields for what an editor chose."""
    return {
        "kind": "fact" if group == "fact" else "rule",
        "binding": group == "binding",
        "data_class": data_class,
    }


def create(caller: Caller, scope: str, body: Mapping[str, Any], *, key: str) -> Written:
    return _written(_call(caller, "POST", _path(scope, "entries"), body=body, key=key))


def update(
    caller: Caller, scope: str, entry_id: str, body: Mapping[str, Any], *, key: str, etag: str
) -> Written:
    path = _path(scope, "entries", _item(entry_id), "update")
    return _written(_call(caller, "POST", path, body=body, key=key, etag=etag))


def withdraw(caller: Caller, scope: str, entry_id: str, *, key: str, etag: str) -> Written:
    path = _path(scope, "entries", _item(entry_id), "withdraw")
    return _written(_call(caller, "POST", path, key=key, etag=etag))


def accept(
    caller: Caller, scope: str, suggestion_id: str, body: Mapping[str, Any], *, key: str
) -> Written:
    path = _path(scope, "suggestions", _item(suggestion_id), "accept")
    return _written(_call(caller, "POST", path, body=body, key=key))


def reject(caller: Caller, scope: str, suggestion_id: str, *, key: str) -> None:
    _call(caller, "POST", _path(scope, "suggestions", _item(suggestion_id), "reject"), key=key)


def name_editors(caller: Caller, team: str, subs: Sequence[str], *, key: str) -> None:
    """Replace the editors of a team: the service knows no single addition or removal."""
    if team == COMPANY:
        raise Refusal("scope_gone")
    _call(caller, "PUT", _path(team, "editors"), body={"editors": sorted(set(subs))}, key=key)


def new_key() -> str:
    """A key for one form; it stays with the form, so sending the form twice changes once."""
    return str(uuid.uuid4())
