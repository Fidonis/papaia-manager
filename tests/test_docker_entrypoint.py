"""The image's entrypoint: a user id without a name gets one, because ssh insists on it, and
the papaia checkout in the mounted workspace is safe for git whoever owns it."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "docker" / "entrypoint.sh"
SH = shutil.which("sh")
GIT = shutil.which("git")

pytestmark = pytest.mark.skipif(SH is None, reason="sh is not available")

_GIT_CONFIG = ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")


def _env(tmp_path: Path, id_script: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    stub = tmp_path / "id"
    stub.write_text(f"#!/bin/sh\n{id_script}\n", encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    for name in ("LD_PRELOAD", "NSS_WRAPPER_PASSWD", "PAPAIA_WORKSPACE_DIR", *_GIT_CONFIG):
        env.pop(name, None)
    env.update(extra or {})
    return env


def _run(tmp_path: Path, id_script: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    done = subprocess.run(
        [str(SH), str(ENTRYPOINT), "sh", "-c", "env"],
        capture_output=True,
        text=True,
        env=_env(tmp_path, id_script, extra),
        check=True,
    )
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def test_a_known_user_is_left_alone(tmp_path: Path) -> None:
    assert "NSS_WRAPPER_PASSWD" not in _run(tmp_path, 'echo app')


def test_an_unknown_user_gets_a_passwd_entry(tmp_path: Path) -> None:
    script = """case "$1" in -un) exit 1 ;; -u) echo 1000 ;; -g) echo 1000 ;; esac"""
    env = _run(tmp_path, script)
    entry = Path(env["NSS_WRAPPER_PASSWD"]).read_text(encoding="utf-8").splitlines()[-1]
    assert entry.startswith("papaia:x:1000:1000:")
    assert env["LD_PRELOAD"] == "libnss_wrapper.so"


# ---------------------------------------------------------------------------
# The checkout is safe for git
# ---------------------------------------------------------------------------


def test_the_workspace_checkout_is_named_safe_for_git(tmp_path: Path) -> None:
    env = _run(tmp_path, "echo app", {"PAPAIA_WORKSPACE_DIR": "/srv/papaia/workspace"})
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_0"] == "/srv/papaia/workspace/papaia"


def test_entries_set_before_are_kept(tmp_path: Path) -> None:
    env = _run(
        tmp_path,
        "echo app",
        {
            "PAPAIA_WORKSPACE_DIR": "/srv/papaia/workspace",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.pager",
            "GIT_CONFIG_VALUE_0": "cat",
        },
    )
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert (env["GIT_CONFIG_KEY_0"], env["GIT_CONFIG_VALUE_0"]) == ("core.pager", "cat")
    assert env["GIT_CONFIG_KEY_1"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_1"] == "/srv/papaia/workspace/papaia"


def test_without_a_workspace_nothing_is_trusted(tmp_path: Path) -> None:
    assert "GIT_CONFIG_COUNT" not in _run(tmp_path, "echo app")


@pytest.mark.parametrize("count", ["abc", "01", "-1"])
def test_a_count_that_cannot_be_extended_is_left_alone(tmp_path: Path, count: str) -> None:
    # git reports a bogus count itself, and the next entry of a padded one would go under
    # a name git does not read.
    env = _run(
        tmp_path,
        "echo app",
        {"PAPAIA_WORKSPACE_DIR": "/srv/papaia/workspace", "GIT_CONFIG_COUNT": count},
    )
    assert env["GIT_CONFIG_COUNT"] == count
    assert not any(name.startswith("GIT_CONFIG_KEY_") for name in env)


@pytest.mark.skipif(GIT is None, reason="git is not available")
def test_git_uses_a_checkout_of_another_owner_below_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    repo = workspace / "papaia"
    repo.mkdir(parents=True)
    subprocess.run([str(GIT), "init", "-q", str(repo)], check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # git's own switch for "this repository belongs to someone else": the container runs
    # as the UID setup was run with, the checkout belongs to whoever cloned it. An empty
    # safe.directory clears what the host's own git configuration trusts (the CI runner
    # images name '*' in /etc/gitconfig); the entrypoint's entry comes after it.
    foreign = {
        "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": "",
    }
    command = [str(GIT), "-C", str(repo), "rev-parse", "--git-dir"]

    refused = subprocess.run(
        [str(SH), str(ENTRYPOINT), *command],
        capture_output=True,
        text=True,
        env=_env(bin_dir, "echo app", foreign),
        check=False,
    )
    assert refused.returncode != 0
    assert "dubious ownership" in refused.stderr

    trusted = subprocess.run(
        [str(SH), str(ENTRYPOINT), *command],
        capture_output=True,
        text=True,
        env=_env(bin_dir, "echo app", {**foreign, "PAPAIA_WORKSPACE_DIR": str(workspace)}),
        check=False,
    )
    assert trusted.returncode == 0, trusted.stderr
    assert trusted.stdout.strip() == ".git"
