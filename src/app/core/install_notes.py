"""The steps an add-on leaves to the operator after its installation (`install_notes`).

`papaia-ctl addon install` prints them at the end of its checklist, inside the job log; the
manager shows the same entries as a list. Read with the rules of the core's
`addons.install_notes`: the key is a list of strings, or a single string for one step, an
empty entry is no step, and anything else names none. Display only; the manifest is foreign
content, so whatever shows an entry escapes it.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml


def install_notes(manifest: Mapping[str, Any]) -> list[str]:
    """The entries of the manifest's `install_notes`, in the order written."""
    notes = manifest.get("install_notes")
    if isinstance(notes, str):
        notes = [notes]
    if not isinstance(notes, list):
        return []
    return [str(note).rstrip() for note in notes if note is not None and str(note).strip()]


def install_notes_at(addon_dir: Path | None) -> list[str]:
    """The entries of the manifest in `addon_dir`; [] when there is none to read."""
    if addon_dir is None:
        return []
    try:
        manifest = yaml.safe_load((addon_dir / "papaia-app.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return []
    return install_notes(manifest) if isinstance(manifest, Mapping) else []
