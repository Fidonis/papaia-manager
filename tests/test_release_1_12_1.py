"""Release 1.12.1: one version everywhere it is written and a changelog entry for the page
"Data subject requests" that lets a requester named twice confirm alone while
`approvals.four_eyes` is off (#310).

The tag itself is not part of the tree; these tests pin what the tag has to agree with: the
package version (which the image label and the release take), the lock file and the German
catalogue's header.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.12.1"


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_package_is_version_1_12_1() -> None:
    project = tomllib.loads((ROOT / "src" / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["version"] == VERSION


def test_the_lock_file_names_the_same_version() -> None:
    lock = (ROOT / "src" / "uv.lock").read_text(encoding="utf-8")
    entry = re.search(r'\[\[package\]\]\nname = "papaia-manager"\nversion = "([^"]+)"', lock)
    assert entry is not None
    assert entry.group(1) == VERSION


def test_the_german_catalogue_names_the_same_version() -> None:
    po = ROOT / "src" / "app" / "locale" / "de" / "LC_MESSAGES" / "messages.po"
    assert f'"Project-Id-Version: papaia-manager {VERSION}\\n"' in po.read_text(encoding="utf-8")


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
