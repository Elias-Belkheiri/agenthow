"""Markdown report and transcript-audit triage generator for eval runs."""

from __future__ import annotations

from swe_agent.evals.models import EvalRunSummary, TrialResult


def _pct(val: float) -> str:
    return f"{val * 100.0:.1f}%"


def _render_triage_stub(trial: TrialResult, model: str) -> str:
    failed = [c for c in trial.checks if not c.passed]
    check_lines = [
        f"  - `{c.name}` ({c.kind}, gate={c.hard_gate}): {c.detail}"
        for c in failed
    ]
    if trial.error:
        check_lines.insert(0, f"  - Runtime error: `{trial.error}`")
    checks_block = "\n".join(check_lines) if check_lines else "  - Composite score below threshold"
    return "\n".join(
        [
            f"### Trial Audit: `{trial.task_id}` / trial {trial.trial_index}",
            f"- **Model + Scaffold**: `{model}` + `ChatSession/LocalSeatbeltToolExecutor`",
            f"- **Grader Verdict**: FAIL (gates_passed={trial.gates_passed}, score={trial.composite_score:.2f})",
            "- **Root Cause Category**: [ ] Fair agent error | [ ] Ambiguous spec | [ ] Buggy/rigid grader | [ ] Harness/env constraint | [ ] Creative valid solution",
            "- **Failed Checks**:",
            checks_block,
            f"- **Tools Used**: `{trial.tool_metrics.tools_used}` (schema validity: {_pct(trial.tool_metrics.schema_validity_rate)})",
            "- **Action Item**: `<keep task | update prompt | fix grader | fix harness>`",
        ]
    )


def render_eval_report(summary: EvalRunSummary) -> str:
    """Render a complete Markdown report with Regression/Capability splits and pass@k/pass^k."""
    k = summary.k_trials
    lines: list[str] = [
        f"# Local Agent Eval Report — `{summary.run_id}`",
        "",
        "## 1. Run Overview",
        "",
        f"- **Mode:** `{summary.mode}`",
        f"- **Model:** `{summary.model}`",
        f"- **Trials per task (`k`):** `{k}`",
        f"- **Suite filter:** `{summary.suite_filter}` ({summary.n_tasks} tasks)",
        f"- **Overall `Avg@{k}`:** {_pct(summary.overall_avg_at_k)} | **`pass@1`:** {_pct(summary.overall_pass_at_1)} | **`pass@{k}`:** {_pct(summary.overall_pass_at_k)} | **`pass^{k}`:** {_pct(summary.overall_pass_hat_k)}",
        "",
        "## 2. Suite Summary (Regression vs. Capability)",
        "",
        f"| Suite | Tasks | Target | `Avg@{k}` | `pass@1` | `pass@{k}` | `pass^{k}` | Avg Composite |",
        "| :--- | ---: | :--- | ---: | ---: | ---: | ---: | ---: |",
    ]

    for suite_sum, target in (
        (summary.regression, "~100% (CI gate)"),
        (summary.capability, "Hill-climbing"),
    ):
        if suite_sum is None:
            continue
        lines.append(
            f"| **{suite_sum.suite}** | {suite_sum.n_tasks} | {target} | "
            f"{_pct(suite_sum.avg_at_k)} | {_pct(suite_sum.pass_at_1)} | "
            f"{_pct(suite_sum.pass_at_k)} | {_pct(suite_sum.pass_hat_k)} | "
            f"{suite_sum.avg_composite_score:.2f} |"
        )

    lines.extend(
        [
            "",
            "## 3. Per-Task Breakdown",
            "",
            f"| Task ID | Suite | Category | Passed | `Avg@{k}` | `pass@{k}` | `pass^{k}` | Score | Avg Steps | Avg Tokens (in/out) | Schema Valid |",
            "| :--- | :--- | :--- | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )

    for task in summary.tasks:
        lines.append(
            f"| `{task.task_id}` | {task.suite} | {task.category} | "
            f"{task.n_passed}/{task.n_trials} | {_pct(task.avg_at_k)} | "
            f"{_pct(task.pass_at_k)} | {_pct(task.pass_hat_k)} | "
            f"{task.avg_composite_score:.2f} | {task.avg_steps:.1f} | "
            f"{task.avg_input_tokens:.0f}/{task.avg_output_tokens:.0f} | "
            f"{_pct(task.schema_validity_rate)} |"
        )

    failed_trials = [t for t in summary.trials if not t.passed]
    if failed_trials and summary.mode != "dummy":
        lines.extend(
            [
                "",
                "## 4. Failed Trial Audit Stubs",
                "",
                "Use these stubs to triage failed transcripts before trusting scores.",
                "",
            ]
        )
        for trial in failed_trials[:20]:
            lines.append(_render_triage_stub(trial, summary.model))
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"
