#!/usr/bin/env python3
"""Decide over the vulnerability report of the manager's image (scripts/scan-image.sh).

The scanner writes its complete report; this gate decides from it:

- a CRITICAL or HIGH finding with a fix fails, unless an entry of
  security/image-exceptions.yaml covers it. A CRITICAL one is never accepted;
- a CRITICAL or HIGH finding without a fix is listed and passes, and lower severities are
  counted;
- an expired entry fails on its own, so it is reviewed or removed;
- a report that is not of a Debian image of the platform asked for, or that does not list the
  Docker CLI and the Compose plugin, is refused: a scan that saw nothing does not pass.

Usage: scripts/image_scan.py --report FILE --platform linux/amd64|linux/arm64
           [--exceptions security/image-exceptions.yaml]
Exit codes: 0 pass, 1 a finding or an expired entry fails, 2 a file is missing or malformed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

EXCEPTIONS = Path(__file__).resolve().parents[1] / "security" / "image-exceptions.yaml"
PLATFORMS = ("linux/amd64", "linux/arm64")
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
GATED = ("CRITICAL", "HIGH")
MAX_DAYS = 14
FIELDS = ("id", "package", "reason", "expires", "approved_by")
# Go programs of the image that the scanner has to have read.
PROGRAMS = ("usr/bin/docker", "usr/libexec/docker/cli-plugins/docker-compose")

_ID = re.compile(r"(?:CVE-\d{4}-\d{4,}|GHSA(?:-[23456789cfghjmpqrvwx]{4}){3})")


class ScanError(ValueError):
    """A report or an exception file that cannot be used; the message says why."""


@dataclass(frozen=True)
class Accepted:
    id: str
    package: str
    expires: date


@dataclass(frozen=True)
class Finding:
    id: str
    package: str
    severity: str
    target: str
    installed: str
    fixed: str  # empty: no fix is available

    def __str__(self) -> str:
        fix = f"fixed in {self.fixed}" if self.fixed else "no fix"
        return f"{self.severity} {self.id} {self.package} {self.installed} ({self.target}): {fix}"


def load_exceptions(path: Path, today: date) -> list[Accepted]:
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ScanError(f"{path.name}: cannot be read as YAML") from exc
    if (
        not isinstance(doc, dict)
        or set(doc) != {"exceptions"}
        or not isinstance(doc["exceptions"], list)
    ):
        raise ScanError(f"{path.name}: expected one list `exceptions`")
    accepted: dict[tuple[str, str], Accepted] = {}
    for number, entry in enumerate(doc["exceptions"], start=1):
        where = f"{path.name}: entry {number}"
        if not isinstance(entry, dict) or set(entry) != set(FIELDS):
            raise ScanError(f"{where}: needs exactly the fields {', '.join(FIELDS)}")
        for name in ("id", "package", "reason", "approved_by"):
            if not isinstance(entry[name], str) or not entry[name].strip():
                raise ScanError(f"{where}: {name} must be a text")
        if not _ID.fullmatch(entry["id"]):
            raise ScanError(f"{where}: id must be a CVE or GHSA id")
        expires = entry["expires"]
        if type(expires) is not date:
            raise ScanError(f"{where}: expires must be a date (YYYY-MM-DD)")
        if expires > today + timedelta(days=MAX_DAYS):
            raise ScanError(f"{where}: expires is more than {MAX_DAYS} days ahead")
        key = (entry["id"], entry["package"])
        if key in accepted:
            raise ScanError(f"{where}: {entry['id']} for {entry['package']} is listed twice")
        accepted[key] = Accepted(*key, expires)
    return list(accepted.values())


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def load_report(path: Path, platform: str) -> list[Finding]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScanError(f"{path.name}: cannot be read as JSON") from exc
    doc = _mapping(doc)
    if doc.get("SchemaVersion") != 2 or not isinstance(doc.get("Results"), list):
        raise ScanError(f"{path.name}: not a report of the scanner (schema version 2)")
    metadata = _mapping(doc.get("Metadata"))
    config = _mapping(metadata.get("ImageConfig"))
    scanned = f"{config.get('os')}/{config.get('architecture')}"
    if scanned != platform:
        raise ScanError(f"{path.name}: the report is of {scanned}, not of {platform}")
    if _mapping(metadata.get("OS")).get("Family") != "debian":
        raise ScanError(f"{path.name}: the scanner did not recognise Debian")

    results = [_mapping(result) for result in doc["Results"]]
    if not any(result.get("Class") == "os-pkgs" for result in results):
        raise ScanError(f"{path.name}: the report lists no Debian packages")
    targets = {result.get("Target") for result in results}
    for program in PROGRAMS:
        if program not in targets:
            raise ScanError(f"{path.name}: the report does not list {program}")

    findings = []
    for result in results:
        for vulnerability in result.get("Vulnerabilities") or []:
            item = _mapping(vulnerability)
            if (
                item.get("Severity") not in SEVERITIES
                or not item.get("VulnerabilityID")
                or not item.get("PkgName")
            ):
                raise ScanError(f"{path.name}: a finding without id, package or severity")
            findings.append(
                Finding(
                    id=str(item["VulnerabilityID"]),
                    package=str(item["PkgName"]),
                    severity=item["Severity"],
                    target=str(result.get("Target")),
                    installed=str(item.get("InstalledVersion") or ""),
                    fixed=str(item.get("FixedVersion") or ""),
                )
            )
    return findings


def decide(
    findings: Sequence[Finding], accepted: Sequence[Accepted], today: date
) -> tuple[list[str], list[str]]:
    """(what fails, what is only reported)."""
    valid = {(entry.id, entry.package) for entry in accepted if entry.expires >= today}
    failures = []
    notes = []
    for finding in findings:
        if finding.severity not in GATED:
            continue
        if not finding.fixed:
            notes.append(str(finding))
        elif finding.severity == "HIGH" and (finding.id, finding.package) in valid:
            notes.append(f"accepted: {finding}")
        else:
            failures.append(str(finding))
    failures += [
        f"the exception {entry.id} for {entry.package} expired on {entry.expires}"
        for entry in accepted
        if entry.expires < today
    ]
    return failures, notes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Decide over the scan report of the image.")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--platform", choices=PLATFORMS, required=True)
    parser.add_argument("--exceptions", type=Path, default=EXCEPTIONS)
    args = parser.parse_args(argv)
    today = datetime.now(UTC).date()
    try:
        accepted = load_exceptions(args.exceptions, today)
        findings = load_report(args.report, args.platform)
    except ScanError as exc:
        print(f"image-scan: {exc}", file=sys.stderr)
        return 2
    failures, notes = decide(findings, accepted, today)
    counts = Counter(finding.severity for finding in findings)
    print(f"{args.platform}: " + ", ".join(f"{counts[name]} {name}" for name in SEVERITIES))
    for note in notes:
        print(f"  {note}")
    for failure in failures:
        print(f"FAIL {failure}")
    print("image-scan: " + (f"{len(failures)} failing" if failures else "pass"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
