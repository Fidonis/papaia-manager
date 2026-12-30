"""The workflows that build the image scan it: a pull request on both platforms, a release
before the push, and none of them with the cache of another run."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _job(workflow: str, job: str) -> dict[str, Any]:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text(encoding="utf-8"))
    found: dict[str, Any] = doc["jobs"][job]
    return found


def _index(steps: list[dict[str, Any]], text: str) -> int:
    return next(i for i, step in enumerate(steps) if text in step.get("run", ""))


def test_a_pull_request_builds_and_scans_both_platforms() -> None:
    job = _job("image.yml", "build-and-scan")
    platforms = [entry["platform"] for entry in job["strategy"]["matrix"]["include"]]
    assert platforms == ["linux/amd64", "linux/arm64"]
    steps = job["steps"]
    assert _index(steps, "docker/check-fixed-packages.sh") < _index(steps, "scripts/scan-image.sh")


def test_a_release_is_scanned_before_the_push() -> None:
    steps = _job("docker.yml", "build-and-push")["steps"]
    scan = _index(steps, "scripts/scan-image.sh")
    assert "amd64 arm64" in steps[scan]["run"]
    pushes = [i for i, step in enumerate(steps) if step.get("with", {}).get("push")]
    assert len(pushes) == 1
    assert scan < pushes[0]
    built = [s["with"]["platforms"] for s in steps[:scan] if "platforms" in s.get("with", {})]
    assert built == ["linux/amd64", "linux/arm64"]


def test_no_build_uses_the_cache_of_another_run() -> None:
    for workflow in ("docker.yml", "image.yml"):
        text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
        assert "cache-from" not in text, workflow
        assert "cache-to" not in text, workflow
