"""Restore-runner argument assembly and inspect parsing.

The runner's whole security and correctness surface is the argv it hands to
`docker run` and the mounts it inherits, so both are asserted against a fixture
`docker inspect` payload. Nothing here talks to a Docker daemon.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.core import runner, upgrade
from app.core.runner import (
    _UPGRADE_WITH_PRUNE,
    RUNNER_NAME_PREFIX,
    UPGRADE_KIND,
    ContainerSpec,
    RunnerError,
    _spec_from_inspect,
    _status_from_inspect,
    build_run_args,
    build_stack_run_args,
    build_upgrade_run_args,
    is_valid_target_version,
    runner_name,
)

_RESTORE_POINT = "2026-07-30_12-41-24"

_WORKSPACE = "/srv/papaia/workspace"
_CONFIG = "/srv/papaia/config"
_BACKUP = "/mnt/backups/papaia"

# Trimmed to the fields the runner reads, in the shape `docker inspect` emits.
_INSPECT = [
    {
        "Id": "abc123",
        "Name": "/papaia-papaia-manager-1",
        "Config": {
            "Image": "ghcr.io/fidonis/papaia-manager:0.2.0",
            "User": "1000:1000",
            "Labels": {"de.fidonis.module": "papaia-manager"},
        },
        "HostConfig": {
            "Binds": [
                "/var/run/docker.sock:/var/run/docker.sock",
                f"{_WORKSPACE}:{_WORKSPACE}",
                f"{_CONFIG}:{_CONFIG}",
                f"{_BACKUP}:{_BACKUP}",
                f"{_CONFIG}/certs:/certs:ro",
            ],
            "GroupAdd": ["999"],
            "ExtraHosts": ["host.docker.internal:host-gateway"],
        },
    }
]


@pytest.fixture
def spec() -> ContainerSpec:
    return _spec_from_inspect(json.loads(json.dumps(_INSPECT)))


def _args(spec: ContainerSpec, **kwargs: object) -> list[str]:
    return build_run_args(
        spec,
        restore_point=_RESTORE_POINT,
        workspace_dir=_WORKSPACE,
        config_dir=_CONFIG,
        backup_dir=_BACKUP,
        **kwargs,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Spec inheritance
# ---------------------------------------------------------------------------


def test_spec_is_read_from_the_inspect_payload(spec: ContainerSpec) -> None:
    assert spec.image == "ghcr.io/fidonis/papaia-manager:0.2.0"
    assert spec.user == "1000:1000"
    assert spec.group_add == ["999"]
    assert spec.extra_hosts == ["host.docker.internal:host-gateway"]
    assert f"{_BACKUP}:{_BACKUP}" in spec.binds


@pytest.mark.parametrize("payload", [[], {}, [[]], [{"Config": {}, "HostConfig": {}}]])
def test_an_unusable_inspect_payload_raises(payload: object) -> None:
    with pytest.raises(RunnerError):
        _spec_from_inspect(payload)


def test_every_inherited_bind_is_passed_through(spec: ContainerSpec) -> None:
    args = _args(spec)
    for bind in spec.binds:
        assert bind in args, f"bind {bind} was dropped"
        assert args[args.index(bind) - 1] == "--volume"


def test_the_backup_directory_is_mounted_at_its_host_path(spec: ContainerSpec) -> None:
    # Path parity is what makes --backup-dir mean the same thing on both sides.
    assert f"{_BACKUP}:{_BACKUP}" in _args(spec)


def test_user_and_group_membership_are_inherited(spec: ContainerSpec) -> None:
    args = _args(spec)
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[args.index("--group-add") + 1] == "999"
    assert args[args.index("--add-host") + 1] == "host.docker.internal:host-gateway"


def test_every_runner_gets_the_workspace_its_entrypoint_trusts(spec: ContainerSpec) -> None:
    # The image's entrypoint names $PAPAIA_WORKSPACE_DIR/papaia safe for git. Without it a
    # core whose papaia-ctl does not do so itself stops at its first git call when the
    # checkout belongs to another user than the runner's. Nothing else of the manager's
    # environment is passed on: it carries the session and client secrets.
    runners = [
        _args(spec),
        build_stack_run_args(spec, action="stop", workspace_dir=_WORKSPACE, config_dir=_CONFIG),
        build_upgrade_run_args(
            spec, target_version="1.2.0", workspace_dir=_WORKSPACE, config_dir=_CONFIG
        ),
    ]
    for args in runners:
        env = [args[i + 1] for i, a in enumerate(args) if a == "--env"]
        assert env == [f"PAPAIA_WORKSPACE_DIR={_WORKSPACE}"]
        assert args.index("--env") < args.index(spec.image)


# ---------------------------------------------------------------------------
# The papaia-ctl command line
# ---------------------------------------------------------------------------


def test_the_runner_is_detached_named_and_not_restarted(spec: ContainerSpec) -> None:
    args = _args(spec)
    assert "--detach" in args
    assert args[args.index("--name") + 1] == f"{RUNNER_NAME_PREFIX}{_RESTORE_POINT}"
    assert args[args.index("--restart") + 1] == "no"


def test_the_runner_carries_the_discovery_labels(spec: ContainerSpec) -> None:
    args = _args(spec)
    labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
    assert "de.fidonis.module=papaia-restore" in labels
    assert f"de.fidonis.runner-target={_RESTORE_POINT}" in labels


def test_papaia_ctl_is_invoked_from_the_mounted_workspace(spec: ContainerSpec) -> None:
    args = _args(spec)
    image_at = args.index(spec.image)
    command = args[image_at + 1 :]
    assert command[0] == "bash"
    assert command[1].replace("\\", "/") == f"{_WORKSPACE}/papaia/tools/papaia-ctl"
    assert command[2] == "restore"


def test_the_command_is_non_interactive_and_scoped(spec: ContainerSpec) -> None:
    args = _args(spec)
    # -y is mandatory: papaia-ctl refuses to restore without confirmation and
    # there is no TTY in a detached container.
    assert "-y" in args
    assert f"--restore-point={_RESTORE_POINT}" in args
    assert f"--config-dir={_CONFIG}" in args
    assert f"--backup-dir={_BACKUP}" in args


def test_restart_clean_is_absent_unless_requested(spec: ContainerSpec) -> None:
    assert "--restart-clean" not in _args(spec)
    assert "--restart-clean" in _args(spec, restart_clean=True)


@pytest.mark.parametrize(
    "bad_id", ["", "latest", "../../etc", "-y", "2026-07-30_12-41-24 --restart-clean"]
)
def test_an_invalid_restore_point_is_refused_before_any_argv_is_built(
    spec: ContainerSpec, bad_id: str
) -> None:
    with pytest.raises(ValueError, match="not a valid snapshot id"):
        build_run_args(
            spec,
            restore_point=bad_id,
            workspace_dir=_WORKSPACE,
            config_dir=_CONFIG,
            backup_dir=_BACKUP,
        )


# ---------------------------------------------------------------------------
# Status parsing
# ---------------------------------------------------------------------------


def _status_payload(status: str, exit_code: int) -> list[dict[str, object]]:
    return [
        {
            "Name": f"/{RUNNER_NAME_PREFIX}{_RESTORE_POINT}",
            "State": {
                "Status": status,
                "ExitCode": exit_code,
                "StartedAt": "2026-07-30T10:45:00Z",
                "FinishedAt": "2026-07-30T10:52:11Z",
            },
            "Config": {"Labels": {"de.fidonis.restore-point": _RESTORE_POINT}},
        }
    ]


def test_a_running_runner_reports_no_exit_code() -> None:
    # Docker reports ExitCode 0 while a container runs, which would otherwise
    # read as a completed, successful restore.
    status = _status_from_inspect(_status_payload("running", 0))
    assert status.is_running
    assert status.exit_code is None
    assert not status.succeeded
    assert status.target == _RESTORE_POINT


def test_a_clean_exit_is_reported_as_success() -> None:
    status = _status_from_inspect(_status_payload("exited", 0))
    assert not status.is_running
    assert status.succeeded
    assert status.exit_code == 0


def test_a_non_zero_exit_is_reported_as_failure() -> None:
    status = _status_from_inspect(_status_payload("exited", 3))
    assert not status.is_running
    assert not status.succeeded
    assert status.exit_code == 3


def test_the_restore_point_falls_back_to_the_container_name() -> None:
    payload = _status_payload("exited", 0)
    payload[0]["Config"] = {"Labels": {}}
    assert _status_from_inspect(payload).target == _RESTORE_POINT


def test_runner_name_is_derived_from_the_restore_point() -> None:
    assert runner_name(_RESTORE_POINT) == f"{RUNNER_NAME_PREFIX}{_RESTORE_POINT}"


@pytest.mark.parametrize("payload", [[], {}, [None]])
def test_an_unusable_status_payload_raises(payload: object) -> None:
    with pytest.raises(RunnerError):
        _status_from_inspect(payload)


# ---------------------------------------------------------------------------
# Stack runner
# ---------------------------------------------------------------------------


def _stack(spec: ContainerSpec, action: str, **kwargs: object) -> list[str]:
    return build_stack_run_args(
        spec,
        action=action,
        workspace_dir=_WORKSPACE,
        config_dir=_CONFIG,
        **kwargs,  # type: ignore[arg-type]
    )


def _command(args: list[str], spec: ContainerSpec) -> str:
    """Everything after the image: what the runner actually executes."""
    return " ".join(args[args.index(spec.image) + 1 :]).replace("\\", "/")


def test_a_stack_runner_is_told_apart_from_a_restore(spec: ContainerSpec) -> None:
    # Same mechanics, different label and name. Without the split, `find_runner`
    # could report a restore as the outcome of a restart.
    args = _stack(spec, "restart")
    labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
    assert "de.fidonis.module=papaia-stack" in labels
    assert "de.fidonis.runner-target=restart" in labels
    assert args[args.index("--name") + 1] == "papaia-stack-restart"


def test_stopping_the_stack_runs_one_papaia_ctl(spec: ContainerSpec) -> None:
    assert _command(_stack(spec, "stop"), spec) == (
        f"bash -c bash {_WORKSPACE}/papaia/tools/papaia-ctl stop --config-dir={_CONFIG}"
    )


def test_clean_up_is_appended_to_the_stop(spec: ContainerSpec) -> None:
    assert _command(_stack(spec, "stop", clean_up=True), spec).endswith("--clean-up")


def test_restarting_the_stack_is_a_stop_followed_by_a_start(spec: ContainerSpec) -> None:
    # papaia-ctl has no restart verb. The `&&` matters: leaving the stack down is
    # recoverable, starting one that never came down cleanly is not.
    command = _command(_stack(spec, "restart"), spec)
    assert " && " in command
    stop, start = command.split(" && ")
    assert stop.endswith(f"papaia-ctl stop --config-dir={_CONFIG}")
    assert start.endswith(f"papaia-ctl start --config-dir={_CONFIG}")


def test_a_stack_action_never_touches_the_addons(spec: ContainerSpec) -> None:
    # `papaia-ctl stop` accepts --addons, and passing it would take every add-on
    # down with the core stack -- the bulk action this feature deliberately omits.
    for action in ("start", "stop", "restart"):
        assert "--addons" not in " ".join(_stack(spec, action))


def test_the_stack_runner_inherits_the_managers_mounts(spec: ContainerSpec) -> None:
    # Same reason as the restore runner: path parity and Docker socket access
    # hold by construction rather than by being re-derived here.
    args = _stack(spec, "stop")
    volumes = [a for i, a in enumerate(args) if args[i - 1] == "--volume"]
    assert f"{_WORKSPACE}:{_WORKSPACE}" in volumes
    assert "/var/run/docker.sock:/var/run/docker.sock" in volumes


def test_the_stack_runner_is_never_restarted_by_the_daemon(spec: ContainerSpec) -> None:
    args = _stack(spec, "stop")
    assert args[args.index("--restart") + 1] == "no"


def test_an_unknown_stack_action_is_refused(spec: ContainerSpec) -> None:
    with pytest.raises(ValueError, match="is not in"):
        _stack(spec, "uninstall")


def test_clean_up_rides_along_with_the_stop_half_of_a_restart(spec: ContainerSpec) -> None:
    # A restart that removes the containers in between is a full recreate. The
    # flag belongs on the stop, which is the only half that has one.
    stop, start = _command(_stack(spec, "restart", clean_up=True), spec).split(" && ")
    assert stop.endswith("--clean-up")
    assert "--clean-up" not in start


def test_clean_up_is_refused_on_a_start(spec: ContainerSpec) -> None:
    # papaia-ctl start has no such flag and stops nothing, so honouring it would
    # be a lie.
    with pytest.raises(ValueError, match="needs something to stop"):
        _stack(spec, "start", clean_up=True)


def test_the_legacy_restore_point_label_is_still_read() -> None:
    # A restore recreates the manager mid-operation, so the new code routinely
    # inspects a runner the previous version started.
    payload = json.loads(json.dumps(_INSPECT))
    payload[0]["Name"] = "/papaia-restore-something-else"
    payload[0]["Config"]["Labels"] = {"de.fidonis.restore-point": _RESTORE_POINT}
    assert _status_from_inspect(payload).target == _RESTORE_POINT


# ---------------------------------------------------------------------------
# Upgrade runner
# ---------------------------------------------------------------------------


def _upgrade(spec: ContainerSpec, version: str = "1.2.0", **kwargs: object) -> list[str]:
    return build_upgrade_run_args(
        spec,
        target_version=version,
        workspace_dir=_WORKSPACE,
        config_dir=_CONFIG,
        **kwargs,  # type: ignore[arg-type]
    )


def test_an_upgrade_runner_is_told_apart_from_a_restore_and_a_stack(
    spec: ContainerSpec,
) -> None:
    args = _upgrade(spec)
    labels = [args[i + 1] for i, a in enumerate(args) if a == "--label"]
    assert "de.fidonis.module=papaia-upgrade" in labels
    assert "de.fidonis.runner-target=1.2.0" in labels
    assert args[args.index("--name") + 1] == "papaia-upgrade-1.2.0"


def test_the_upgrade_runner_pins_the_target_version(spec: ContainerSpec) -> None:
    # Never omitted. Without --version papaia-ctl means "go to whatever is
    # newest", and a tag published between the operator reading the migration
    # list and clicking the button would move the deployment somewhere nobody
    # reviewed.
    assert "--version=1.2.0" in _upgrade(spec)


def test_the_upgrade_is_non_interactive(spec: ContainerSpec) -> None:
    # There is no TTY here, and cmd_upgrade refuses to proceed without a
    # confirmation. The operator gave it in the browser; this flag is that.
    assert "-y" in _upgrade(spec)


def test_the_upgrade_runs_papaia_ctl_from_the_mounted_workspace(
    spec: ContainerSpec,
) -> None:
    assert _command(_upgrade(spec), spec) == (
        f"bash {_WORKSPACE}/papaia/tools/papaia-ctl upgrade"
        f" --config-dir={_CONFIG} --version=1.2.0 -y"
    )


def test_force_and_no_backup_are_absent_unless_requested(spec: ContainerSpec) -> None:
    args = _upgrade(spec)
    assert "--force" not in args
    assert "--no-backup" not in args


def test_force_and_no_backup_are_passed_when_requested(spec: ContainerSpec) -> None:
    args = _upgrade(spec, force=True, no_backup=True)
    assert "--force" in args
    assert "--no-backup" in args


def test_the_upgrade_runner_never_passes_a_backup_dir(spec: ContainerSpec) -> None:
    # papaia-ctl upgrade has no such flag -- it delegates to cmd_backup, which
    # resolves the directory from the config bundle. Passing one would be
    # rejected as an unknown option, after the confirmation and before anything
    # useful happened.
    assert not any(a.startswith("--backup-dir") for a in _upgrade(spec))


def test_the_upgrade_runner_inherits_the_managers_mounts(spec: ContainerSpec) -> None:
    args = _upgrade(spec)
    volumes = [a for i, a in enumerate(args) if args[i - 1] == "--volume"]
    assert f"{_WORKSPACE}:{_WORKSPACE}" in volumes
    assert f"{_CONFIG}:{_CONFIG}" in volumes
    assert f"{_BACKUP}:{_BACKUP}" in volumes
    assert "/var/run/docker.sock:/var/run/docker.sock" in volumes
    assert args[args.index("--user") + 1] == "1000:1000"
    assert args[args.index("--group-add") + 1] == "999"


def test_the_upgrade_runner_is_never_restarted_by_the_daemon(spec: ContainerSpec) -> None:
    # An upgrade that failed has to stay failed and visible, not be retried by
    # the daemon against a half-migrated configuration.
    args = _upgrade(spec)
    assert args[args.index("--restart") + 1] == "no"


@pytest.mark.parametrize(
    "version",
    ["", "1.2", "v1.2.0", "1.2.0-rc.1", "1.2.0; rm -rf /", "--force", "../1.2.0", "1.2.0\n"],
)
def test_an_invalid_target_version_is_refused_before_any_argv_is_built(
    spec: ContainerSpec, version: str
) -> None:
    # The value reaches both a `--version=` argv and the container name, so a
    # well-formed release version is the only thing that may get past here.
    assert not is_valid_target_version(version)
    with pytest.raises(ValueError, match="is not a release version"):
        _upgrade(spec, version)


def test_a_release_version_is_accepted() -> None:
    assert is_valid_target_version("1.2.0")
    assert is_valid_target_version("10.0.11")


# ---------------------------------------------------------------------------
# Upgrade runner with the image cleanup
# ---------------------------------------------------------------------------


def _labels(args: list[str]) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == "--label"]


def test_the_cleanup_is_absent_unless_requested(spec: ContainerSpec) -> None:
    # The bare papaia-ctl invocation is what every existing run was, and what an
    # operator who unticked the box still gets -- no wrapper shell at all.
    args = _upgrade(spec)
    assert "-c" not in args
    assert not any(label.startswith("de.fidonis.upgrade-prune-images") for label in _labels(args))


def test_the_cleanup_is_a_wrapper_around_the_unchanged_papaia_ctl_command(
    spec: ContainerSpec,
) -> None:
    args = _upgrade(spec, force=True, no_backup=True, prune_images=True)
    tail = args[args.index(spec.image) + 1 :]
    assert tail[:2] == ["bash", "-c"]
    # `$0`, the two paths the cleanup needs, then papaia-ctl's whole argv --
    # every value arrives as a positional parameter, none is spliced into the
    # script text.
    assert tail[3:6] == ["papaia-upgrade", _CONFIG, _WORKSPACE]
    # The path is a `Path`, so it carries backslashes when the suite runs on Windows.
    assert [a.replace("\\", "/") for a in tail[6:]] == [
        "bash",
        f"{_WORKSPACE}/papaia/tools/papaia-ctl",
        "upgrade",
        f"--config-dir={_CONFIG}",
        "--version=1.2.0",
        "-y",
        "--force",
        "--no-backup",
    ]
    script = tail[2]
    assert _CONFIG not in script
    assert _WORKSPACE not in script
    assert "1.2.0" not in script


def test_the_cleanup_runner_is_labelled(spec: ContainerSpec) -> None:
    assert "de.fidonis.upgrade-prune-images=true" in _labels(_upgrade(spec, prune_images=True))


def test_the_label_is_read_back_from_a_runner_the_previous_manager_started() -> None:
    payload = json.loads(json.dumps(_INSPECT))
    payload[0]["Name"] = "/papaia-upgrade-1.2.0"
    payload[0]["Config"]["Labels"] = {
        "de.fidonis.runner-target": "1.2.0",
        "de.fidonis.upgrade-prune-images": "true",
    }
    assert _status_from_inspect(payload, UPGRADE_KIND).prune_images is True
    payload[0]["Config"]["Labels"].pop("de.fidonis.upgrade-prune-images")
    assert _status_from_inspect(payload, UPGRADE_KIND).prune_images is False


@pytest.mark.parametrize("prune", [False, True])
def test_no_backup_is_read_back_from_the_runners_command_line(
    spec: ContainerSpec, prune: bool
) -> None:
    # The flag is the one thing the log cannot tell once its opening lines are gone.
    args = _upgrade(spec, no_backup=True, prune_images=prune)
    payload = json.loads(json.dumps(_INSPECT))
    payload[0]["Name"] = "/papaia-upgrade-1.2.0"
    payload[0]["Config"]["Cmd"] = args[args.index(spec.image) + 1 :]
    assert _status_from_inspect(payload, UPGRADE_KIND).no_backup is True
    args = _upgrade(spec, prune_images=prune)
    payload[0]["Config"]["Cmd"] = args[args.index(spec.image) + 1 :]
    assert _status_from_inspect(payload, UPGRADE_KIND).no_backup is False


def test_a_runner_without_a_command_line_has_no_no_backup() -> None:
    assert _status_from_inspect(_status_payload("exited", 0)).no_backup is False


# `bash` on a Windows PATH is usually the WSL launcher, which does not pass a
# multi-line `-c` script through intact; the suite runs this on Linux in CI.
@pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None, reason="needs a POSIX bash"
)
@pytest.mark.parametrize(("ctl_exit", "cleanup_runs"), [(0, True), (3, False)])
def test_the_wrapper_cleans_up_only_after_success_and_keeps_the_exit_code(
    tmp_path: Path, ctl_exit: int, cleanup_runs: bool
) -> None:
    # Executed for real with a stand-in papaia-ctl and a stand-in `python`. Two
    # properties carry the design: the cleanup must not run after a failed
    # upgrade, and a cleanup that fails must not change the upgrade's outcome.
    log = tmp_path / "cleanup.log"
    (tmp_path / "ctl.sh").write_text(f"exit {ctl_exit}\n", encoding="utf-8", newline="\n")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "python"
    fake.write_text(
        f'#!/bin/bash\necho "$@" >> "{log.as_posix()}"\nexit 1\n', encoding="utf-8", newline="\n"
    )
    fake.chmod(0o755)

    proc = subprocess.run(
        ["bash", "-c", _UPGRADE_WITH_PRUNE, "papaia-upgrade", "/cfg", "/ws",
         "bash", str(tmp_path / "ctl.sh")],
        env={**os.environ, "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == ctl_exit
    assert log.exists() is cleanup_runs
    if cleanup_runs:
        assert log.read_text().strip() == (
            "-m app.core.images prune --config-dir /cfg --workspace-dir /ws"
        )
        # The stand-in failed (exit 1); the run still reports the upgrade's 0.
        assert "Image cleanup skipped" in proc.stdout


def _stub_docker(monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Run `script` where `docker` would run, with the stream wiring the caller asked for."""
    real = asyncio.create_subprocess_exec

    async def _exec(*_argv: str, **kwargs: object) -> asyncio.subprocess.Process:
        return await real(sys.executable, "-c", script, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runner.asyncio, "create_subprocess_exec", _exec)


_CORE_STREAMS = """
import sys
def out(line): print(line, flush=True)
def err(line): print(line, file=sys.stderr, flush=True)
out("[papaia-ctl] Starting the stack...")
err("NPM provisioning skipped: NPM API did not become ready")
err("[!] NPM proxy-host provisioning failed. Once the stack is healthy, run it.")
err("Keycloak role sync skipped: Keycloak did not become ready")
out("[ok] start complete.")
"""


def test_the_runner_log_carries_what_the_core_writes_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_docker(monkeypatch, _CORE_STREAMS)
    log = asyncio.run(runner.runner_log("papaia-upgrade-1.8.0"))
    assert log.index("Starting the stack") < log.index("NPM provisioning skipped")
    assert log.index("Keycloak role sync skipped") < log.index("start complete")
    problems = upgrade.provisioning_problems(log, workspace_dir="/w", config_dir="/c")
    assert [p.step for p in problems] == ["npm-provision", "keycloak-role-sync"]


def test_a_merged_docker_call_still_reports_why_it_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_docker(
        monkeypatch, "import sys; print('No such container', file=sys.stderr); sys.exit(1)"
    )
    with pytest.raises(RunnerError, match="No such container"):
        asyncio.run(runner._docker("logs", "gone", merge_stderr=True))


def test_a_runner_log_that_cannot_be_read_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_docker(monkeypatch, "import sys; sys.exit(1)")
    assert asyncio.run(runner.runner_log("gone")) == ""


def test_other_docker_calls_keep_stderr_out_of_their_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_docker(
        monkeypatch, "import sys; print('[]'); print('a warning', file=sys.stderr)"
    )
    assert asyncio.run(runner._docker("inspect", "x")).strip() == "[]"
