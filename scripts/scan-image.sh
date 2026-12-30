#!/usr/bin/env bash
# Scan one platform of the manager's image for known vulnerabilities and let
# scripts/image_scan.py decide over the report.
#
# The scanner runs in a new container without a cache, so every scan loads the current
# vulnerability database; a download that fails ends the scan with an error.
#
# Usage: scripts/scan-image.sh IMAGE_TAR PLATFORM REPORT
#   IMAGE_TAR  the image as `docker save` or `docker buildx build --output type=docker` writes it
#   PLATFORM   linux/amd64 or linux/arm64
#   REPORT     where the JSON report is written; an existing file is refused
# TRIVY_DB_REPOSITORY, when set, names another source of the vulnerability database.
# Exit codes: 0 pass, 1 a finding or an expired exception fails, 2 no usable scan.
set -euo pipefail

# Trivy 0.76.2 (amd64 and arm64).
trivy=aquasec/trivy:0.76.2@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb

if [[ $# -ne 3 || ! -f "${1:-}" ]]; then
  echo "usage: scripts/scan-image.sh IMAGE_TAR PLATFORM REPORT" >&2
  exit 2
fi
if [[ -e "$3" ]]; then
  echo "scan-image: $3 exists already" >&2
  exit 2
fi
tar=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
platform=$2
out=$(cd "$(dirname "$3")" && pwd)
report=$(basename "$3")
root=$(cd "$(dirname "$0")/.." && pwd)

# Vulnerabilities only: the secret scan reports the synthetic test vectors of the platform kit.
if ! docker run --rm --env TRIVY_DB_REPOSITORY \
  --volume "${tar}:/image.tar:ro" --volume "${out}:/out" "${trivy}" \
  image --input /image.tar --scanners vuln --list-all-pkgs --no-progress --timeout 10m \
  --format json --output "/out/${report}"; then
  echo "scan-image: the scan did not finish; nothing was checked" >&2
  exit 2
fi
exec uv run --frozen --project "${root}/src" python "${root}/scripts/image_scan.py" \
  --report "${out}/${report}" --platform "${platform}"
