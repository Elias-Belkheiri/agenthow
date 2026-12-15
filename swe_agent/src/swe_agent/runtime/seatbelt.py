"""Fail-closed macOS Seatbelt (sandbox-exec) bash runner."""

from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
from typing import Sequence

from pydantic import BaseModel

from swe_agent.models import SweAgentError

_SENSITIVE_HOME_SUBPATHS: tuple[str, ...] = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".config/gh",
    "Library/Keychains",
)

_DEFAULT_BASH_ENV: dict[str, str] = {
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "CI": "true",
}


class SeatbeltUnavailableError(SweAgentError):
    """Raised when macOS Seatbelt or the target workspace is unavailable."""


class SeatbeltExecResult(BaseModel):
    """Result of executing a command inside a macOS Seatbelt sandbox."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False


def _escape_sb_string(value: str) -> str:
    """Escape backslashes and double quotes for Seatbelt Scheme string literals."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _resolve_safe_tmpdir(resolved_workspace: Path) -> Path | None:
    """Return resolved TMPDIR if it is a macOS per-user temp dir not enclosing workspace."""
    raw_tmpdir = os.environ.get("TMPDIR", "").strip()
    if not raw_tmpdir:
        return None
    if not (
        raw_tmpdir.startswith("/var/folders/")
        or raw_tmpdir == "/var/folders"
        or raw_tmpdir.startswith("/private/var/folders/")
        or raw_tmpdir == "/private/var/folders"
    ):
        return None
    resolved_tmp = Path(raw_tmpdir).resolve()
    if not str(resolved_tmp).startswith("/private/var/folders/"):
        return None
    # Do not widen write access if workspace is nested inside TMPDIR (e.g. pytest tmp_path).
    if resolved_workspace != resolved_tmp and resolved_workspace.is_relative_to(resolved_tmp):
        return None
    return resolved_tmp


def build_seatbelt_profile(
    workspace_root: Path,
    *,
    allow_network: bool = False,
    extra_writable_dirs: Sequence[Path] = (),
) -> str:
    """Build a fail-closed macOS Seatbelt (.sb) profile for workspace-confined execution."""
    resolved_workspace = workspace_root.resolve()

    lines: list[str] = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
        f'(allow file-write* (subpath "{_escape_sb_string(str(resolved_workspace))}"))',
        '(allow file-write* (subpath "/private/tmp"))',
        '(allow file-write* (literal "/dev/null"))',
        '(allow file-write* (literal "/dev/tty"))',
    ]

    safe_tmpdir = _resolve_safe_tmpdir(resolved_workspace)
    if safe_tmpdir is not None:
        lines.append(f'(allow file-write* (subpath "{_escape_sb_string(str(safe_tmpdir))}"))')

    for extra_dir in extra_writable_dirs:
        resolved_extra = extra_dir.resolve()
        lines.append(
            f'(allow file-write* (subpath "{_escape_sb_string(str(resolved_extra))}"))'
        )

    home = Path.home().resolve()
    for rel_path in _SENSITIVE_HOME_SUBPATHS:
        sensitive = home / rel_path
        lines.append(f'(deny file-read* (subpath "{_escape_sb_string(str(sensitive))}"))')

    if not allow_network:
        lines.append("(deny network*)")

    return "\n".join(lines) + "\n"


def truncate_output(text: str, max_bytes: int = 8192) -> tuple[str, bool]:
    """Truncate text to at most max_bytes, keeping 25% head and 75% tail."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", bool(raw)

    placeholder = f"\n... [omitted {len(raw)} bytes] ...\n".encode("utf-8")
    if max_bytes <= len(placeholder):
        return raw[:max_bytes].decode("utf-8", errors="ignore"), True

    usable = max_bytes - len(placeholder)
    head_bytes = int(usable * 0.25)
    tail_bytes = usable - head_bytes

    head_str = raw[:head_bytes].decode("utf-8", errors="ignore")
    tail_str = raw[-tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes > 0 else ""
    omitted = len(raw) - len(head_str.encode("utf-8")) - len(tail_str.encode("utf-8"))
    marker = f"\n... [omitted {omitted} bytes] ...\n"
    return f"{head_str}{marker}{tail_str}", True


class SeatbeltRunner:
    """Fail-closed subprocess runner confined by macOS sandbox-exec."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        allow_network: bool = False,
        sandbox_exec_path: Path = Path("/usr/bin/sandbox-exec"),
        max_output_bytes: int = 8192,
        extra_writable_dirs: Sequence[Path] = (),
    ) -> None:
        if not workspace_root.is_dir():
            raise SeatbeltUnavailableError(
                f"Workspace root is not an existing directory: {workspace_root}"
            )
        if not sandbox_exec_path.is_file():
            raise SeatbeltUnavailableError(
                f"macOS sandbox-exec binary not found at: {sandbox_exec_path}"
            )
        self.workspace_root = workspace_root.resolve()
        self.allow_network = allow_network
        self.sandbox_exec_path = sandbox_exec_path
        self.max_output_bytes = max_output_bytes
        self.extra_writable_dirs = tuple(extra_writable_dirs)

    def run(self, command: str, *, timeout_s: int = 60) -> SeatbeltExecResult:
        """Execute a bash command inside the Seatbelt sandbox."""
        profile = build_seatbelt_profile(
            self.workspace_root,
            allow_network=self.allow_network,
            extra_writable_dirs=self.extra_writable_dirs,
        )
        env = dict(os.environ)
        env.update(_DEFAULT_BASH_ENV)

        proc = subprocess.Popen(
            [str(self.sandbox_exec_path), "-p", profile, "/bin/bash", "-lc", command],
            cwd=str(self.workspace_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=env,
            start_new_session=True,
        )

        timed_out = False
        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
            exit_code = proc.returncode if proc.returncode is not None else -1
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
            exit_code = proc.returncode if proc.returncode is not None else -1

        truncated_stdout, stdout_was_truncated = truncate_output(
            stdout or "", max_bytes=self.max_output_bytes
        )
        truncated_stderr, stderr_was_truncated = truncate_output(
            stderr or "", max_bytes=self.max_output_bytes
        )

        return SeatbeltExecResult(
            exit_code=exit_code,
            stdout=truncated_stdout,
            stderr=truncated_stderr,
            timed_out=timed_out,
            truncated=stdout_was_truncated or stderr_was_truncated,
        )
