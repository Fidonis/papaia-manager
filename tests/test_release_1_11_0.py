"""Release 1.11.0: a changelog entry for the checks of an add-on, the workplace and the left-out
modules on the Modules page, and the proxy nodes of a module start (#281, #286, #287, #279).

The version written in the package, the lock file and the German catalogue is the current
release's, which `test_release_1_12_0.py` pins.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.11.0"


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


def test_the_changelog_has_a_dated_1_11_0_entry_above_1_10_0() -> None:
    text = _changelog()
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.10.0]")


def test_the_entry_names_the_checks_of_an_add_on() -> None:
    added = _section(_entry(VERSION), "Added")
    for needle in ("#281", "#280", "`$PAPAIA_CONFIG_DIR/platform/checks.json`", "`papaia.checks/1`",
                   "Fidonis/papaia#699", "2 MiB", "1 KiB", "30 minutes",
                   "`papaia-ctl checks timer status`", "`app.core.addon_checks`"):
        assert needle in added, needle


def test_the_entry_names_the_modules_page_and_the_proxy_nodes() -> None:
    fixed = _section(_entry(VERSION), "Fixed")
    for needle in ("#286", "#284", "`papaia-work`", "`core:work`", "`WORK_PUBLIC_URL`",
                   "#287", "#285", "`--accept-unlisted-images`", "`listed_in`",
                   "#279", "#258", "Fidonis/papaia#614", "`topology.ingress`", "`nodes_of`"):
        assert needle in fixed, needle


def test_the_entry_says_what_it_needs_how_to_upgrade_and_what_is_known() -> None:
    notes = _section(_entry(VERSION), "Notes")
    assert "papAIa core 1.13.0" in notes
    assert "papaia-ctl upgrade --version=1.13.0" in notes
    assert "**Known issue:**" in notes
    assert "`golang.org/x/net`" in notes
