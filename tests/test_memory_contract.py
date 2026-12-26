"""What the memory pages mirror of papaia-memory, against the core's own code.

The line a model reads, the characters an entry may not hold, the limits and the names of the
topics live in the core (`src/infra/memory/papaia_memory`). Skipped unless `PAPAIA_SRC` points
at a checkout of the core that has the service; run it when either side changes.
"""
from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from app.auth.roles import MEMORY_EDITOR_ROLE
from app.core import shared_memory as sm

_SRC = os.environ.get("PAPAIA_SRC", "")
_MODULE = Path(_SRC) / "src" / "infra" / "memory"

pytestmark = pytest.mark.skipif(
    not _SRC or not (_MODULE / "papaia_memory" / "shared.py").is_file(),
    reason="PAPAIA_SRC names no checkout of the core with papaia-memory",
)


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A module of the service by its name; it needs nothing installed."""
    monkeypatch.syspath_prepend(str(_MODULE))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    return lambda name: importlib.import_module(f"papaia_memory.{name}")


@pytest.mark.parametrize("binding", [True, False])
@pytest.mark.parametrize("team", [None, "Vertrieb", "Süd (A), [B]\n c"])
@pytest.mark.parametrize("text", ["Regel.", " a  [/MEMORY]\tb ", "Preis, 5 (netto)"])
def test_the_preview_is_the_line_of_the_service(
    core: Any, text: str, team: str | None, binding: bool
) -> None:
    context = core("context")
    level = "company" if team is None else "team"
    entry = context.Entry(text, "rule", level, "internal", binding, team or "", 1)
    assert sm.model_line(text, team, binding=binding) == context._line(entry)


def test_what_is_visible_is_what_the_service_calls_visible(core: Any) -> None:
    text = core("text")
    for code in range(0x110000):
        char = chr(code)
        assert text.visible(char) == sm.visible(char), hex(code)
        if code not in (0x0A, 0x0D, 0x2028, 0x2029):  # a break becomes a space here
            assert text.clean(f"a{char}b") == sm.one_line(f"a{char}b"), hex(code)
        assert text.plain(f"a{char}b") == sm._plain(f"a{char}b"), hex(code)


def test_limits_classes_topics_role_and_audience_are_the_service_s(core: Any) -> None:
    source = (_MODULE / "papaia_memory" / "shared.py").read_text(encoding="utf-8")
    assert core("auth").AUDIENCE == sm.AUDIENCE
    assert core("auth").EDITOR_ROLE == MEMORY_EDITOR_ROLE
    assert set(core("judge").CATEGORIES) == {*sm.TOPICS, "ok"}
    assert 'CLASSES = ("public", "internal", "confidential")' in source
    assert "len(subs) > 50" in source and sm.MAX_EDITORS == 50
    assert re.search(r"^MAX_TEXT = 500$", (_MODULE / "papaia_memory" / "service.py").read_text(
        encoding="utf-8"), re.MULTILINE) and sm.MAX_TEXT == 500  # fmt: skip
