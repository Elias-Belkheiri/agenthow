"""V.7 multi-model benchmark runner, metrics extractor, and Markdown report generator."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from swe_agent.evals.metrics import avg_at_k, pass_at_k, pass_hat_k
from swe_agent.evaluator import extract_patch_files
from swe_agent.models import EvalResult, StepRecord, StopReason, TaskResult


class ModelEntry(BaseModel):
    """Single model/configuration entry in a benchmark suite."""

    id: str = Field(..., min_length=1)
    label: str = Field(..., min_length=1)
    base_url: str = Field(..., min_length=1)
    model: str = Field(..., min_length=1)
    max_steps: int = Field(30, gt=0)
    max_context_tokens: int = Field(32_000, gt=0)
    enabled: bool = True
    run_id: str | None = None
    trials: int = Field(1, ge=1)
    notes: str = ""

    def effective_run_id(self) -> str:
        return self.run_id or f"bench-{self.id}"

    def effective_trial_run_ids(self) -> list[str]:
        base = self.effective_run_id()
        if self.trials == 1:
            return [base]
        return [f"{base}-t{idx}" for idx in range(self.trials)]


class AblationSpec(BaseModel):
    """Before/after ablation comparison between two model entries."""

    baseline_id: str
    variant_id: str
    description: str


class BenchmarkConfig(BaseModel):
    """Declarative V.7 benchmark configuration."""

    tasks: list[str] = Field(..., min_length=1)
    task_selection_rationale: str = ""
    models: list[ModelEntry] = Field(..., min_length=1)
    ablations: list[AblationSpec] = Field(default_factory=list)


@dataclass(frozen=True)
class IntermediaryMetrics:
    """Per-task V.7 intermediary metrics extracted from trace.jsonl and patch.diff."""

    first_patch_file_step: int | None
    first_edit_step: int | None
    first_passing_test_step: int | None
    submission_lag_steps: int | None


@dataclass(frozen=True)
class TaskRunMetrics:
    """Combined execution, evaluation, and intermediary metrics for one task."""

    instance_id: str
    present: bool
    resolved: bool
    status: str
    stop_reason: str
    steps_used: int
    input_tokens: int
    output_tokens: int
    elapsed_seconds: float
    retries: int
    request_latencies_ms: list[float]
    intermediary: IntermediaryMetrics


@dataclass(frozen=True)
class ModelRunSummary:
    """Aggregated V.7 metrics for one model entry across all benchmark tasks."""

    entry: ModelEntry
    task_metrics: list[TaskRunMetrics]
    resolved_count: int
    total_tasks: int
    total_retries: int
    avg_latency_ms: float
    availability_pct: float
    trials: int = 1
    avg_at_k: float | None = None
    pass_at_1: float | None = None
    pass_at_k: float | None = None
    pass_hat_k: float | None = None


_TEST_CMD_MARKERS = ("pytest", "bin/test", "runtests.py", "unittest")
_PROVIDER_FAILURE_REASONS = {
    StopReason.PROVIDER_UNAVAILABLE.value,
    StopReason.PROVIDER_FATAL.value,
}


def _parse_json_dict(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


def _load_trace(trace_path: Path) -> list[StepRecord]:
    if not trace_path.is_file():
        return []
    steps: list[StepRecord] = []
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            steps.append(StepRecord.model_validate_json(line))
    return steps


def extract_intermediary_metrics(
    steps: list[StepRecord],
    patch_text: str,
) -> IntermediaryMetrics:
    """Extract V.7 exploration, edit, and submission-discipline metrics from steps."""
    patch_files = {p.lstrip("./") for p in extract_patch_files(patch_text)}
    first_patch_file_step: int | None = None
    first_edit_step: int | None = None
    first_passing_test_step: int | None = None
    finish_step: int | None = None

    for step in steps:
        for tc in step.tool_calls:
            args = _parse_json_dict(tc.arguments_json)
            if tc.name in ("read_file", "edit_file", "write_file"):
                path = str(args.get("path") or "").lstrip("./")
                if first_patch_file_step is None and path and path in patch_files:
                    first_patch_file_step = step.step
            if tc.name in ("edit_file", "write_file") and first_edit_step is None:
                first_edit_step = step.step
            if tc.name == "finish" and finish_step is None:
                finish_step = step.step

        for tr in step.tool_results:
            if tr.finished and finish_step is None:
                finish_step = step.step
            if tr.name == "bash" and not tr.is_error and first_passing_test_step is None:
                matching_call = next(
                    (c for c in step.tool_calls if c.id == tr.tool_call_id),
                    None,
                )
                cmd = (
                    str(_parse_json_dict(matching_call.arguments_json).get("command") or "")
                    if matching_call
                    else ""
                )
                if any(m in cmd for m in _TEST_CMD_MARKERS) and "Exit code: 0" in tr.content:
                    first_passing_test_step = step.step

    submission_lag: int | None = None
    if first_passing_test_step is not None:
        end_step = finish_step if finish_step is not None else (steps[-1].step if steps else None)
        if end_step is not None and end_step >= first_passing_test_step:
            submission_lag = end_step - first_passing_test_step

    return IntermediaryMetrics(
        first_patch_file_step=first_patch_file_step,
        first_edit_step=first_edit_step,
        first_passing_test_step=first_passing_test_step,
        submission_lag_steps=submission_lag,
    )


def summarize_model_run(
    entry: ModelEntry,
    task_ids: list[str],
    runs_dir: Path,
    *,
    run_id_override: str | None = None,
) -> ModelRunSummary:
    """Load saved artifacts for a model run and compute V.7 summary metrics."""
    run_dir = runs_dir / (run_id_override or entry.effective_run_id())
    task_metrics: list[TaskRunMetrics] = []
    all_latencies: list[float] = []
    total_retries = 0
    resolved_count = 0
    available_count = 0

    for iid in task_ids:
        tdir = run_dir / iid
        result_path = tdir / "result.json"
        eval_path = tdir / "eval.json"
        patch_path = tdir / "patch.diff"
        trace_path = tdir / "trace.jsonl"

        if not result_path.is_file():
            task_metrics.append(
                TaskRunMetrics(
                    instance_id=iid,
                    present=False,
                    resolved=False,
                    status="pending",
                    stop_reason="PENDING",
                    steps_used=0,
                    input_tokens=0,
                    output_tokens=0,
                    elapsed_seconds=0.0,
                    retries=0,
                    request_latencies_ms=[],
                    intermediary=IntermediaryMetrics(None, None, None, None),
                )
            )
            continue

        res = TaskResult.model_validate_json(result_path.read_text(encoding="utf-8"))
        ev = (
            EvalResult.model_validate_json(eval_path.read_text(encoding="utf-8"))
            if eval_path.is_file()
            else None
        )
        patch_text = patch_path.read_text(encoding="utf-8") if patch_path.is_file() else res.patch
        steps = _load_trace(trace_path)
        latencies = [s.latency_ms for s in steps]
        all_latencies.extend(latencies)
        total_retries += res.retries

        resolved = ev.resolved if ev is not None else False
        if resolved:
            resolved_count += 1
        if res.stop_reason.value not in _PROVIDER_FAILURE_REASONS:
            available_count += 1

        task_metrics.append(
            TaskRunMetrics(
                instance_id=iid,
                present=True,
                resolved=resolved,
                status=ev.status if ev is not None else "not_evaluated",
                stop_reason=res.stop_reason.value,
                steps_used=res.steps_used,
                input_tokens=res.input_tokens,
                output_tokens=res.output_tokens,
                elapsed_seconds=res.elapsed_seconds,
                retries=res.retries,
                request_latencies_ms=latencies,
                intermediary=extract_intermediary_metrics(steps, patch_text),
            )
        )

    present_count = sum(1 for tm in task_metrics if tm.present)
    avg_latency = sum(all_latencies) / len(all_latencies) if all_latencies else 0.0
    availability = (available_count / present_count * 100.0) if present_count else 0.0

    return ModelRunSummary(
        entry=entry,
        task_metrics=task_metrics,
        resolved_count=resolved_count,
        total_tasks=len(task_ids),
        total_retries=total_retries,
        avg_latency_ms=avg_latency,
        availability_pct=availability,
        trials=1,
        avg_at_k=resolved_count / len(task_ids) if task_ids else 0.0,
        pass_at_1=resolved_count / len(task_ids) if task_ids else 0.0,
        pass_at_k=resolved_count / len(task_ids) if task_ids else 0.0,
        pass_hat_k=resolved_count / len(task_ids) if task_ids else 0.0,
    )


def summarize_multi_trial_model_run(
    entry: ModelEntry,
    task_ids: list[str],
    runs_dir: Path,
) -> ModelRunSummary:
    """Aggregate 1 or more benchmark trials into pass@1, pass@k, pass^k, and Avg@k."""
    trial_ids = entry.effective_trial_run_ids()
    if len(trial_ids) == 1:
        return summarize_model_run(entry, task_ids, runs_dir, run_id_override=trial_ids[0])

    trial_summaries = [
        summarize_model_run(entry, task_ids, runs_dir, run_id_override=rid)
        for rid in trial_ids
    ]
    k = len(trial_summaries)
    n_tasks = len(task_ids)

    avg_list: list[float] = []
    p1_list: list[float] = []
    pk_list: list[float] = []
    phk_list: list[float] = []
    for idx in range(n_tasks):
        c = sum(1 for ts in trial_summaries if ts.task_metrics[idx].resolved)
        avg_list.append(avg_at_k(k, c))
        p1_list.append(pass_at_k(k, c, 1))
        pk_list.append(pass_at_k(k, c, k))
        phk_list.append(pass_hat_k(k, c, k))

    first = trial_summaries[0]
    all_latencies = [
        lat for ts in trial_summaries for tm in ts.task_metrics for lat in tm.request_latencies_ms
    ]
    avg_latency = sum(all_latencies) / len(all_latencies) if all_latencies else 0.0
    total_retries = sum(ts.total_retries for ts in trial_summaries)
    avg_availability = sum(ts.availability_pct for ts in trial_summaries) / k

    return ModelRunSummary(
        entry=entry,
        task_metrics=first.task_metrics,
        resolved_count=sum(
            1 for i in range(n_tasks) if any(ts.task_metrics[i].resolved for ts in trial_summaries)
        ),
        total_tasks=n_tasks,
        total_retries=total_retries,
        avg_latency_ms=avg_latency,
        availability_pct=avg_availability,
        trials=k,
        avg_at_k=sum(avg_list) / n_tasks if n_tasks else 0.0,
        pass_at_1=sum(p1_list) / n_tasks if n_tasks else 0.0,
        pass_at_k=sum(pk_list) / n_tasks if n_tasks else 0.0,
        pass_hat_k=sum(phk_list) / n_tasks if n_tasks else 0.0,
    )


def _fmt_opt(val: int | None) -> str:
    return str(val) if val is not None else "N/A"


def render_benchmark_report(
    config: BenchmarkConfig,
    summaries: list[ModelRunSummary],
) -> str:
    """Render a V.7-compliant BENCHMARK_REPORT.md from model summaries."""
    by_id = {s.entry.id: s for s in summaries}
    lines: list[str] = [
        "# Model Benchmark Report (V.7)",
        "",
        "## 1. Setup",
        "",
        f"- **Tasks ({len(config.tasks)}):** " + ", ".join(f"`{t}`" for t in config.tasks),
        f"- **Selection rationale:** {config.task_selection_rationale or 'Representative SWE-bench Verified tasks.'}",
        f"- **Models benchmarked ({len(summaries)}):**",
    ]
    for s in summaries:
        lines.append(
            f"  - **{s.entry.label}** (`{s.entry.model}` via `{s.entry.base_url}`, "
            f"`max_steps={s.entry.max_steps}`, `max_context_tokens={s.entry.max_context_tokens}`)"
        )
    if len(summaries) < 5:
        lines.append(
            f"- *Note: Currently includes {len(summaries)} model configuration(s); "
            "add remaining models to `benchmark_config.json` and re-run `swe-agent benchmark` to reach >= 5 models.*"
        )

    lines.extend([
        "",
        "## 2. Results Table",
        "",
        "| Model | Task | Pass/Fail | Stop Reason | Steps | Input Tokens | Output Tokens | Wall-Clock (s) |",
        "| :--- | :--- | :---: | :--- | ---: | ---: | ---: | ---: |",
    ])
    for s in summaries:
        for tm in s.task_metrics:
            verdict = "PASS" if tm.resolved else ("PENDING" if not tm.present else "FAIL")
            lines.append(
                f"| {s.entry.label} | `{tm.instance_id}` | {verdict} | `{tm.stop_reason}` | "
                f"{tm.steps_used} | {tm.input_tokens:,} | {tm.output_tokens:,} | {tm.elapsed_seconds:.1f} |"
            )

    lines.extend([
        "",
        "## 3. Provider Reliability",
        "",
        "| Model | Solve Rate | Avg Latency / Req | Total Retries | Availability |",
        "| :--- | :---: | ---: | ---: | ---: |",
    ])
    for s in summaries:
        lines.append(
            f"| {s.entry.label} | {s.resolved_count}/{s.total_tasks} | "
            f"{s.avg_latency_ms / 1000.0:.2f}s | {s.total_retries} | {s.availability_pct:.0f}% |"
        )

    if any(s.trials > 1 for s in summaries):
        lines.extend([
            "",
            "### Multi-Trial Reliability (`pass@k` / `pass^k` / `Avg@k`)",
            "",
            "| Model | `k` | `Avg@k` | `pass@1` | `pass@k` | `pass^k` |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for s in summaries:
            lines.append(
                f"| {s.entry.label} | {s.trials} | "
                f"{(s.avg_at_k or 0.0) * 100:.1f}% | "
                f"{(s.pass_at_1 or 0.0) * 100:.1f}% | "
                f"{(s.pass_at_k or 0.0) * 100:.1f}% | "
                f"{(s.pass_hat_k or 0.0) * 100:.1f}% |"
            )

    lines.extend([
        "",
        "## 4. Intermediary Metrics",
        "",
        "| Model | Task | First Patch-File Step | First Edit Step | First Passing Test Step | Submission Lag (steps) |",
        "| :--- | :--- | ---: | ---: | ---: | ---: |",
    ])
    for s in summaries:
        for tm in s.task_metrics:
            im = tm.intermediary
            lines.append(
                f"| {s.entry.label} | `{tm.instance_id}` | {_fmt_opt(im.first_patch_file_step)} | "
                f"{_fmt_opt(im.first_edit_step)} | {_fmt_opt(im.first_passing_test_step)} | "
                f"{_fmt_opt(im.submission_lag_steps)} |"
            )

    lines.extend(["", "## 5. Ablation Study", ""])
    if not config.ablations:
        lines.append("_No ablation pairs configured yet._")
    else:
        for ab in config.ablations:
            base = by_id.get(ab.baseline_id)
            var = by_id.get(ab.variant_id)
            lines.append(f"### {ab.description}")
            if base is None or var is None:
                lines.append("_Waiting for both baseline and variant runs to complete._")
                continue
            lines.extend([
                "",
                "| Metric | Baseline (`" + base.entry.label + "`) | Variant (`" + var.entry.label + "`) |",
                "| :--- | ---: | ---: |",
                f"| Resolved | {base.resolved_count}/{base.total_tasks} | {var.resolved_count}/{var.total_tasks} |",
                f"| Total Input Tokens | {sum(t.input_tokens for t in base.task_metrics):,} | {sum(t.input_tokens for t in var.task_metrics):,} |",
                f"| Total Output Tokens | {sum(t.output_tokens for t in base.task_metrics):,} | {sum(t.output_tokens for t in var.task_metrics):,} |",
                f"| Avg Wall-Clock / Task | {sum(t.elapsed_seconds for t in base.task_metrics) / max(1, len(base.task_metrics)):.1f}s | {sum(t.elapsed_seconds for t in var.task_metrics) / max(1, len(var.task_metrics)):.1f}s |",
                "",
            ])

    lines.extend(["", "## 6. Conclusions", ""])
    if summaries:
        ranked = sorted(
            summaries,
            key=lambda s: (s.resolved_count, -sum(t.input_tokens for t in s.task_metrics)),
            reverse=True,
        )
        best = ranked[0]
        lines.append(
            f"- **Current top performer:** **{best.entry.label}** "
            f"({best.resolved_count}/{best.total_tasks} resolved, "
            f"avg latency {best.avg_latency_ms / 1000.0:.2f}s/req, "
            f"{best.availability_pct:.0f}% availability)."
        )
    if len(summaries) < 5:
        lines.append(
            "- **Next step:** Enable additional models in `benchmark_config.json` and re-run "
            "`swe-agent benchmark` (already-completed runs like Gemini will be skipped automatically)."
        )
    lines.append("")
    return "\n".join(lines)
