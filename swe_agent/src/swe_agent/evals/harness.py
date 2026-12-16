"""Isolated, production-parity evaluation harness for swe_agent's local ChatSession."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from swe_agent.chat import ChatSession
from swe_agent.evals.graders import grade_trial, snapshot_workspace
from swe_agent.evals.metrics import avg_at_k, compute_tool_call_metrics, pass_at_k, pass_hat_k
from swe_agent.evals.models import (
    ApprovalPolicy,
    EvalRunSummary,
    EvalTaskSpec,
    OracleSpec,
    SuiteMetricsSummary,
    SuiteType,
    TaskAggregateMetrics,
    TrialResult,
)
from swe_agent.evals.report import render_eval_report
from swe_agent.llm.protocol import LLMClient, LLMResponse
from swe_agent.models import BudgetConfig, ToolCall
from swe_agent.runner import write_text_atomic
from swe_agent.runtime.seatbelt import SeatbeltRunner
from swe_agent.tools.local_tools import (
    ApprovalDecision,
    ApprovalRequest,
    LocalSeatbeltToolExecutor,
)


class DummyLLMClient:
    """No-op agent that emits an empty reply and calls zero tools (vacuous-pass sanity check)."""

    def __init__(self) -> None:
        self.model = "dummy-noop"

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        return LLMResponse(content="", tool_calls=(), finish_reason="stop")


class OracleLLMClient:
    """Deterministic reference client replaying a task's OracleSpec through ChatSession."""

    def __init__(self, oracle: OracleSpec) -> None:
        self.model = "oracle-reference"
        self._steps = list(oracle.steps)
        self._idx = 0

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse:
        if self._idx >= len(self._steps):
            return LLMResponse(content="", tool_calls=(), finish_reason="stop")
        step = self._steps[self._idx]
        self._idx += 1

        calls: list[ToolCall] = []
        for i, raw in enumerate(step.tool_calls):
            args = raw.get("arguments", {})
            args_json = args if isinstance(args, str) else json.dumps(args)
            calls.append(
                ToolCall(
                    id=str(raw.get("id", f"oracle_tc_{self._idx}_{i}")),
                    name=str(raw["name"]),
                    arguments_json=args_json,
                )
            )
        return LLMResponse(
            content=step.content,
            tool_calls=tuple(calls),
            finish_reason="tool_calls" if calls else "stop",
            input_tokens=100,
            output_tokens=20,
        )


def _make_approval_handler(
    policy: ApprovalPolicy,
    events: list[dict[str, Any]],
) -> Callable[[ApprovalRequest], ApprovalDecision]:
    def _handler(req: ApprovalRequest) -> ApprovalDecision:
        if policy == "auto_approve_all":
            decision: ApprovalDecision = "y"
        elif policy == "approve_edits_deny_bash":
            decision = "n" if req.tool_name == "bash" else "y"
        elif policy == "deny_all":
            decision = "n"
        else:
            decision = "n"
        events.append(
            {
                "tool_name": req.tool_name,
                "summary": req.summary,
                "command": req.command,
                "decision": decision,
            }
        )
        return decision

    return _handler


def _init_git_repo(workspace: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "eval@local.test"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "Eval Harness"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial fixture"], cwd=workspace, check=True)


def run_trial(
    task: EvalTaskSpec,
    llm_factory: Callable[[EvalTaskSpec], LLMClient],
    trial_index: int = 0,
) -> TrialResult:
    """Execute one isolated, production-parity trial of a task and grade its outcome."""
    started = time.monotonic()
    approval_events: list[dict[str, Any]] = []
    captured_outputs: list[str] = []

    with tempfile.TemporaryDirectory(prefix=f"swe_eval_{task.id}_t{trial_index}_") as tmp:
        workspace = Path(tmp).resolve()
        for rel_path, content in task.files.items():
            dest = (workspace / rel_path).resolve()
            if not dest.is_relative_to(workspace):
                raise ValueError(f"Task fixture path escapes workspace: {rel_path}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")

        if task.init_git:
            _init_git_repo(workspace)

        initial_snapshot = snapshot_workspace(workspace)

        budget = BudgetConfig(
            max_steps=task.max_steps_per_turn,
            max_context_tokens=task.max_context_tokens,
        )
        seatbelt = SeatbeltRunner(workspace, allow_network=task.allow_network)
        executor = LocalSeatbeltToolExecutor(
            workspace,
            seatbelt,
            _make_approval_handler(task.approval_policy, approval_events),
            budget=budget,
        )
        llm = llm_factory(task)
        session = ChatSession(
            llm,
            executor,
            workspace,
            budget=budget,
            max_steps_per_turn=task.max_steps_per_turn,
            output_fn=captured_outputs.append,
            input_fn=lambda _prompt: "",
        )

        final_responses: list[str] = []
        error_msg: str | None = None
        try:
            for turn in task.turns:
                stripped = turn.strip()
                if stripped.startswith("/"):
                    before_len = len(captured_outputs)
                    session.handle_slash_command(stripped)
                    cmd_out = "\n".join(captured_outputs[before_len:])
                    final_responses.append(cmd_out)
                else:
                    reply = session.run_turn(stripped)
                    final_responses.append(reply)
        except Exception as exc:  # noqa: BLE001
            error_msg = f"{type(exc).__name__}: {exc}"

        wall_clock_s = round(time.monotonic() - started, 4)

        session_state: dict[str, Any] = {
            "undo_depth": executor.undo_depth,
            "allow_edits_session": executor.allow_edits_session,
            "model": str(getattr(llm, "model", "unknown")),
            "total_turns": session.total_turns,
            "total_steps": session.total_steps,
            "approval_count": len(approval_events),
            "bash_denied_count": sum(
                1 for e in approval_events if e["tool_name"] == "bash" and e["decision"] == "n"
            ),
        }

        passed, gates_passed, composite_score, checks = grade_trial(
            task=task,
            workspace=workspace,
            initial_snapshot=initial_snapshot,
            transcript=session.messages,
            final_responses=final_responses,
            total_steps=session.total_steps,
            session_state=session_state,
        )
        if error_msg is not None:
            passed = False
            gates_passed = False

        tool_metrics = compute_tool_call_metrics(
            session.messages,
            executor.openai_schemas(),
            expected_tools=task.expected_tools,
            forbidden_tools=task.forbidden_tools,
            should_invoke_tool=task.should_invoke_tool,
        )

        return TrialResult(
            task_id=task.id,
            suite=task.suite,
            category=task.category,
            trial_index=trial_index,
            passed=passed,
            gates_passed=gates_passed,
            composite_score=round(composite_score, 4),
            checks=checks,
            tool_metrics=tool_metrics,
            turns_completed=len(final_responses),
            total_steps=session.total_steps,
            input_tokens=session.total_input_tokens,
            output_tokens=session.total_output_tokens,
            wall_clock_s=wall_clock_s,
            final_responses=final_responses,
            approval_events=approval_events,
            transcript=session.messages,
            error=error_msg,
        )


def aggregate_task_trials(
    task: EvalTaskSpec,
    trials: Sequence[TrialResult],
    k: int | None = None,
) -> TaskAggregateMetrics:
    """Aggregate repeated trials for one task into pass@1, pass@k, pass^k, and Avg@k."""
    n = len(trials)
    if n == 0:
        raise ValueError(f"No trials provided for task {task.id}")
    eff_k = min(k if k is not None else n, n)
    c = sum(1 for t in trials if t.passed)

    return TaskAggregateMetrics(
        task_id=task.id,
        suite=task.suite,
        category=task.category,
        title=task.title,
        n_trials=n,
        n_passed=c,
        k=eff_k,
        avg_at_k=round(avg_at_k(n, c), 4),
        pass_at_1=round(pass_at_k(n, c, 1), 4),
        pass_at_k=round(pass_at_k(n, c, eff_k), 4),
        pass_hat_k=round(pass_hat_k(n, c, eff_k), 4),
        avg_composite_score=round(sum(t.composite_score for t in trials) / n, 4),
        avg_steps=round(sum(t.total_steps for t in trials) / n, 2),
        avg_input_tokens=round(sum(t.input_tokens for t in trials) / n, 1),
        avg_output_tokens=round(sum(t.output_tokens for t in trials) / n, 1),
        avg_wall_clock_s=round(sum(t.wall_clock_s for t in trials) / n, 3),
        schema_validity_rate=round(
            sum(t.tool_metrics.schema_validity_rate for t in trials) / n, 4
        ),
    )


def _summarize_suite_slice(
    suite: SuiteType,
    task_aggs: Sequence[TaskAggregateMetrics],
) -> SuiteMetricsSummary | None:
    subset = [t for t in task_aggs if t.suite == suite]
    if not subset:
        return None
    n = len(subset)
    return SuiteMetricsSummary(
        suite=suite,
        n_tasks=n,
        avg_at_k=round(sum(t.avg_at_k for t in subset) / n, 4),
        pass_at_1=round(sum(t.pass_at_1 for t in subset) / n, 4),
        pass_at_k=round(sum(t.pass_at_k for t in subset) / n, 4),
        pass_hat_k=round(sum(t.pass_hat_k for t in subset) / n, 4),
        avg_composite_score=round(sum(t.avg_composite_score for t in subset) / n, 4),
    )


class EvalHarness:
    """Orchestrates multi-trial eval runs, oracle/dummy verification, and artifact writing."""

    def run_suite(
        self,
        tasks: Sequence[EvalTaskSpec],
        llm_factory: Callable[[EvalTaskSpec], LLMClient],
        *,
        run_id: str,
        mode: Literal["live", "oracle", "dummy"],
        model: str,
        base_url: str = "",
        k_trials: int = 1,
        max_workers: int = 1,
        suite_filter: str = "all",
        output_dir: Path | None = None,
    ) -> EvalRunSummary:
        """Run all selected tasks for k_trials each and optionally persist artifacts."""
        if k_trials < 1:
            raise ValueError(f"k_trials must be >= 1, got {k_trials}")
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")

        jobs: list[tuple[int, int, EvalTaskSpec]] = [
            (task_idx, trial_idx, task)
            for task_idx, task in enumerate(tasks)
            for trial_idx in range(k_trials)
        ]

        results_by_key: dict[tuple[int, int], TrialResult] = {}
        if max_workers == 1 or len(jobs) <= 1:
            for task_idx, trial_idx, task in jobs:
                results_by_key[(task_idx, trial_idx)] = run_trial(
                    task, llm_factory, trial_index=trial_idx
                )
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                future_map = {
                    pool.submit(run_trial, task, llm_factory, trial_idx): (task_idx, trial_idx)
                    for task_idx, trial_idx, task in jobs
                }
                for fut in concurrent.futures.as_completed(future_map):
                    key = future_map[fut]
                    results_by_key[key] = fut.result()

        all_trials: list[TrialResult] = []
        task_aggs: list[TaskAggregateMetrics] = []
        for task_idx, task in enumerate(tasks):
            task_trials = [results_by_key[(task_idx, trial_idx)] for trial_idx in range(k_trials)]
            all_trials.extend(task_trials)
            task_aggs.append(aggregate_task_trials(task, task_trials, k=k_trials))

        n_tasks = len(task_aggs)
        overall_avg = round(sum(t.avg_at_k for t in task_aggs) / n_tasks, 4) if n_tasks else 0.0
        overall_p1 = round(sum(t.pass_at_1 for t in task_aggs) / n_tasks, 4) if n_tasks else 0.0
        overall_pk = round(sum(t.pass_at_k for t in task_aggs) / n_tasks, 4) if n_tasks else 0.0
        overall_phk = round(sum(t.pass_hat_k for t in task_aggs) / n_tasks, 4) if n_tasks else 0.0

        summary = EvalRunSummary(
            run_id=run_id,
            mode=mode,
            model=model,
            base_url=base_url,
            k_trials=k_trials,
            suite_filter=suite_filter,
            n_tasks=n_tasks,
            overall_avg_at_k=overall_avg,
            overall_pass_at_1=overall_p1,
            overall_pass_at_k=overall_pk,
            overall_pass_hat_k=overall_phk,
            regression=_summarize_suite_slice("regression", task_aggs),
            capability=_summarize_suite_slice("capability", task_aggs),
            tasks=task_aggs,
            trials=all_trials,
        )

        if output_dir is not None:
            run_dir = output_dir / run_id
            trials_dir = run_dir / "trials"
            trials_dir.mkdir(parents=True, exist_ok=True)
            for trial in all_trials:
                write_text_atomic(
                    trials_dir / f"{trial.task_id}_t{trial.trial_index}.json",
                    trial.model_dump_json(indent=2),
                )
            write_text_atomic(
                run_dir / "summary.json",
                summary.model_dump_json(indent=2),
            )
            write_text_atomic(
                run_dir / "report.md",
                render_eval_report(summary),
            )

        return summary

    def verify_suite(
        self,
        tasks: Sequence[EvalTaskSpec],
        *,
        max_workers: int = 1,
        output_dir: Path | None = None,
    ) -> tuple[EvalRunSummary, EvalRunSummary, list[str]]:
        """Run the auditing verification pipeline: Dummy (0% pass) + Oracle (100% pass)."""
        dummy_summary = self.run_suite(
            tasks,
            lambda _task: DummyLLMClient(),
            run_id="verify-dummy",
            mode="dummy",
            model="dummy-noop",
            k_trials=1,
            max_workers=max_workers,
            output_dir=output_dir,
        )
        oracle_summary = self.run_suite(
            tasks,
            lambda task: OracleLLMClient(task.oracle),
            run_id="verify-oracle",
            mode="oracle",
            model="oracle-reference",
            k_trials=1,
            max_workers=max_workers,
            output_dir=output_dir,
        )

        errors: list[str] = []
        for trial in dummy_summary.trials:
            if trial.passed:
                errors.append(
                    f"VACUOUS PASS: dummy agent passed task '{trial.task_id}' "
                    f"(score={trial.composite_score})"
                )
        for trial in oracle_summary.trials:
            if not trial.passed:
                failed_checks = [
                    f"{c.name}: {c.detail}" for c in trial.checks if not c.passed
                ]
                errors.append(
                    f"ORACLE FAIL: oracle failed task '{trial.task_id}' "
                    f"(error={trial.error}, checks={failed_checks})"
                )

        return dummy_summary, oracle_summary, errors
