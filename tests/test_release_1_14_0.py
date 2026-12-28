"""Release 1.14.0: one version everywhere it is written and a changelog entry for agentgateway next
to LiteLLM (#363, #366), the shared memory (#343, #364), the web search of core 1.16.0 (#364) and
the review of ingested documents (#346).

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


def test_the_changelog_has_a_dated_1_14_0_entry_above_1_13_0() -> None:
    text = _changelog()
    assert re.search(rf"^## \[{re.escape(VERSION)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", text, re.M)
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.13.0]")


def test_the_entry_names_the_core_and_what_the_manager_does_not_offer() -> None:
    text = _changelog()
    entry = text[text.index(f"## [{VERSION}]"):text.index("## [1.13.0]")]
    for needle in ("papAIa core 1.16.0", "`setup --model-gateway`", "`AGENTGATEWAY_ADMIN_URL`",
                   "`work.web_search_default`", "`memory.modules_off`", "`--reranker-model`",
                   "`memory-pgdata`"):
        assert needle in entry, needle
