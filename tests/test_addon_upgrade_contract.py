"""The plan of `papaia-ctl addon upgrade --dry-run --json` as the core writes it, read by the
manager: an add-on that keeps data in the directory of its installed version is refused with
the steps to move it, and a plan without a refusal carries the core's warnings.

These tests run the core's own plan step and are skipped without its checkout: point
`PAPAIA_SRC` at a checkout of `Fidonis/papaia` whose plan has `data` (core 1.14.0). Repeat them
when either side's form changes.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.core import addon_upgrades
from app.core.addon_upgrades import blocked_reason, fetch_plan
from app.core.ctl import CtlError

_SRC = os.environ.get("PAPAIA_SRC", "")


def _core_plans_data() -> bool:
    return bool(_SRC) and (Path(_SRC) / "tools" / "lib" / "addon_data.py").is_file()


pytestmark = pytest.mark.skipif(
    not _core_plans_data(),
    reason="PAPAIA_SRC does not point at a checkout of the core whose upgrade plan has `data`",
)

_COMPOSE = """\
services:
  docs:
    image: stub
    volumes:
      - ${MEDIA_DIRECTORY:-./data/media}:/media
"""


def _version(directory: Path, version: str) -> Path:
    directory.mkdir(parents=True)
    (directory / "papaia-app.yaml").write_text(
        yaml.safe_dump({"name": "docs", "version": version, "addon_api": 1}), encoding="utf-8"
    )
    (directory / "docker-compose.yml").write_text(_COMPOSE, encoding="utf-8")
    (directory / ".env.example").write_text("# MEDIA_DIRECTORY=\n", encoding="utf-8")
    return directory


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """docs 1.0.0 registered, with one document in its directory, and 1.1.0 next to it."""
    config = tmp_path / "config"
    (config / "addons" / "docs").mkdir(parents=True)
    (config / "addons" / "docs" / ".env").write_text("", encoding="utf-8")
    (config / ".env").write_text(f"PAPAIA_WORKSPACE_DIR={tmp_path}\n", encoding="utf-8")
    old = _version(tmp_path / "aaaaaaaaaaaa" / "docs", "1.0.0")
    new = _version(tmp_path / "bbbbbbbbbbbb" / "docs", "1.1.0")
    (config / "deployment.yaml").write_text(
        yaml.safe_dump({"addons": [{"name": "docs", "path": str(old), "active": True}]}),
        encoding="utf-8",
    )
    document = old / "data" / "media" / "0000001.pdf"
    document.parent.mkdir(parents=True)
    document.write_bytes(b"%PDF-1.7")

    def ctl(name: str, config_dir: str, flags: list[str]) -> subprocess.CompletedProcess[str]:
        """What `cmd_addon_upgrade` of the core's shell runs for a dry run, with standard error
        in the same stream as in `core.ctl`."""
        return subprocess.run(
            [sys.executable, "-P", "-m", "lib.cli", "--repo-root", _SRC, "--config-dir",
             config_dir, "addon-upgrade-plan", f"--name={name}", *flags],
            env={**os.environ, "PYTHONPATH": str(Path(_SRC) / "tools")},
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
        )

    async def run(
        *, name: str, config_dir: str, extra_flags: list[str], **_: Any
    ) -> AsyncIterator[str]:
        flags = [flag for flag in extra_flags if flag != "--dry-run"]
        done = await asyncio.to_thread(ctl, name, config_dir, flags)

        async def stream() -> AsyncIterator[str]:
            for line in done.stdout.splitlines():
                yield line
            if done.returncode:
                raise CtlError("papaia-ctl failed", done.returncode)

        return stream()

    monkeypatch.setattr(addon_upgrades, "run_addon_verb", run)
    return {"config": config, "old": old, "new": new, "document": document}


def _plan(world: dict[str, Path]) -> dict[str, Any]:
    return asyncio.run(
        fetch_plan(
            name="docs", candidate=world["new"], workspace_dir=str(world["config"].parent),
            config_dir=str(world["config"]),
        )
    )


def test_data_in_the_directory_of_the_version_is_refused_with_the_steps(
    world: dict[str, Path],
) -> None:
    plan = _plan(world)

    assert plan["blocked"] is True
    reason = blocked_reason(plan)
    assert reason == plan["data"]["message"]
    assert len(reason.splitlines()) > 5
    assert str(world["document"].parent) in reason
    assert "papaia-ctl addon stop docs" in reason
    assert "MEDIA_DIRECTORY=" in reason
    assert "output" not in plan


def _ships(directory: Path, images: dict[str, str], defaults: dict[str, str]) -> None:
    """A version whose compose file takes each image from a variable, with the default the
    compose file has for it, and whose `.env.example` sets `images`."""
    services = {
        key.lower(): {"image": f"${{{key}:-{default}}}"} for key, default in defaults.items()
    }
    (directory / "docker-compose.yml").write_text(
        yaml.safe_dump({"services": services}), encoding="utf-8"
    )
    (directory / ".env.example").write_text(
        "".join(f"{key}={value}\n" for key, value in images.items()), encoding="utf-8"
    )


@pytest.mark.skipif(
    not (_SRC and (Path(_SRC) / "tools" / "lib" / "addon_image_pins.py").is_file()),
    reason="the core of PAPAIA_SRC does not move image references",
)
def test_a_replaced_and_a_removed_image_reference_have_the_form_the_review_reads(
    world: dict[str, Path],
) -> None:
    world["document"].unlink()
    world["document"].parent.rmdir()
    # The bundle holds what 1.0.0 shipped. 1.1.0 ships another reference for the first key and
    # none for the second, whose compose default is then another image.
    _ships(world["old"], {"APP_IMAGE": "app:1", "HELPER_IMAGE": "helper:1"},
           {"APP_IMAGE": "app:1", "HELPER_IMAGE": "helper:1"})
    _ships(world["new"], {"APP_IMAGE": "app:2"}, {"APP_IMAGE": "app:2", "HELPER_IMAGE": "helper:2"})
    (world["config"] / "addons" / "docs" / ".env").write_text(
        "APP_IMAGE=app:1\nHELPER_IMAGE=helper:1\n", encoding="utf-8"
    )

    plan = _plan(world)

    pins = plan["image_pins"]
    assert pins["replaced"] == [{"key": "APP_IMAGE", "from": "app:1", "to": "app:2"}]
    assert pins["removed"] == [{"key": "HELPER_IMAGE", "from": "helper:1"}]
    assert pins["message"] is None
    # The keys the review lists under the images are not listed as configuration keys too.
    assert plan["env"]["removed"] == [] and plan["env"]["default_changed"] == []


def test_the_parts_of_a_plan_have_the_form_the_review_reads(world: dict[str, Path]) -> None:
    world["document"].unlink()
    world["document"].parent.rmdir()
    plan = _plan(world)

    assert plan["blocked"] is False
    parts = {name: part for name, part in plan.items()
             if isinstance(part, dict) and "message" in part}
    assert "data" in parts
    for name, part in parts.items():
        assert part["message"] is None, name
        assert all(isinstance(warning, str) for warning in part["warnings"]), name
