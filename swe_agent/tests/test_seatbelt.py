"""Tests for the fail-closed macOS Seatbelt bash runner."""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

from swe_agent.models import SweAgentError
from swe_agent.runtime.seatbelt import (
    SeatbeltExecResult,
    SeatbeltRunner,
    SeatbeltUnavailableError,
    build_seatbelt_profile,
    truncate_output,
)

_IS_MACOS_WITH_SANDBOX = (
    sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file()
)


def test_seatbelt_unavailable_error_inherits_swe_agent_error() -> None:
    assert issubclass(SeatbeltUnavailableError, SweAgentError)


def test_build_seatbelt_profile_rules_and_denies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    fake_tmpdir = "/private/var/folders/ab/cdef1234/T"
    monkeypatch.setenv("TMPDIR", fake_tmpdir)

    profile = build_seatbelt_profile(workspace, allow_network=False)

    assert "(version 1)" in profile
    assert "(deny file-write*)" in profile
    assert f'(allow file-write* (subpath "{workspace.resolve()}"))' in profile
    assert '(allow file-write* (subpath "/private/tmp"))' in profile
    assert '(allow file-write* (literal "/dev/null"))' in profile
    assert '(allow file-write* (literal "/dev/tty"))' in profile
    assert f'(allow file-write* (subpath "{fake_tmpdir}"))' in profile

    home = Path.home().resolve()
    for sensitive in (".ssh", ".aws", ".gnupg", ".config/gh", "Library/Keychains"):
        assert f'(deny file-read* (subpath "{home / sensitive}"))' in profile

    assert "(deny network*)" in profile


def test_build_seatbelt_profile_network_toggle(tmp_path: Path) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()

    profile_denied = build_seatbelt_profile(workspace, allow_network=False)
    profile_allowed = build_seatbelt_profile(workspace, allow_network=True)

    assert "(deny network*)" in profile_denied
    assert "(deny network*)" not in profile_allowed


def test_build_seatbelt_profile_ignores_tmpdir_outside_var_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.setenv("TMPDIR", "/Users/someone/custom_tmp")

    profile = build_seatbelt_profile(workspace, allow_network=False)

    assert "/Users/someone/custom_tmp" not in profile


def test_seatbelt_runner_fail_closed_missing_sandbox_exec(tmp_path: Path) -> None:
    missing = tmp_path / "nonexistent-sandbox-exec"
    with pytest.raises(SeatbeltUnavailableError, match="sandbox-exec"):
        SeatbeltRunner(tmp_path, sandbox_exec_path=missing)


def test_seatbelt_runner_fail_closed_missing_workspace(tmp_path: Path) -> None:
    missing_dir = tmp_path / "does_not_exist"
    with pytest.raises(SeatbeltUnavailableError, match="Workspace"):
        SeatbeltRunner(missing_dir)


def test_truncate_output_within_limit() -> None:
    text = "hello world"
    result, truncated = truncate_output(text, max_bytes=1024)
    assert result == text
    assert truncated is False


def test_truncate_output_preserves_25_head_75_tail() -> None:
    head_marker = "HEAD_" * 200  # 1000 bytes
    middle = "MID_" * 2000      # 8000 bytes
    tail_marker = "TAIL_" * 400  # 2000 bytes
    text = f"{head_marker}{middle}{tail_marker}"

    result, truncated = truncate_output(text, max_bytes=1024)

    assert truncated is True
    assert len(result.encode("utf-8")) <= 1024
    assert result.startswith("HEAD_")
    assert result.endswith("TAIL_")
    assert "omitted" in result

    # Verify ~25% head / ~75% tail split around the omission marker
    marker_start = result.index("\n... [omitted ")
    marker_end = result.index(" bytes] ...\n") + len(" bytes] ...\n")
    head_part = result[:marker_start]
    tail_part = result[marker_end:]
    assert len(tail_part) > len(head_part) * 2


@pytest.mark.skipif(not _IS_MACOS_WITH_SANDBOX, reason="Requires macOS /usr/bin/sandbox-exec")
def test_seatbelt_integration_allows_write_inside_workspace(tmp_path: Path) -> None:
    runner = SeatbeltRunner(tmp_path, allow_network=False)
    target = tmp_path / "allowed.txt"

    result = runner.run(f"echo 'ok' > '{target}'")

    assert isinstance(result, SeatbeltExecResult)
    assert result.exit_code == 0
    assert result.timed_out is False
    assert target.read_text(encoding="utf-8").strip() == "ok"


@pytest.mark.skipif(not _IS_MACOS_WITH_SANDBOX, reason="Requires macOS /usr/bin/sandbox-exec")
def test_seatbelt_integration_denies_write_outside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    escape_target = tmp_path / "escape.txt"

    runner = SeatbeltRunner(workspace, allow_network=False)
    result = runner.run(f"touch '{escape_target}'")

    assert result.exit_code != 0
    assert not escape_target.exists()


@pytest.mark.skipif(not _IS_MACOS_WITH_SANDBOX, reason="Requires macOS /usr/bin/sandbox-exec")
def test_seatbelt_integration_denies_network_when_disabled(tmp_path: Path) -> None:
    runner = SeatbeltRunner(tmp_path, allow_network=False)
    cmd = (
        f"{sys.executable} -c "
        "\"import socket; socket.create_connection(('1.1.1.1', 80), timeout=1)\""
    )

    result = runner.run(cmd, timeout_s=5)

    assert result.exit_code != 0
    assert result.timed_out is False


@pytest.mark.skipif(not _IS_MACOS_WITH_SANDBOX, reason="Requires macOS /usr/bin/sandbox-exec")
def test_seatbelt_integration_timeout_kills_process_group(tmp_path: Path) -> None:
    runner = SeatbeltRunner(tmp_path, allow_network=False)

    result = runner.run("sleep 30", timeout_s=1)

    assert result.timed_out is True
    assert result.exit_code != 0
