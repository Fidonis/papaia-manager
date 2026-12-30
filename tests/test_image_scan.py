"""The scan of the image: what fails it, what only gets reported, and what is no scan at all.

scripts/image_scan.py decides over the scanner's report; scripts/scan-image.sh runs the scanner.
The scanner itself is replaced by a stand-in for `docker` here.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import image_scan  # noqa: E402

COMPOSE = "usr/libexec/docker/cli-plugins/docker-compose"
TODAY = datetime.now(UTC).date()
BASH = shutil.which("bash")


def _finding(
    severity: str = "HIGH",
    fixed: str = "0.64.0",
    vid: str = "CVE-2026-97044",
    package: str = "golang.org/x/net",
) -> dict[str, str]:
    return {
        "VulnerabilityID": vid,
        "PkgName": package,
        "InstalledVersion": "0.60.0",
        "FixedVersion": fixed,
        "Severity": severity,
    }


def _report(*findings: dict[str, str], architecture: str = "amd64") -> dict[str, Any]:
    return {
        "SchemaVersion": 2,
        "Metadata": {
            "OS": {"Family": "debian", "Name": "13.2"},
            "ImageConfig": {"os": "linux", "architecture": architecture},
        },
        "Results": [
            {"Target": "/image.tar (debian 13.2)", "Class": "os-pkgs"},
            {"Target": "usr/bin/docker", "Class": "lang-pkgs"},
            {"Target": COMPOSE, "Class": "lang-pkgs", "Vulnerabilities": list(findings)},
        ],
    }


def _entry(days: int = 7, **changed: str) -> str:
    entry = {
        "id": "CVE-2026-97044",
        "package": "golang.org/x/net",
        "reason": "The code is not reached.",
        "expires": (TODAY + timedelta(days=days)).isoformat(),
        "approved_by": "Someone",
        **changed,
    }
    lines = [f"{key}: {value}" for key, value in entry.items()]
    return "  - " + "\n    ".join(lines) + "\n"


def _run(
    tmp_path: Path,
    report: dict[str, Any] | str,
    exceptions: str = "exceptions: []\n",
    platform: str = "linux/amd64",
) -> int:
    report_file = tmp_path / "report.json"
    text = report if isinstance(report, str) else json.dumps(report)
    report_file.write_text(text, encoding="utf-8")
    exceptions_file = tmp_path / "exceptions.yaml"
    exceptions_file.write_text(exceptions, encoding="utf-8")
    return image_scan.main(
        [
            *("--report", str(report_file)),
            *("--platform", platform),
            *("--exceptions", str(exceptions_file)),
        ]
    )


# -- the decision --------------------------------------------------------------------------


@pytest.mark.parametrize("severity", ["HIGH", "CRITICAL"])
def test_a_finding_with_a_fix_fails_and_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], severity: str
) -> None:
    assert _run(tmp_path, _report(_finding(severity))) == 1
    out = capsys.readouterr().out
    assert f"FAIL {severity} CVE-2026-97044 golang.org/x/net 0.60.0 ({COMPOSE})" in out


def test_a_finding_without_a_fix_is_listed_and_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, _report(_finding("CRITICAL", fixed=""))) == 0
    assert "CRITICAL CVE-2026-97044" in capsys.readouterr().out


@pytest.mark.parametrize("severity", ["MEDIUM", "LOW", "UNKNOWN"])
def test_a_lower_severity_is_only_counted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], severity: str
) -> None:
    assert _run(tmp_path, _report(_finding(severity))) == 0
    out = capsys.readouterr().out
    assert f"1 {severity}" in out
    assert "CVE-2026-97044" not in out


# -- exceptions ----------------------------------------------------------------------------


def test_an_exception_covers_its_finding_only(tmp_path: Path) -> None:
    exceptions = "exceptions:\n" + _entry()
    assert _run(tmp_path, _report(_finding()), exceptions) == 0
    assert _run(tmp_path, _report(_finding(package="stdlib")), exceptions) == 1
    assert _run(tmp_path, _report(_finding(vid="CVE-2026-97047")), exceptions) == 1


def test_a_critical_finding_is_never_accepted(tmp_path: Path) -> None:
    assert _run(tmp_path, _report(_finding("CRITICAL")), "exceptions:\n" + _entry()) == 1


def test_an_exception_counts_on_its_last_day(tmp_path: Path) -> None:
    assert _run(tmp_path, _report(_finding()), "exceptions:\n" + _entry(days=0)) == 0


def test_an_expired_exception_fails_even_without_its_finding(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, _report(), "exceptions:\n" + _entry(days=-1)) == 1
    assert "CVE-2026-97044 for golang.org/x/net expired on" in capsys.readouterr().out


@pytest.mark.parametrize(
    "exceptions",
    [
        "",
        "exceptions:\n",
        "other: []\n",
        "exceptions: [\n",
        "exceptions:\n" + _entry(days=15),
        "exceptions:\n" + _entry(expires="soon"),
        "exceptions:\n" + _entry(reason='""'),
        "exceptions:\n" + _entry(id="CVE-1"),
        "exceptions:\n" + _entry(severity="CRITICAL"),
        "exceptions:\n" + _entry() + _entry(),
        "exceptions:\n  - id: CVE-2026-97044\n",
    ],
)
def test_a_malformed_exception_file_is_refused(tmp_path: Path, exceptions: str) -> None:
    assert _run(tmp_path, _report(), exceptions) == 2


def test_the_exceptions_of_the_repository_are_valid() -> None:
    image_scan.load_exceptions(image_scan.EXCEPTIONS, TODAY)


# -- a report that shows no scan -----------------------------------------------------------


def _without(target: str) -> dict[str, Any]:
    report = _report()
    report["Results"] = [item for item in report["Results"] if item["Target"] != target]
    return report


@pytest.mark.parametrize(
    "report",
    [
        "",
        "[]",
        "{}",
        {**_report(), "SchemaVersion": 1},
        {**_report(), "Results": None},
        {**_report(), "Metadata": {}},
        _report(architecture="arm64"),
        _without("/image.tar (debian 13.2)"),
        _without("usr/bin/docker"),
        _without(COMPOSE),
        _report({"VulnerabilityID": "CVE-2026-97044", "PkgName": "stdlib"}),
    ],
)
def test_a_report_that_shows_no_scan_of_the_image_is_refused(
    tmp_path: Path, report: dict[str, Any] | str
) -> None:
    assert _run(tmp_path, report) == 2


def test_the_platform_is_compared_with_the_image(tmp_path: Path) -> None:
    assert _run(tmp_path, _report(architecture="arm64"), platform="linux/arm64") == 0


# -- the scanner ---------------------------------------------------------------------------

# Writes the prepared report where the scanner would, or fails as it does without a database.
STUB_DOCKER = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_DIR/docker-args"
if [ -f "$STUB_DIR/no-database" ]; then echo "FATAL failed to download DB" >&2; exit 1; fi
cp "$STUB_DIR/prepared.json" "$STUB_DIR/out/report.json"
"""
STUB_UV = f"""#!/bin/sh
while [ "$1" != python ]; do shift; done
shift
exec "{Path(sys.executable).as_posix()}" "$@"
"""

needs_linux = pytest.mark.skipif(
    BASH is None or os.name == "nt", reason="needs bash and POSIX paths"
)


def _scan(tmp_path: Path, report: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (("docker", STUB_DOCKER), ("uv", STUB_UV)):
        (stubs / name).write_text(body, encoding="utf-8")
        (stubs / name).chmod(0o755)
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "prepared.json").write_text(json.dumps(report), encoding="utf-8")
    (tmp_path / "image.tar").write_bytes(b"image")
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "STUB_DIR": str(tmp_path),
    }
    return subprocess.run(
        [
            BASH,
            str(REPO / "scripts" / "scan-image.sh"),
            str(tmp_path / "image.tar"),
            "linux/amd64",
            str(tmp_path / "out" / "report.json"),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


@needs_linux
def test_the_scan_passes_and_fails_with_the_decision(tmp_path: Path) -> None:
    (tmp_path / "good").mkdir()
    (tmp_path / "bad").mkdir()
    good = _scan(tmp_path / "good", _report())
    assert good.returncode == 0, good.stdout + good.stderr
    bad = _scan(tmp_path / "bad", _report(_finding()))
    assert bad.returncode == 1
    assert "FAIL HIGH CVE-2026-97044" in bad.stdout


@needs_linux
def test_the_scan_fails_without_the_vulnerability_database(tmp_path: Path) -> None:
    (tmp_path / "no-database").touch()
    done = _scan(tmp_path, _report())
    assert done.returncode == 2
    assert "nothing was checked" in done.stderr


@needs_linux
def test_the_scanner_is_pinned_and_starts_without_a_cache(tmp_path: Path) -> None:
    assert _scan(tmp_path, _report()).returncode == 0
    args = (tmp_path / "docker-args").read_text(encoding="utf-8").splitlines()
    assert args[:2] == ["run", "--rm"]
    assert any(arg.startswith("aquasec/trivy:") and "@sha256:" in arg for arg in args)
    assert [arg for arg in args if arg.endswith(("/image.tar:ro", ":/out"))] == [
        f"{tmp_path}/image.tar:/image.tar:ro",
        f"{tmp_path}/out:/out",
    ]
    assert not any("cache" in arg or arg == "--skip-db-update" for arg in args)


@needs_linux
def test_a_report_of_an_earlier_scan_is_not_read_again(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "report.json").write_text("{}", encoding="utf-8")
    done = _scan(tmp_path, _report())
    assert done.returncode == 2
    assert not (tmp_path / "docker-args").exists()
