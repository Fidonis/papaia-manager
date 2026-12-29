"""The pages under "Memory" (Gedächtnis): what the company and its teams tell every model.

    /memory                                         company and teams, what waits, four eyes
    /memory/inbox                                   everything that waits for a decision
    /memory/scopes/<scope>                          the entries of the company or of a team
    /memory/scopes/<scope>/new                      a new entry
    /memory/scopes/<scope>/entries/<id>/edit        change an entry
    /memory/scopes/<scope>/entries/<id>/withdraw    withdraw it, after a question
    /memory/scopes/<scope>/entries/<id>/history     its versions
    /memory/scopes/<scope>/suggestions/<id>/accept  take an idea, changed or as it is; approve
    /memory/scopes/<scope>/suggestions/<id>/reject  remove it, after a question
    /memory/scopes/<team>/editors                   who may edit a team in Mein Bereich

Nothing is kept here: every page asks the core's `papaia-memory` (`app.core.shared_memory`)
with the signed-in person's own token.

Rules, each checked on the server on every request:

- every route needs the realm role `memory-editor` (`MemoryEditor`) before anything else, also
  before a token is asked for; papaia-memory checks the role again;
- a form carries the session's CSRF token, a key of its own that stays with it when it is sent
  twice, and the version of the entry the person saw, so nothing is overwritten unseen;
- naming an editor hands out a right and needs a sign-in of at most five minutes ago; taking
  it away does not;
- what a person typed comes back with every refusal;
- each attempt is one entry in the audit log and one `papaia.audit/1` row: who, what, which
  entry, with which result. Never a text, neither there nor in a log.

The memory of a person is not part of any answer papaia-memory gives the manager; the pages
say so. Texts of entries are other people's words and are shown as text, never as markup.
"""
from __future__ import annotations

import difflib
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Any

import anyio
import anyio.to_thread
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from markupsafe import Markup
from papaia_kit.correlation import new_correlation_id
from papaia_kit.ui.formats import FormatError, format_moment

from app.auth.csrf import get_csrf_token, verify_csrf
from app.auth.deps import MemoryEditor, stepped_up
from app.auth.oidc import OIDCClaims
from app.auth.roles import is_identity_admin
from app.auth.user_token import UserTokenUnavailable, user_access_token
from app.config import Settings, get_settings
from app.core import kit_audit
from app.core import shared_memory as sm
from app.core.audit import write_audit_entry
from app.core.installation import class_title
from app.core.keycloak_users import KeycloakError, KeycloakUsers, admin_endpoint
from app.core.qdrant import tls_verify
from app.i18n import gettext as _
from app.i18n import pgettext
from app.i18n import runtime as i18n_runtime
from app.routers.ui import _ctx, _no_store
from app.routers.users_deps import KeycloakTransport
from app.shell import frame_language
from app.templating import templates as _templates

router = APIRouter()

SettingsDep = Annotated[Settings, Depends(get_settings)]
PAGE = "/memory"
INBOX = f"{PAGE}/inbox"
_SCOPE = PAGE + "/scopes/{scope}"
_NOTICE = "memory_notice"
# Longer than an entry may be, so a text that is too long comes back to its author; what is
# longer than this was not typed into the form.
_MAX_TYPED = 2000
_MAX_FIELD = 512
_MAX_SEARCH = 100
_FOUND = 10
# Scopes one visit of the inbox reads, and how many requests it has under way at once.
_INBOX_SCOPES = 25
_AT_ONCE = 4
_NAMES_AT_ONCE = 8

# Status of the page and result of the audit entry for each refusal.
_REFUSALS: dict[sm.Reason, tuple[int, str]] = {
    "stale": (412, "conflict"),
    "full": (422, "refused"),
    "text": (422, "refused"),
    "topic": (422, "refused"),
    "invalid": (422, "refused"),
    "check_unavailable": (503, "unavailable"),
    "second_person": (403, "denied"),
    "no_role": (403, "denied"),
    "gone": (404, "not_found"),
    "scope_gone": (404, "not_found"),
    "repeated_differently": (409, "conflict"),
    "unauthenticated": (403, "refused"),
    "exchange": (502, "unavailable"),
    "unavailable": (503, "unavailable"),
}
# What a person can put right herself is a warning; the rest is an error.
_WARNINGS = frozenset({"stale", "second_person", "gone", "repeated_differently"})


async def memory_token(request: Request, _user: MemoryEditor) -> str:
    """The editor's own access token; asked for only once her role is known."""
    try:
        return await user_access_token(request)
    except UserTokenUnavailable:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=_("session expired")
        ) from None


TokenDep = Annotated[str, Depends(memory_token)]


@dataclass(frozen=True, slots=True)
class Visit:
    """One request of an editor: who asks, and what it takes to ask the services for her."""

    request: Request
    user: OIDCClaims
    settings: Settings
    caller: sm.Caller
    transport: Any

    async def ask[T](self, call: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        return await anyio.to_thread.run_sync(partial(call, self.caller, *args, **kwargs))

    def keycloak(self) -> KeycloakUsers | None:
        """Keycloak with the editor's own rights, or None where it would refuse her anyway:
        only the identity role carries the right to look persons up."""
        if not self.settings.is_internal_keycloak or not is_identity_admin(
            self.user, self.settings
        ):
            return None
        endpoint = admin_endpoint(self.settings.oidc_issuer_kc_token)
        if endpoint is None:
            return None
        return KeycloakUsers(
            endpoint,
            self.caller.token,
            verify=tls_verify(self.settings.ssl_cert_file),
            transport=self.transport,
        )


def get_visit(
    request: Request,
    user: MemoryEditor,
    settings: SettingsDep,
    token: TokenDep,
    transport: KeycloakTransport,
) -> Visit:
    # An id of another shape names nothing; it never gets into an address or a page.
    ids = request.path_params
    if not sm.SCOPE.fullmatch(ids.get("scope", sm.COMPANY)) or any(
        name in ids and not sm.ID.fullmatch(ids[name]) for name in ("entry_id", "suggestion_id")
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    cid = kit_audit.current_binding().correlation_id or new_correlation_id()
    return Visit(request, user, settings, sm.Caller(settings, token, cid), transport)


VisitDep = Annotated[Visit, Depends(get_visit)]


# -- what the pages say ----------------------------------------------------------------------


def _kind_titles() -> dict[str, str]:
    """One entry's kind."""
    return {"binding": _("Binding"), "rule": _("Rule"), "fact": _("Fact")}


def _group_titles() -> dict[str, str]:
    return {"binding": _("Binding"), "rule": _("Rules"), "fact": _("Facts")}


def _group_notes() -> dict[str, str]:
    return {
        "binding": _("Comes first and outranks what teams and persons have set."),
        "rule": _("Applies unless a team or a person has set something else."),
        "fact": _("Background the model should know."),
    }


def _class_notes() -> dict[str, str]:
    return {
        "public": _("Goes to every model, also in the cloud."),
        "internal": _("Goes only to models cleared for internal data."),
        "confidential": _(
            "Goes only to models cleared for confidential data, as a rule those in-house."
        ),
    }


def _choices(titles: Mapping[str, str], notes: Mapping[str, str]) -> list[dict[str, str]]:
    """The choices of a form, each with what it means; all texts are the catalogue's."""
    return [
        {"value": value, "label": Markup("<strong>{}.</strong> {}").format(title, notes[value])}
        for value, title in titles.items()
    ]


def _topic_text(topic: str | None) -> str:
    texts = {
        "health": _("The text says something about health."),
        "belief": _("The text says something about religion or belief."),
        "union": _("The text says something about trade union membership."),
        "origin": _("The text says something about origin."),
        "sex": _("The text says something about sexual life or orientation."),
        "crime": _("The text says something about offences, warnings or debts."),
        "secret": _(
            "The text holds a password, a key or an account, card or identity number."
        ),
        "other_person": _("The text judges a person or tells something private about one."),
        "privilege": _("The text claims rights or exceptions from rules."),
    }
    return texts.get(topic or "", _("The text belongs to a topic that is not kept."))


def _reason_text(refusal: sm.Refusal) -> str:
    """What happened and what to do about it, for every refusal."""
    if refusal.reason == "topic":
        return _(
            "%(topic)s Such statements are not kept in the memory, because every model would "
            "read them. Put it in other words or leave it out."
        ) % {"topic": _topic_text(refusal.topic)}
    texts: dict[str, str] = {
        "stale": _("Somebody changed this entry in the meantime. Nothing was saved."),
        "full": _(
            "There is no room left: either the limit of this memory or the number of changes "
            "that may wait is reached. Shorten or withdraw entries, or decide on what waits, "
            "and save again."
        ),
        "text": _(
            "The text holds characters nobody can see, often after copying from another "
            "program, or it begins like a mark of the source, such as “(company)”. Type the "
            "passage again."
        ),
        "invalid": _("The service refused the input. Check the fields and save again."),
        "check_unavailable": _(
            "Nothing was saved. Every text is checked by a model before all others read it, "
            "and that model does not answer right now. Try again in a few minutes; your text "
            "stays here."
        ),
        "second_person": _(
            "You proposed this change yourself. Another person with the role memory-editor "
            "has to confirm it."
        ),
        "no_role": _(
            "Your sign-in does not carry the role memory-editor. If you received it only "
            "now, sign out and in again."
        ),
        "gone": _("This was already decided or withdrawn. Nothing was changed."),
        "scope_gone": _(
            "This memory does not exist or is switched off. The team may have been removed."
        ),
        "repeated_differently": _(
            "This form was sent before with another text, and that may have been saved. Look "
            "at the entries first; saving again makes a further change."
        ),
        "unauthenticated": _("Your sign-in could not be passed on. Sign in again and retry."),
        "exchange": _(
            "The sign-in service does not let the manager ask the memory service for you. "
            "An administrator runs “papaia-ctl realm sync” on the host."
        ),
        "unavailable": _(
            "The memory service does not answer. Whether the last change was saved is not "
            "certain. Try again in a moment; sending the same form twice changes only once."
        ),
    }
    return texts[refusal.reason]


def _state(reason: str) -> dict[str, str]:
    """Heading and text of the page that stands in for one that cannot be shown."""
    states = {
        "company_off": (
            _("The memory of the company is switched off"),
            _(
                "Its entries are kept but reach no model. An administrator switches it on "
                "under “Settings › Installation”."
            ),
        ),
        "teams_off": (
            _("The memory of teams is switched off"),
            _(
                "Its entries are kept but reach no model. An administrator switches it on "
                "under “Settings › Installation”."
            ),
        ),
        "scope_gone": (
            _("This memory does not exist"),
            _(
                "The team may have been removed or marked as technical."
            ),
        ),
        "gone": (
            _("This entry does not exist any more"),
            _("It was withdrawn, or the suggestion was already decided."),
        ),
        "no_role": (
            _("You may not edit the memory yet"),
            _(
                "Your sign-in does not carry the role memory-editor. If you received it only "
                "now, sign out and in again."
            ),
        ),
        "unauthenticated": (
            _("Your sign-in could not be passed on"),
            _("Sign out and in again."),
        ),
        "exchange": (
            _("The memory service is not connected yet"),
            _(
                "The sign-in service does not let the manager ask the memory service for you. "
                "An administrator runs “papaia-ctl realm sync” on the host."
            ),
        ),
    }
    heading, text = states.get(
        reason,
        (
            _("The memory service does not answer"),
            _(
                "Nothing can be shown or changed right now. Reload the page in a moment. If it "
                "stays that way, check the service papaia-memory under “Services”."
            ),
        ),
    )
    return {"reason": reason, "heading": heading, "text": text}


def _notices() -> dict[str, str]:
    return {
        "created": _("The entry is saved. Models read it from the next message on."),
        "changed": _("The change is saved. Models read it from the next message on."),
        "withdrawn": _("The entry is withdrawn. No model receives it any more."),
        "accepted": _("The suggestion is taken over. Models read it from the next message on."),
        "approved": _("The change is confirmed and counts from the next message on."),
        "rejected": _("The suggestion is rejected and removed."),
        "taken_back": _("Your change is taken back. The entry stays as it is."),
        "waiting": _(
            "Your change waits for a second person. Until somebody confirms it, everything "
            "stays as it is."
        ),
        "repeated": _("This was already saved. Nothing was changed twice."),
        "unchanged": _("You changed nothing, so nothing was saved."),
        "editor_added": _("The person may edit this team from now on."),
        "editor_there": _("The person may already edit this team."),
        "editor_removed": _("The person may no longer edit this team."),
    }


# -- views -----------------------------------------------------------------------------------


@dataclass(slots=True)
class Node:
    """A team in the tree of its groups."""

    team: sm.Team
    children: list[Node] = field(default_factory=list)


def tree(teams: Iterable[sm.Team]) -> list[Node]:
    """The teams under the nearest group above them that is a team as well, in the order of
    their paths: a group and what is below it before the next one."""
    roots: list[Node] = []
    by_path: dict[str, Node] = {}
    for team in sorted(teams, key=lambda t: t.path.split("/")):
        node = Node(team)
        by_path[team.path] = node
        above = team.path.rpartition("/")[0]
        while above and above not in by_path:
            above = above.rpartition("/")[0]
        (by_path[above].children if above else roots).append(node)
    return roots


Parts = list[tuple[str, bool]]


def word_diff(old: str, new: str) -> tuple[Parts, Parts]:
    """Both texts in pieces, each with whether the other text lacks it."""
    before, after = re.findall(r"\s+|\S+", old), re.findall(r"\s+|\S+", new)
    left: Parts = []
    right: Parts = []
    matcher = difflib.SequenceMatcher(a=before, b=after, autojunk=False)
    for kind, a1, a2, b1, b2 in matcher.get_opcodes():
        if a2 > a1:
            left.append(("".join(before[a1:a2]), kind != "equal"))
        if b2 > b1:
            right.append(("".join(after[b1:b2]), kind != "equal"))
    return left, right


def _day(iso: str) -> str:
    """A calendar day such as `2027-03-24` the way the page's language writes it."""
    language = frame_language(i18n_runtime.locale_state().locale)
    try:
        noon = datetime.fromisoformat(iso).replace(hour=12, tzinfo=UTC)
        return format_moment(noon, kind="log", lang=language, time_zone="UTC").date
    except (ValueError, FormatError):
        return iso


@dataclass(frozen=True, slots=True)
class Waiting:
    """A suggestion or change as the pages show it, with the entry it is about."""

    item: sm.Suggestion
    scope: str
    team: str | None  # the name; None is the company
    old: sm.Entry | None
    old_parts: Parts
    new_parts: Parts
    key: str

    @property
    def orphaned(self) -> bool:
        """The entry the change is about is no longer there."""
        return self.item.entry_id is not None and self.old is None

    @property
    def is_change(self) -> bool:
        return self.item.source == "change"

    @property
    def can_accept(self) -> bool:
        return not (self.orphaned or self.item.stale or (self.is_change and self.item.mine))

    @property
    def model_line(self) -> str:
        return sm.model_line(self.item.text, self.team, binding=self.item.binding)


def _waiting(data: sm.Scope, team: sm.Team | None) -> list[Waiting]:
    found = []
    for item in data.suggestions:
        old = data.entry(item.entry_id)
        old_parts, new_parts = word_diff(old.text, item.text) if old else ([], [(item.text, False)])
        found.append(
            Waiting(
                item, data.id, team.name if team else None, old, old_parts, new_parts, sm.new_key()
            )
        )
    return found


@dataclass(frozen=True, slots=True)
class Place:
    """The company or one team, as the service shows it to an editor."""

    overview: sm.Overview
    team: sm.Team | None
    data: sm.Scope

    @property
    def id(self) -> str:
        return self.data.id


class SwitchedOff(Exception):  # noqa: N818 - a state of the installation
    """The memory of the company or of teams is switched off; the service answers 404 for it.
    `state` names the page that says so."""

    def __init__(self, state: str) -> None:
        super().__init__(state)
        self.state = state


async def _place(visit: Visit, scope: str) -> Place:
    overview = await visit.ask(sm.overview)
    team = overview.team(scope)
    if scope == sm.COMPANY:
        if not overview.company_on:
            raise SwitchedOff("company_off")
    elif not overview.teams_on:
        raise SwitchedOff("teams_off")
    elif team is None:
        raise sm.Refusal("scope_gone")
    return Place(overview, team, await visit.ask(sm.read, scope))


async def _place_or_none(visit: Visit, scope: str) -> Place | None:
    """The same for a page that has something to say without it."""
    try:
        return await _place(visit, scope)
    except (sm.Refusal, SwitchedOff):
        return None


@dataclass(frozen=True, slots=True)
class Person:
    """A person as the page of the editors shows her."""

    sub: str
    name: str | None
    username: str = ""
    enabled: bool = True
    # None: not known, because the account may not look it up.
    member: bool | None = None


def _display_name(rep: Mapping[str, Any]) -> str | None:
    parts = [rep.get("firstName"), rep.get("lastName")]
    full = " ".join(p.strip() for p in parts if isinstance(p, str) and p.strip())
    username = rep.get("username")
    name = sm.shown_name(full or (username if isinstance(username, str) else ""))
    return name or None


async def _gathered[T](
    calls: Mapping[str, Callable[[], Awaitable[T]]], at_once: int
) -> dict[str, T | sm.Refusal | None]:
    """Every call's answer by its key: the refusal of one is the answer of that one alone.
    Keycloak's failures read as None, a person who cannot be named."""
    found: dict[str, T | sm.Refusal | None] = {}
    gate = anyio.Semaphore(at_once)

    async def run(key: str, call: Callable[[], Awaitable[T]]) -> None:
        async with gate:
            try:
                found[key] = await call()
            except sm.Refusal as refusal:
                found[key] = refusal
            except KeycloakError:
                found[key] = None

    async with anyio.create_task_group() as group:
        for key, call in calls.items():
            group.start_soon(run, key, call)
    return found


async def _names(visit: Visit, subs: Iterable[str | None]) -> dict[str, str]:
    """The names of these persons as far as the editor's own account may look them up."""
    wanted = sorted({sub for sub in subs if sub and sub != visit.user.sub})
    client = visit.keycloak() if wanted else None
    if client is None:
        return {}
    async with client:
        found = await _gathered(
            {sub: partial(client.get_user, sub) for sub in wanted}, _NAMES_AT_ONCE
        )
    return {
        sub: name
        for sub, rep in found.items()
        if isinstance(rep, dict) and (name := _display_name(rep))
    }


# -- pages -----------------------------------------------------------------------------------


def _render(
    visit: Visit,
    template: str,
    *,
    status_code: int = status.HTTP_200_OK,
    names: Mapping[str, str] | None = None,
    **context: Any,
) -> HTMLResponse:
    request = visit.request
    known = dict(names or {})

    def person(sub: str | None) -> str:
        """After "by": German needs another case there than in a list."""
        if sub is None:
            return pgettext("after: by", "a person who is no longer known")
        if sub == visit.user.sub:
            return pgettext("after: by", "you")
        return known.get(sub) or pgettext(
            "after: by", "a person whose name your account may not see"
        )

    def listed(sub: str) -> str:
        if sub == visit.user.sub:
            return _("You")
        return known.get(sub) or _("A person whose name your account may not see")

    notice = request.session.pop(_NOTICE, None)
    shared: dict[str, Any] = {
        "notice": _notices().get(notice) if isinstance(notice, str) else None,
        "problem": None,
        "person": person,
        "listed": listed,
        "groups": sm.GROUPS,
        "group_titles": _group_titles(),
        "kind_titles": _kind_titles(),
        "group_notes": _group_notes(),
        "class_notes": _class_notes(),
        "class_title": class_title,
        "new_key": sm.new_key,
        "day": _day,
        "pk_lang": frame_language(i18n_runtime.locale_state().locale),
        "pk_csrf": get_csrf_token(request),
    }
    return _no_store(
        _templates.TemplateResponse(
            request,
            template,
            _ctx(request, visit.user, **{**shared, **context}),
            status_code=status_code,
        )
    )


def _state_page(visit: Visit, reason: str) -> HTMLResponse:
    code = {"off": 200, "company_off": 404, "teams_off": 404}.get(reason)
    if code is None:
        code = _REFUSALS[reason][0]  # type: ignore[index]
    return _render(
        visit,
        "memory.html",
        status_code=code,
        state=None if reason == "off" else _state(reason),
        off=reason == "off",
        overview=None,
    )


def _problem(refusal: sm.Refusal, *, deciding: bool = False) -> dict[str, Any]:
    text = _reason_text(refusal)
    if deciding and refusal.reason == "stale":
        text = _(
            "The entry changed after this change was proposed, so it can no longer be "
            "confirmed. Reject it and make the change again on the entry as it is now."
        )
    return {
        "reason": refusal.reason,
        "text": text,
        "tone": "warning" if refusal.reason in _WARNINGS else "error",
    }


def _shown(
    page: Callable[..., Awaitable[Response]],
) -> Callable[..., Awaitable[Response]]:
    """A page of the memory, or the state that stands in for it."""

    async def run(visit: Visit, *args: Any, **kwargs: Any) -> Response:
        if not sm.active(visit.settings.papaia_config_dir):
            return _state_page(visit, "off")
        try:
            return await page(visit, *args, **kwargs)
        except SwitchedOff as off:
            return _state_page(visit, off.state)
        except sm.Refusal as refusal:
            return _state_page(visit, refusal.reason)

    return run


@router.get(PAGE, response_class=HTMLResponse)
async def memory_page(visit: VisitDep) -> Response:
    """Company and teams with what waits; reading writes nothing."""
    return await _overview_page(visit)


@_shown
async def _overview_page(visit: Visit) -> Response:
    overview = await visit.ask(sm.overview)
    return _render(
        visit, "memory.html", state=None, off=False, overview=overview,
        teams=tree(overview.teams),
    )


@router.get(INBOX, response_class=HTMLResponse)
async def inbox_page(visit: VisitDep) -> Response:
    """Everything that waits, of the company and of every team."""
    return await _inbox_page(visit)


@_shown
async def _inbox_page(visit: Visit, refusal: sm.Refusal | None = None) -> Response:
    overview = await visit.ask(sm.overview)
    teams = {t.id: t for t in overview.teams}
    waiting = [sm.COMPANY] if overview.company_on and overview.company_waiting else []
    waiting += [t.id for t in overview.teams if t.waiting]
    read = await _gathered(
        {scope: partial(visit.ask, sm.read, scope) for scope in waiting[:_INBOX_SCOPES]}, _AT_ONCE
    )
    items: list[Waiting] = []
    unread: list[str] = []
    for scope in waiting[:_INBOX_SCOPES]:
        data, team = read[scope], teams.get(scope)
        if isinstance(data, sm.Scope):
            items += _waiting(data, team)
        else:
            unread.append(team.name if team else _("Company"))
    items.sort(key=lambda w: w.item.created_at)
    return _render(
        visit,
        "memory_inbox.html",
        status_code=_REFUSALS[refusal.reason][0] if refusal else status.HTTP_200_OK,
        names=await _names(visit, (w.item.sub for w in items)),
        problem=_problem(refusal, deciding=True) if refusal else None,
        overview=overview,
        ideas=[w for w in items if not w.is_change],
        changes=[w for w in items if w.is_change],
        unread=unread,
        further=[
            {"id": s, "name": teams[s].name} for s in waiting[_INBOX_SCOPES:] if s in teams
        ],
        back="inbox",
    )


@router.get(_SCOPE, response_class=HTMLResponse)
async def scope_page(scope: str, visit: VisitDep) -> Response:
    """The entries of the company or of a team, and what waits there."""
    return await _scope_page(visit, scope)


@_shown
async def _scope_page(visit: Visit, scope: str, refusal: sm.Refusal | None = None) -> Response:
    place = await _place(visit, scope)
    items = _waiting(place.data, place.team)
    editors = place.team.editors if place.team else ()
    return _render(
        visit,
        "memory_scope.html",
        status_code=_REFUSALS[refusal.reason][0] if refusal else status.HTTP_200_OK,
        names=await _names(visit, [*(w.item.sub for w in items), *editors]),
        problem=_problem(refusal, deciding=True) if refusal else None,
        place=place,
        waiting=items,
        changing={w.item.entry_id for w in items if w.item.entry_id},
        by_group={g: [e for e in place.data.entries if e.group == g] for g in sm.GROUPS},
        back="scope",
    )


# -- forms -----------------------------------------------------------------------------------


async def _form(request: Request, *allowed: str) -> dict[str, str]:
    """The fields of a form: the session's CSRF token, the form's own key and `allowed`, each
    once. Anything else was not sent by a page of the manager."""
    form = await request.form()
    token = form.get("pk_csrf")
    verify_csrf(request, token if isinstance(token, str) else None)
    fields: dict[str, str] = {}
    for name, value in form.multi_items():
        limit = _MAX_TYPED if name in ("text", "seen_text") else _MAX_FIELD
        if (
            name in fields
            or name not in ("pk_csrf", "key", *allowed)
            or not isinstance(value, str)
            or len(value) > limit
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_("Invalid value.")
            )
        fields[name] = value
    if not sm.ID.fullmatch(fields.get("key", "")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_("Invalid value.")
        )
    return fields


_TYPED = ("text", "group", "data_class", "seen_text", "seen_group", "seen_class")


@dataclass(frozen=True, slots=True)
class Draft:
    """A form for an entry: what was typed, and what it started from.

    `mode` is `new`, `edit` (an entry) or `accept` (the idea of a member); `item` the id of
    the entry or suggestion. The key stays with the form for as long as it asks for the same
    change."""

    mode: str
    text: str = ""
    group: str = "rule"
    data_class: str = "internal"
    item: str = ""
    etag: str = ""
    seen: sm.Content | None = None
    key: str = field(default_factory=sm.new_key)

    @classmethod
    def of(cls, mode: str, content: sm.Entry | sm.Suggestion) -> Draft:
        return cls(
            mode, content.text, content.group, content.data_class, content.id,
            content.etag if isinstance(content, sm.Entry) else "", content,
        )

    @classmethod
    def sent(cls, mode: str, form: Mapping[str, str], item: str = "") -> Draft:
        group, data_class = form.get("group", ""), form.get("data_class", "")
        seen = None
        if "seen_text" in form:
            origin = sm.fields_of(form.get("seen_group", ""), form.get("seen_class", ""))
            seen = sm.Content(text=form["seen_text"], **origin)
        return cls(
            mode, sm.one_line(form.get("text", "")), group, data_class, item,
            form.get("etag", ""), seen, form["key"],
        )

    def errors(self) -> dict[str, str]:
        """What the form can say without asking the service."""
        found = {}
        if not self.text:
            found["text"] = _("Enter the text of the entry.")
        elif len(self.text) > sm.MAX_TEXT:
            found["text"] = _(
                "The text has %(count)s characters; at most %(limit)s are possible."
            ) % {"count": len(self.text), "limit": sm.MAX_TEXT}
        if self.group not in sm.GROUPS:
            found["group"] = _("Choose one of the kinds.")
        if self.data_class not in sm.CLASSES:
            found["data_class"] = _("Choose one of the data classes.")
        return found

    def changes(self) -> dict[str, Any]:
        """What differs from what the person saw. Taken from the form alone, so sending it
        twice asks for the same; and a text that did not change is not checked again."""
        fields = sm.fields_of(self.group, self.data_class)
        if self.seen is None:
            return {"text": self.text, **fields}
        out: dict[str, Any] = {}
        if self.text != self.seen.text:
            out["text"] = self.text
        if self.group != self.seen.group:
            out |= {"kind": fields["kind"], "binding": fields["binding"]}
        if self.data_class != self.seen.data_class:
            out["data_class"] = self.data_class
        return out


# Where the link of an error leads: the field, or the first choice of a group.
_FIELD_IDS = {"text": "text", "group": "group-1", "data_class": "data_class-1"}


def _entry_page(
    visit: Visit,
    scope: str,
    draft: Draft,
    place: Place | None,
    *,
    errors: Mapping[str, str] | None = None,
    short: Mapping[str, str] | None = None,
    problem: Mapping[str, Any] | None = None,
    current: sm.Entry | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    team = place.team.name if place and place.team else None
    return _render(
        visit,
        "memory_entry.html",
        status_code=status_code,
        scope=scope,
        place=place,
        draft=draft,
        errors=dict(errors or {}),
        # The summary says what is wrong; what to do about it stands at the field.
        error_links=[
            {"id": _FIELD_IDS[name], "label": (short or {}).get(name, text)}
            for name, text in (errors or {}).items()
        ],
        problem=problem,
        current=current,
        also_waiting=place is not None
        and draft.mode == "edit"
        and any(s.entry_id == draft.item for s in place.data.suggestions),
        limit=sm.MAX_TEXT,
        source=sm.line_source(team) if place else None,
        model_line=sm.model_line(draft.text, team, binding=draft.group == "binding")
        if place and draft.text
        else "",
        group_choices=_choices(_kind_titles(), _group_notes()),
        class_choices=_choices({c: class_title(c) for c in sm.CLASSES}, _class_notes()),
    )


async def _refused_entry(
    visit: Visit, scope: str, draft: Draft, refusal: sm.Refusal
) -> HTMLResponse:
    """The form again, with everything typed and what stands in the way of it."""
    place = await _place_or_none(visit, scope)
    problem, errors = _problem(refusal), {}
    code = _REFUSALS[refusal.reason][0]
    current = None
    short = {"text": _topic_text(refusal.topic)} if refusal.reason == "topic" else {}
    if refusal.reason in ("text", "topic"):
        errors["text"] = problem["text"]
    for name, _code in refusal.fields if refusal.reason == "invalid" else ():
        if name == "text":
            errors["text"] = _("The service does not accept this text.")
        elif name in ("kind", "binding"):
            errors["group"] = _("Choose one of the kinds.")
        elif name == "data_class":
            errors["data_class"] = _("Choose one of the data classes.")
    if refusal.reason == "repeated_differently":
        draft = replace(draft, key=sm.new_key())
    if refusal.reason in ("stale", "gone") and place is not None:
        current = place.data.entry(draft.item) if draft.mode == "edit" else None
        if current is not None:
            draft = replace(draft, etag=current.etag, seen=current, key=sm.new_key())
        elif refusal.reason == "gone" or draft.mode == "edit":
            # Nothing is left to change: what was typed can still become an entry of its own.
            draft = replace(draft, mode="new", item="", etag="", seen=None, key=sm.new_key())
            problem["text"] = (
                _(
                    "Somebody decided on this suggestion or withdrew the entry in the meantime. "
                    "Nothing was saved. Your text is still here; save it as a new entry if it "
                    "is still needed."
                )
            )
    return _entry_page(
        visit, scope, draft, place,
        errors=errors, short=short, problem=problem, current=current, status_code=code,
    )  # fmt: skip


def _audit(
    visit: Visit, action: str, scope: str, item: str | None, result: str, **params: Any
) -> None:
    """One entry per attempt. The object is the entry's id; its text is nowhere in it."""
    write_audit_entry(
        visit.settings.papaia_config_dir,
        user=visit.user.preferred_username or visit.user.sub,
        action=f"memory.{action}",
        target=f"{scope}/{item}" if item else scope,
        params=params or None,
        result=result,
        object_ref={"type": "memory_entry", "id": item} if item else None,
    )


async def _change[T](
    visit: Visit, action: str, scope: str, item: str | None, call: Callable[[], Awaitable[T]],
    **params: Any,
) -> T:
    """Run one change and record it, whatever becomes of it."""
    try:
        outcome = await call()
    except sm.Refusal as refusal:
        _audit(visit, action, scope, item, _REFUSALS[refusal.reason][1], **params)
        raise
    if isinstance(outcome, sm.Written):
        if outcome.pending:
            params["waits"] = True
        item = item or outcome.id
    _audit(visit, action, scope, item, "ok", **params)
    return outcome


def _done(visit: Visit, notice: str, href: str) -> RedirectResponse:
    """Back to a page that can be reloaded without sending the form again."""
    visit.request.session[_NOTICE] = notice
    return RedirectResponse(href, status_code=status.HTTP_303_SEE_OTHER)


def _notice_of(written: sm.Written, notice: str) -> str:
    if written.repeated:
        return "repeated"
    return "waiting" if written.pending else notice


def _scope_href(scope: str) -> str:
    return f"{PAGE}/scopes/{scope}"


def _back(scope: str, form: Mapping[str, str]) -> str:
    return INBOX if form.get("back") == "inbox" else _scope_href(scope)


@router.get(_SCOPE + "/new", response_class=HTMLResponse)
async def new_page(scope: str, visit: VisitDep) -> Response:
    return await _new_page(visit, scope)


@_shown
async def _new_page(visit: Visit, scope: str) -> Response:
    group = visit.request.query_params.get("group", "")
    draft = Draft("new", group=group if group in sm.GROUPS else "rule")
    return _entry_page(visit, scope, draft, await _place(visit, scope))


@router.post(_SCOPE + "/new", response_class=HTMLResponse)
async def create_entry(scope: str, visit: VisitDep) -> Response:
    draft = Draft.sent("new", await _form(visit.request, "text", "group", "data_class"))
    if errors := draft.errors():
        return _entry_page(
            visit, scope, draft, await _place_or_none(visit, scope), errors=errors, status_code=422
        )
    try:
        written = await _change(
            visit, "entry_create", scope, None,
            lambda: visit.ask(sm.create, scope, draft.changes(), key=draft.key),
        )
    except sm.Refusal as refusal:
        return await _refused_entry(visit, scope, draft, refusal)
    return _done(visit, _notice_of(written, "created"), _scope_href(scope))


_ENTRY = _SCOPE + "/entries/{entry_id}"


@router.get(_ENTRY + "/edit", response_class=HTMLResponse)
async def edit_page(scope: str, entry_id: str, visit: VisitDep) -> Response:
    return await _edit_page(visit, scope, entry_id)


@_shown
async def _edit_page(visit: Visit, scope: str, entry_id: str) -> Response:
    place = await _place(visit, scope)
    entry = place.data.entry(entry_id)
    if entry is None:
        raise sm.Refusal("gone")
    return _entry_page(visit, scope, Draft.of("edit", entry), place)


@router.post(_ENTRY + "/edit", response_class=HTMLResponse)
async def update_entry(scope: str, entry_id: str, visit: VisitDep) -> Response:
    form = await _form(visit.request, *_TYPED, "etag")
    draft = Draft.sent("edit", form, entry_id)
    if errors := draft.errors():
        return _entry_page(
            visit, scope, draft, await _place_or_none(visit, scope), errors=errors, status_code=422
        )
    changes = draft.changes()
    if not changes:
        return _done(visit, "unchanged", _scope_href(scope))
    try:
        written = await _change(
            visit, "entry_update", scope, entry_id,
            lambda: visit.ask(
                sm.update, scope, entry_id, changes, key=draft.key, etag=draft.etag
            ),
        )
    except sm.Refusal as refusal:
        return await _refused_entry(visit, scope, draft, refusal)
    return _done(visit, _notice_of(written, "changed"), _scope_href(scope))


@router.post(_ENTRY + "/keep", response_class=HTMLResponse)
async def keep_entry(scope: str, entry_id: str, visit: VisitDep) -> Response:
    """An entry that came about by itself stays: saved as it is, by somebody."""
    form = await _form(visit.request, "etag", "key")
    try:
        written = await _change(
            visit, "entry_update", scope, entry_id,
            lambda: visit.ask(
                sm.update, scope, entry_id, {}, key=form.get("key", ""), etag=form.get("etag", "")
            ),
        )
    except sm.Refusal as refusal:
        return await _listed(visit, scope, form, refusal)
    return _done(visit, _notice_of(written, "changed"), _scope_href(scope))


@router.get(_ENTRY + "/history", response_class=HTMLResponse)
async def history_page(scope: str, entry_id: str, visit: VisitDep) -> Response:
    return await _history_page(visit, scope, entry_id)


@_shown
async def _history_page(visit: Visit, scope: str, entry_id: str) -> Response:
    place = await _place(visit, scope)
    versions = await visit.ask(sm.history, scope, entry_id)
    if not versions:
        raise sm.Refusal("gone")
    rows = []
    for index, version in enumerate(versions):
        before = versions[index + 1] if index + 1 < len(versions) else None
        parts = word_diff(before.text, version.text)[1] if before else [(version.text, False)]
        rows.append({"version": version, "before": before, "parts": parts})
    return _render(
        visit,
        "memory_history.html",
        names=await _names(
            visit, [sub for v in versions for sub in (v.author, v.approved_by)]
        ),
        place=place,
        rows=rows,
        current=place.data.entry(entry_id),
    )


# -- withdraw and reject: asked before it is done ----------------------------------------------


def _confirm_page(
    visit: Visit,
    place: Place,
    action: str,
    content: sm.Entry | Waiting,
    *,
    back: str,
    key: str | None = None,
    problem: Mapping[str, Any] | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return _render(
        visit,
        "memory_confirm.html",
        status_code=status_code,
        problem=problem,
        place=place,
        action=action,
        entry=content if isinstance(content, sm.Entry) else None,
        waiting=None if isinstance(content, sm.Entry) else content,
        key=key or sm.new_key(),
        back=back,
        back_href=INBOX if back == "inbox" else _scope_href(place.id),
    )


@router.get(_ENTRY + "/withdraw", response_class=HTMLResponse)
async def withdraw_page(scope: str, entry_id: str, visit: VisitDep) -> Response:
    return await _withdraw_page(visit, scope, entry_id)


@_shown
async def _withdraw_page(
    visit: Visit, scope: str, entry_id: str, refusal: sm.Refusal | None = None,
    key: str | None = None,
) -> Response:
    place = await _place(visit, scope)
    entry = place.data.entry(entry_id)
    if entry is None:
        raise refusal or sm.Refusal("gone")
    return _confirm_page(
        visit, place, "withdraw", entry, back="scope", key=key,
        problem=_problem(refusal) if refusal else None,
        status_code=_REFUSALS[refusal.reason][0] if refusal else status.HTTP_200_OK,
    )  # fmt: skip


@router.post(_ENTRY + "/withdraw", response_class=HTMLResponse)
async def withdraw_entry(scope: str, entry_id: str, visit: VisitDep) -> Response:
    form = await _form(visit.request, "etag")
    try:
        written = await _change(
            visit, "entry_withdraw", scope, entry_id,
            lambda: visit.ask(
                sm.withdraw, scope, entry_id, key=form["key"], etag=form.get("etag", "")
            ),
        )
    except sm.Refusal as refusal:
        # After a change by somebody else the question is a new one, with a key of its own.
        key = None if refusal.reason in ("stale", "repeated_differently") else form["key"]
        return await _withdraw_page(visit, scope, entry_id, refusal, key)
    return _done(visit, _notice_of(written, "withdrawn"), _scope_href(scope))


_SUGGESTION = _SCOPE + "/suggestions/{suggestion_id}"


async def _found(visit: Visit, scope: str, suggestion_id: str) -> tuple[Place, Waiting]:
    place = await _place(visit, scope)
    for waiting in _waiting(place.data, place.team):
        if waiting.item.id == suggestion_id:
            return place, waiting
    raise sm.Refusal("gone")


@router.get(_SUGGESTION + "/accept", response_class=HTMLResponse)
async def accept_page(scope: str, suggestion_id: str, visit: VisitDep) -> Response:
    """The idea of a member in the form of an entry, to change it before it is taken over."""
    return await _accept_page(visit, scope, suggestion_id)


@_shown
async def _accept_page(visit: Visit, scope: str, suggestion_id: str) -> Response:
    place, waiting = await _found(visit, scope, suggestion_id)
    if waiting.is_change:
        # A change is confirmed exactly as its author proposed it, or not at all.
        raise sm.Refusal("gone")
    return _entry_page(visit, scope, Draft.of("accept", waiting.item), place)


async def _listed(visit: Visit, scope: str, form: Mapping[str, str], refusal: sm.Refusal) -> (
    Response
):
    """The list the decision was made on, with why it did not go through."""
    if form.get("back") == "inbox":
        return await _inbox_page(visit, refusal)
    return await _scope_page(visit, scope, refusal)


@router.post(_SUGGESTION + "/accept", response_class=HTMLResponse)
async def accept_suggestion(scope: str, suggestion_id: str, visit: VisitDep) -> Response:
    """Take the idea of a member, changed or as it is, or confirm the change of another
    editor. papaia-memory refuses the confirmation of one's own change."""
    form = await _form(visit.request, *_TYPED, "etag", "back", "source")
    typed = "text" in form
    draft = Draft.sent("accept", form, suggestion_id) if typed else None
    if draft is not None and (errors := draft.errors()):
        return _entry_page(
            visit, scope, draft, await _place_or_none(visit, scope), errors=errors, status_code=422
        )
    changes = draft.changes() if draft is not None else {}
    try:
        written = await _change(
            visit, "suggestion_accept", scope, suggestion_id,
            lambda: visit.ask(sm.accept, scope, suggestion_id, changes, key=form["key"]),
            changed=bool(changes),
        )
    except sm.Refusal as refusal:
        if draft is not None:
            return await _refused_entry(visit, scope, draft, refusal)
        return await _listed(visit, scope, form, refusal)
    done = "approved" if form.get("source") == "change" else "accepted"
    return _done(visit, _notice_of(written, done), _back(scope, form))


@router.get(_SUGGESTION + "/reject", response_class=HTMLResponse)
async def reject_page(scope: str, suggestion_id: str, visit: VisitDep) -> Response:
    return await _reject_page(visit, scope, suggestion_id)


@_shown
async def _reject_page(visit: Visit, scope: str, suggestion_id: str) -> Response:
    place, waiting = await _found(visit, scope, suggestion_id)
    action = "take_back" if waiting.is_change and waiting.item.mine else "reject"
    back = "inbox" if visit.request.query_params.get("back") == "inbox" else "scope"
    return _confirm_page(visit, place, action, waiting, back=back)


@router.post(_SUGGESTION + "/reject", response_class=HTMLResponse)
async def reject_suggestion(scope: str, suggestion_id: str, visit: VisitDep) -> Response:
    form = await _form(visit.request, "back", "own")
    own = form.get("own") == "1"
    try:
        await _change(
            visit, "suggestion_reject", scope, suggestion_id,
            lambda: visit.ask(sm.reject, scope, suggestion_id, key=form["key"]),
        )
    except sm.Refusal as refusal:
        return await _listed(visit, scope, form, refusal)
    return _done(visit, "taken_back" if own else "rejected", _back(scope, form))


# -- who may edit a team ---------------------------------------------------------------------


def _member(paths: Sequence[str], team: sm.Team) -> bool:
    """Whether somebody in these groups belongs to the team: in it or in a group below it."""
    return any(path == team.path or path.startswith(team.path + "/") for path in paths)


async def _persons(
    client: KeycloakUsers, team: sm.Team, found: Mapping[str, Mapping[str, Any] | None]
) -> dict[str, Person]:
    groups = await _gathered(
        {sub: partial(client.group_paths, sub) for sub, rep in found.items() if rep},
        _NAMES_AT_ONCE,
    )
    persons = {}
    for sub, rep in found.items():
        if rep is None:
            persons[sub] = Person(sub, None)
            continue
        paths, username = groups.get(sub), rep.get("username")
        persons[sub] = Person(
            sub,
            _display_name(rep),
            sm.shown_name(username) if isinstance(username, str) else "",
            rep.get("enabled") is not False,
            _member(paths, team) if isinstance(paths, list) else None,
        )
    return persons


@router.get(_SCOPE + "/editors", response_class=HTMLResponse)
async def editors_page(scope: str, visit: VisitDep) -> Response:
    """Who may edit a team, and the search for somebody to name (`?q=`)."""
    return await _editors_page(visit, scope)


@_shown
async def _editors_page(
    visit: Visit, scope: str, problem: Mapping[str, Any] | None = None, code: int = 200
) -> Response:
    overview = await visit.ask(sm.overview)
    team = overview.team(scope)
    if team is None:
        if scope != sm.COMPANY and not overview.teams_on:
            raise SwitchedOff("teams_off")
        raise sm.Refusal("scope_gone")
    search = visit.request.query_params.get("q", "").strip()[:_MAX_SEARCH]
    named = {sub: Person(sub, None) for sub in team.editors}
    results: list[Person] | None = None
    failed = False
    client = visit.keycloak()
    if client is not None:
        async with client:
            reps = await _gathered(
                {sub: partial(client.get_user, sub) for sub in team.editors}, _NAMES_AT_ONCE
            )
            named = await _persons(
                client, team, {s: r if isinstance(r, dict) else None for s, r in reps.items()}
            )
            if search:
                try:
                    hits = await client.list_users(search=search, limit=_FOUND)
                    results = list((await _persons(
                        client,
                        team,
                        {str(h["id"]): h for h in hits
                         if isinstance(h.get("id"), str) and sm.SUB.fullmatch(h["id"])},
                    )).values())
                except KeycloakError:
                    failed = True
    return _render(
        visit,
        "memory_editors.html",
        status_code=code,
        problem=problem,
        team=team,
        named=[named[sub] for sub in team.editors],
        search=search,
        results=results,
        search_failed=failed,
        can_search=client is not None,
        full=len(team.editors) >= sm.MAX_EDITORS,
        max_editors=sm.MAX_EDITORS,
        stepped_up=stepped_up(visit.request),
        step_up_href=f"/auth/step-up?next={_scope_href(scope)}/editors",
        new_key=sm.new_key,
    )


async def _known_person(visit: Visit, sub: str) -> bool:
    """Whether the account exists and is active; only such a one gets the right."""
    client = visit.keycloak()
    if client is None or not sm.SUB.fullmatch(sub):
        return False
    async with client:
        try:
            rep = await client.get_user(sub)
        except KeycloakError:
            return False
    return rep.get("enabled") is not False


async def _editors_change(visit: Visit, scope: str, form: Mapping[str, str], add: bool) -> Response:
    person, href = form.get("person", ""), f"{_scope_href(scope)}/editors"
    action = "editor_add" if add else "editor_remove"
    # It goes into the audit log, which holds no free text.
    if not sm.SUB.fullmatch(person):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_("Invalid value.")
        )

    async def warn(text: str, code: int) -> Response:
        _audit(visit, action, scope, None, "refused")
        return await _editors_page(visit, scope, {"text": text, "tone": "warning"}, code)

    if add and not stepped_up(visit.request):
        return await warn(
            _("Confirm your sign-in first: naming somebody hands out a right."), 403
        )
    if add and not await _known_person(visit, person):
        return await warn(
            _("This account does not exist, is disabled or may not be looked up by you."), 422
        )

    async def change() -> str:
        # The service takes the whole list, so the list is read right before.
        team = (await visit.ask(sm.overview)).team(scope)
        if team is None:
            raise sm.Refusal("scope_gone")
        if (person in team.editors) == add:
            return "editor_there" if add else "editor_removed"
        if add and len(team.editors) >= sm.MAX_EDITORS:
            raise sm.Refusal("full")
        subs = [*team.editors, person] if add else [s for s in team.editors if s != person]
        await visit.ask(sm.name_editors, scope, subs, key=form["key"])
        return "editor_added" if add else "editor_removed"

    try:
        notice = await _change(visit, action, scope, None, change, person=person)
    except sm.Refusal as refusal:
        problem = _problem(refusal)
        if refusal.reason == "full":
            problem["text"] = _("At most %(count)s persons may edit a team.") % {
                "count": sm.MAX_EDITORS
            }
        elif refusal.reason == "repeated_differently":
            problem["text"] = _(
                "Somebody changed the list at the same moment. Look at it and try again."
            )
        return await _editors_page(visit, scope, problem, _REFUSALS[refusal.reason][0])
    return _done(visit, notice, href)


@router.post(_SCOPE + "/editors/add", response_class=HTMLResponse)
async def add_editor(scope: str, visit: VisitDep) -> Response:
    return await _editors_change(visit, scope, await _form(visit.request, "person"), True)


@router.post(_SCOPE + "/editors/remove", response_class=HTMLResponse)
async def remove_editor(scope: str, visit: VisitDep) -> Response:
    return await _editors_change(visit, scope, await _form(visit.request, "person"), False)
