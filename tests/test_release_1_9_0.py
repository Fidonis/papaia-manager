"""Release 1.9.0: one version everywhere it is written and a changelog entry for the module
changes of papAIa core 1.11.0 (#244, #245) and the uninstall dialog (#246).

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
VERSION = "1.9.0"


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


def test_the_package_is_version_1_9_0() -> None:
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


def test_the_changelog_has_a_dated_1_9_0_entry_above_1_8_1() -> None:
    text = _changelog()
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.8.1]")


def test_the_entry_names_the_workplace_and_the_audit_entries_of_a_module() -> None:
    added = _section(_entry(VERSION), "Added")
    for needle in ("#245", "`papaia-work`", "`/audit?module=<id>`", "`/audit/modules/<id>`",
                   "`MANAGER_AUDITOR_ROLE`", "`audit.module_view`", "`admin_url`"):
        assert needle in added, needle


def test_the_entry_names_the_chat_switch_and_my_area() -> None:
    changed = _section(_entry(VERSION), "Changed")
    for needle in ("#244", "`setup --enable-librechat`", "`--enable-me`", "`PURGE_MODULES`"):
        assert needle in changed, needle


def test_the_entry_names_the_uninstall_dialog() -> None:
    fixed = _section(_entry(VERSION), "Fixed")
    for needle in ("#246", "Fidonis/papaia#523", "`addons/<name>/`", "`papaia/VERSION`",
                   "`--purge-data`"):
        assert needle in fixed, needle


def test_the_entry_says_what_it_needs_and_how_to_upgrade() -> None:
    notes = _section(_entry(VERSION), "Notes")
    assert "papAIa core 1.11.0" in notes
    assert "papaia-ctl upgrade --version=1.11.0" in notes


def test_the_manager_still_warns_below_core_1_10_0() -> None:
    assert papaia_lib.SUPPORTED_CORE_MIN == (1, 10, 0)
