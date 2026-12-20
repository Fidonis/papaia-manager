"""The ingester's way out through papaia-egress: the refusal of a run and the allow list after
a save (app.core.ingest.egress)."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import get_settings
from app.core import ctl
from app.core.ingest import egress
from app.core.ingest.runs import RunView

NOT_ALLOWED = (
    "egress_refused: not_allowed nas.firma.local:445: the host is not on the ingester's allow "
    "list; after a source was added or changed, the operator runs 'papaia-ctl rag egress' (or "
    "starts the stack again)"
)
BLOCKED = (
    "egress_refused: blocked_address 192.168.10.30:445: the host has an internal address; the "
    "operator opens it for the source papaia-rag in security/egress-internal-targets.yaml, then "
    "runs 'papaia-ctl rag egress'"
)


def _view(error: str | None) -> RunView:
    return RunView(
        run_id="r1", job_id="fileserver", mode="upsert", status="failed", label="Failed",
        active=False, started_at="2026-12-20T10:00:00+00:00",
        finished_at="2026-12-20T10:00:05+00:00", error=error, counters={},
        sync_status="failed",
    )


def test_a_refused_run_names_reason_and_target() -> None:
    refused = egress.refusal(NOT_ALLOWED)
    assert refused == egress.Refusal("not_allowed", "nas.firma.local", 445)
    assert refused.target == "nas.firma.local:445" and not refused.internal
    blocked = egress.refusal(BLOCKED)
    assert blocked is not None and blocked.internal
    assert blocked.single_range == "192.168.10.30/32" and blocked.address
    named = egress.refusal(BLOCKED.replace("192.168.10.30", "nas.firma.local"))
    assert named is not None and named.internal and not named.address


def test_the_entry_name_is_one_the_core_accepts() -> None:
    import re

    core_name = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")  # lib/egress.py _NAME_RE
    for job_id in ("fileserver", "Fileserver Team/2", "x" * 200, "--"):
        assert core_name.match(egress.entry_name(job_id)), job_id


def test_other_errors_are_no_refusal() -> None:
    for error in (None, "", "sync failed with exit code 1", "full_scope: collection would drop"):
        assert egress.refusal(error) is None
    assert _view("sync failed with exit code 1").egress_refusal is None
    assert _view(NOT_ALLOWED).egress_refusal is not None


@pytest.fixture
def settings(tmp_path: Path):
    get_settings.cache_clear()
    workspace = tmp_path / "workspace"
    lib = workspace / "papaia" / "tools" / "lib"
    lib.mkdir(parents=True)
    (lib / "rag_network.py").write_text("")
    yield get_settings().model_copy(update={
        "papaia_workspace_dir": str(workspace), "papaia_config_dir": str(tmp_path / "config"),
    })
    get_settings.cache_clear()


async def test_a_core_without_the_sealed_networks_needs_nothing(tmp_path: Path) -> None:
    get_settings.cache_clear()
    plain = get_settings().model_copy(update={"papaia_workspace_dir": str(tmp_path)})
    assert await egress.follow_catalog(plain) == egress.Followed(None)
    get_settings.cache_clear()


async def test_the_list_is_rendered_again_after_a_write(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    async def fake(**kwargs: object) -> tuple[int, str, str]:
        calls.append(kwargs)
        return 0, "RAG ingester may reach: nas.firma.local:445\n", ""

    monkeypatch.setattr(ctl, "run_rag_egress", fake)
    assert await egress.follow_catalog(settings) == egress.Followed(True)
    assert calls == [{
        "workspace_dir": settings.papaia_workspace_dir,
        "config_dir": settings.papaia_config_dir,
    }]


async def test_sources_the_proxy_cannot_pass_are_named(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(**_kwargs: object) -> tuple[int, str, str]:
        return 0, "", "WARNING: old (webdav) is reached over http, the proxy tunnels https only\n"

    monkeypatch.setattr(ctl, "run_rag_egress", fake)
    followed = await egress.follow_catalog(settings)
    assert followed.done is True
    assert "old (webdav) is reached over http" in followed.note


@pytest.mark.parametrize(
    "outcome", [(3, "", "ERROR: egress: bad"), ctl.CtlError("gone", exit_code=1)]
)
async def test_a_render_that_fails_names_the_command(
    settings, monkeypatch: pytest.MonkeyPatch, outcome: object
) -> None:
    async def fake(**_kwargs: object) -> tuple[int, str, str]:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome  # type: ignore[return-value]

    monkeypatch.setattr(ctl, "run_rag_egress", fake)
    followed = await egress.follow_catalog(settings)
    assert followed.done is False
    assert egress.COMMAND in followed.note
    # After a delete the list is wider than the catalog until the operator renders it.
    removed = await egress.follow_catalog(settings, removed=True)
    assert removed.done is False
    assert egress.COMMAND in removed.note and "removed source" in removed.note
    assert removed.note != followed.note


async def test_an_older_core_without_the_command_needs_nothing(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake(**_kwargs: object) -> tuple[int, str, str]:
        return 2, "", "lib.cli: error: argument command: invalid choice: 'rag-egress'"

    monkeypatch.setattr(ctl, "run_rag_egress", fake)
    assert await egress.follow_catalog(settings) == egress.Followed(None)


async def test_the_runner_is_the_allowlisted_command(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    async def fake_run_py(**kwargs: object) -> tuple[int, str, str]:
        seen.update(kwargs)
        return 0, "", ""

    monkeypatch.setattr(ctl, "_run_py", fake_run_py)
    await ctl.run_rag_egress(workspace_dir="/w", config_dir="/c")
    assert seen["command"] == "rag-egress" and "extra_flags" not in seen
    assert "rag-egress" in ctl.ALLOWED_PY_WRITE_COMMANDS
