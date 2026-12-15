# V.7 Model Benchmark Plan (Extensible Multi-Model Harness)

**Goal:** Implement an extensible, idempotent V.7 benchmarking & reporting pipeline in `swe_agent/` that runs and compares models across the same SWE-bench Verified tasks, computes all V.7 metrics from saved run artifacts, and generates a structured Markdown benchmark report. Start with Gemini now; add other providers/models later with zero code changes.

---

## Architecture & Extensibility

1. **Declarative Benchmark Config (`swe_agent/benchmark_config.json`):**
   - `tasks`: list of `instance_id`s (e.g. `sympy__sympy-14711`, `sympy__sympy-13480`, `pydata__xarray-4629`) + `task_selection_rationale`.
   - `models`: list of `ModelEntry(id, label, base_url, model, max_steps, max_context_tokens, enabled, notes)` + optional `ablations` (`baseline_id`, `variant_id`, `change_description`).
   - Adding a new model later = add 1 JSON entry with `"enabled": true` and re-run `swe-agent benchmark`.

2. **Idempotent Runner (`swe_agent/src/swe_agent/benchmark.py`):**
   - Maps each enabled `ModelEntry` to a deterministic `run_id` (`bench-<entry.id>`).
   - If `runs/bench-<entry.id>/manifest.json` already exists with all target tasks `done`, skips execution (or uses `--resume` if incomplete) so already-benchmarked models like Gemini are never re-run when new models are added.
   - Reuses `BatchRunner`, `TaskController`, `SweEvaluator`, and `OpenAICompatClient` directly.

3. **Deterministic Metrics & Report Generator (`benchmark.py`):**
   Reads `manifest.json`, `<id>/result.json`, `<id>/eval.json`, `<id>/patch.diff`, and `<id>/trace.jsonl` to compute:
   - **Results table:** Pass/Fail, Iterations, Input tokens, Output tokens, Wall-clock time.
   - **Provider reliability:** Avg latency/request, Total retries, Availability %.
   - **Intermediary metrics:**
     - *Exploration efficiency:* first step reading/editing any file in `patch.diff`.
     - *First edit step:* first step calling `edit_file` or `write_file`.
     - *Submission discipline:* steps between `finish` / first passing test run and termination.
   - **Ablation study:** before/after delta table comparing `baseline_id` vs `variant_id` on the same tasks.
   - **Conclusions:** data-driven summary (noting pending models if `< 5` models have been run so far).

4. **CLI Integration (`swe_agent/src/swe_agent/cli.py`):**
   - `swe-agent benchmark --config benchmark_config.json --output BENCHMARK_REPORT.md [--report-only] [--verbose]`
   - `--report-only` regenerates the Markdown report from existing `runs/` without making any API/Docker calls.

---

## Implementation Steps
1. **Task 1 (`benchmark.py` + `tests/test_benchmark.py`):** Pydantic config/metric schemas, `trace.jsonl` intermediary metric extractors, Markdown report renderer, and unit tests.
2. **Task 2 (`cli.py` + `benchmark_config.json` + tests):** Add `benchmark` subcommand (with `--report-only`, `--config`, `--output`, `--verbose`), `benchmark_config.json` configured with Gemini baseline + ablation (and ready for future models), and CLI tests.
3. **Task 3 (Live Gemini Benchmark + Ablation):** Run `gemini-3.5-flash` baseline (`max_context_tokens=32000`) and an ablation (`max_context_tokens=16000` or `gemini-2.5-flash`) on the 3 tasks, generate `swe_agent/BENCHMARK_REPORT.md`, and verify all tests pass.
