"""Tests for ContainerRuntime protocol and DockerRuntime."""

from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from swe_agent.models import ContainerLostError, ContainerSpawnError
from swe_agent.runtime.docker_runtime import DockerRuntime, DockerSession
from swe_agent.runtime.protocol import ExecResult


def _completed(
    args: list[str] | None = None,
    returncode: int = 0,
    stdout: str | bytes = "",
    stderr: str | bytes = "",
) -> subprocess.CompletedProcess[object]:
    return subprocess.CompletedProcess(
        args=args or ["docker"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_check_available_succeeds_when_daemon_responds() -> None:
    runtime = DockerRuntime()
    with patch("swe_agent.runtime.docker_runtime.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout="24.0.7\n")
        runtime.check_available()
        cmd = mock_run.call_args[0][0]
        assert cmd[:2] == ["docker", "info"]


def test_check_available_raises_spawn_error_when_missing_or_unreachable() -> None:
    runtime = DockerRuntime()
    with patch(
        "swe_agent.runtime.docker_runtime.subprocess.run",
        side_effect=FileNotFoundError("docker"),
    ):
        with pytest.raises(ContainerSpawnError):
            runtime.check_available()

    with patch(
        "swe_agent.runtime.docker_runtime.subprocess.run",
        return_value=_completed(returncode=1, stderr="Cannot connect to the Docker daemon"),
    ):
        with pytest.raises(ContainerSpawnError):
            runtime.check_available()


def test_ensure_image_pulls_with_retry_and_platform() -> None:
    runtime = DockerRuntime()
    with patch("swe_agent.runtime.docker_runtime.subprocess.run") as mock_run:
        # inspect fails -> pull fails once -> retry pull succeeds
        mock_run.side_effect = [
            _completed(returncode=1),
            _completed(returncode=1, stderr="transient error"),
            _completed(returncode=0),
        ]
        runtime.ensure_image("python:3.10-slim", platform="linux/amd64")
        assert mock_run.call_count == 3
        pull_cmd = mock_run.call_args_list[1][0][0]
        assert pull_cmd == ["docker", "pull", "--platform", "linux/amd64", "python:3.10-slim"]

    with patch("swe_agent.runtime.docker_runtime.subprocess.run") as mock_run:
        mock_run.side_effect = [
            _completed(returncode=1),
            _completed(returncode=1, stderr="err1"),
            _completed(returncode=1, stderr="err2"),
        ]
        with pytest.raises(ContainerSpawnError):
            runtime.ensure_image("missing:latest")


def test_session_spawns_with_labels_workdir_and_always_removes_on_exception() -> None:
    runtime = DockerRuntime()
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _completed(cmd, returncode=0)
        if cmd[:2] == ["docker", "run"]:
            return _completed(cmd, returncode=0, stdout="cid-12345\n")
        if cmd[:3] == ["docker", "rm", "-f"]:
            return _completed(cmd, returncode=0)
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("swe_agent.runtime.docker_runtime.subprocess.run", side_effect=fake_run):
        with pytest.raises(RuntimeError, match="boom"):
            with runtime.session(
                "swebench/test:latest",
                run_id="run-42",
                task_id="django__django-1",
            ) as sess:
                assert sess.container_id == "cid-12345"
                raise RuntimeError("boom")

    run_cmd = next(c for c in calls if c[:2] == ["docker", "run"])
    assert "--label" in run_cmd
    assert "swe-agent.managed=true" in run_cmd
    assert "swe-agent.run_id=run-42" in run_cmd
    assert "swe-agent.task_id=django__django-1" in run_cmd
    assert "-w" in run_cmd
    assert run_cmd[run_cmd.index("-w") + 1] == "/testbed"
    assert run_cmd[-2:] == ["sleep", "infinity"]

    rm_cmds = [c for c in calls if c[:3] == ["docker", "rm", "-f"]]
    assert rm_cmds == [["docker", "rm", "-f", "cid-12345"]]


def test_session_auto_selects_linux_amd64_for_x86_64_images() -> None:
    runtime = DockerRuntime()
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["docker", "image", "inspect"]:
            return _completed(cmd, returncode=1)
        if cmd[:2] == ["docker", "pull"]:
            return _completed(cmd, returncode=0)
        if cmd[:2] == ["docker", "run"]:
            return _completed(cmd, returncode=0, stdout="cid-amd64\n")
        if cmd[:3] == ["docker", "rm", "-f"]:
            return _completed(cmd, returncode=0)
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("swe_agent.runtime.docker_runtime.subprocess.run", side_effect=fake_run):
        with runtime.session(
            "swebench/sweb.eval.x86_64.sympy_1776_sympy-14711:latest",
            run_id="run-1",
            task_id="sympy__sympy-14711",
        ):
            pass

    pull_cmd = next(c for c in calls if c[:2] == ["docker", "pull"])
    run_cmd = next(c for c in calls if c[:2] == ["docker", "run"])
    assert "--platform" in pull_cmd and pull_cmd[pull_cmd.index("--platform") + 1] == "linux/amd64"
    assert "--platform" in run_cmd and run_cmd[run_cmd.index("--platform") + 1] == "linux/amd64"


def test_exec_passes_stdin_workdir_env_and_returns_exec_result() -> None:
    session = DockerSession("cid-abc")
    with patch("swe_agent.runtime.docker_runtime.subprocess.run") as mock_run:
        mock_run.return_value = _completed(
            returncode=0,
            stdout=b"hello world\n",
            stderr=b"",
        )
        res = session.exec(
            ["cat"],
            stdin=b"hello world\n",
            timeout_sec=12.0,
            workdir="/app",
            env={"FOO": "bar", "BAZ": "1"},
        )

    assert res == ExecResult(exit_code=0, stdout="hello world\n", stderr="", timed_out=False)
    cmd = mock_run.call_args[0][0]
    assert cmd[:3] == ["docker", "exec", "-i"]
    assert "-w" in cmd and cmd[cmd.index("-w") + 1] == "/app"
    assert "-e" in cmd
    assert "FOO=bar" in cmd
    assert "BAZ=1" in cmd
    assert cmd[-2:] == ["cid-abc", "cat"]
    assert mock_run.call_args.kwargs["input"] == b"hello world\n"
    assert mock_run.call_args.kwargs["timeout"] == 12.0


def test_exec_handles_timeout_cleanly() -> None:
    session = DockerSession("cid-abc")
    exc = subprocess.TimeoutExpired(
        cmd=["docker", "exec", "cid-abc", "sleep", "30"],
        timeout=1.0,
        output=b"partial out",
        stderr=b"partial err",
    )
    with patch("swe_agent.runtime.docker_runtime.subprocess.run", side_effect=exc):
        res = session.exec(["sleep", "30"], timeout_sec=1.0)

    assert res.timed_out is True
    assert res.exit_code == 124
    assert res.stdout == "partial out"
    assert res.stderr == "partial err"


@pytest.mark.parametrize("exit_code", [125, 137])
def test_exec_checks_is_running_on_transport_error_and_raises_when_dead(
    exit_code: int,
) -> None:
    session = DockerSession("cid-dead")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        if cmd[:2] == ["docker", "exec"]:
            return _completed(cmd, returncode=exit_code, stderr=b"container died")
        if cmd[:2] == ["docker", "inspect"]:
            return _completed(cmd, returncode=0, stdout="false\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("swe_agent.runtime.docker_runtime.subprocess.run", side_effect=fake_run):
        with pytest.raises(ContainerLostError):
            session.exec(["echo", "hi"])


def test_exec_returns_result_if_137_but_container_still_running() -> None:
    session = DockerSession("cid-alive")

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        if cmd[:2] == ["docker", "exec"]:
            return _completed(cmd, returncode=137, stdout=b"", stderr=b"Killed")
        if cmd[:2] == ["docker", "inspect"]:
            return _completed(cmd, returncode=0, stdout="true\n")
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("swe_agent.runtime.docker_runtime.subprocess.run", side_effect=fake_run):
        res = session.exec(["some-oom-cmd"])
        assert res.exit_code == 137
        assert res.timed_out is False


def test_cleanup_by_run_id_queries_labels_and_removes_matching() -> None:
    runtime = DockerRuntime()
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[object]:
        calls.append(cmd)
        if cmd[:2] == ["docker", "ps"]:
            return _completed(cmd, returncode=0, stdout="cid-1\ncid-2\n")
        if cmd[:3] == ["docker", "rm", "-f"]:
            return _completed(cmd, returncode=0)
        raise AssertionError(f"Unexpected command: {cmd}")

    with patch("swe_agent.runtime.docker_runtime.subprocess.run", side_effect=fake_run):
        removed = runtime.cleanup_by_run_id(run_id="run-99")

    assert removed == ["cid-1", "cid-2"]
    ps_cmd = calls[0]
    assert ps_cmd == [
        "docker",
        "ps",
        "-aq",
        "--filter",
        "label=swe-agent.managed=true",
        "--filter",
        "label=swe-agent.run_id=run-99",
    ]
    assert calls[1] == ["docker", "rm", "-f", "cid-1", "cid-2"]


def test_cleanup_by_run_id_without_run_id_skips_rm_when_empty() -> None:
    runtime = DockerRuntime()
    with patch(
        "swe_agent.runtime.docker_runtime.subprocess.run",
        return_value=_completed(returncode=0, stdout=""),
    ) as mock_run:
        removed = runtime.cleanup_by_run_id()

    assert removed == []
    assert mock_run.call_count == 1
    assert mock_run.call_args[0][0] == [
        "docker",
        "ps",
        "-aq",
        "--filter",
        "label=swe-agent.managed=true",
    ]


@pytest.mark.docker
def test_docker_session_exec_timeout_isolation_and_cleanup() -> None:
    runtime = DockerRuntime()
    runtime.check_available()

    container_id: str | None = None
    with runtime.session(
        "python:3.10-slim",
        run_id="test-integration",
        task_id="docker-smoke",
        workdir="/tmp",
    ) as session:
        container_id = session.container_id
        assert session.is_running() is True

        res_hello = session.exec(["echo", "hello"])
        assert res_hello.exit_code == 0
        assert res_hello.stdout.strip() == "hello"
        assert res_hello.timed_out is False

        res_timeout = session.exec(["sleep", "30"], timeout_sec=1.0)
        assert res_timeout.timed_out is True

        res_ok = session.exec(["echo", "ok"])
        assert res_ok.exit_code == 0
        assert res_ok.stdout.strip() == "ok"
        assert res_ok.timed_out is False

    assert container_id is not None
    inspect = subprocess.run(
        ["docker", "inspect", container_id],
        capture_output=True,
        text=True,
    )
    assert inspect.returncode != 0
