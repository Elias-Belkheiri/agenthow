# `swe_agent` — Standalone SWE-bench Coding Agent & Evaluator

A clean, standalone SWE-bench coding agent and fresh-container evaluator built in `swe_agent/` (decoupled from `student/` and `moulinette/`) to practice **System Design** (Ports & Adapters, process isolation, resilience, checkpointing, observability) and **AI Engineering** (tool contracts, observation masking, token/step budgeting, provider quirks, evaluation hygiene).

---

## 1. Architecture Overview (What & Where)

The system is organized into five decoupled layers behind explicit `Protocol` boundaries in [`swe_agent/src/swe_agent/`](src/swe_agent/):

```text
  BatchRunner (runner.py) + CLI (cli.py)
        │  loads tasks, checkpoints manifest.json, handles SIGINT/--resume
        ├──▶ TaskController (controller.py) ──▶ OpenAICompatClient (llm/openai_compat.py)
        │          │                        └──▶ ContainerToolExecutor (tools/container_tools.py)
        │          │                                   │
        └──▶ SweEvaluator (evaluator.py) ──────────────┴──▶ DockerRuntime (runtime/docker_runtime.py)
```

| Layer | Where | What It Owns |
| :--- | :--- | :--- |
| **Contracts & Errors** | [`models.py`](src/swe_agent/models.py) | Pydantic models (`TaskSpec`, `BudgetConfig`, `ToolCall`, `ToolResult`, `StepRecord`, `TaskResult`, `EvalResult`, `StopReason`) and typed `ProviderError` / `ContainerError` hierarchies. |
| **Container Runtime** | [`runtime/protocol.py`](src/swe_agent/runtime/protocol.py), [`runtime/docker_runtime.py`](src/swe_agent/runtime/docker_runtime.py) | `DockerRuntime` & `DockerSession`: image pulls (auto-selecting `--platform linux/amd64` for `x86_64` SWE-bench images), stateless `docker exec`, liveness checks (`ContainerLostError`), `swe-agent.managed=true` labels, and `finally: docker rm -f` cleanup. |
| **Tooling** | [`tools/protocol.py`](src/swe_agent/tools/protocol.py), [`tools/container_tools.py`](src/swe_agent/tools/container_tools.py) | `ContainerToolExecutor` exposing 5 OpenAI-schema tools (`read_file`, `edit_file`, `write_file`, `bash`, `finish`) plus `export_patch()`. |
| **LLM Client** | [`llm/protocol.py`](src/swe_agent/llm/protocol.py), [`llm/openai_compat.py`](src/swe_agent/llm/openai_compat.py) | Custom thin `httpx` OpenAI-compatible client + `KeyPool` (key rotation, `Retry-After`, jittered backoff, 4-class error taxonomy, key redaction, and `extra_content` preservation for Gemini `thought_signature`). |
| **Context & Budgets** | [`context.py`](src/swe_agent/context.py) | `ContextManager` (non-mutating observation masking) and `BudgetTracker` (steps, cumulative input/output+reasoning tokens, wall-clock). |
| **Agent Loop & Prompts** | [`prompts.py`](src/swe_agent/prompts.py), [`controller.py`](src/swe_agent/controller.py) | `TaskController.solve()`: system/user prompt setup, step-budget cues, plain-text nudges, malformed JSON self-correction, emergency compaction, per-step `trace.jsonl` streaming, and `git diff` export. |
| **Dataset & Grader** | [`dataset.py`](src/swe_agent/dataset.py), [`evaluator.py`](src/swe_agent/evaluator.py) | `load_tasks()` (HuggingFace `SWE-bench/SWE-bench_Verified` with `local_files_only=True` fallback) and `SweEvaluator` (fresh-container patch + hidden `test_patch` grading). |
| **Batching & CLI** | [`runner.py`](src/swe_agent/runner.py), [`cli.py`](src/swe_agent/cli.py), [`debug_log.py`](src/swe_agent/debug_log.py) | `BatchRunner` (atomic `manifest.json` checkpointing, `--resume`, provider circuit breaker, `SIGINT`/`SIGTERM` cancellation), CLI (`run`, `eval`, `cleanup`), `.env` key matching, and `--verbose` color logs. |

Supporting design docs live in [`docs/plans/2026-12-11-swe-agent-design.md`](../docs/plans/2026-12-11-swe-agent-design.md) and [`docs/plans/2026-12-11-swe-agent-implementation-plan.md`](../docs/plans/2026-12-11-swe-agent-implementation-plan.md).

---

## 2. Key Design Decisions (Why & How)

### Why Ports & Adapters (`Protocol` interfaces)
Every external boundary (`ContainerRuntime`, `ToolExecutor`, `LLMClient`) is a small Python `Protocol`.
- **Why:** Allows 174 unit tests to run in ~9 seconds with deterministic in-memory fakes (`httpx.MockTransport`, `FakeContainerRuntime`, `FakeLLMClient`) and zero Docker/network dependencies, while allowing adapters (e.g., an MCP client) to be swapped later without editing `TaskController`.

### Why Stateless `docker exec` + Stdin-Piped File Tools
- **How:** One container stays alive (`sleep infinity`) per task so `/testbed` edits persist, while each tool call spawns a fresh `docker exec` process that exits when done. `read_file`, `edit_file`, and `write_file` pipe JSON over `stdin` to a Python 3.6+-compatible `python3 -c` script.
- **Why:** A hung or crashed command (`timeout -k 5`) never wedges a shared interactive shell, every logged command is self-contained, and `stdin` JSON avoids shell-escaping bugs with quotes, backticks, `$vars`, and multiline patches.

### Why These 5 Tool Guardrails
- `read_file`: capped at `max_read_lines` (default `250`, 16 KB) with a navigation header (`showing lines X-Y of Z total`) so one read cannot blow the context window while pagination remains obvious.
- `edit_file`: requires **exact unique match** (fails safely on 0 or >1 matches) and runs `ast.parse` on `.py` files to warn immediately on syntax errors.
- `write_file`: refuses to overwrite existing files unless `overwrite=true`.
- `bash`: activates conda `testbed`, sets `PAGER=cat GIT_PAGER=cat CI=true`, and truncates output to `bash_output_max_bytes` (default `8192`) keeping **25% head + 75% tail** (preserving pytest tracebacks).
- `finish`: explicit completion signal so the loop knows when the model intends to submit.

### How Context & Token Budgets Work
1. **Observation masking (`ContextManager.prepare`):** Runs before each LLM call on a *copy* of `messages` (preserving full history). Once estimated tokens (`len(json) // 3`) exceed `75%` of `max_context_tokens`:
   - `system` + initial `user` message (`messages[:2]`) and all `assistant` messages/`tool_calls` stay **intact**.
   - Only `role="tool"` outputs `> 500` chars older than the last `recent_turns_to_keep` (`6`) turns are replaced with `[omitted older tool output: N chars from <tool> — re-read if needed]`.
   - On `ContextLengthExceededError`, `TaskController` shrinks `keep_turns` (`6 -> 3 -> 1`) and retries.
2. **Step-budget cue:** Appends `[Step X/Y — N remaining]` (and a post-50% nudge if no `edit_file`/`write_file` succeeded yet) to tool observations sent to the model.
3. **Graceful budget exit:** Even on `BUDGET_STEPS`, `BUDGET_TOKENS`, or `BUDGET_TIME`, `TaskController` still exports `git -c core.fileMode=false diff` so partial fixes are preserved and graded.

### How Provider Resilience Works (`OpenAICompatClient`)
- **4-class error handling:**
  - `429`: honors `Retry-After`, rotates to the next non-cooled-down key in `KeyPool`, or sleeps with jittered exponential backoff.
  - `5xx` / timeout / transport error: retries up to `max_retries` with backoff, then raises `ProviderUnavailableError` (tripping `BatchRunner`'s circuit breaker after 2 consecutive provider-down tasks).
  - `400` context-length markers: raises `ContextLengthExceededError` (0 HTTP retries; triggers compaction).
  - `401` / `403` / other `4xx`: marks key dead (rotates if more keys remain, otherwise `FatalProviderError` with sanitized detail).
- **Gemini compatibility:** Preserves `tool_calls[*].extra_content` (containing `google.thought_signature`) across turns.

### How Fresh-Container Evaluation Prevents Cheating (`SweEvaluator`)
1. Short-circuits empty patches (`empty_patch`).
2. Spawns a **brand-new** container from `task.docker_image` (never the agent's working container).
3. Applies `patch.diff` (`git apply -v`, fallback `patch --batch --fuzz=5 -p1`).
4. Resets any files touched by the hidden `test_patch` (`git checkout -- ...`), then applies `test_patch`.
5. Runs the repo's test runner (`pytest -rA`, SymPy `bin/test`, or Django `runtests.py`) and marks `resolved = True` only when all `FAIL_TO_PASS` and `PASS_TO_PASS` tests pass.

---

## 3. Running & Testing

### Setup & Keys
Create `swe_agent/.env` (ignored by `.gitignore`) with your provider key(s):
```env
GEMINI_API_KEY=...
# or GROQ_API_KEY=... / OPENROUTER_API_KEY=... / OPENAI_API_KEY=...
# or comma-separated rotation: SWE_AGENT_API_KEYS=key1,key2
```
`cli.py` auto-loads `.env` and matches the key to `--base-url`.

### CLI Commands
```bash
cd swe_agent

# Run a single task or batch (with live color-coded logs via --verbose)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli run \
  --base-url https://generativelanguage.googleapis.com/v1beta/openai \
  --model gemini-3.5-flash \
  --max-context-tokens 32000 \
  --run-id my-run \
  --instances sympy__sympy-14711,sympy__sympy-13480 \
  --verbose

# Resume an interrupted or circuit-broken run (skips 'done' & 'failed' tasks)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli run --resume my-run --instances sympy__sympy-14711,sympy__sympy-13480 --verbose

# Re-evaluate saved patches without re-running the agent
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval --run-id my-run --verbose

# Sweep any orphaned swe-agent containers
PYTHONPATH=src .venv/bin/python -m swe_agent.cli cleanup

# Run multi-model V.7 benchmark (configured via benchmark_config.json; supports trials > 1 for pass@k/pass^k/Avg@k)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli benchmark --config benchmark_config.json --output BENCHMARK_REPORT.md --verbose
PYTHONPATH=src .venv/bin/python -m swe_agent.cli benchmark --report-only --config benchmark_config.json --output BENCHMARK_REPORT.md
```

Run artifacts are saved atomically under `swe_agent/runs/<run_id>/`:
- `manifest.json` — run config & per-task status (`pending | done | error_retryable | failed`)
- `<instance_id>/trace.jsonl` — per-step `StepRecord` stream (flushed every step)
- `<instance_id>/patch.diff`, `result.json`, `eval.json`

### Test Suites
```bash
cd swe_agent

# Fast unit suite (no Docker or network required): 174 passed
PYTHONPATH=src .venv/bin/python -m pytest -m "not docker" -q

# Real Docker integration suite (requires running Docker daemon): 3 passed
PYTHONPATH=src .venv/bin/python -m pytest -m docker -v
```

---

## 4. Interactive Chat (`swe-agent chat`)

`swe-agent chat` runs an interactive multi-turn terminal REPL against a local workspace (no Docker required), backed by `ChatSession` ([`chat.py`](src/swe_agent/chat.py)), `LocalSeatbeltToolExecutor` ([`tools/local_tools.py`](src/swe_agent/tools/local_tools.py)), and `SeatbeltRunner` ([`runtime/seatbelt.py`](src/swe_agent/runtime/seatbelt.py)).

### Usage
```bash
cd swe_agent

# Start an interactive session (auto-selects Gemini URL + gemini-3.5-flash when only GEMINI_API_KEY/GOOGLE_API_KEY is set)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli chat --workspace /path/to/project

# Explicit provider, model, network, and budget flags
PYTHONPATH=src .venv/bin/python -m swe_agent.cli chat \
  --workspace /path/to/project \
  --base-url https://generativelanguage.googleapis.com/v1beta/openai \
  --model gemini-3.5-flash \
  --max-context-tokens 32000 \
  --max-steps-per-turn 20 \
  --allow-network \
  --verbose
```

### Seatbelt Confinement (Fail-Closed)
- **Bash sandboxing:** Every `bash` tool call runs inside macOS `/usr/bin/sandbox-exec` (`SeatbeltRunner`). If `sandbox-exec` or `--workspace` is missing, `swe-agent chat` exits with an error rather than falling back to unsandboxed execution.
- **Filesystem & secrets:** Writes are confined to `--workspace` (and a safe per-user `TMPDIR` when it does not enclose the workspace). Sensitive home directories (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`, `~/Library/Keychains`) are denied read/write access.
- **Network:** Outbound network access in `bash` is **blocked by default** (`(deny network*)`); pass `--allow-network` to enable it.
- **Path-confined file tools:** `read_file`, `edit_file`, `write_file`, `glob_files`, and `grep_search` resolve symlinks and reject paths escaping `--workspace`.

### Approval Model & Undo
- **Read/search tools** (`read_file`, `glob_files`, `grep_search`) execute without prompting.
- **Mutating file tools** (`edit_file`, `write_file`) show a colored unified diff and prompt `Approve? [y=yes / n=no / a=allow all edits this session]`. Selecting `a` auto-approves subsequent file edits for the rest of the session and pushes snapshots onto an in-memory undo stack (`/undo`).
- **Shell commands** (`bash`) render the exact command in a box and **always** require per-command `[y/n]` approval (never auto-approved by `a`).

### Slash Commands
| Command | Description |
| :--- | :--- |
| `/help` | Show available slash commands |
| `/status` | Show workspace, model, turns/steps, token usage, context %, approval mode, and undo depth |
| `/diff` | Show uncommitted `git diff` in `--workspace` |
| `/undo` | Revert the last file edit or creation made by the agent |
| `/compact` | Mask older tool outputs to free context space |
| `/model [name]` | Show or switch the active model without clearing conversation history |
| `/clear` | Reset conversation history back to the system prompt |
| `/exit`, `/quit` | Exit the interactive session (also `Ctrl-D`) |

---

## 5. Local Agent Evaluation Suite (`swe-agent eval-suite`)

An isolated, production-parity deterministic eval suite for `ChatSession` + `LocalSeatbeltToolExecutor` + `SeatbeltRunner` lives in [`swe_agent/src/swe_agent/evals/`](src/swe_agent/evals/).

- **20 balanced tasks:** 12 **Regression** tasks (target ~100% CI gate) and 8 **Capability** tasks (harder multi-step / long-horizon tasks) covering coding fixes, search Q&A, negative restraint (should-not-act / no-tool / no-edit), Seatbelt security boundaries, multi-turn `/undo` & `/compact` state, and syntax recovery.
- **Deterministic code-based graders:** hidden post-trial `pytest` suites (written only after the trial ends to prevent test tampering), file assertions, workspace SHA-256 unchanged checks, response assertions, tool-policy gates, and session-state checks.
- **Non-determinism & tool metrics:** unbiased `pass@1`, `pass@k`, `pass^k`, and `Avg@k` estimators plus invocation accuracy, selection precision/recall, and JSON schema validity.
- **Built-in verification pipeline:** `--mode verify` runs both a **Dummy (no-op) agent** (must score **0%**, proving no vacuous passes) and every task's **Oracle reference solution** through the real Seatbelt scaffold (must score **100%**).

```bash
cd swe_agent

# List all 20 eval tasks (regression + capability)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite --list

# Verify eval integrity (Dummy 0% + Oracle 100%, no API key required)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite --mode verify

# Run the live agent across 3 independent trials per task for pass@3 / pass^3 / Avg@3
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite \
  --mode live \
  --model gemini-3.5-flash \
  --trials 3 \
  --suite all \
  --run-id gemini-3.5-flash-k3
```

Artifacts are written under `swe_agent/eval_runs/<run_id>/`: `summary.json`, `report.md` (with failed-trial audit stubs), and per-trial `trials/<task_id>_t<idx>.json` transcripts.
