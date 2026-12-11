# Standalone SWE-bench Coding Agent Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use `executing-plans` (or `subagent-driven-development`) to implement this plan task-by-task.

**Goal:** Build a clean, standalone SWE-bench coding agent and fresh-container Docker evaluator in `swe_agent/` designed for deep hands-on learning of System Design and AI Engineering.

**Architecture:** Ports & Adapters across 5 decoupled layers (`BatchRunner` -> `TaskController` + `SweEvaluator` -> `OpenAICompatClient` (`httpx`) & `ContainerToolExecutor` -> `DockerRuntime` using stateless `docker exec` + stdin-piped JSON file ops). Every external boundary sits behind a Protocol so unit tests run in <2s without Docker or network calls, while `@pytest.mark.docker` tests verify real container mechanics.

**Tech Stack:** Python 3.10+, `uv`, `pydantic>=2.7`, `httpx>=0.27`, `datasets>=2.19` (HuggingFace SWE-bench Verified), `pytest>=8.0`, Docker CLI (`docker run`/`exec`/`inspect`/`rm`).

---

## Pre-Flight Notes

- Always work from repository root `/Users/Elias/Desktop/AgentHoe`, running commands inside `swe_agent/` via `uv run ...`.
- Add `swe_agent/runs/` to `.gitignore` so benchmark artifacts never pollute git history.
- Stage only explicit paths when committing (`git add swe_agent/...`), never `git add .` (avoid staging unrelated untracked files).

---

### Task 1: Project Scaffold, `.gitignore` & Core Data Contracts

**Learning focus:** Designing strict Pydantic data contracts and a typed error taxonomy before writing any business logic.

**Files:**
- Modify: `.gitignore`
- Create: `swe_agent/pyproject.toml`
- Create: `swe_agent/src/swe_agent/__init__.py`
- Create: `swe_agent/src/swe_agent/models.py`
- Test: `swe_agent/tests/test_models.py`

**Step 1: Scaffold `swe_agent/pyproject.toml` and ignore `swe_agent/runs/`**

Add `swe_agent/runs/` and `swe_agent/.venv/` to root `.gitignore`.

Create `swe_agent/pyproject.toml`:
```toml
[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[project]
name = "swe-agent"
version = "0.1.0"
description = "Standalone SWE-bench coding agent and evaluator for System Design & AI Engineering"
requires-python = ">=3.10"
dependencies = [
    "pydantic>=2.7,<3",
    "httpx>=0.27,<1",
    "datasets>=2.19",
]

[project.optional-dependencies]
dev = [
    "pytest>=8.0",
]

[project.scripts]
swe-agent = "swe_agent.cli:main"

[tool.hatch.build.targets.wheel]
packages = ["src/swe_agent"]

[tool.pytest.ini_options]
testpaths = ["tests"]
markers = [
    "docker: integration tests that require a running Docker daemon",
]
```

Create empty `swe_agent/src/swe_agent/__init__.py`.

**Step 2: Write the failing test (`swe_agent/tests/test_models.py`)**

```python
import pytest
from pydantic import ValidationError
from swe_agent.models import (
    BudgetConfig,
    EvalResult,
    StepRecord,
    StopReason,
    TaskResult,
    TaskSpec,
    ToolCall,
    ToolResult,
)


def test_task_spec_derives_default_docker_image():
    task = TaskSpec(
        instance_id="sympy__sympy-14711",
        repo="sympy/sympy",
        problem_statement="Fix Add + 0.",
        test_patch="diff --git a/t.py b/t.py\n",
        fail_to_pass=["test_add_zero"],
        pass_to_pass=["test_add_basic"],
    )
    assert (
        task.docker_image
        == "swebench/sweb.eval.x86_64.sympy_1776_sympy-14711:latest"
    )


def test_budget_config_rejects_non_positive_limits():
    with pytest.raises(ValidationError):
        BudgetConfig(max_steps=0)
    with pytest.raises(ValidationError):
        BudgetConfig(max_context_tokens=-10)


def test_task_result_roundtrips_json():
    result = TaskResult(
        instance_id="sympy__sympy-14711",
        stop_reason=StopReason.FINISHED,
        patch="diff --git a/a.py b/a.py\n",
        steps_used=4,
        input_tokens=1200,
        output_tokens=300,
        elapsed_seconds=12.5,
        retries=1,
    )
    restored = TaskResult.model_validate_json(result.model_dump_json())
    assert restored == result


def test_eval_result_tracks_resolution():
    ev = EvalResult(
        instance_id="sympy__sympy-14711",
        resolved=True,
        status="passed",
        fail_to_pass_passed=["test_add_zero"],
        fail_to_pass_failed=[],
        pass_to_pass_passed=["test_add_basic"],
        pass_to_pass_failed=[],
    )
    assert ev.resolved is True
```

**Step 3: Run test to verify it fails**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_models.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'swe_agent.models'`).

**Step 4: Implement `swe_agent/src/swe_agent/models.py`**

Define:
- `StopReason(str, Enum)`: `FINISHED`, `NO_TOOL_LIMIT`, `BUDGET_STEPS`, `BUDGET_TOKENS`, `BUDGET_TIME`, `CONTEXT_OVERFLOW`, `PROVIDER_UNAVAILABLE`, `PROVIDER_FATAL`, `CONTAINER_SPAWN_FAILED`, `CONTAINER_LOST`, `CANCELLED`.
- `TaskSpec(BaseModel)`: `instance_id`, `repo`, `problem_statement`, `hints_text: str = ""`, `test_patch: str = ""`, `base_commit: str = ""`, `version: str = ""`, `fail_to_pass: list[str] = []`, `pass_to_pass: list[str] = []`, `docker_image: str = ""` (with `@model_validator(mode="after")` deriving `swebench/sweb.eval.x86_64.{id.lower().replace('__', '_1776_')}:latest` if empty).
- `BudgetConfig(BaseModel)`: `max_steps: int = Field(30, gt=0)`, `max_input_tokens: int = Field(250_000, gt=0)`, `max_output_tokens: int = Field(16_000, gt=0)`, `max_wall_seconds: float = Field(900.0, gt=0)`, `max_context_tokens: int = Field(64_000, gt=0)`, `max_read_lines: int = Field(250, gt=0)`, `bash_output_max_bytes: int = Field(8192, gt=0)`, `recent_turns_to_keep: int = Field(6, gt=0)`.
- `ToolCall(BaseModel)`: `id: str`, `name: str`, `arguments_json: str`.
- `ToolResult(BaseModel)`: `tool_call_id: str`, `name: str`, `content: str`, `is_error: bool = False`, `finished: bool = False`, `finish_summary: str | None = None`.
- `StepRecord(BaseModel)`: `step: int`, `timestamp: str`, `input_tokens: int`, `output_tokens: int`, `reasoning_tokens: int = 0`, `usage_estimated: bool = False`, `latency_ms: float`, `retries: int = 0`, `finish_reason: str = ""`, `assistant_text: str = ""`, `tool_calls: list[ToolCall] = []`, `tool_results: list[ToolResult] = []`, `compacted_messages: int = 0`.
- `TaskResult(BaseModel)`: `instance_id: str`, `stop_reason: StopReason`, `patch: str`, `steps_used: int`, `input_tokens: int`, `output_tokens: int`, `elapsed_seconds: float`, `retries: int = 0`, `error: str | None = None`, `finish_summary: str | None = None`.
- `EvalResult(BaseModel)`: `instance_id: str`, `resolved: bool`, `status: str`, `fail_to_pass_passed: list[str]`, `fail_to_pass_failed: list[str]`, `pass_to_pass_passed: list[str]`, `pass_to_pass_failed: list[str]`, `raw_log: str = ""`, `elapsed_seconds: float = 0.0`.
- Custom exception hierarchy: `SweAgentError`, `ProviderError`, `RateLimitError(retry_after: float | None)`, `ProviderUnavailableError`, `ContextLengthExceededError`, `FatalProviderError`, `ContainerError`, `ContainerSpawnError`, `ContainerLostError`.

**Step 5: Run tests to verify pass**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_models.py -v`
Expected: PASS.

**Step 6: Commit**

```bash
git add .gitignore swe_agent/pyproject.toml swe_agent/src/swe_agent/__init__.py swe_agent/src/swe_agent/models.py swe_agent/tests/test_models.py
git commit -m "feat(swe_agent): scaffold package and core Pydantic models"
```

---

### Task 2: Container Runtime Protocol & `DockerRuntime`

**Learning focus:** Process isolation, stateless `docker exec`, hard kill timeouts (`timeout -k 5`), liveness checks, and 3-layer container cleanup via Docker labels.

**Files:**
- Create: `swe_agent/src/swe_agent/runtime/__init__.py`
- Create: `swe_agent/src/swe_agent/runtime/protocol.py`
- Create: `swe_agent/src/swe_agent/runtime/docker_runtime.py`
- Test: `swe_agent/tests/test_docker_runtime.py`

**Step 1: Define protocols (`swe_agent/src/swe_agent/runtime/protocol.py`)**

```python
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False


class ContainerSession(Protocol):
    @property
    def container_id(self) -> str: ...
    def exec(
        self,
        cmd: list[str],
        *,
        stdin: bytes | None = None,
        timeout_sec: float = 60.0,
        workdir: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult: ...
    def is_running(self) -> bool: ...
    def close(self) -> None: ...


class ContainerRuntime(Protocol):
    def check_available(self) -> None: ...
    def session(
        self,
        image: str,
        *,
        run_id: str,
        task_id: str,
        workdir: str = "/testbed",
    ) -> AbstractContextManager[ContainerSession]: ...
    def cleanup_by_run_id(self, run_id: str | None = None) -> list[str]: ...
```

**Step 2: Write unit + Docker integration tests (`swe_agent/tests/test_docker_runtime.py`)**

Write:
1. Unit tests (mocking `subprocess.run`) verifying:
   - `docker run` includes `--label swe-agent.managed=true`, `--label swe-agent.run_id=...`, `-w /testbed`, `sleep infinity`.
   - `exec()` returns `timed_out=True` on `subprocess.TimeoutExpired` and checks `is_running()` when docker transport fails (raising `ContainerLostError` if container stopped).
   - `session()` context manager ALWAYS runs `docker rm -f <id>` even if body raises an exception.
   - `cleanup_by_run_id()` queries `docker ps -aq --filter label=swe-agent.managed=true` and removes matching containers.
2. `@pytest.mark.docker` integration tests using `python:3.10-slim`:
   - Spawn container, run `echo hello`, verify stdout + exit code 0.
   - Run `sleep 30` with `timeout_sec=1.0`, verify `timed_out=True` and subsequent `echo ok` STILL succeeds cleanly (proving stateless fault isolation!).
   - Verify container is gone after exiting `with runtime.session(...)`.

**Step 3: Run unit tests to verify they fail**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_docker_runtime.py -m "not docker" -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'swe_agent.runtime.docker_runtime'`).

**Step 4: Implement `swe_agent/src/swe_agent/runtime/docker_runtime.py`**

Implement `DockerSession` and `DockerRuntime`:
- `check_available()`: runs `docker info --format '{{.ServerVersion}}'`, raises `ContainerSpawnError` if daemon unreachable.
- `ensure_image(image)`: checks `docker image inspect <image>`, else runs `docker pull --platform linux/amd64 <image>` (with 1 retry on transient error). *(Note: accept optional `platform` parameter so local `python:3.10-slim` tests work natively while SWE-bench images specify `linux/amd64` when needed.)*
- `exec(...)`: passes `stdin` cleanly via `subprocess.run(..., input=stdin, capture_output=True, timeout=timeout_sec + 5)` while also enforcing in-container timeout when appropriate or killing hung `docker exec` cleanly. On non-zero transport error (`exit_code in (125, 137)` or docker daemon message), calls `is_running()` and raises `ContainerLostError` if the container died.
- `close()`: idempotent `docker rm -f <container_id>` (ignores already-removed).
- `cleanup_by_run_id(run_id)`: removes all containers labeled `swe-agent.managed=true` (and optional `swe-agent.run_id=<run_id>`).

**Step 5: Run unit tests AND Docker integration tests**

Run:
```bash
cd swe_agent && uv run --extra dev pytest tests/test_docker_runtime.py -m "not docker" -v
cd swe_agent && uv run --extra dev pytest tests/test_docker_runtime.py -m docker -v
```
Expected: All PASS (if Docker daemon is running; unit suite always passes offline).

**Step 6: Commit**

```bash
git add swe_agent/src/swe_agent/runtime swe_agent/tests/test_docker_runtime.py
git commit -m "feat(swe_agent): add ContainerRuntime protocol and DockerRuntime"
```

---

### Task 3: Container Toolset (`ToolExecutor` + 5 Tools)

**Learning focus:** Designing safe, token-conscious LLM tools — stdin-piped JSON payloads (zero escaping bugs), paginated `read_file`, exact-match `edit_file` with `.py` syntax validation, and head+tail `bash` truncation.

**Files:**
- Create: `swe_agent/src/swe_agent/tools/__init__.py`
- Create: `swe_agent/src/swe_agent/tools/protocol.py`
- Create: `swe_agent/src/swe_agent/tools/container_tools.py`
- Test: `swe_agent/tests/test_container_tools.py`

**Step 1: Define `ToolExecutor` protocol (`swe_agent/src/swe_agent/tools/protocol.py`)**

```python
from typing import Any, Protocol
from swe_agent.models import ToolResult


class ToolExecutor(Protocol):
    def openai_schemas(self) -> list[dict[str, Any]]: ...
    def execute(self, tool_call_id: str, name: str, arguments: dict[str, Any]) -> ToolResult: ...
```

**Step 2: Write failing unit + Docker tests (`swe_agent/tests/test_container_tools.py`)**

Test with an in-memory `FakeContainerSession` (plus 1 `@pytest.mark.docker` round-trip test):
- `openai_schemas()` returns valid OpenAI `type="function"` schemas for all 5 tools: `read_file`, `edit_file`, `write_file`, `bash`, `finish`.
- `read_file`:
  - Returns line-numbered lines with navigation header `[File: ... showing lines 1-250 of 600 total ...]`.
  - Clamps window to `max_read_lines` when model requests `start_line=1, end_line=9999`.
  - Returns clean `is_error=True` on missing file or invalid line range.
- `edit_file`:
  - Succeeds when `old_str` matches exactly once (even with single quotes, double quotes, backticks, `$HOME`, and multiline code).
  - Fails with actionable error when `old_str` matches 0 times or 2+ times (without mutating the file).
  - Appends a clear `SyntaxError` warning when an edit to a `.py` file produces invalid Python syntax.
- `write_file`:
  - Creates a new file cleanly; refuses to overwrite an existing file when `overwrite=False`.
- `bash`:
  - Activates conda `testbed` safely (`|| true`), sets `PAGER=cat GIT_PAGER=cat CI=true`, wraps with `timeout -k 5`.
  - Truncates >8 KB output keeping **head (2 KB) + tail (6 KB)** with an explicit omission notice.
  - Reports `timed_out=True` clearly in tool output.
- `finish`:
  - Returns `ToolResult(finished=True, finish_summary=...)` without touching Docker.
- Unknown tool name or missing required arguments -> returns `ToolResult(is_error=True)` (never crashes Controller).

**Step 3: Run tests to verify failure**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_container_tools.py -m "not docker" -v`
Expected: FAIL (`ModuleNotFoundError`).

**Step 4: Implement `swe_agent/src/swe_agent/tools/container_tools.py`**

Implement `ContainerToolExecutor(session, budget)`:
- Helper `truncate_head_tail(text: str, max_bytes: int, head_ratio: float = 0.25) -> str`.
- Embedded minimal Python helper scripts invoked via `session.exec(["python3", "-c", script], stdin=json_bytes)` for `read_file`, `edit_file`, and `write_file` (works on Python 3.6+ inside old SWE-bench images!).
- `bash`: runs `["bash", "-lc", wrapped_cmd]` with `env={"PAGER": "cat", "GIT_PAGER": "cat", "CI": "true"}` and `timeout -k 5`.
- `export_patch()` helper on `ContainerToolExecutor` (or `DockerSession`): runs `git -c core.fileMode=false diff`.

**Step 5: Run unit + Docker tests**

Run:
```bash
cd swe_agent && uv run --extra dev pytest tests/test_container_tools.py -m "not docker" -v
cd swe_agent && uv run --extra dev pytest tests/test_container_tools.py -m docker -v
```
Expected: All PASS.

**Step 6: Commit**

```bash
git add swe_agent/src/swe_agent/tools swe_agent/tests/test_container_tools.py
git commit -m "feat(swe_agent): implement ToolExecutor and 5 container tools"
```

---

### Task 4: Custom Thin `OpenAICompatClient` (`httpx`)

**Learning focus:** Wire-level LLM HTTP protocol, API key rotation with per-key cooldowns, `Retry-After` + jittered exponential backoff, and explicit 4-class error classification.

**Files:**
- Create: `swe_agent/src/swe_agent/llm/__init__.py`
- Create: `swe_agent/src/swe_agent/llm/protocol.py`
- Create: `swe_agent/src/swe_agent/llm/openai_compat.py`
- Test: `swe_agent/tests/test_openai_compat.py`

**Step 1: Define `LLMClient` protocol (`swe_agent/src/swe_agent/llm/protocol.py`)**

```python
from dataclasses import dataclass, field
from typing import Any, Protocol
from swe_agent.models import ToolCall


@dataclass(frozen=True)
class LLMResponse:
    content: str
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    usage_estimated: bool = False
    latency_ms: float = 0.0
    retries: int = 0


class LLMClient(Protocol):
    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        timeout_sec: float = 120.0,
    ) -> LLMResponse: ...
```

**Step 2: Write failing tests with `httpx.MockTransport` (`swe_agent/tests/test_openai_compat.py`)**

Test every edge case cleanly using injectable `sleep` and `clock` functions (tests run in <0.1s!):
1. Normal response with `tool_calls` + `usage` (including `completion_tokens_details.reasoning_tokens`).
2. `429` with `Retry-After: 3` and **2 API keys** -> immediately rotates to key 2 without sleeping, records `retries=1`, succeeds.
3. `429` when all keys are cooled down -> sleeps `Retry-After` (or backoff), retries, succeeds.
4. `503` twice then `200` -> retries with exponential backoff, records `retries=2`.
5. `503` exceeding `max_retries` -> raises `ProviderUnavailableError`.
6. `400` with `"maximum context length"` -> raises `ContextLengthExceededError` (0 retries).
7. `401` invalid key -> fails fast with `FatalProviderError` (0 retries when single key; rotates if multiple keys, fails if all 401).
8. Missing `usage` in response -> falls back to conservative estimate with `usage_estimated=True`.

**Step 3: Run tests to verify failure**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_openai_compat.py -v`
Expected: FAIL (`ModuleNotFoundError`).

**Step 4: Implement `swe_agent/src/swe_agent/llm/openai_compat.py`**

Implement `KeyPool` (tracks per-key cooldown timestamp + dead-auth flags) and `OpenAICompatClient(base_url, model, api_keys, max_retries=4, transport=None, sleep=time.sleep, clock=time.monotonic)`:
- Builds `POST {base_url.rstrip('/')}/chat/completions`.
- Parses `choices[0].message.content` (coercing `None` -> `""`), `tool_calls`, `finish_reason`, and `usage`.
- Classifies status codes + error message patterns cleanly into the 4 error classes.
- Never logs or prints API key values in exceptions or traces.

**Step 5: Run tests to verify pass**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_openai_compat.py -v`
Expected: PASS.

**Step 6: Commit**

```bash
git add swe_agent/src/swe_agent/llm swe_agent/tests/test_openai_compat.py
git commit -m "feat(swe_agent): add custom httpx OpenAICompatClient with key rotation and backoff"
```

---

### Task 5: `ContextManager` & Token Budget Tracker

**Learning focus:** Deterministic Layer-2 observation masking (preventing quadratic context explosion without lossy LLM summarization) and strict cumulative token/step/wall-clock accounting.

**Files:**
- Create: `swe_agent/src/swe_agent/context.py`
- Test: `swe_agent/tests/test_context.py`

**Step 1: Write failing tests (`swe_agent/tests/test_context.py`)**

Test:
1. Below 75% of `max_context_tokens` -> messages returned unchanged (`compacted_count == 0`).
2. Above 75% of `max_context_tokens` -> `system` + initial `user` message + last `K` turns preserved verbatim; older `tool` messages >500 chars replaced with compact stub `[omitted older tool output: N chars from <tool_name> — re-read if needed]`; assistant thoughts and `tool_calls` remain intact.
3. Emergency compaction (`compact_emergency(messages, keep_turns=...)`) shrinks window progressively (`6 -> 3 -> 1`).
4. `BudgetTracker` detects `BUDGET_STEPS`, `BUDGET_TOKENS` (input or output+reasoning), and `BUDGET_TIME` cleanly via injectable `clock`.

**Step 2: Run tests to verify failure**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_context.py -v`
Expected: FAIL.

**Step 3: Implement `swe_agent/src/swe_agent/context.py`**

Implement:
- `estimate_tokens(messages: list[dict[str, Any]]) -> int` (conservative `total_chars // 3` over serialized messages).
- `ContextManager(budget: BudgetConfig)` with `prepare(messages, keep_turns: int | None = None) -> tuple[list[dict[str, Any]], int]` (never mutates the original message list in place — returns a prepared copy so full history remains clean!).
- `BudgetTracker(budget: BudgetConfig, clock=time.monotonic)` tracking `steps`, `input_tokens`, `output_tokens`, `retries`, and `check_before_step() -> StopReason | None` + `record_response(resp) -> StopReason | None`.

**Step 4: Run tests to verify pass**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_context.py -v`
Expected: PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/context.py swe_agent/tests/test_context.py
git commit -m "feat(swe_agent): add observation-masking ContextManager and BudgetTracker"
```

---

### Task 6: Single-Task `TaskController` & System Prompt

**Learning focus:** Designing a crisp, testable agent loop state machine (nudging, malformed tool JSON self-correction, emergency context recovery, crash-safe JSONL step streaming, guaranteed `git diff` export).

**Files:**
- Create: `swe_agent/src/swe_agent/prompts.py`
- Create: `swe_agent/src/swe_agent/controller.py`
- Test: `swe_agent/tests/test_controller.py`

**Step 1: Write failing tests (`swe_agent/tests/test_controller.py`)**

Using `FakeLLMClient` and `FakeContainerRuntime`:
1. Happy path: step 1 `read_file`, step 2 `edit_file`, step 3 `bash("pytest")`, step 4 `finish("fixed")` -> returns `StopReason.FINISHED`, exports `git diff`, writes 4 lines to `steps.jsonl`, closes container.
2. Plain-text nudge: step 1 returns text only -> Controller nudges once; step 2 calls `finish` -> succeeds. Two consecutive text-only turns -> stops with `StopReason.NO_TOOL_LIMIT` and exports diff.
3. Malformed tool JSON (`arguments_json="{bad"`) -> returns error `tool` message back to model; model fixes on next turn and succeeds.
4. `finish_reason == "length"` -> injects truncation warning message to model.
5. `ContextLengthExceededError` -> Controller triggers emergency compaction (`keep_turns` reduced) and retries the turn once; succeeds!
6. Budget exhaustion (`max_steps=2` or `max_input_tokens`) -> stops with `BUDGET_STEPS` / `BUDGET_TOKENS` and **still exports `git diff`**.
7. `ContainerLostError` mid-task -> stops immediately with `CONTAINER_LOST` and closes container cleanly.
8. `ProviderUnavailableError` -> stops with `PROVIDER_UNAVAILABLE`, closes container, preserves partial `steps.jsonl`.

**Step 2: Run tests to verify failure**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_controller.py -v`
Expected: FAIL.

**Step 3: Implement `swe_agent/src/swe_agent/prompts.py` and `swe_agent/src/swe_agent/controller.py`**

- `prompts.py`: Concise, methodology-driven system prompt teaching:
  1. Explore & reproduce the bug first using `bash`/`read_file`.
  2. Understand root cause and locate relevant existing tests.
  3. Apply minimal, surgical edits via `edit_file`.
  4. Verify with tests and inspect `git diff` before calling `finish(summary)`.
  5. Note that each `bash` call is stateless (starts in `/testbed` with conda `testbed` active) and outputs are truncated.
- `controller.py`: `TaskController(llm, runtime, budget, clock=time.monotonic, cancelled=lambda: False)` with `solve(task: TaskSpec, run_id: str, trace_path: Path | None = None) -> TaskResult`.
  - Flushes each `StepRecord` as JSONL immediately (`f.flush()`).
  - Always exports `git -c core.fileMode=false diff` before exiting `with runtime.session(...)` unless the container is lost/spawn-failed.

**Step 4: Run tests to verify pass**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_controller.py -v`
Expected: PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/prompts.py swe_agent/src/swe_agent/controller.py swe_agent/tests/test_controller.py
git commit -m "feat(swe_agent): implement TaskController agent loop and prompts"
```

---

### Task 7: SWE-bench Dataset Loader & Standalone `SweEvaluator`

**Learning focus:** Understanding how SWE-bench grading actually works — why evaluation uses a fresh container, applying model patch + hidden `test_patch`, mapping repo test runners, and parsing test pass/fail logs deterministically.

**Files:**
- Create: `swe_agent/src/swe_agent/dataset.py`
- Create: `swe_agent/src/swe_agent/evaluator.py`
- Test: `swe_agent/tests/test_evaluator.py`

**Step 1: Write failing tests (`swe_agent/tests/test_evaluator.py`)**

Test:
1. Empty patch -> returns `EvalResult(resolved=False, status="empty_patch")` without even starting a container.
2. Patch fails `git apply` AND `patch --fuzz=5` -> returns `EvalResult(resolved=False, status="patch_apply_failed")` and cleans up container.
3. Valid patch + `test_patch` applied in fresh container; pytest log parsing detects all `FAIL_TO_PASS` and `PASS_TO_PASS` tests PASSED -> `EvalResult(resolved=True, status="passed")`.
4. One `FAIL_TO_PASS` fails or one `PASS_TO_PASS` regresses -> `EvalResult(resolved=False, status="tests_failed")` with exact failed lists populated.
5. Test runner parsers covered for:
   - `pytest` (`PASSED` / `FAILED` / `ERROR` lines, e.g. `xarray`, `scikit-learn`, `requests`, `pytest`)
   - `sympy` (`bin/test` output: `test_name ok` / `test_name F` / `test_name E`)
   - `django` (`runtests.py` output: `test_foo (module.TestCase) ... ok` / `FAIL` / `ERROR`)
6. `@pytest.mark.docker` integration test: create a tiny git repo inside `python:3.10-slim`, apply a fix patch + hidden test patch in a fresh container, run `pytest`, verify `resolved=True`!

**Step 2: Run tests to verify failure**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_evaluator.py -m "not docker" -v`
Expected: FAIL.

**Step 3: Implement `swe_agent/src/swe_agent/dataset.py` and `swe_agent/src/swe_agent/evaluator.py`**

- `dataset.py`: `load_tasks(instance_ids=None, repo=None, limit=None, dataset_name="SWE-bench/SWE-bench_Verified", split="test") -> list[TaskSpec]` — parses JSON-encoded `FAIL_TO_PASS` / `PASS_TO_PASS` columns cleanly into `list[str]`.
- `evaluator.py`:
  - `extract_patch_files(patch: str) -> list[str]` (from `diff --git a/... b/...` headers so we `git checkout -- <test_files>` before applying `test_patch`).
  - Repo-aware test command builder (covering `sympy/sympy`, `django/django`, and `pytest -rA` repos like `pydata/xarray`, `scikit-learn/scikit-learn`, `psf/requests`, `astropy/astropy`, `matplotlib/matplotlib`, `pytest-dev/pytest`).
  - Deterministic log parsers (`parse_pytest_log`, `parse_sympy_log`, `parse_django_log`).
  - `SweEvaluator(runtime, timeout_sec=300.0).evaluate(task: TaskSpec, patch: str, run_id: str) -> EvalResult`.

**Step 4: Run unit + Docker tests**

Run:
```bash
cd swe_agent && uv run --extra dev pytest tests/test_evaluator.py -m "not docker" -v
cd swe_agent && uv run --extra dev pytest tests/test_evaluator.py -m docker -v
```
Expected: All PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/dataset.py swe_agent/src/swe_agent/evaluator.py swe_agent/tests/test_evaluator.py
git commit -m "feat(swe_agent): add SWE-bench dataset loader and standalone fresh-container evaluator"
```

---

### Task 8: `BatchRunner`, Checkpointing, Resume & CLI

**Learning focus:** Idempotent resumable batch processing, atomic manifest writes, provider-down circuit breaking, graceful `SIGINT`/`SIGTERM` shutdown, and clean CLI ergonomics.

**Files:**
- Create: `swe_agent/src/swe_agent/runner.py`
- Create: `swe_agent/src/swe_agent/cli.py`
- Test: `swe_agent/tests/test_runner.py`

**Step 1: Write failing tests (`swe_agent/tests/test_runner.py`)**

Using `tmp_path` + fake controller & evaluator:
1. Full 3-task run writes `manifest.json`, `<id>/patch.diff`, `<id>/result.json`, `<id>/eval.json` and reports summary (e.g. `2/3 resolved`).
2. Resume behavior: task 1 is `done`, task 2 is `error_retryable`, task 3 is `pending` -> `BatchRunner.run(resume=True)` skips task 1 (verified via call count!) and runs tasks 2 & 3.
3. Circuit breaker: 2 consecutive `StopReason.PROVIDER_UNAVAILABLE` tasks abort the batch early leaving remaining tasks `pending` (so `--resume` runs them once the provider recovers).
4. Signal/cancellation: setting cancel flag after task 1 exits cleanly without starting task 2 and persists manifest atomically.

**Step 2: Run tests to verify failure**

Run: `cd swe_agent && uv run --extra dev pytest tests/test_runner.py -v`
Expected: FAIL.

**Step 3: Implement `swe_agent/src/swe_agent/runner.py` and `swe_agent/src/swe_agent/cli.py`**

- `runner.py`:
  - `RunManifest(BaseModel)`: `run_id`, `created_at`, `model`, `base_url`, `budget`, `tasks: dict[str, TaskStatus]` (`pending | done | error_retryable | failed`).
  - Atomic manifest writes (`write to manifest.json.tmp` -> `os.replace(...)` so a crash mid-write never corrupts state!).
  - `BatchRunner` registers `SIGINT`/`SIGTERM` handler during `run()` (restoring previous handlers in `finally:`), calls `runtime.check_available()`, runs solve -> evaluate per task, and supports `circuit_breaker_threshold=2`.
- `cli.py` (`argparse`, zero extra CLI dependency):
  - `swe-agent run --model <m> --base-url <url> [--instances id1,id2] [--limit 3] [--resume <run_id>] [--skip-eval]` (reads `SWE_AGENT_API_KEYS` or `OPENAI_API_KEY` / `OPENROUTER_API_KEY` from env; never accepts keys on CLI args to keep shell history clean).
  - `swe-agent eval --run-id <run_id> [--instance <id>]` (re-grade saved patches cleanly).
  - `swe-agent cleanup [--run-id <run_id>]` (sweeps any orphaned `swe-agent.managed=true` containers).

**Step 4: Run full unit test suite**

Run: `cd swe_agent && uv run --extra dev pytest -m "not docker" -v`
Expected: All PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/runner.py swe_agent/src/swe_agent/cli.py swe_agent/tests/test_runner.py
git commit -m "feat(swe_agent): add resumable BatchRunner, checkpointing, and CLI"
```

---

### Task 9: Live Canary Run, Trace Study & Optional Extensions

**Learning focus:** Observing real LLM failure modes in `steps.jsonl`, verifying end-to-end Docker evaluation + `--resume`, and iterating like a real AI Engineer.

**Step 1: Run a single canary SWE-bench Verified task**

```bash
cd swe_agent
export SWE_AGENT_API_KEYS="<your-key-1>,<your-key-2>"
uv run swe-agent run \
  --model "<model-name>" \
  --base-url "<provider-url>" \
  --instances sympy__sympy-14711
```

**Step 2: Inspect the trace (`swe_agent/runs/<run_id>/sympy__sympy-14711/steps.jsonl`)**

Check:
- How many steps until the agent found the right file?
- Did `read_file` pagination headers guide it cleanly?
- Did `bash` truncation preserve the pytest traceback?
- Did `edit_file` ever hit 0/multiple matches, and did the model self-recover?
- Did `SweEvaluator` apply the patch cleanly in a fresh container and parse tests accurately?
- Confirm `docker ps -a --filter label=swe-agent.managed=true` is empty (zero leaked containers).

**Step 3: Run a 3-task batch and test interrupt + `--resume`**

```bash
cd swe_agent
uv run swe-agent run \
  --model "<model-name>" \
  --base-url "<provider-url>" \
  --instances sympy__sympy-14711,sympy__sympy-13480,pydata__xarray-4629
```
Press `Ctrl+C` after task 1 finishes, verify container cleanup, then re-run with `--resume <run_id>` and verify task 1 is skipped.

**Step 4 (Optional Extension): `MCPToolExecutor` Adapter**
Once the core agent solves tasks reliably, add `swe_agent/src/swe_agent/tools/mcp_adapter.py` implementing `ToolExecutor` over JSON-RPC stdio to experience Ports & Adapters in action without changing a single line of `TaskController`.
