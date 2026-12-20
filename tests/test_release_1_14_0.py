"""Release 1.14.0: one version everywhere it is written and a changelog entry for the RAG
administration of qdrant-ingest 1.4.0 and qdrant-mcp-rbac 0.7.0, which also carries what was
planned as 1.13.0 (#316 to #333).

The tag itself is not part of the tree; these tests pin what the tag has to agree with: the
package version (which the image label and the release take), the lock file and the German
catalogue's header.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.14.0"


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_package_is_version_1_14_0() -> None:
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


def test_the_changelog_has_a_dated_1_14_0_entry_above_1_12_1() -> None:
    text = _changelog()
    assert re.search(rf"^## \[{re.escape(VERSION)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", text, re.M)
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.12.1]")


def test_1_13_0_has_no_section_of_its_own() -> None:
    # 1.13.0 was not released on its own; its changes are part of the 1.14.0 entry.
    assert "## [1.13.0]" not in _changelog()


def test_the_entry_names_the_backends_and_the_new_operation() -> None:
    text = _changelog()
    entry = text[text.index(f"## [{VERSION}]"):text.index("## [1.12.1]")]
    for needle in ("qdrant-ingest 1.4.0", "qdrant-mcp-rbac 0.7.0", "1.13.0",
                   "`rag.uploads/put_document@1`", "`data_class`"):
        assert needle in entry, needle
