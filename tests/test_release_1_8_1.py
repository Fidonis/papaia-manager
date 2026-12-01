"""Release 1.8.1: one version everywhere it is written and a changelog entry for the fix of
the add-on Compose project (#241), which papAIa core 1.10.0 records, and for the dependencies
raised for known vulnerabilities.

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
VERSION = "1.8.1"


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


def test_the_package_is_version_1_8_1() -> None:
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


def test_the_changelog_has_a_dated_1_8_1_entry_above_1_8_0() -> None:
    text = _changelog()
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.8.0]")


def test_the_entry_names_the_fix_of_the_add_on_project() -> None:
    fixed = _section(_entry(VERSION), "Fixed")
    for needle in ("#241", "Fidonis/papaia#464", "`project`", "`deployment.yaml`",
                   "`deploy/papaia-addon`", "add-ons are unchanged"):
        assert needle in fixed, needle


def test_the_entry_names_the_dependencies_raised_for_known_vulnerabilities() -> None:
    security = _section(_entry(VERSION), "Security")
    for needle in ("`cryptography` 50.0.2", "CVE-2026-69247", "`pyasn1` 0.6.5",
                   "CVE-2026-119194", "CVE-2026-78661"):
        assert needle in security, needle


def test_the_lock_holds_the_versions_the_entry_names() -> None:
    lock = (ROOT / "src" / "uv.lock").read_text(encoding="utf-8")
    for name, version in (("cryptography", "50.0.2"), ("pyasn1", "0.6.5")):
        entry = re.search(rf'\[\[package\]\]\nname = "{name}"\nversion = "([^"]+)"', lock)
        assert entry is not None, name
        assert entry.group(1) == version, name


def test_the_entry_says_what_it_needs_and_how_to_upgrade() -> None:
    notes = _section(_entry(VERSION), "Notes")
    assert "papAIa core 1.10.0" in notes
    assert "papaia-ctl upgrade --version=1.10.0" in notes


def test_the_manager_still_warns_below_core_1_10_0() -> None:
    assert papaia_lib.SUPPORTED_CORE_MIN == (1, 10, 0)
