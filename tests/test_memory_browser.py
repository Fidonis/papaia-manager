"""The browser path of the pages under "Memory" (tests/memory_browser.mjs).

Serves the manager in the stand-in world (tests/design_serve.py, 127.0.0.1) with Mira signed in,
who edits the memory of the company and of teams, and drives the pages in Chromium in both
themes, at desktop and 320 px width, with the keyboard, and once without any script. Needs the
browser tools of scripts/design-tools.sh; the CI job `csp` installs them.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
CHECK = REPO / "tests" / "memory_browser.mjs"
NODE = shutil.which("node")
TOOLS = REPO / ".pk" / "node_modules" / "playwright-core" / "index.mjs"

pytestmark = pytest.mark.skipif(
    NODE is None or not TOOLS.is_file(),
    reason="browser tools not installed (scripts/design-tools.sh)",
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture(scope="module")
def manager(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, Path, Path]]:
    work = tmp_path_factory.mktemp("memory-browser")
    state, log = work / "storage-state.json", work / "manager.log"
    port = _free_port()
    with log.open("w", encoding="utf-8") as out:
        server = subprocess.Popen(  # noqa: S603 -- fixed argv, no shell
            [
                sys.executable,
                str(REPO / "tests" / "design_serve.py"),
                "--port",
                str(port),
                "--storage-state",
                f"mira={state}",
                "--fresh-sign-in",
            ],
            cwd=REPO / "src",
            stdout=out,
            stderr=subprocess.STDOUT,
        )
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(200):
                if server.poll() is not None:
                    pytest.fail("the manager did not start:\n" + log.read_text(encoding="utf-8"))
                try:
                    with urllib.request.urlopen(base + "/health", timeout=1):  # noqa: S310
                        if state.is_file() and state.stat().st_size:
                            break
                except OSError:
                    pass
                time.sleep(0.1)
            else:
                pytest.fail("the manager does not answer")
            yield base, state, log
        finally:
            server.terminate()
            server.wait(timeout=10)


def test_the_memory_pages_in_a_browser(manager: tuple[str, Path, Path]) -> None:
    base, state, log = manager
    assert NODE is not None
    done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        [NODE, str(CHECK), "--base-url", base, "--storage-state", str(state)],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert done.returncode in (0, 1), done.stdout + done.stderr
    report = json.loads(done.stdout)
    failed = [c for c in report["checks"] if not c["ok"]]
    assert failed == [], json.dumps(failed, indent=2)
    names = {c["name"] for c in report["checks"]}
    for theme in ("light", "dark"):
        assert f"{theme}: no report of the content security policy" in names
        assert f"{theme}: after saving the focus is on the notice" in names
        assert f"{theme}: editors: no sideways scrolling at 320 px" in names
    assert "no script: a change is confirmed" in names
    assert done.returncode == 0
    # What was typed is in no log of the manager.
    assert "Diagnose" not in log.read_text(encoding="utf-8")


def test_the_check_refuses_a_page_off_the_loopback() -> None:
    assert NODE is not None
    done = subprocess.run(  # noqa: S603 -- fixed argv, no shell
        [NODE, str(CHECK), "--base-url", "http://example.test", "--storage-state", "x"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert done.returncode == 2
    assert "loopback only" in done.stderr
