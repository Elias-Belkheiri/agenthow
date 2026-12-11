# Standalone SWE-bench Coding Agent — System Design

**Date:** 2026-12-11
**Scope:** Standalone learning build in `swe_agent/` (decoupled from `student/` and `moulinette/`)
**Primary Goal:** Deep hands-on mastery of **System Design** (process isolation, ports & adapters, resilience, checkpointing, observability) and **AI Engineering** (native tool calling, prompt & tool contracts, context compaction, token budgeting, evaluation hygiene).

---

## 1. High-Level Architecture & Layer Boundaries

Rather than coupling task iteration, LLM networking, Docker commands, and grading inside one monolithic loop, the system follows **Ports & Adapters (Hexagonal Architecture)** across 5 layers:

```text
                    ┌──────────────────────────────────────────┐
                    │       BatchRunner (CLI + Resume)         │
                    │  - Loads SWE-bench Verified tasks        │
                    │  - Reads/writes run manifest & traces    │
                    │  - Loops over tasks, skips done ones     │
                    └───────────┬──────────────────┬───────────┘
                                │ (1) solve(task)  │ (2) evaluate(task, patch)
                                ▼                  ▼
            ┌───────────────────────────┐   ┌───────────────────────────┐
            │     TaskController        │   │      SweEvaluator         │
            │  - Fresh message history  │   │  - Fresh eval container   │
            │  - Budget & step loop     │   │  - Applies patch +        │
            │  - ContextManager         │   │    hidden test_patch      │
            │  - Per-step JSONL logger  │   │  - Runs test cmd & grades │
            └──────┬─────────────┬──────┘   └─────────────┬─────────────┘
                   │             │                        │
         LLMClient │             │ ToolExecutor           │ ContainerRuntime
                   ▼             ▼                        │
        ┌────────────────┐ ┌──────────────────────┐       │
        │ OpenAICompat   │ │ ContainerToolExecutor│       │
        │ Client (httpx) │ │ - read_file          │       │
        │ - Key pool     │ │ - edit_file          │       │
        │ - 429/5xx      │ │ - write_file         │       │
        │   backoff      │ │ - bash (timeout/cap) │       │
        └────────────────┘ │ - finish             │       │
                           └──────────┬───────────┘       │
                                      │ ContainerRuntime  │
                                      ▼                   ▼
                           ┌──────────────────────────────────┐
                           │     DockerRuntime (CLI)          │
                           │  - pull / start / exec / rm -f   │
                           │  - labels + orphan sweep         │
                           └──────────────────────────────────┘
```

### Package Layout (`swe_agent/`)

```text
swe_agent/
├── pyproject.toml
├── src/swe_agent/
│   ├── __init__.py
│   ├── models.py          # Pydantic schemas & error taxonomy
│   ├── dataset.py         # SWE-bench Verified loader (HuggingFace)
│   ├── llm/
│   │   ├── __init__.py
│   │   ├── protocol.py    # LLMClient protocol & normalized response
│   │   └── openai_compat.py # Custom thin httpx client + key pool + backoff
│   ├── runtime/
│   │   ├── __init__.py
│   │   ├── protocol.py    # ContainerRuntime & ContainerSession protocols
│   │   └── docker_runtime.py # Stateless docker exec, timeouts, label sweep
│   ├── tools/
│   │   ├── __init__.py
│   │   ├── protocol.py    # ToolExecutor protocol & ToolSchema
│   │   └── container_tools.py # read_file, edit_file, write_file, bash, finish
│   ├── context.py         # Observation masking & token budget tracking
│   ├── controller.py      # Single-task agent loop + JSONL step writer
│   ├── evaluator.py       # Standalone fresh-container SWE-bench grader
│   ├── runner.py          # BatchRunner, manifest checkpointing, circuit breaker
│   └── cli.py             # CLI commands: run, eval, cleanup
└── tests/
    ├── test_models.py
    ├── test_docker_runtime.py     # Unit + @pytest.mark.docker integration tests
    ├── test_container_tools.py
    ├── test_openai_compat.py      # httpx.MockTransport tests
    ├── test_context.py
    ├── test_controller.py
    ├── test_evaluator.py
    └── test_runner.py
```

### Key Architectural Decisions & Trade-Offs

1. **Stateless `docker exec` over a stateful container filesystem**
   - The container stays running (`sleep infinity`) so `/testbed` file edits persist across steps.
   - Each tool call runs a **new process** via `docker exec` and exits cleanly. A hung or crashed command cannot poison subsequent steps, and every logged command is self-contained and reproducible.
   - File mutations (`read_file`, `edit_file`, `write_file`) pipe JSON over `stdin` into `python3 -c` inside the container, eliminating shell-escaping bugs.
2. **In-process `ToolExecutor` now, MCP-ready later**
   - For 1 controller $\times$ 5 fixed container tools, putting an MCP server between the Controller and Docker adds process lifecycle overhead with no solve-rate benefit.
   - Keeping `ToolExecutor` as an explicit protocol lets an optional `MCPToolExecutor` adapter be dropped in later without modifying `TaskController`.
3. **Custom thin OpenAI-compatible client over `httpx`**
   - Covers OpenRouter, Groq, DeepSeek, Together, Gemini OpenAI endpoint, OpenAI, and local Ollama/vLLM via `POST {base_url}/chat/completions`.
   - Keeps wire formatting, `Retry-After` handling, key rotation, and error classification 100% transparent and testable via `httpx.MockTransport`.

---

## 2. Core Data Flow & Contracts

### Single-Task Lifecycle (`TaskController.solve`)
1. Initialize fresh message list: `[system_prompt, user_prompt(problem_statement, repo, hints)]`.
2. Open a fresh container session (`with runtime.session(task.docker_image, labels=...) as container:`).
3. Loop `step = 1 .. budget.max_steps`:
   - Check cumulative token budget (`max_input_tokens`, `max_output_tokens`) and wall-clock deadline (`max_wall_seconds`).
   - Run `ContextManager.prepare(messages)` (Layer 2 observation masking if near context cap).
   - Call `llm.complete(prepared_messages, tools=tool_schemas)`.
   - On `ContextLengthExceededError`, invoke emergency compaction (shrink recent window `K`: `6 -> 3 -> 1`) and retry once.
   - Append assistant message and handle outcomes:
     - **Tool calls**: execute each sequentially via `ToolExecutor`. If `finish` is called, record summary and exit loop cleanly. If tool JSON arguments are malformed, return a structured error as a `tool` message so the model can self-correct.
     - **Plain text (no tool calls)**: nudge once (`"Please call a tool to inspect/edit/test, or call finish when ready."`); stop only after 2 consecutive no-tool responses.
     - **`finish_reason == "length"`**: inject an explicit truncation warning so the model splits large edits.
   - Flush a `StepRecord` line to `runs/<run_id>/<instance_id>/steps.jsonl` immediately after each step.
4. Before exiting the container context, export `git -c core.fileMode=false diff` (even on budget exhaustion, so partial progress is preserved).
5. Always `docker rm -f <container_id>` inside `finally:`.

### The 5 Tool Contracts (`ContainerToolExecutor`)
- **`read_file(path, start_line=1, end_line=250)`**: Returns line-numbered content (`1: ...`) capped at `max_read_lines` (default 250) and 16 KB, prefixed with a header showing total file line count and how to paginate or grep.
- **`edit_file(path, old_str, new_str)`**: Stdin-piped JSON to `python3 -c`. Requires `old_str` to match **exactly once** (returns actionable error on 0 or >1 matches). For `.py` files, runs `ast.parse` and appends an immediate syntax-error warning if invalid.
- **`write_file(path, content, overwrite=False)`**: Stdin-piped file creation. Refuses to overwrite existing files unless `overwrite=True` to prevent accidental whole-file clobbering.
- **`bash(command, timeout_sec=60)`**: Stateless `docker exec` running `timeout -k 5 <sec> bash -lc "source /opt/miniconda3/bin/activate testbed >/dev/null 2>&1 || true; <cmd>"` with `PAGER=cat`, `GIT_PAGER=cat`, `CI=true`. Returns `exit_code`, `timed_out`, and head (2 KB) + tail (6 KB) truncated output.
- **`finish(summary)`**: Explicit completion signal; triggers `git diff` export and exits the loop.

### Standalone Fresh-Container Evaluation (`SweEvaluator`)
Grading **never** runs in the agent's working container:
1. Start a fresh container from `task.docker_image`.
2. Pipe the agent's `patch.diff` to `/tmp/model.patch` and apply with `git apply -v` (fallback: `patch --batch --fuzz=5 -p1`). Empty or unapplicable patches return `EvalResult(resolved=False, status="patch_apply_failed")`.
3. Apply the dataset's hidden `test_patch` (`git checkout` touched test files if modified by agent, then `git apply`).
4. Run the repo's test command targeting `FAIL_TO_PASS` + `PASS_TO_PASS` inside conda `testbed` with a hard timeout.
5. Parse pytest/unittest/django/sympy output into per-test pass/fail sets; `resolved = True` iff all `FAIL_TO_PASS` and `PASS_TO_PASS` tests pass.
6. Always `docker rm -f` in `finally:`.

---

## 3. Context, Tokens, Provider Errors & Resilience

### Context Management (2 Deterministic Layers)
- **Layer 1 (Tool boundary)**: `read_file` windowing (default 250 lines + navigation header) and `bash` head+tail truncation (~8 KB).
- **Layer 2 (Observation masking)**: Always pin `system` + initial `user` message and keep the last `K` turns (default `6`) intact. When estimated prompt size exceeds `75%` of `max_context_tokens`, replace older large `tool` outputs (`> 500 chars`) with compact stubs (`[omitted older tool output: N chars from <tool> — re-read if needed]`), preserving all assistant reasoning and tool call signatures.

### Token & Budget Management
Configurable `BudgetConfig`:
- `max_steps = 30`, `max_input_tokens = 250_000`, `max_output_tokens = 16_000` (including reasoning tokens), `max_wall_seconds = 900`, `max_context_tokens = 64_000`.
- Reconcile exact provider `usage` after each call; use `len(chars) // 3` only for preflight sizing or missing usage (`usage_estimated=True`).
- On budget exhaustion, stop cleanly (`budget_steps` / `budget_tokens` / `budget_time`) and still export `git diff`.

### Provider Error Taxonomy (`OpenAICompatClient`)
1. **Rate Limit (`429`)**: Honor `Retry-After`; rotate to the next non-cooled-down API key in the pool; otherwise exponential backoff + jitter.
2. **Transient (`500/502/503/504`, timeout, connect error)**: Exponential backoff + jitter up to `max_retries` (default 4), then raise `ProviderUnavailableError`.
3. **Context Overflow (`400` context-length pattern)**: Raise `ContextLengthExceededError` -> emergency compaction + 1 retry.
4. **Fatal (`401/403` across all keys, `404`, malformed `400`)**: Fail fast (0 retries) -> `FatalProviderError`.

### Container Resilience & Guaranteed Cleanup
- Preflight `docker info` check before starting a batch.
- Image pull with timeout + 1 retry on transient registry failure.
- On `docker exec` transport failure, inspect `State.Running`; if container died/OOM'd, stop task immediately as `container_lost`.
- **3-layer cleanup**: (1) `try/finally` `docker rm -f`, (2) `SIGINT`/`SIGTERM` signal handler tearing down active container, (3) `--label swe-agent.run_id=<run_id>` + `swe-agent cleanup` orphan sweeper.

### Checkpointing & Resumable Batch Runs
```text
runs/<run_id>/
  manifest.json          # RunConfig + per-task status: pending|done|error_retryable|failed
  <instance_id>/
    steps.jsonl          # Flushed after every step
    patch.diff           # Exported git diff
    result.json          # TaskResult
    eval.json            # EvalResult
```
- **Circuit breaker**: On `ProviderUnavailableError`, mark the task `error_retryable` and abort the batch after 2 consecutive provider-down tasks.
- **Resume**: `swe-agent run --resume <run_id>` skips `done` tasks and runs remaining `pending` / `error_retryable` tasks.

---

## 4. Testing Strategy & Build Milestones

1. **Fast Unit Tests (`pytest`, <2s, no Docker/network)**: `httpx.MockTransport` for provider retries/rotation/errors; in-memory fakes for `ContainerRuntime`, `ToolExecutor`, `LLMClient`, `SweEvaluator`, and `BatchRunner` resume.
2. **Docker Integration Tests (`pytest -m docker`)**: Lightweight `python:3.10-slim` container testing real `docker exec` timeouts, stdin-piped file tools with quotes/newlines, `git diff`, label cleanup, and fresh-container patch apply.
3. **Live Canary Benchmark**: Test on `sympy__sympy-14711`, inspect `steps.jsonl`, then run a 3-task batch (`sympy__sympy-14711`, `sympy__sympy-13480`, `pydata__xarray-4629`) and test `Ctrl+C` + `--resume`.

See `docs/plans/2026-12-11-swe-agent-implementation-plan.md` for the step-by-step TDD implementation tasks.
