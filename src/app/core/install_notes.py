"""The steps an add-on leaves to the operator after its installation (`install_notes`).

`papaia-ctl addon install` prints them at the end of its checklist, inside the job log; the
manager shows the same entries as a list. Read with the rules of the core's
`addons.install_notes`: the key is a list of strings, or a single string for one step, an
empty entry is no step, and anything else names none. Display only; the manifest is foreign
content: control and direction characters of an entry are replaced, and whatever shows one
escapes it.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml


def _readable(text: str) -> str:
    """`text` without the characters that are not seen and can reorder what is: a person
    types what a step says, so it has to read as what it is."""
    return "".join(
        "?" if c not in "\n\t" and unicodedata.category(c) in {"Cc", "Cf", "Cs", "Co"} else c
        for c in text.replace("\r\n", "\n")
    )


def install_notes(manifest: Mapping[str, Any]) -> list[str]:
    """The entries of the manifest's `install_notes`, in the order written."""
    notes = manifest.get("install_notes")
    if isinstance(notes, str):
        notes = [notes]
    if not isinstance(notes, list):
        return []
    return [
        _readable(str(note).rstrip())
        for note in notes
        if note is not None and str(note).strip()
    ]


def install_notes_at(addon_dir: Path | None) -> list[str]:
    """The entries of the manifest in `addon_dir`; [] when there is none to read."""
    if addon_dir is None:
        return []
    try:
        manifest = yaml.safe_load((addon_dir / "papaia-app.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return []
    return install_notes(manifest) if isinstance(manifest, Mapping) else []
