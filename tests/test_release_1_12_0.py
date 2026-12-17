"""Release 1.12.0: a changelog entry for the shell the
modules share (kit 0.4.0), its cookies, and a core upgraded in place under the same timestamp
(#293, #290, #295).

The version written in the package, the lock file and the German catalogue is the current
release's, which `test_release_1_12_1.py` pins.
"""
from __future__ import annotations

import re
from pathlib import Path

from app.core import papaia_lib

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.12.0"


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def _entry(version: str) -> str:
    """The changelog entry of `version`, up to the next entry."""
    text = _changelog()
    start = re.search(rf"^## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", text, re.M)
    assert start is not None, f"no entry [{version}] with a date"
    following = re.search(r"^## \[", text[start.end():], re.M)
    end = start.end() + following.start() if following else len(text)
    return text[start.end():end]


def _section(entry: str, heading: str) -> str:
    start = re.search(rf"^### {re.escape(heading)}$", entry, re.M)
    assert start is not None, f"no section '### {heading}'"
    following = re.search(r"^### ", entry[start.end():], re.M)
    end = start.end() + following.start() if following else len(entry)
    return entry[start.end():end]


def test_the_changelog_has_a_dated_1_12_0_entry_above_1_11_0() -> None:
    text = _changelog()
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.11.0]")


def test_the_entry_names_the_shared_shell_and_its_cookies() -> None:
    changed = _section(_entry(VERSION), "Changed")
    for needle in ("papaia-kit 0.4.0", "`PREFS_COOKIE_DOMAIN`", "`pk_sidebar`", "`pk_ui`",
                   "add-on API 25"):
        assert needle in changed, needle


def test_the_entry_names_the_core_upgraded_in_place() -> None:
    assert "upgraded in place under the same timestamp" in _section(_entry(VERSION), "Fixed")


def test_the_entry_says_what_it_needs_how_to_upgrade_and_what_is_known() -> None:
    notes = _section(_entry(VERSION), "Notes")
    for needle in ("papAIa core 1.14.0", "papaia-ctl upgrade --version=1.14.0",
                   "`PREFS_COOKIE_DOMAIN`", "0.3.0 and papaia-work 0.4.0", "**Known issue:**",
                   "`golang.org/x/net`"):
        assert needle in notes, needle


def test_the_manager_still_warns_below_core_1_10_0() -> None:
    assert papaia_lib.SUPPORTED_CORE_MIN == (1, 10, 0)
