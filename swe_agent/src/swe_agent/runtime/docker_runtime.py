"""Docker-based implementation of ContainerRuntime and ContainerSession."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import subprocess

from swe_agent import debug_log
from swe_agent.models import ContainerLostError, ContainerSpawnError
from swe_agent.runtime.protocol import ExecResult


_MANAGED_LABEL = "swe-agent.managed=true"
_TRANSPORT_ERROR_CODES = frozenset({125, 137})


def _decode_output(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


class DockerSession:
    """Active Docker container session supporting stateless command execution."""

    def __init__(self, container_id: str) -> None:
        self._container_id = container_id
        self._closed = False

    @property
    def container_id(self) -> str:
        return self._container_id

    def exec(
        self,
        cmd: list[str],
        *,
        stdin: bytes | None = None,
        timeout_sec: float = 60.0,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        """Execute a command inside the container via `docker exec`."""
        docker_cmd = ["docker", "exec"]
        if stdin is not None:
            docker_cmd.append("-i")
        if workdir is not None:
            docker_cmd.extend(["-w", workdir])
        if env:
            for key, value in env.items():
                docker_cmd.extend(["-e", f"{key}={value}"])
        docker_cmd.append(self._container_id)
        docker_cmd.extend(cmd)

        try:
            result = subprocess.run(
                docker_cmd,
                input=stdin,
                capture_output=True,
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecResult(
                exit_code=124,
                stdout=_decode_output(exc.stdout),
                stderr=_decode_output(exc.stderr),
                timed_out=True,
            )
        except FileNotFoundError as exc:
            if not self.is_running():
                raise ContainerLostError(
                    f"Container {self._container_id} lost: {exc}"
                ) from exc
            raise ContainerLostError(f"Docker CLI unavailable: {exc}") from exc

        if result.returncode in _TRANSPORT_ERROR_CODES and not self.is_running():
            raise ContainerLostError(
                f"Container {self._container_id} lost (exit code {result.returncode})"
            )

        return ExecResult(
            exit_code=result.returncode,
            stdout=_decode_output(result.stdout),
            stderr=_decode_output(result.stderr),
            timed_out=False,
        )

    def is_running(self) -> bool:
        """Return True if the container is currently running."""
        try:
            result = subprocess.run(
                [
                    "docker",
                    "inspect",
                    "-f",
                    "{{.State.Running}}",
                    self._container_id,
                ],
                capture_output=True,
                text=True,
                timeout=10.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0 and result.stdout.strip().lower() == "true"

    def close(self) -> None:
        """Force-remove the container. Safe to call multiple times."""
        if self._closed:
            return
        self._closed = True
        try:
            subprocess.run(
                ["docker", "rm", "-f", self._container_id],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass


class DockerRuntime:
    """Docker CLI-backed ContainerRuntime."""

    def check_available(self) -> None:
        """Verify that the Docker CLI and daemon are reachable."""
        try:
            result = subprocess.run(
                ["docker", "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise ContainerSpawnError(f"Docker unavailable: {exc}") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit code {result.returncode}"
            raise ContainerSpawnError(f"Docker daemon unreachable: {detail}")

    def ensure_image(self, image: str, platform: str | None = None) -> None:
        """Ensure the requested image exists locally, pulling with one retry if missing."""
        try:
            inspect = subprocess.run(
                ["docker", "image", "inspect", image],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise ContainerSpawnError(
                f"Failed to inspect image {image}: {exc}"
            ) from exc

        if inspect.returncode == 0:
            debug_log.emit("DOCKER", f"Image cached locally: {image}")
            return

        pull_cmd = ["docker", "pull"]
        if platform:
            pull_cmd.extend(["--platform", platform])
        pull_cmd.append(image)

        debug_log.emit("DOCKER", f"Pulling image {image} (platform={platform or 'default'})...")

        last_error = ""
        for _ in range(2):
            try:
                pull = subprocess.run(
                    pull_cmd,
                    capture_output=True,
                    text=True,
                    timeout=300.0,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
                last_error = str(exc)
                continue

            if pull.returncode == 0:
                return
            last_error = pull.stderr.strip() or f"exit code {pull.returncode}"

        raise ContainerSpawnError(
            f"Failed to pull image {image}: {last_error}"
        )

    @contextmanager
    def session(
        self,
        image: str,
        *,
        run_id: str,
        task_id: str,
        workdir: str = "/testbed",
        platform: str | None = None,
    ) -> Iterator[DockerSession]:
        """Spawn a managed container and guarantee its removal on exit."""
        if platform is None and "x86_64" in image:
            platform = "linux/amd64"
        self.ensure_image(image, platform=platform)

        run_cmd = [
            "docker",
            "run",
            "-d",
            "--label",
            _MANAGED_LABEL,
            "--label",
            f"swe-agent.run_id={run_id}",
            "--label",
            f"swe-agent.task_id={task_id}",
            "-w",
            workdir,
        ]
        if platform:
            run_cmd.extend(["--platform", platform])
        run_cmd.extend([image, "sleep", "infinity"])

        try:
            result = subprocess.run(
                run_cmd,
                capture_output=True,
                text=True,
                timeout=60.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise ContainerSpawnError(
                f"Failed to spawn container for {image}: {exc}"
            ) from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or f"exit code {result.returncode}"
            raise ContainerSpawnError(
                f"Failed to spawn container for {image}: {detail}"
            )

        container_id = result.stdout.strip()
        if not container_id:
            raise ContainerSpawnError(
                f"Docker returned empty container ID for {image}"
            )

        debug_log.emit("DOCKER", f"Container started: {container_id[:12]} ({task_id})")
        session = DockerSession(container_id)
        try:
            yield session
        finally:
            debug_log.emit("DOCKER", f"Removing container: {container_id[:12]} ({task_id})")
            session.close()

    def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]:
        """Find and force-remove managed containers, optionally filtered by run_id."""
        ps_cmd = ["docker", "ps", "-aq", "--filter", f"label={_MANAGED_LABEL}"]
        if run_id is not None:
            ps_cmd.extend(["--filter", f"label=swe-agent.run_id={run_id}"])

        try:
            result = subprocess.run(
                ps_cmd,
                capture_output=True,
                text=True,
                timeout=15.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return []

        if result.returncode != 0:
            return []

        container_ids = [
            line.strip() for line in result.stdout.splitlines() if line.strip()
        ]
        if not container_ids:
            return []

        try:
            subprocess.run(
                ["docker", "rm", "-f", *container_ids],
                capture_output=True,
                text=True,
                timeout=30.0,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            pass

        return container_ids
