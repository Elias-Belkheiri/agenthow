from __future__ import annotations

import json
from pathlib import Path

from swe_agent import cli
from swe_agent.benchmark import (
    AblationSpec,
    BenchmarkConfig,
    ModelEntry,
    extract_intermediary_metrics,
    render_benchmark_report,
    summarize_model_run,
)
from swe_agent.models import EvalResult, StepRecord, StopReason, TaskResult, ToolCall, ToolResult


def _write_task_artifacts(
    run_dir: Path,
    instance_id: str,
    *,
    resolved: bool,
    steps: list[StepRecord],
    patch: str,
    stop_reason: StopReason = StopReason.FINISHED,
    retries: int = 0,
) -> None:
    task_dir = run_dir / instance_id
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "patch.diff").write_text(patch, encoding="utf-8")

    result = TaskResult(
        instance_id=instance_id,
        stop_reason=stop_reason,
        patch=patch,
        steps_used=len(steps),
        input_tokens=sum(s.input_tokens for s in steps),
        output_tokens=sum(s.output_tokens for s in steps),
        elapsed_seconds=12.5,
        retries=retries,
    )
    (task_dir / "result.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")

    ev = EvalResult(
        instance_id=instance_id,
        resolved=resolved,
        status="passed" if resolved else "tests_failed",
    )
    (task_dir / "eval.json").write_text(ev.model_dump_json(indent=2), encoding="utf-8")

    with (task_dir / "trace.jsonl").open("w", encoding="utf-8") as fh:
        for s in steps:
            fh.write(s.model_dump_json() + "\n")


def test_extract_intermediary_metrics_detects_patch_file_edit_and_submission_gap() -> None:
    patch = "diff --git a/sympy/core/add.py b/sympy/core/add.py\n--- a/sympy/core/add.py\n+++ b/sympy/core/add.py\n"
    steps = [
        StepRecord(
            step=1,
            timestamp="2026-12-15T00:00:00Z",
            input_tokens=100,
            output_tokens=20,
            latency_ms=500.0,
            tool_calls=[
                ToolCall(id="1", name="bash", arguments_json='{"command":"ls"}'),
            ],
            tool_results=[
                ToolResult(tool_call_id="1", name="bash", content="Exit code: 0"),
            ],
        ),
        StepRecord(
            step=2,
            timestamp="2026-12-15T00:00:01Z",
            input_tokens=120,
            output_tokens=25,
            latency_ms=600.0,
            tool_calls=[
                ToolCall(
                    id="2",
                    name="read_file",
                    arguments_json='{"path":"sympy/core/add.py","start_line":1}',
                ),
            ],
            tool_results=[
                ToolResult(tool_call_id="2", name="read_file", content="1: def f(): pass"),
            ],
        ),
        StepRecord(
            step=3,
            timestamp="2026-12-15T00:00:02Z",
            input_tokens=140,
            output_tokens=30,
            latency_ms=700.0,
            tool_calls=[
                ToolCall(
                    id="3",
                    name="edit_file",
                    arguments_json='{"path":"sympy/core/add.py","old_str":"a","new_str":"b"}',
                ),
            ],
            tool_results=[
                ToolResult(tool_call_id="3", name="edit_file", content="Edited sympy/core/add.py"),
            ],
        ),
        StepRecord(
            step=4,
            timestamp="2026-12-15T00:00:03Z",
            input_tokens=150,
            output_tokens=15,
            latency_ms=400.0,
            tool_calls=[
                ToolCall(id="4", name="bash", arguments_json='{"command":"pytest tests/test_add.py"}'),
            ],
            tool_results=[
                ToolResult(tool_call_id="4", name="bash", content="Exit code: 0\n1 passed"),
            ],
        ),
        StepRecord(
            step=5,
            timestamp="2026-12-15T00:00:04Z",
            input_tokens=160,
            output_tokens=10,
            latency_ms=300.0,
            tool_calls=[
                ToolCall(id="5", name="finish", arguments_json='{"summary":"done"}'),
            ],
            tool_results=[
                ToolResult(tool_call_id="5", name="finish", content="done", finished=True),
            ],
        ),
    ]

    metrics = extract_intermediary_metrics(steps, patch)
    assert metrics.first_patch_file_step == 2
    assert metrics.first_edit_step == 3
    assert metrics.first_passing_test_step == 4
    assert metrics.submission_lag_steps == 1


def test_summarize_model_run_and_render_report_with_ablation(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    base_entry = ModelEntry(
        id="gemini-3.5-flash-32k",
        label="Gemini 3.5 Flash (32k)",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.5-flash",
        max_context_tokens=32_000,
    )
    var_entry = ModelEntry(
        id="gemini-3.5-flash-16k",
        label="Gemini 3.5 Flash (16k ablation)",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.5-flash",
        max_context_tokens=16_000,
    )
    config = BenchmarkConfig(
        tasks=["sympy__sympy-14711", "sympy__sympy-13480"],
        task_selection_rationale="Selected representative <15 min SymPy tasks.",
        models=[base_entry, var_entry],
        ablations=[
            AblationSpec(
                baseline_id="gemini-3.5-flash-32k",
                variant_id="gemini-3.5-flash-16k",
                description="Context window threshold 32k vs 16k",
            )
        ],
    )

    step1 = StepRecord(
        step=1,
        timestamp="2026-12-15T00:00:00Z",
        input_tokens=1000,
        output_tokens=50,
        latency_ms=1000.0,
        tool_calls=[ToolCall(id="1", name="edit_file", arguments_json='{"path":"a.py"}')],
        tool_results=[ToolResult(tool_call_id="1", name="edit_file", content="ok")],
    )
    patch = "diff --git a/a.py b/a.py\n"
    _write_task_artifacts(runs_dir / "bench-gemini-3.5-flash-32k", "sympy__sympy-14711", resolved=True, steps=[step1], patch=patch, retries=1)
    _write_task_artifacts(runs_dir / "bench-gemini-3.5-flash-32k", "sympy__sympy-13480", resolved=False, steps=[step1], patch="")
    _write_task_artifacts(runs_dir / "bench-gemini-3.5-flash-16k", "sympy__sympy-14711", resolved=False, steps=[step1], patch="")
    _write_task_artifacts(runs_dir / "bench-gemini-3.5-flash-16k", "sympy__sympy-13480", resolved=False, steps=[step1], patch="")

    s1 = summarize_model_run(base_entry, config.tasks, runs_dir)
    s2 = summarize_model_run(var_entry, config.tasks, runs_dir)
    assert s1.resolved_count == 1
    assert s1.total_retries == 1
    assert s1.avg_latency_ms == 1000.0
    assert s1.availability_pct == 100.0

    md = render_benchmark_report(config, [s1, s2])
    assert "## 1. Setup" in md
    assert "## 2. Results Table" in md
    assert "## 3. Provider Reliability" in md
    assert "## 4. Intermediary Metrics" in md
    assert "## 5. Ablation Study" in md
    assert "## 6. Conclusions" in md
    assert "Gemini 3.5 Flash (32k)" in md
    assert "Context window threshold 32k vs 16k" in md
    assert "1/2" in md


def test_cli_benchmark_report_only_writes_markdown(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    entry = ModelEntry(
        id="gemini-only",
        label="Gemini 3.5 Flash",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.5-flash",
    )
    cfg = BenchmarkConfig(
        tasks=["sympy__sympy-14711"],
        task_selection_rationale="Canary task.",
        models=[entry],
    )
    cfg_path = tmp_path / "benchmark_config.json"
    cfg_path.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")

    step1 = StepRecord(
        step=1,
        timestamp="2026-12-15T00:00:00Z",
        input_tokens=500,
        output_tokens=25,
        latency_ms=800.0,
    )
    _write_task_artifacts(runs_dir / "bench-gemini-only", "sympy__sympy-14711", resolved=True, steps=[step1], patch="diff --git a/x.py b/x.py\n")

    out_md = tmp_path / "BENCHMARK_REPORT.md"
    rc = cli.main(
        [
            "benchmark",
            "--config",
            str(cfg_path),
            "--runs-dir",
            str(runs_dir),
            "--output",
            str(out_md),
            "--report-only",
        ]
    )
    assert rc == 0
    text = out_md.read_text(encoding="utf-8")
    assert "Gemini 3.5 Flash" in text
    assert "PASS" in text


def test_benchmark_multi_trial_pass_at_k_and_pass_hat_k(tmp_path: Path) -> None:
    from swe_agent.benchmark import summarize_multi_trial_model_run

    runs_dir = tmp_path / "runs"
    entry = ModelEntry(
        id="m1",
        label="Model 1",
        base_url="https://api.openai.com/v1",
        model="gpt-test",
        trials=3,
    )
    step1 = StepRecord(
        step=1,
        timestamp="2026-12-15T00:00:00Z",
        input_tokens=100,
        output_tokens=10,
        latency_ms=200.0,
    )
    # 2 out of 3 trials pass
    for idx, resolved in enumerate((True, False, True)):
        _write_task_artifacts(
            runs_dir / f"bench-m1-t{idx}",
            "sympy__sympy-14711",
            resolved=resolved,
            steps=[step1],
            patch="diff --git a/x.py b/x.py\n" if resolved else "",
        )

    summary = summarize_multi_trial_model_run(entry, ["sympy__sympy-14711"], runs_dir)
    assert summary.trials == 3
    assert summary.avg_at_k is not None and abs(summary.avg_at_k - 2 / 3) < 1e-4
    assert summary.pass_at_1 is not None and abs(summary.pass_at_1 - 2 / 3) < 1e-4
    assert summary.pass_at_k == 1.0
    assert summary.pass_hat_k == 0.0

    cfg = BenchmarkConfig(tasks=["sympy__sympy-14711"], models=[entry])
    report = render_benchmark_report(cfg, [summary])
    assert "Multi-Trial Reliability" in report
    assert "66.7%" in report
    assert "100.0%" in report
    assert "0.0%" in report
