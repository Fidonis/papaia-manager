"""Release 1.11.0: one version everywhere it is written and a changelog entry for the checks of
an add-on, the workplace and the left-out modules on the Modules page, and the proxy nodes of a
module start (#281, #286, #287, #279).

The tag itself is not part of the tree; these tests pin what the tag has to agree with: the
package version (which the image label and the release take), the lock file and the German
catalogue's header.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

from app.core import papaia_lib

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


def test_the_package_is_version_1_11_0() -> None:
    project = tomllib.loads((ROOT / "src" / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == VERSION


def test_the_lock_file_names_the_same_version() -> None:
    lock = (ROOT / "src" / "uv.lock").read_text(encoding="utf-8")
    entry = re.search(r'\[\[package\]\]\nname = "papaia-manager"\nversion = "([^"]+)"', lock)
    assert entry is not None
    assert entry.group(1) == VERSION


def test_the_german_catalogue_names_the_same_version() -> None:
    po = (ROOT / "src" / "app" / "locale" / "de" / "LC_MESSAGES" / "messages.po")
    assert f'"Project-Id-Version: papaia-manager {VERSION}\\n"' in po.read_text(encoding="utf-8")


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


def test_the_manager_still_warns_below_core_1_10_0() -> None:
    assert papaia_lib.SUPPORTED_CORE_MIN == (1, 10, 0)
