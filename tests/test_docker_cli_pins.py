"""The Docker CLI and the Compose plugin of the image: one version each, and a Compose plugin
that is built with the fixed Go and golang.org/x/net (docker/Dockerfile, stage `compose`)."""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEXT = (REPO / "docker" / "Dockerfile").read_text(encoding="utf-8")
ARGS = dict(re.findall(r"^ARG ([A-Z_0-9]+)=(\S+)$", TEXT, flags=re.MULTILINE))


def _stage(name: str) -> str:
    found = re.search(rf"^FROM [^\n]+ AS {name}$.*?(?=^FROM |\Z)", TEXT, re.MULTILINE | re.DOTALL)
    assert found is not None, name
    return found.group(0)


def test_the_docker_cli_is_installed_in_one_version() -> None:
    assert re.fullmatch(r"5:\d+\.\d+\.\d+-\d+~debian\.13~trixie", ARGS["DOCKER_CE_CLI_VERSION"])
    runtime = _stage("runtime")
    assert '"docker-ce-cli=${DOCKER_CE_CLI_VERSION}"' in runtime
    assert not re.search(r"^\s+docker-ce-cli\b", runtime, re.MULTILINE)


def test_the_compose_package_is_not_installed_as_well() -> None:
    code = "\n".join(line for line in TEXT.splitlines() if not line.startswith("#"))
    assert "docker-compose-plugin" not in code


def test_the_compose_source_is_one_commit() -> None:
    stage = _stage("compose")
    assert re.fullmatch(r"\d+\.\d+\.\d+", ARGS["COMPOSE_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{40}", ARGS["COMPOSE_COMMIT"])
    assert 'test "$(git -C /src rev-parse HEAD)" = "${COMPOSE_COMMIT}"' in stage


def test_the_compose_plugin_is_built_with_the_fixed_versions() -> None:
    stage = _stage("compose")
    go = re.match(
        r"FROM --platform=\$BUILDPLATFORM golang:(\d+)\.(\d+)\.(\d+)-trixie@sha256:[0-9a-f]{64} ",
        stage,
    )
    assert go is not None
    assert tuple(map(int, go.groups())) >= (1, 27, 5)
    net = tuple(map(int, ARGS["COMPOSE_X_NET_VERSION"].split(".")))
    assert net >= (0, 64, 0)
    assert "GOTOOLCHAIN=local" in stage
    # The build reads both versions back from the binary.
    assert "go version -m /out/docker-compose" in stage


def test_the_runtime_checks_the_version_of_the_plugin() -> None:
    runtime = _stage("runtime")
    copied = runtime.index("/usr/libexec/docker/cli-plugins/docker-compose")
    assert copied < runtime.index(
        'RUN test "$(docker compose version --short)" = "${COMPOSE_VERSION}"'
    )


def test_the_licence_of_compose_and_the_change_are_in_the_image() -> None:
    stage = _stage("compose")
    assert "cp LICENSE NOTICE /out/doc/" in stage
    assert "/out/doc/CHANGES" in stage
    assert "COPY --from=compose /out/doc/ /usr/share/doc/docker-compose/" in _stage("runtime")
