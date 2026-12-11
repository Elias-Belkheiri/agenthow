"""Unit tests for BatchRunner, checkpointing, circuit breaker, cancellation, and CLI."""

from __future__ import annotations

import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest

from swe_agent import cli
from swe_agent.models import (
    BudgetConfig,
    ContainerSpawnError,
    EvalResult,
    StopReason,
    TaskResult,
    TaskSpec,
)
from swe_agent.runner import (
    BatchRunner,
    BatchSummary,
    RunManifest,
    TaskStatus,
    write_manifest_atomic,
)


def _make_task(instance_id: str, repo: str = "django/django") -> TaskSpec:
    return TaskSpec(
        instance_id=instance_id,
        repo=repo,
        problem_statement=f"Fix issue {instance_id}",
        fail_to_pass=["tests/test_a.py::test_fix"],
        pass_to_pass=["tests/test_a.py::test_existing"],
    )


def _make_result(
    instance_id: str,
    *,
    stop_reason: StopReason = StopReason.FINISHED,
    patch: str = "diff --git a/x.py b/x.py\n+pass\n",
) -> TaskResult:
    return TaskResult(
        instance_id=instance_id,
        stop_reason=stop_reason,
        patch=patch,
        steps_used=3,
        input_tokens=100,
        output_tokens=50,
        elapsed_seconds=1.5,
    )


class FakeRuntime:
    def __init__(self) -> None:
        self.check_available_calls = 0
        self.cleanup_calls: list[str | None] = []

    def check_available(self) -> None:
        self.check_available_calls += 1

    def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]:
        self.cleanup_calls.append(run_id)
        return []


class FakeController:
    def __init__(self, results_by_id: dict[str, TaskResult]) -> None:
        self.results_by_id = results_by_id
        self.called_ids: list[str] = []
        self.trace_paths: list[Path | None] = []
        self.on_solve: Any = None

    def solve(
        self,
        task: TaskSpec,
        *,
        run_id: str,
        trace_path: Path | None = None,
    ) -> TaskResult:
        self.called_ids.append(task.instance_id)
        self.trace_paths.append(trace_path)
        res = self.results_by_id[task.instance_id]
        if self.on_solve is not None:
            self.on_solve(task, res)
        return res


class FakeEvaluator:
    def __init__(self, resolved_ids: set[str] | None = None) -> None:
        self.resolved_ids = resolved_ids or set()
        self.evaluated_calls: list[tuple[str, str, str]] = []

    def evaluate(
        self,
        task: TaskSpec,
        patch: str,
        *,
        run_id: str,
    ) -> EvalResult:
        self.evaluated_calls.append((task.instance_id, patch, run_id))
        resolved = task.instance_id in self.resolved_ids
        return EvalResult(
            instance_id=task.instance_id,
            resolved=resolved,
            status="resolved" if resolved else "failed",
        )


def test_full_batch_run_writes_artifacts_and_summary(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2"), _make_task("t3")]
    controller = FakeController(
        {
            "t1": _make_result("t1"),
            "t2": _make_result("t2"),
            "t3": _make_result("t3"),
        }
    )
    evaluator = FakeEvaluator(resolved_ids={"t1", "t3"})
    runtime = FakeRuntime()
    runner = BatchRunner(controller, evaluator, runtime, runs_dir=tmp_path)

    summary = runner.run(
        tasks,
        run_id="run-1",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
    )

    assert runtime.check_available_calls == 1
    assert isinstance(summary, BatchSummary)
    assert summary.run_id == "run-1"
    assert summary.total_tasks == 3
    assert summary.completed == 3
    assert summary.resolved == 2
    assert summary.retryable_errors == 0
    assert summary.failed == 0
    assert summary.aborted_reason is None

    run_dir = tmp_path / "run-1"
    manifest_path = run_dir / "manifest.json"
    assert manifest_path.exists()
    assert not (run_dir / "manifest.json.tmp").exists()

    manifest = RunManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    assert manifest.tasks == {
        "t1": TaskStatus.DONE,
        "t2": TaskStatus.DONE,
        "t3": TaskStatus.DONE,
    }

    for tid, expected_resolved in [("t1", True), ("t2", False), ("t3", True)]:
        tdir = run_dir / tid
        assert (tdir / "patch.diff").read_text(encoding="utf-8") == controller.results_by_id[tid].patch
        loaded_result = TaskResult.model_validate_json((tdir / "result.json").read_text(encoding="utf-8"))
        assert loaded_result.instance_id == tid
        loaded_eval = EvalResult.model_validate_json((tdir / "eval.json").read_text(encoding="utf-8"))
        assert loaded_eval.resolved is expected_resolved


def test_skip_eval_skips_evaluator(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2")]
    controller = FakeController({"t1": _make_result("t1"), "t2": _make_result("t2")})
    evaluator = FakeEvaluator(resolved_ids={"t1"})
    runtime = FakeRuntime()
    runner = BatchRunner(controller, evaluator, runtime, runs_dir=tmp_path)

    summary = runner.run(
        tasks,
        run_id="run-skip-eval",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
        skip_eval=True,
    )

    assert evaluator.evaluated_calls == []
    assert summary.completed == 2
    assert summary.resolved == 0
    assert not (tmp_path / "run-skip-eval" / "t1" / "eval.json").exists()


def test_resume_skips_done_and_runs_retryable_and_pending(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2"), _make_task("t3")]
    run_dir = tmp_path / "run-resume"
    run_dir.mkdir(parents=True)

    initial_manifest = RunManifest(
        run_id="run-resume",
        created_at="2026-01-01T00:00:00+00:00",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
        tasks={
            "t1": TaskStatus.DONE,
            "t2": TaskStatus.ERROR_RETRYABLE,
            "t3": TaskStatus.PENDING,
        },
    )
    write_manifest_atomic(run_dir / "manifest.json", initial_manifest)

    controller = FakeController(
        {
            "t1": _make_result("t1"),
            "t2": _make_result("t2"),
            "t3": _make_result("t3"),
        }
    )
    evaluator = FakeEvaluator(resolved_ids={"t2"})
    runtime = FakeRuntime()
    runner = BatchRunner(controller, evaluator, runtime, runs_dir=tmp_path)

    summary = runner.run(
        tasks,
        run_id="run-resume",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
        resume=True,
    )

    assert controller.called_ids == ["t2", "t3"]
    assert summary.completed == 3
    assert summary.resolved == 1

    updated = RunManifest.model_validate_json((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert updated.tasks == {
        "t1": TaskStatus.DONE,
        "t2": TaskStatus.DONE,
        "t3": TaskStatus.DONE,
    }


def test_circuit_breaker_aborts_on_consecutive_provider_unavailable_and_resets_on_finished(
    tmp_path: Path,
) -> None:
    # First task is PROVIDER_UNAVAILABLE, second is FINISHED (resets counter),
    # third & fourth are PROVIDER_UNAVAILABLE (trips threshold=2), fifth stays PENDING.
    tasks = [_make_task(f"t{i}") for i in range(1, 6)]
    controller = FakeController(
        {
            "t1": _make_result("t1", stop_reason=StopReason.PROVIDER_UNAVAILABLE, patch=""),
            "t2": _make_result("t2", stop_reason=StopReason.FINISHED),
            "t3": _make_result("t3", stop_reason=StopReason.PROVIDER_UNAVAILABLE, patch=""),
            "t4": _make_result("t4", stop_reason=StopReason.PROVIDER_UNAVAILABLE, patch=""),
            "t5": _make_result("t5", stop_reason=StopReason.FINISHED),
        }
    )
    evaluator = FakeEvaluator(resolved_ids={"t2"})
    runtime = FakeRuntime()
    runner = BatchRunner(
        controller,
        evaluator,
        runtime,
        runs_dir=tmp_path,
        circuit_breaker_threshold=2,
    )

    summary = runner.run(
        tasks,
        run_id="run-cb",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
    )

    assert controller.called_ids == ["t1", "t2", "t3", "t4"]
    assert summary.aborted_reason == "provider_circuit_breaker"
    assert summary.total_tasks == 5
    assert summary.completed == 1
    assert summary.resolved == 1
    assert summary.retryable_errors == 3
    assert "run-cb" in runtime.cleanup_calls

    manifest = RunManifest.model_validate_json(
        (tmp_path / "run-cb" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest.tasks == {
        "t1": TaskStatus.ERROR_RETRYABLE,
        "t2": TaskStatus.DONE,
        "t3": TaskStatus.ERROR_RETRYABLE,
        "t4": TaskStatus.ERROR_RETRYABLE,
        "t5": TaskStatus.PENDING,
    }


def test_cancellation_exits_cleanly_and_persists_manifest(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2")]
    cancelled_flag = False

    def is_cancelled() -> bool:
        return cancelled_flag

    controller = FakeController({"t1": _make_result("t1"), "t2": _make_result("t2")})

    def flip_cancel(task: TaskSpec, _res: TaskResult) -> None:
        nonlocal cancelled_flag
        if task.instance_id == "t1":
            cancelled_flag = True

    controller.on_solve = flip_cancel
    evaluator = FakeEvaluator(resolved_ids={"t1"})
    runtime = FakeRuntime()
    runner = BatchRunner(
        controller,
        evaluator,
        runtime,
        runs_dir=tmp_path,
        cancelled=is_cancelled,
    )

    summary = runner.run(
        tasks,
        run_id="run-cancel",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
    )

    assert controller.called_ids == ["t1"]
    assert summary.aborted_reason == "cancelled"
    assert summary.completed == 1
    assert "run-cancel" in runtime.cleanup_calls

    manifest = RunManifest.model_validate_json(
        (tmp_path / "run-cancel" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest.tasks == {
        "t1": TaskStatus.DONE,
        "t2": TaskStatus.PENDING,
    }


def test_cli_cleanup_calls_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = FakeRuntime()
    monkeypatch.setattr(cli, "DockerRuntime", lambda: runtime)

    exit_code = cli.main(["cleanup", "--run-id", "r1"])
    assert exit_code == 0
    assert runtime.cleanup_calls == ["r1"]


def test_cli_run_refuses_missing_api_keys(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    for var in (
        "SWE_AGENT_API_KEYS",
        "OPENAI_API_KEY",
        "OPENROUTER_API_KEY",
        "GROQ_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli, "_load_dotenv", lambda: None)

    exit_code = cli.main(
        [
            "run",
            "--model",
            "gpt-4o",
            "--runs-dir",
            str(tmp_path),
        ]
    )
    assert exit_code != 0
    captured = capsys.readouterr()
    assert "API key" in captured.err


def test_cli_run_reads_env_api_keys_and_runs_batch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("SWE_AGENT_API_KEYS", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-123")

    captured_keys: list[list[str]] = []

    class StubLLM:
        def __init__(self, base_url: str, model: str, api_keys: list[str]) -> None:
            captured_keys.append(list(api_keys))

        def close(self) -> None:
            pass

    runtime = FakeRuntime()
    monkeypatch.setattr(cli, "DockerRuntime", lambda: runtime)
    monkeypatch.setattr(cli, "OpenAICompatClient", StubLLM)
    monkeypatch.setattr(cli, "load_tasks", lambda **_kw: [_make_task("t1")])
    monkeypatch.setattr(
        cli,
        "TaskController",
        lambda llm, rt, budget, **_kw: FakeController({"t1": _make_result("t1")}),
    )
    monkeypatch.setattr(
        cli,
        "SweEvaluator",
        lambda rt: FakeEvaluator(resolved_ids={"t1"}),
    )

    exit_code = cli.main(
        [
            "run",
            "--model",
            "gpt-4o",
            "--run-id",
            "r-cli",
            "--runs-dir",
            str(tmp_path),
            "--instances",
            "t1",
        ]
    )
    assert exit_code == 0
    assert captured_keys == [["sk-test-123"]]
    assert (tmp_path / "r-cli" / "manifest.json").exists()


def test_cli_eval_re_evaluates_saved_patches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "r1"
    t1_dir = run_dir / "t1"
    t1_dir.mkdir(parents=True)
    (t1_dir / "patch.diff").write_text("diff --git a/a.py b/a.py\n+x=1\n", encoding="utf-8")
    manifest = RunManifest(
        run_id="r1",
        created_at="2026-01-01T00:00:00+00:00",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
        tasks={"t1": TaskStatus.DONE},
    )
    write_manifest_atomic(run_dir / "manifest.json", manifest)

    runtime = FakeRuntime()
    evaluator = FakeEvaluator(resolved_ids={"t1"})
    monkeypatch.setattr(cli, "DockerRuntime", lambda: runtime)
    monkeypatch.setattr(cli, "SweEvaluator", lambda rt: evaluator)
    monkeypatch.setattr(cli, "load_tasks", lambda instance_ids=None, **_kw: [_make_task("t1")])

    exit_code = cli.main(["eval", "--run-id", "r1", "--runs-dir", str(tmp_path)])
    assert exit_code == 0
    assert len(evaluator.evaluated_calls) == 1
    assert evaluator.evaluated_calls[0][0] == "t1"
    assert evaluator.evaluated_calls[0][2] == "r1"
    eval_data = json.loads((t1_dir / "eval.json").read_text(encoding="utf-8"))
    assert eval_data["resolved"] is True


def test_sigint_cancels_batch_and_restores_signal_handler(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2")]
    controller = FakeController({"t1": _make_result("t1"), "t2": _make_result("t2")})

    def trigger_sigint(task: TaskSpec, _res: TaskResult) -> None:
        if task.instance_id == "t1":
            os.kill(os.getpid(), signal.SIGINT)

    controller.on_solve = trigger_sigint
    evaluator = FakeEvaluator(resolved_ids={"t1"})
    runtime = FakeRuntime()
    runner = BatchRunner(controller, evaluator, runtime, runs_dir=tmp_path)

    prev_sigint = signal.getsignal(signal.SIGINT)
    summary = runner.run(
        tasks,
        run_id="run-sigint",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
    )

    assert signal.getsignal(signal.SIGINT) is prev_sigint
    assert controller.called_ids == ["t1"]
    assert summary.aborted_reason == "cancelled"
    manifest = RunManifest.model_validate_json(
        (tmp_path / "run-sigint" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest.tasks == {"t1": TaskStatus.DONE, "t2": TaskStatus.PENDING}


def test_cli_run_parses_comma_separated_swe_agent_api_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("SWE_AGENT_API_KEYS", "k1, k2 ,k3")
    captured_keys: list[list[str]] = []

    class StubLLM:
        def __init__(self, base_url: str, model: str, api_keys: list[str]) -> None:
            captured_keys.append(list(api_keys))

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli, "DockerRuntime", lambda: FakeRuntime())
    monkeypatch.setattr(cli, "OpenAICompatClient", StubLLM)
    monkeypatch.setattr(cli, "load_tasks", lambda **_kw: [_make_task("t1")])
    monkeypatch.setattr(
        cli,
        "TaskController",
        lambda llm, rt, budget, **_kw: FakeController({"t1": _make_result("t1")}),
    )
    monkeypatch.setattr(cli, "SweEvaluator", lambda rt: FakeEvaluator(resolved_ids={"t1"}))

    exit_code = cli.main(
        ["run", "--model", "gpt-4o", "--run-id", "r-keys", "--runs-dir", str(tmp_path)]
    )
    assert exit_code == 0
    assert captured_keys == [["k1", "k2", "k3"]]


def test_provider_fatal_marks_failed_and_resume_skips_failed(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2")]
    controller = FakeController(
        {
            "t1": _make_result("t1", stop_reason=StopReason.PROVIDER_FATAL, patch=""),
            "t2": _make_result("t2", stop_reason=StopReason.FINISHED),
        }
    )
    evaluator = FakeEvaluator(resolved_ids={"t2"})
    runtime = FakeRuntime()
    runner = BatchRunner(controller, evaluator, runtime, runs_dir=tmp_path)

    summary1 = runner.run(
        tasks,
        run_id="run-fatal",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
    )
    assert summary1.failed == 1
    assert summary1.completed == 1
    assert evaluator.evaluated_calls == [("t2", controller.results_by_id["t2"].patch, "run-fatal")]

    controller.called_ids.clear()
    summary2 = runner.run(
        tasks,
        run_id="run-fatal",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
        resume=True,
    )
    assert controller.called_ids == []
    assert summary2.failed == 1
    assert summary2.completed == 1


def test_controller_returning_cancelled_aborts_and_marks_retryable(tmp_path: Path) -> None:
    tasks = [_make_task("t1"), _make_task("t2")]
    controller = FakeController(
        {
            "t1": _make_result("t1", stop_reason=StopReason.CANCELLED, patch=""),
            "t2": _make_result("t2"),
        }
    )
    evaluator = FakeEvaluator()
    runtime = FakeRuntime()
    runner = BatchRunner(controller, evaluator, runtime, runs_dir=tmp_path)

    summary = runner.run(
        tasks,
        run_id="run-solve-cancel",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
    )

    assert controller.called_ids == ["t1"]
    assert summary.aborted_reason == "cancelled"
    assert summary.retryable_errors == 1
    assert "run-solve-cancel" in runtime.cleanup_calls
    manifest = RunManifest.model_validate_json(
        (tmp_path / "run-solve-cancel" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest.tasks == {"t1": TaskStatus.ERROR_RETRYABLE, "t2": TaskStatus.PENDING}


def test_retry_unlinks_stale_trace_file(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-trace"
    t1_dir = run_dir / "t1"
    t1_dir.mkdir(parents=True)
    trace_file = t1_dir / "trace.jsonl"
    trace_file.write_text('{"stale": true}\n', encoding="utf-8")

    write_manifest_atomic(
        run_dir / "manifest.json",
        RunManifest(
            run_id="run-trace",
            created_at="2026-01-01T00:00:00+00:00",
            model="gpt-4o",
            base_url="https://api.example.com/v1",
            budget=BudgetConfig(),
            tasks={"t1": TaskStatus.ERROR_RETRYABLE},
        ),
    )

    trace_existed_at_solve: list[bool] = []
    controller = FakeController({"t1": _make_result("t1")})
    controller.on_solve = lambda _t, _r: trace_existed_at_solve.append(trace_file.exists())

    runner = BatchRunner(controller, FakeEvaluator(), FakeRuntime(), runs_dir=tmp_path)
    runner.run(
        [_make_task("t1")],
        run_id="run-trace",
        model="gpt-4o",
        base_url="https://api.example.com/v1",
        budget=BudgetConfig(),
        resume=True,
    )
    assert trace_existed_at_solve == [False]


@pytest.mark.parametrize("bad_id", ["", ".", "..", "a/b", "a\\b"])
def test_validate_safe_id_rejects_traversal(tmp_path: Path, bad_id: str) -> None:
    runner = BatchRunner(FakeController({}), FakeEvaluator(), FakeRuntime(), runs_dir=tmp_path)
    with pytest.raises(ValueError, match="Invalid run_id"):
        runner.run(
            [_make_task("t1")],
            run_id=bad_id,
            model="gpt-4o",
            base_url="https://api.example.com/v1",
            budget=BudgetConfig(),
        )

    with pytest.raises(ValueError, match="Invalid instance_id"):
        runner.run(
            [_make_task(bad_id)],
            run_id="safe-run",
            model="gpt-4o",
            base_url="https://api.example.com/v1",
            budget=BudgetConfig(),
        )


def test_cli_resume_restores_manifest_config_and_wires_cancelled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    run_dir = tmp_path / "r-res"
    run_dir.mkdir(parents=True)
    write_manifest_atomic(
        run_dir / "manifest.json",
        RunManifest(
            run_id="r-res",
            created_at="2026-01-01T00:00:00+00:00",
            model="saved-model",
            base_url="https://saved.example.com/v1",
            budget=BudgetConfig(max_steps=12, max_context_tokens=16_000),
            tasks={"t1": TaskStatus.DONE, "t2": TaskStatus.PENDING},
        ),
    )

    seen_llm_args: list[tuple[str, str]] = []
    seen_budget: list[BudgetConfig] = []
    seen_cancelled: list[Any] = []

    class StubLLM:
        def __init__(self, base_url: str, model: str, api_keys: list[str]) -> None:
            seen_llm_args.append((base_url, model))

        def close(self) -> None:
            pass

    def fake_controller_factory(llm: Any, rt: Any, budget: BudgetConfig, **kw: Any) -> FakeController:
        seen_budget.append(budget)
        seen_cancelled.append(kw.get("cancelled"))
        return FakeController({"t1": _make_result("t1"), "t2": _make_result("t2")})

    monkeypatch.setattr(cli, "DockerRuntime", lambda: FakeRuntime())
    monkeypatch.setattr(cli, "OpenAICompatClient", StubLLM)
    monkeypatch.setattr(cli, "load_tasks", lambda **_kw: [_make_task("t1"), _make_task("t2")])
    monkeypatch.setattr(cli, "TaskController", fake_controller_factory)
    monkeypatch.setattr(cli, "SweEvaluator", lambda rt: FakeEvaluator(resolved_ids={"t2"}))

    exit_code = cli.main(["run", "--resume", "r-res", "--runs-dir", str(tmp_path)])
    assert exit_code == 0
    assert seen_llm_args == [("https://saved.example.com/v1", "saved-model")]
    assert seen_budget[0].max_steps == 12
    assert seen_budget[0].max_context_tokens == 16_000
    assert callable(seen_cancelled[0])
    assert seen_cancelled[0]() is False


def test_cli_resume_without_run_id_fails(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    exit_code = cli.main(["run", "--resume"])
    assert exit_code == 1
    assert "--resume requires --run-id" in capsys.readouterr().err


def test_cli_eval_errors_and_filters(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    # Missing run directory
    assert cli.main(["eval", "--run-id", "missing", "--runs-dir", str(tmp_path)]) == 1
    assert "Run directory not found" in capsys.readouterr().err

    # Fallback scan without manifest.json + --instance filter
    run_dir = tmp_path / "r-no-manifest"
    for tid in ("t1", "t2"):
        tdir = run_dir / tid
        tdir.mkdir(parents=True)
        (tdir / "patch.diff").write_text(f"diff {tid}", encoding="utf-8")

    evaluator = FakeEvaluator(resolved_ids={"t2"})
    monkeypatch.setattr(cli, "DockerRuntime", lambda: FakeRuntime())
    monkeypatch.setattr(cli, "SweEvaluator", lambda rt: evaluator)
    monkeypatch.setattr(
        cli,
        "load_tasks",
        lambda instance_ids=None, **_kw: [_make_task(i) for i in (instance_ids or ["t1", "t2"])],
    )

    assert cli.main(["eval", "--run-id", "r-no-manifest", "--runs-dir", str(tmp_path), "--instance", "t2"]) == 0
    assert [c[0] for c in evaluator.evaluated_calls] == ["t2"]

    evaluator.evaluated_calls.clear()
    assert cli.main(["eval", "--run-id", "r-no-manifest", "--runs-dir", str(tmp_path)]) == 0
    assert [c[0] for c in evaluator.evaluated_calls] == ["t1", "t2"]


def test_cli_handles_container_spawn_error_and_invalid_run_id_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert cli.main(["cleanup", "--run-id", "../escape"]) == 1
    assert "Invalid run_id" in capsys.readouterr().err

    class BrokenRuntime(FakeRuntime):
        def check_available(self) -> None:
            raise ContainerSpawnError("docker daemon unreachable")

    class StubLLM:
        def __init__(self, base_url: str, model: str, api_keys: list[str]) -> None:
            pass

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli, "DockerRuntime", BrokenRuntime)
    monkeypatch.setattr(cli, "OpenAICompatClient", StubLLM)
    monkeypatch.setattr(cli, "load_tasks", lambda **_kw: [_make_task("t1")])

    exit_code = cli.main(
        ["run", "--model", "gpt-4o", "--run-id", "r-err", "--runs-dir", str(tmp_path)]
    )
    assert exit_code == 1
    assert "docker daemon unreachable" in capsys.readouterr().err


def test_cli_loads_dotenv_groq_key(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for var in ("SWE_AGENT_API_KEYS", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / ".env").write_text('GROQ_API_KEY="gsk_test_dotenv"\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    cli._load_dotenv()
    assert cli._resolve_api_keys() == ["gsk_test_dotenv"]


def test_cli_resolves_provider_matched_key_for_gemini_and_groq(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SWE_AGENT_API_KEYS", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "gsk_1")
    monkeypatch.setenv("GEMINI_API_KEY", "AIza_1")

    assert cli._resolve_api_keys("https://api.groq.com/openai/v1") == ["gsk_1"]
    assert cli._resolve_api_keys("https://generativelanguage.googleapis.com/v1beta/openai") == [
        "AIza_1"
    ]
