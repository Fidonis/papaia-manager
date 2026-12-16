"""The release checks the runner's sign-in to Docker Hub before it pulls from there.

The hosted runners come signed in to Docker Hub with an account of GitHub. While Docker Hub
refuses that account, every pull and build fails, although the same pull works without a
sign-in. `.github/scripts/check-docker-hub-sign-in.sh` signs out then, and only then.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = ".github/scripts/check-docker-hub-sign-in.sh"
TOKEN = "https://auth.docker.io/token"


def test_the_release_checks_the_sign_in_before_the_first_pull() -> None:
    text = (REPO / ".github" / "workflows" / "docker.yml").read_text(encoding="utf-8")
    steps = yaml.safe_load(text)["jobs"]["build-and-push"]["steps"]
    check = next(i for i, step in enumerate(steps) if step.get("run") == SCRIPT)
    pulls = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("docker/")]
    assert pulls
    assert check < pulls[0]


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("bash"), reason="runs the script with bash"
)
@pytest.mark.parametrize(
    ("answer", "signs_out"),
    [
        ("", False),
        (f"unexpected status from GET request to {TOKEN}: 401 Unauthorized", True),
        (f"unexpected status from POST request to {TOKEN}: 429 Too Many Requests", True),
        (f"unexpected status from GET request to {TOKEN}: 503 Service Unavailable", False),
        ("dial tcp: lookup registry-1.docker.io: i/o timeout", False),
    ],
)
def test_only_a_refused_sign_in_is_removed(tmp_path: Path, answer: str, signs_out: bool) -> None:
    stand_ins = {
        "docker": 'echo "$1" >> "$CALLS"\n'
        '[ "$1" = buildx ] || exit 0\n[ -z "$ANSWER" ] || { echo "ERROR: $ANSWER"; exit 1; }\n',
        "timeout": 'shift\nexec "$@"\n',
        "sleep": ":\n",
    }
    for name, body in stand_ins.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        (tmp_path / name).chmod(0o755)
    calls = tmp_path / "calls"
    path = f"{tmp_path}{os.pathsep}{os.environ['PATH']}"
    subprocess.run(
        ["bash", str(REPO / SCRIPT)],
        env={**os.environ, "PATH": path, "ANSWER": answer, "CALLS": str(calls)},
        check=True,
        capture_output=True,
    )
    assert ("logout" in calls.read_text(encoding="utf-8").splitlines()) is signs_out
