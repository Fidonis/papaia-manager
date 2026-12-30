"""Release 1.13.0: a changelog entry for the RAG administration of qdrant-ingest 1.4.0 and
qdrant-mcp-rbac 0.7.0 (#316 to #333), the background refresh of the add-on catalogs, the settings
of new chats and the profiled add-on services.

The version written in the package, the lock file and the German catalogue is the current
release's, which `test_release_1_14_1.py` pins.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "1.13.0"


def _changelog() -> str:
    return (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")


def test_the_changelog_has_a_dated_1_13_0_entry_above_1_12_1() -> None:
    text = _changelog()
    assert re.search(rf"^## \[{re.escape(VERSION)}\] - \d{{4}}-\d{{2}}-\d{{2}}$", text, re.M)
    assert text.index("## [Unreleased]") < text.index(f"## [{VERSION}]")
    assert text.index(f"## [{VERSION}]") < text.index("## [1.12.1]")


def test_the_entry_names_the_backends_and_the_new_operation() -> None:
    text = _changelog()
    entry = text[text.index(f"## [{VERSION}]"):text.index("## [1.12.1]")]
    for needle in ("qdrant-ingest 1.4.0", "qdrant-mcp-rbac 0.7.0",
                   "`rag.uploads/put_document@1`", "`data_class`"):
        assert needle in entry, needle
