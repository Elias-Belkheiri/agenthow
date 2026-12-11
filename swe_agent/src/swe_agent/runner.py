"""Resumable batch runner, checkpointing, circuit breaker, and signal handling."""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from swe_agent.models import (
    BudgetConfig,
    EvalResult,
    StopReason,
    TaskResult,
    TaskSpec,
)

_RETRYABLE_STOP_REASONS = frozenset(
    {
        StopReason.PROVIDER_UNAVAILABLE,
        StopReason.CONTAINER_SPAWN_FAILED,
        StopReason.CONTAINER_LOST,
        StopReason.CANCELLED,
    }
)


class TaskStatus(str, Enum):
    """Execution status of a task within a batch run."""

    PENDING = "pending"
    DONE = "done"
    ERROR_RETRYABLE = "error_retryable"
    FAILED = "failed"


class RunManifest(BaseModel):
    """Persistent checkpoint manifest for a batch run."""

    run_id: str
    created_at: str
    model: str
    base_url: str
    budget: BudgetConfig
    tasks: dict[str, TaskStatus]


class BatchSummary(BaseModel):
    """Aggregated outcome of a batch run."""

    run_id: str
    total_tasks: int
    completed: int
    resolved: int
    retryable_errors: int
    failed: int
    aborted_reason: str | None = None

    @property
    def resolved_count(self) -> int:
        """Alias for resolved count."""
        return self.resolved


class ControllerProtocol(Protocol):
    """Minimal controller interface required by BatchRunner."""

    def solve(
        self,
        task: TaskSpec,
        *,
        run_id: str,
        trace_path: Path | None = None,
    ) -> TaskResult: ...


class EvaluatorProtocol(Protocol):
    """Minimal evaluator interface required by BatchRunner."""

    def evaluate(
        self,
        task: TaskSpec,
        patch: str,
        *,
        run_id: str,
    ) -> EvalResult: ...


class RuntimeProtocol(Protocol):
    """Minimal runtime interface required by BatchRunner."""

    def check_available(self) -> None: ...

    def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]: ...


def validate_safe_id(value: str, label: str = "id") -> str:
    """Validate that a run_id or instance_id is a safe single path component."""
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError(f"Invalid {label}: {value!r}")
    return value


def write_text_atomic(path: Path, content: str) -> None:
    """Persist text atomically via a temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def write_manifest_atomic(path: Path, manifest: RunManifest) -> None:
    """Persist manifest JSON atomically via a temporary file and os.replace."""
    write_text_atomic(path, manifest.model_dump_json(indent=2))


def read_manifest(path: Path) -> RunManifest:
    """Load and validate a RunManifest from disk."""
    return RunManifest.model_validate_json(path.read_text(encoding="utf-8"))


def _map_stop_reason(reason: StopReason) -> TaskStatus:
    """Map an agent StopReason to a persistent TaskStatus."""
    if reason in _RETRYABLE_STOP_REASONS:
        return TaskStatus.ERROR_RETRYABLE
    if reason == StopReason.PROVIDER_FATAL:
        return TaskStatus.FAILED
    return TaskStatus.DONE


def _count_resolved(tasks: Sequence[TaskSpec], run_dir: Path) -> int:
    """Count resolved tasks by reading persisted eval.json files."""
    resolved = 0
    for task in tasks:
        eval_path = run_dir / task.instance_id / "eval.json"
        if not eval_path.exists():
            continue
        eval_result = EvalResult.model_validate_json(eval_path.read_text(encoding="utf-8"))
        if eval_result.resolved:
            resolved += 1
    return resolved


class BatchRunner:
    """Executes a batch of SWE-bench tasks with checkpointing and resume support."""

    def __init__(
        self,
        controller: ControllerProtocol,
        evaluator: EvaluatorProtocol,
        runtime: RuntimeProtocol,
        runs_dir: Path = Path("runs"),
        circuit_breaker_threshold: int = 2,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self._controller = controller
        self._evaluator = evaluator
        self._runtime = runtime
        self._runs_dir = Path(runs_dir)
        self._circuit_breaker_threshold = max(1, circuit_breaker_threshold)
        self._external_cancelled = cancelled
        self._signal_cancelled = False

    @property
    def is_cancelled(self) -> bool:
        """Return True if a signal or external cancellation callback was triggered."""
        return self._signal_cancelled or (
            self._external_cancelled() if self._external_cancelled is not None else False
        )

    def run(
        self,
        tasks: Sequence[TaskSpec],
        *,
        run_id: str,
        model: str,
        base_url: str,
        budget: BudgetConfig,
        resume: bool = False,
        skip_eval: bool = False,
    ) -> BatchSummary:
        """Run or resume a batch of tasks, persisting checkpoints after each task."""
        validate_safe_id(run_id, "run_id")
        for task in tasks:
            validate_safe_id(task.instance_id, "instance_id")

        self._runtime.check_available()

        run_dir = self._runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = run_dir / "manifest.json"
        manifest = self._load_or_init_manifest(
            manifest_path,
            tasks,
            run_id=run_id,
            model=model,
            base_url=base_url,
            budget=budget,
            resume=resume,
        )

        self._signal_cancelled = False

        def _handle_signal(_signum: int, _frame: Any) -> None:
            self._signal_cancelled = True

        prev_handlers = self._install_signal_handlers(_handle_signal)
        aborted_reason: str | None = None
        consecutive_unavailable = 0

        try:
            for task in tasks:
                if self.is_cancelled:
                    aborted_reason = "cancelled"
                    self._runtime.cleanup_by_run_id(run_id)
                    break

                current_status = manifest.tasks.get(task.instance_id, TaskStatus.PENDING)
                if resume and current_status in (TaskStatus.DONE, TaskStatus.FAILED):
                    continue

                task_dir = run_dir / task.instance_id
                task_dir.mkdir(parents=True, exist_ok=True)
                trace_path = task_dir / "trace.jsonl"
                trace_path.unlink(missing_ok=True)

                result = self._controller.solve(
                    task,
                    run_id=run_id,
                    trace_path=trace_path,
                )
                write_text_atomic(task_dir / "patch.diff", result.patch)
                write_text_atomic(
                    task_dir / "result.json",
                    result.model_dump_json(indent=2),
                )

                status = _map_stop_reason(result.stop_reason)
                manifest.tasks[task.instance_id] = status
                write_manifest_atomic(manifest_path, manifest)

                if not skip_eval and status == TaskStatus.DONE:
                    eval_result = self._evaluator.evaluate(
                        task,
                        result.patch,
                        run_id=run_id,
                    )
                    write_text_atomic(
                        task_dir / "eval.json",
                        eval_result.model_dump_json(indent=2),
                    )

                if result.stop_reason == StopReason.PROVIDER_UNAVAILABLE:
                    consecutive_unavailable += 1
                else:
                    consecutive_unavailable = 0

                if consecutive_unavailable >= self._circuit_breaker_threshold:
                    aborted_reason = "provider_circuit_breaker"
                    self._runtime.cleanup_by_run_id(run_id)
                    break

                if result.stop_reason == StopReason.CANCELLED or self.is_cancelled:
                    aborted_reason = "cancelled"
                    self._runtime.cleanup_by_run_id(run_id)
                    break
        finally:
            self._restore_signal_handlers(prev_handlers)

        return self._build_summary(tasks, manifest, run_dir, run_id, aborted_reason)

    def _load_or_init_manifest(
        self,
        manifest_path: Path,
        tasks: Sequence[TaskSpec],
        *,
        run_id: str,
        model: str,
        base_url: str,
        budget: BudgetConfig,
        resume: bool,
    ) -> RunManifest:
        if resume and manifest_path.exists():
            manifest = read_manifest(manifest_path)
            for task in tasks:
                manifest.tasks.setdefault(task.instance_id, TaskStatus.PENDING)
        else:
            manifest = RunManifest(
                run_id=run_id,
                created_at=datetime.now(timezone.utc).isoformat(),
                model=model,
                base_url=base_url,
                budget=budget,
                tasks={task.instance_id: TaskStatus.PENDING for task in tasks},
            )
        write_manifest_atomic(manifest_path, manifest)
        return manifest

    def _build_summary(
        self,
        tasks: Sequence[TaskSpec],
        manifest: RunManifest,
        run_dir: Path,
        run_id: str,
        aborted_reason: str | None,
    ) -> BatchSummary:
        completed = sum(
            1 for t in tasks if manifest.tasks.get(t.instance_id) == TaskStatus.DONE
        )
        retryable_errors = sum(
            1 for t in tasks if manifest.tasks.get(t.instance_id) == TaskStatus.ERROR_RETRYABLE
        )
        failed = sum(
            1 for t in tasks if manifest.tasks.get(t.instance_id) == TaskStatus.FAILED
        )
        resolved = _count_resolved(tasks, run_dir)
        return BatchSummary(
            run_id=run_id,
            total_tasks=len(tasks),
            completed=completed,
            resolved=resolved,
            retryable_errors=retryable_errors,
            failed=failed,
            aborted_reason=aborted_reason,
        )

    @staticmethod
    def _install_signal_handlers(
        handler: Callable[[int, Any], None],
    ) -> dict[int, Any]:
        if threading.current_thread() is not threading.main_thread():
            return {}
        previous: dict[int, Any] = {}
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handler)
        return previous

    @staticmethod
    def _restore_signal_handlers(previous: dict[int, Any]) -> None:
        if not previous or threading.current_thread() is not threading.main_thread():
            return
        for sig, handler in previous.items():
            signal.signal(sig, handler)
