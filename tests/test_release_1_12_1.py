"""Release 1.12.1: a changelog entry for the page "Data subject requests" that lets a requester
named twice confirm alone while `approvals.four_eyes` is off (#310).

The version written in the package, the lock file and the German catalogue is the current
release's, which `test_release_1_13_0.py` pins.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.12.1"


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_changelog_has_a_dated_1_12_1_entry_above_1_12_0() -> None:
    text = _changelog()
    assert re.search(rf"^## \[{re.escape(VERSION)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", text, re.M)
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.12.0]")


def test_the_entry_names_the_page_and_the_setting() -> None:
    text = _changelog()
    entry = text[text.index(f"## [{VERSION}]"):text.index("## [1.12.0]")]
    for needle in ("Data subject requests", "`approvals.four_eyes`", "`can_confirm`",
                   "papAIa core 1.13.0"):
        assert needle in entry, needle
