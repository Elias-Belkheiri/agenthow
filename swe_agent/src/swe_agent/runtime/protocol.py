"""Protocols and value types for container runtimes."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ExecResult:
    """Result of executing a command inside a container."""

    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


class ContainerSession(Protocol):
    """Active container session supporting stateless command execution."""

    @property
    def container_id(self) -> str: ...

    def exec(
        self,
        cmd: list[str],
        *,
        stdin: bytes | None = None,
        timeout_sec: float = 60.0,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult: ...

    def is_running(self) -> bool: ...

    def close(self) -> None: ...


class ContainerRuntime(Protocol):
    """Lifecycle manager for isolated task containers."""

    def check_available(self) -> None: ...

    def session(
        self,
        image: str,
        *,
        run_id: str,
        task_id: str,
        workdir: str = "/testbed",
        platform: str | None = None,
    ) -> AbstractContextManager[ContainerSession]: ...

    def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]: ...
