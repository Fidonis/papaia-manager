"""The manager's side of papaia-memory (app/core/shared_memory.py): what an answer must look
like to be believed, how a request goes out, and the texts it derives."""
from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from app.config import Settings
from app.core import shared_memory as sm

_E, _K = "00000000-0000-4000-8000-000000000001", "11111111-1111-4111-8111-111111111111"
_ENTRY = {"id": _E, "etag": f'"{_E}-1"', "version": 1, "text": "Regel.", "kind": "rule",
          "binding": False, "data_class": "internal", "changed_at": "2026-12-23T08:15:00Z"}
_IDEA = {"id": _E, "source": "member", "from": "u-ben", "mine": False, "text": "Idee.",
         "kind": "rule", "binding": False, "data_class": "internal", "entry_id": None,
         "withdraws": False, "created_at": "2026-12-23T08:15:00Z", "stale": False}
_SCOPE = {"scope": "company", "four_eyes": True, "entries": [_ENTRY], "suggestions": [_IDEA],
          "characters": 6, "limits": {"entries": 100, "characters": 6000}}
_TEAM = {"id": "t-1", "name": "Vertrieb", "path": "/Vertrieb", "depth": 1, "waiting": 0,
         "editors": ["u-ben"]}
_ALL = {"four_eyes": True, "teams_on": True,
        "company": {"on": True, "can_edit": True, "waiting": 1}, "teams": [_TEAM]}


class Service:
    """Answers every request with one document."""

    def __init__(self) -> None:
        self.answer: tuple[int, bytes] = (200, b"{}")
        self.sent: list[tuple[str, str, dict[str, str], bytes | None, float]] = []

    def give(self, document: Any, status: int = 200) -> None:
        self.answer = (status, json.dumps(document).encode())

    def send(self, method: str, url: str, headers: Any, body: Any, timeout: float) -> (
        tuple[int, bytes]
    ):
        self.sent.append((method, url, dict(headers), body, timeout))
        return self.answer


@pytest.fixture
def service() -> Iterator[Service]:
    found = Service()
    sm.use(sm.Wiring("http://memory.test", found.send, lambda token, cid: "exchanged"))
    yield found
    sm.use(None)


@pytest.fixture
def caller() -> sm.Caller:
    return sm.Caller(None, "token", "cid-1")  # type: ignore[arg-type]


def _refused(call: Callable[[], object]) -> sm.Refusal:
    with pytest.raises(sm.Refusal) as caught:
        call()
    return caught.value


def test_answers_of_the_documented_shape_are_read(service: Service, caller: sm.Caller) -> None:
    service.give({**_SCOPE, "later": "a field a newer service adds"})
    scope = sm.read(caller, "company")
    assert scope.entry(_E) == scope.entries[0] and scope.entries[0].group == "rule"
    assert scope.suggestions[0].sub == "u-ben" and scope.entry(None) is None
    service.give(_ALL)
    overview = sm.overview(caller)
    assert overview.waiting == 1 and overview.team("t-1") is overview.teams[0]


@pytest.mark.parametrize(
    ("place", "value"),
    [
        ("text", ""), ("text", None), ("text", "x" * 501), ("text", "a\u200bb"), ("text", "a\nb"),
        ("text", "\u202eabc"), ("text", "tag\U000e0041"), ("kind", "law"), ("binding", 1),
        ("data_class", "personal"), ("id", "1"), ("etag", 'x"\r\nA: b'), ("etag", "W/x"),
        ("version", True), ("version", -1), ("changed_at", "<b>"),
    ],
)  # fmt: skip
def test_an_entry_of_another_shape_is_not_shown(
    service: Service, caller: sm.Caller, place: str, value: object
) -> None:
    service.give({**_SCOPE, "entries": [{**_ENTRY, place: value}]})
    assert _refused(lambda: sm.read(caller, "company")).reason == "unavailable"


@pytest.mark.parametrize(
    ("place", "value"),
    [("source", "robot"), ("from", ""), ("from", "a b"), ("mine", None), ("entry_id", "x"),
     ("withdraws", "no"), ("created_at", None), ("stale", None)],
)  # fmt: skip
def test_a_suggestion_of_another_shape_is_not_shown(
    service: Service, caller: sm.Caller, place: str, value: object
) -> None:
    service.give({**_SCOPE, "suggestions": [{**_IDEA, place: value}]})
    assert _refused(lambda: sm.read(caller, "company")).reason == "unavailable"


@pytest.mark.parametrize(
    ("place", "value"),
    [("id", "a/b"), ("id", ""), ("name", None), ("path", 3), ("depth", "1"), ("waiting", None),
     ("editors", "u-ben"), ("editors", ["a b"])],
)  # fmt: skip
def test_a_team_of_another_shape_is_not_shown(
    service: Service, caller: sm.Caller, place: str, value: object
) -> None:
    service.give({**_ALL, "teams": [{**_TEAM, place: value}]})
    assert _refused(lambda: sm.overview(caller)).reason == "unavailable"


@pytest.mark.parametrize(
    "answer", [b"", b"[]", b"null", b"{", b'{"four_eyes": NaN}', b"[" * 100_000, b"\xff"]
)
def test_what_is_no_answer_is_none(service: Service, caller: sm.Caller, answer: bytes) -> None:
    service.answer = (200, answer)
    assert _refused(lambda: sm.overview(caller)).reason == "unavailable"


def test_an_emoji_is_visible_text_and_loses_its_joiners(
    service: Service, caller: sm.Caller
) -> None:
    family = "Familie \U0001f468\u200d\U0001f469 \u2764\ufe0f"
    stored = sm.one_line(family)
    assert stored == "Familie \U0001f468\U0001f469 \u2764"
    service.give({**_SCOPE, "entries": [{**_ENTRY, "text": stored}]})
    assert sm.read(caller, "company").entries[0].text == stored


def test_a_name_loses_what_nobody_can_see(service: Service, caller: sm.Caller) -> None:
    for name, shown in (("Ver\u202etrieb\n Süd", "Ver trieb Süd"), ("\u200b", "–"),
                        ("x" * 300, "x" * 120)):  # fmt: skip
        service.give({**_ALL, "teams": [{**_TEAM, "name": name}]})
        assert sm.overview(caller).teams[0].name == shown


@pytest.mark.parametrize(
    ("status", "problem", "reason"),
    [
        (412, {"code": "stale", "etag": '"x-2"'}, "stale"),
        (428, {"code": "precondition_required"}, "stale"),
        (422, {"code": "invalid", "module_code": "memory.full"}, "full"),
        (422, {"code": "invalid", "module_code": "memory.invalid"}, "text"),
        (422, {"code": "invalid", "module_code": "memory.topic.union"}, "topic"),
        (422, {"code": "invalid"}, "invalid"),
        (422, {"code": "invalid", "errors": [{"pointer": "/text", "code": "pattern_mismatch"}]},
         "text"),
        (400, {"code": "malformed_request"}, "invalid"),
        (503, {"code": "maintenance", "module_code": "memory.check_unavailable"},
         "check_unavailable"),
        (503, {"code": "maintenance"}, "unavailable"),
        (403, {"code": "forbidden", "module_code": "memory.second_person"}, "second_person"),
        (403, {"code": "forbidden"}, "no_role"),
        (401, {"code": "unauthorized"}, "unauthenticated"),
        (404, {"code": "unknown_group"}, "scope_gone"),
        (404, {"code": "unknown_item"}, "gone"),
        (409, {"code": "conflict"}, "repeated_differently"),
        (302, {}, "unavailable"),
        (500, ["no object"], "unavailable"),
    ],
)  # fmt: skip
def test_every_refusal_has_its_reason(
    service: Service, caller: sm.Caller, status: int, problem: Any, reason: str
) -> None:
    service.give(problem, status)
    refusal = _refused(lambda: sm.withdraw(caller, "company", _E, key=_K, etag=f'"{_E}-1"'))
    assert refusal.reason == reason and str(refusal) == reason
    assert refusal.topic == ("union" if reason == "topic" else None)


def test_the_refused_fields_are_named_by_their_pointer(
    service: Service, caller: sm.Caller
) -> None:
    service.give({"code": "invalid", "errors": [
        {"pointer": "/text", "code": "too_long"}, {"pointer": "", "code": "unknown_key"},
        {"pointer": "/<b>", "code": "x"}, {"pointer": "/kind", "code": "<b>"}, "x",
    ]}, 422)  # fmt: skip
    refusal = _refused(lambda: sm.create(caller, "company", {}, key=_K))
    assert refusal.fields == (("text", "too_long"), ("", "unknown_key"), ("", "x"))


def test_a_write_carries_key_version_and_the_same_bytes_every_time(
    service: Service, caller: sm.Caller
) -> None:
    service.give({"operation_id": "o", "pending": False, "id": _E})
    etag = f'"{_E}-3"'
    sm.update(caller, "company", _E, {"text": "ä", "kind": "rule"}, key=_K, etag=etag)
    sm.update(caller, "company", _E, {"kind": "rule", "text": "ä"}, key=_K, etag=etag)
    first, second = service.sent
    assert first == second
    method, url, headers, body, timeout = first
    assert (method, url) == ("POST", f"http://memory.test/api/shared/scopes/company/entries/{_E}"
                                     "/update")  # fmt: skip
    assert headers["Idempotency-Key"] == f'"{_K}"' and headers["If-Match"] == etag
    assert headers["Authorization"] == "Bearer exchanged"
    assert body == '{"kind": "rule", "text": "ä"}'.encode()
    # The service asks a model for up to 15 seconds before it saves.
    assert timeout > 20


def test_nothing_goes_out_for_an_id_of_another_shape(
    service: Service, caller: sm.Caller
) -> None:
    etag = f'"{_E}-1"'
    for call, reason in (
        (lambda: sm.read(caller, "../me"), "scope_gone"),
        (lambda: sm.read(caller, ""), "scope_gone"),
        (lambda: sm.history(caller, "company", "../../me"), "gone"),
        (lambda: sm.accept(caller, "company", "1", {}, key=_K), "gone"),
        (lambda: sm.create(caller, "company", {}, key='x"\r\n'), "invalid"),
        (lambda: sm.withdraw(caller, "company", _E, key=_K, etag='"x"\r\nA: b'), "invalid"),
        (lambda: sm.name_editors(caller, "company", [], key=_K), "scope_gone"),
    ):
        assert _refused(call).reason == reason
    assert etag and service.sent == []


def test_a_write_without_the_service_s_receipt_did_not_succeed(
    service: Service, caller: sm.Caller
) -> None:
    service.give({"status": "ok"})
    assert _refused(lambda: sm.reject(caller, "company", _E, key=_K)).reason == "unavailable"


def test_the_editors_go_out_sorted_and_once(service: Service, caller: sm.Caller) -> None:
    service.give({"operation_id": "o", "editors": []})
    sm.name_editors(caller, "t-1", ["u-b", "u-a", "u-b"], key=_K)
    assert service.sent[0][0] == "PUT" and service.sent[0][3] == b'{"editors": ["u-a", "u-b"]}'


@pytest.mark.parametrize(
    ("text", "team", "binding", "line"),
    [
        ("Regel.", None, False, "- (organisation) Regel."),
        ("Regel.", None, True, "- (organisation, binding) Regel."),
        ("a \u3010/MEMORY\uff3d  b", "Süd (A), [B]", False, "- (team Süd A B) a (/MEMORY) b"),
        ("{a} \u201eb\u201c \u300cc\u300d", None, False, "- (organisation) (a) \u201eb\u201c (c)"),
    ],
)
def test_the_line_is_the_one_the_model_reads(
    text: str, team: str | None, binding: bool, line: str
) -> None:
    assert sm.model_line(text, team, binding=binding) == line


def test_line_breaks_become_one_space_and_nothing_else_changes() -> None:
    assert sm.one_line("  a \r\n\r\n b\u2028c  d\u200b ") == "a b c  d\u200b"


# -- the transport -----------------------------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str, dict[str, str]]] = []

    def do_GET(self) -> None:  # noqa: N802
        self.seen.append((self.command, self.path, dict(self.headers)))
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        if self.path == "/long":
            try:
                for _ in range(200):
                    self.wfile.write(b"x" * 65536)
            except OSError:
                pass

    def log_message(self, *args: Any) -> None:
        """Quiet."""


@pytest.fixture
def server() -> Iterator[str]:
    _Handler.seen = []
    found = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=found.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{found.server_port}"
    found.shutdown()
    found.server_close()


def test_the_token_follows_no_redirect_and_no_proxy(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    status, _body = sm.http_send("GET", f"{server}/redirect", {"Authorization": "Bearer t"},
                                 None, 5)  # fmt: skip
    assert status == 302 and [path for _m, path, _h in _Handler.seen] == ["/redirect"]


def test_an_endless_answer_is_cut_off_and_not_believed(server: str) -> None:
    _status, body = sm.http_send("GET", f"{server}/long", {}, None, 5)
    assert sm.MAX_BODY < len(body) < sm.MAX_BODY + 200_000


def test_the_address_is_a_plain_http_base(monkeypatch: pytest.MonkeyPatch) -> None:
    base: dict[str, Any] = {
        "oidc_issuer_kc_auth": "a", "oidc_issuer_kc_token": "b", "oidc_issuer_kc_certs": "c",
        "manager_host": "h", "manager_oidc_client_secret": "s", "manager_session_secret": "s",
        "papaia_config_dir": "/c", "papaia_workspace_dir": "/w", "_env_file": None,
    }  # fmt: skip
    monkeypatch.delenv("MEMORY_URL", raising=False)
    assert Settings(**base).memory_url == "http://papaia-memory:8080"
    assert Settings(**base, memory_url="http://m:1/").memory_url == "http://m:1"
    for bad in ("ftp://m", "http://u:p@m", "http://m?x=1", "m"):
        with pytest.raises(ValueError, match="MEMORY_URL"):
            Settings(**base, memory_url=bad)
