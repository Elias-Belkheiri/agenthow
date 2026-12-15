# Interactive Local AI Agent (`swe-agent chat`) Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Add a standalone interactive Terminal REPL (`swe-agent chat`) to `swe_agent` that works directly on local macOS projects with path-confined file/search tools, fail-closed Seatbelt (`sandbox-exec`) bash execution, interactive approval prompts, undo stack, and slash commands.

**Architecture:** Implement `SeatbeltRunner` (`runtime/seatbelt.py`) and `LocalSeatbeltToolExecutor` (`tools/local_tools.py`) behind the existing `ToolExecutor` `Protocol`. Build `ChatSession` (`chat.py`) on top of the existing `OpenAICompatClient` and `ContextManager` so SWE-bench batch mode (`TaskController`) remains untouched while interactive chat gains multi-turn conversation, diff previews, `/undo`, `/diff`, `/compact`, `/model`, `/status`, and `/clear`.

**Tech Stack:** Python 3.10+, Pydantic, `httpx`, macOS `/usr/bin/sandbox-exec`, `pytest` (run from `swe_agent/` via `PYTHONPATH=src .venv/bin/python -m pytest -q`).

---

### Task 1: Fail-Closed macOS Seatbelt Runner (`runtime/seatbelt.py`)

**Files:**
- Create: `swe_agent/src/swe_agent/runtime/seatbelt.py`
- Test: `swe_agent/tests/test_seatbelt.py`

**Step 1: Write the failing tests**

Create `swe_agent/tests/test_seatbelt.py` covering:
1. `build_seatbelt_profile(workspace_root, allow_network=False)` includes `(version 1)`, write rules limited to resolved `workspace_root` and `/private/tmp`, explicit denies for `~/.ssh`, `~/.aws`, `~/.gnupg`, and `(deny network*)` when `allow_network=False` (and omits `(deny network*)` when `allow_network=True`).
2. `SeatbeltRunner` raises `SeatbeltUnavailableError` (fail-closed, never falls back) when `sandbox_exec_path` does not exist.
3. `truncate_output` preserves `25% head + 75% tail` when output exceeds `max_bytes`.
4. Real macOS `sandbox-exec` integration tests (skipped on non-macOS):
   - Writing a file inside `tmp_path` succeeds (`exit_code == 0`).
   - Writing a file outside `tmp_path` (e.g. a sibling `tmp_path.parent / "escape.txt"`) is denied by Seatbelt (`exit_code != 0`, file not created).
   - Network access is denied when `allow_network=False` (e.g. Python `socket.create_connection(("1.1.1.1", 80), timeout=1)` fails with `PermissionError` / `OSError`).
   - Timeout kills the subprocess group and returns `timed_out=True`.

**Step 2: Run tests to verify they fail**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_seatbelt.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'swe_agent.runtime.seatbelt'`.

**Step 3: Implement `swe_agent/src/swe_agent/runtime/seatbelt.py`**

Implement:
- `SeatbeltUnavailableError(SweAgentError)`
- `SeatbeltExecResult(BaseModel)` with `exit_code: int`, `stdout: str`, `stderr: str`, `timed_out: bool`, `truncated: bool`
- `_escape_sb_string(value: str) -> str` (escapes `\` and `"` for Seatbelt Scheme strings)
- `build_seatbelt_profile(workspace_root: Path, *, allow_network: bool = False, extra_writable_dirs: Sequence[Path] = ()) -> str`:
  - Resolves `workspace_root.resolve()`.
  - Uses `(version 1)` + `(allow default)` with explicit deny-all-writes `(deny file-write*)` followed by targeted `(allow file-write* (subpath "..."))` for `workspace_root`, `/private/tmp`, `/dev/null`, `/dev/tty`, and `TMPDIR` (when under `/var/folders` or `/private/var/folders`).
  - Explicitly denies reads of sensitive user paths (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`, `~/Library/Keychains`).
  - Denies `(deny network*)` unless `allow_network=True`.
- `truncate_output(text: str, max_bytes: int = 8192) -> tuple[str, bool]` (25% head + 75% tail).
- `SeatbeltRunner`:
  - `__init__(self, workspace_root: Path, *, allow_network: bool = False, sandbox_exec_path: Path = Path("/usr/bin/sandbox-exec"), max_output_bytes: int = 8192)`
  - Validates `workspace_root.is_dir()` and `sandbox_exec_path.is_file()` (raises `SeatbeltUnavailableError` if missing).
  - `run(self, command: str, *, timeout_s: int = 60) -> SeatbeltExecResult`: invokes `[str(sandbox_exec_path), "-p", profile, "/bin/bash", "-lc", command]` in `cwd=self.workspace_root`, `start_new_session=True`, sanitized env (`PAGER=cat`, `GIT_PAGER=cat`, `CI=true`), kills process group on `TimeoutExpired`, and truncates combined/separate outputs.

**Step 4: Run tests to verify they pass**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_seatbelt.py -v
```
Expected: All tests PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/runtime/seatbelt.py swe_agent/tests/test_seatbelt.py
git diff --cached --check
git commit -m "feat(swe_agent): add fail-closed macOS Seatbelt bash runner"
```

---

### Task 2: Path-Confined Local Tools, Diff Previews, Approval & Undo Stack (`tools/local_tools.py`)

**Files:**
- Create: `swe_agent/src/swe_agent/tools/local_tools.py`
- Test: `swe_agent/tests/test_local_tools.py`

**Step 1: Write the failing tests**

Create `swe_agent/tests/test_local_tools.py` covering:
1. `openai_schemas()` returns all 6 tool schemas: `read_file`, `edit_file`, `write_file`, `grep_search`, `find_files`, `bash`.
2. Path confinement: `../outside.txt`, absolute paths outside `workspace_root`, and symlinks pointing outside `workspace_root` are all rejected with `is_error=True`.
3. `read_file`: line pagination (`start_line`, `end_line`), header `showing lines X-Y of Z total`, and line/byte cap.
4. `grep_search`: finds matches with `file:line:content`, skips `.git`/`.venv`/`node_modules`, respects `glob` and `max_results`.
5. `find_files`: matches filename/glob patterns, skips `.git`/`.venv`/`node_modules`.
6. `edit_file`:
   - Fails cleanly on 0 matches or >1 matches.
   - Calls `approval_handler` with `ApprovalRequest(tool="edit_file", path=..., diff=...)`.
   - When approved (`"y"`), applies edit, warns on Python `ast.parse` syntax error, and records entry on undo stack.
   - When `"a"` (allow-all-edits) is returned once, subsequent `edit_file`/`write_file` calls do not prompt again, **but `bash` still prompts every time**.
   - When denied (`"n"`), leaves file unchanged and returns `ToolResult(is_error=True, content="User denied this action.")`.
7. `write_file`:
   - Refuses to overwrite existing file unless `overwrite=True`.
   - Supports approval, diff preview, and records `previous_content=None` for newly created files.
8. `undo_last()`:
   - Reverts an `edit_file` back to its previous content.
   - Deletes a file newly created by `write_file`.
   - Returns a friendly message when undo stack is empty.
9. `bash`: always invokes `approval_handler` with exact command, delegates to `SeatbeltRunner` on approval, and returns denial error without executing on `"n"`.

**Step 2: Run tests to verify they fail**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_local_tools.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'swe_agent.tools.local_tools'`.

**Step 3: Implement `swe_agent/src/swe_agent/tools/local_tools.py`**

Implement:
- `ApprovalDecision = Literal["y", "n", "a"]`
- `ApprovalRequest` dataclass (`tool_name`, `summary`, `diff: str | None = None`, `command: str | None = None`, `allow_session_option: bool = False`)
- `UndoEntry` dataclass (`path: Path`, `previous_content: str | None`)
- `LocalSeatbeltToolExecutor` implementing `ToolExecutor`:
  - Holds `workspace_root: Path`, `seatbelt: SeatbeltRunner`, `approval_handler: Callable[[ApprovalRequest], ApprovalDecision]`, `allow_edits_session: bool = False`, `undo_stack: list[UndoEntry]`.
  - `_resolve_confined_path(raw_path: str) -> Path`: resolves relative to `workspace_root`, checks `resolved.is_relative_to(self.workspace_root)` (rejecting symlinks/traversal outside workspace).
  - Tool handlers for `read_file`, `grep_search`, `find_files`, `edit_file`, `write_file`, `bash`.
  - `undo_last() -> str` and `undo_depth` property.
  - `format_colored_diff(diff_text: str) -> str` helper for terminal display.

**Step 4: Run tests to verify they pass**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_local_tools.py -v
```
Expected: All tests PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/tools/local_tools.py swe_agent/tests/test_local_tools.py
git diff --cached --check
git commit -m "feat(swe_agent): add LocalSeatbeltToolExecutor with search, diffs, approval, and undo"
```

---

### Task 3: Interactive Prompts & `OpenAICompatClient.model` Property

**Files:**
- Modify: `swe_agent/src/swe_agent/prompts.py`
- Modify: `swe_agent/src/swe_agent/llm/openai_compat.py`
- Test: `swe_agent/tests/test_prompts_and_client.py` (or add to `tests/test_chat.py` in Task 4)

**Step 1: Add `INTERACTIVE_SYSTEM_PROMPT` and `build_workspace_context(workspace_root: Path)` to `prompts.py`**

- Inspects `workspace_root`: lists up to 30 top-level files/dirs (excluding `.git`/`.venv`/`__pycache__`), and if `.git` exists, runs `git rev-parse --abbrev-ref HEAD` and `git status --short` (best-effort, short timeout).
- `build_interactive_system_prompt(workspace_root: Path) -> str` combines `INTERACTIVE_SYSTEM_PROMPT` with the workspace snapshot.

**Step 2: Add `model` property/setter on `OpenAICompatClient`**

In `swe_agent/src/swe_agent/llm/openai_compat.py`:
```python
@property
def model(self) -> str:
    return self._model

@model.setter
def model(self, value: str) -> None:
    if not value.strip():
        raise ValueError("model must be non-empty")
    self._model = value.strip()
```

**Step 3: Run existing unit suite to confirm zero regressions**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_llm_client.py -v
```
Expected: PASS.

**Step 4: Commit**

```bash
git add swe_agent/src/swe_agent/prompts.py swe_agent/src/swe_agent/llm/openai_compat.py
git diff --cached --check
git commit -m "feat(swe_agent): add interactive system prompt builder and mutable client model property"
```

---

### Task 4: Interactive `ChatSession` & Slash Commands (`chat.py`)

**Files:**
- Create: `swe_agent/src/swe_agent/chat.py`
- Test: `swe_agent/tests/test_chat.py`

**Step 1: Write the failing tests**

Create `swe_agent/tests/test_chat.py` using a deterministic `FakeLLMClient` and `LocalSeatbeltToolExecutor` in `tmp_path`:
1. Plain-text assistant reply ends the turn immediately and returns the text to the caller (no SWE-bench nudge).
2. Multi-step tool turn: assistant calls `read_file` -> receives content -> calls `edit_file` (approved) -> replies with summary. Verify file is modified and `extra_content` (`thought_signature`) is preserved in `messages`.
3. User denial recovery: when `approval_handler` returns `"n"`, tool result reports denial and assistant adapts in the next step without raising.
4. Malformed tool JSON: sends self-correction feedback and succeeds on the next step.
5. `ContextLengthExceededError`: shrinks `keep_turns` (`6 -> 3 -> 1`) and retries cleanly.
6. Provider error (`RateLimitError` / `ProviderUnavailableError` / `FatalProviderError`): caught gracefully, returns error banner without losing prior `messages`.
7. Slash commands:
   - `/help` lists commands.
   - `/status` reports workspace, model, token counts, context `%`, approval mode.
   - `/undo` reverts the last edit made by the agent.
   - `/compact` masks older tool outputs and reports estimated tokens saved.
   - `/model new-model` updates `llm.model` without clearing history.
   - `/clear` resets `messages` back to the system prompt only.
   - `/exit` / `/quit` signals REPL exit.

**Step 2: Run tests to verify they fail**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_chat.py -v
```
Expected: FAIL with `ModuleNotFoundError: No module named 'swe_agent.chat'`.

**Step 3: Implement `swe_agent/src/swe_agent/chat.py`**

Implement:
- `ChatSession`:
  - `__init__(self, llm, executor, workspace_root, *, budget=None, max_steps_per_turn=20, output_fn=print, input_fn=input)`
  - Maintains `messages`, `total_input_tokens`, `total_output_tokens`, `total_turns`, `total_steps`.
  - `handle_slash_command(line: str) -> tuple[bool, bool]` (`(handled, should_exit)`) for `/help`, `/status`, `/diff`, `/undo`, `/compact`, `/model`, `/clear`, `/exit`, `/quit`.
  - `run_turn(user_input: str) -> str`:
    - Runs up to `max_steps_per_turn`.
    - Uses `ContextManager.prepare` with emergency compaction fallback `(6, 3, 1)` on `ContextLengthExceededError`.
    - Reuses `_serialize_assistant_message` (imported from `controller.py` so there is zero duplication).
    - Handles `KeyboardInterrupt` during a turn by cleanly aborting the current turn and restoring a consistent message tail.
  - `run_repl() -> int`:
    - Prints welcome banner (workspace, model, Seatbelt status, `/help` hint).
    - Loops reading input (supports `readline` history), routes `/` commands, runs turns, handles `EOFError` (`Ctrl-D`) and idle `KeyboardInterrupt` (`Ctrl-C`).
- `terminal_approval_handler(req: ApprovalRequest, input_fn=input, output_fn=print) -> ApprovalDecision`:
  - Renders colored diff (for `edit_file`/`write_file`) or exact command box (for `bash`) and prompts `[y/n/a]` or `[y/n]`.

**Step 4: Run tests to verify they pass**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_chat.py -v
```
Expected: All tests PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/chat.py swe_agent/tests/test_chat.py
git diff --cached --check
git commit -m "feat(swe_agent): add interactive ChatSession loop and slash commands"
```

---

### Task 5: Wire `swe-agent chat` CLI Command & Update Documentation

**Files:**
- Modify: `swe_agent/src/swe_agent/cli.py`
- Modify: `swe_agent/README.md`
- Test: `swe_agent/tests/test_cli.py` (add `chat` parser & dispatch tests)

**Step 1: Write failing CLI tests for `swe-agent chat`**

In `swe_agent/tests/test_cli.py`, add tests verifying:
- `swe-agent chat --workspace /tmp --model gemini-3.5-flash --allow-network` parses correctly.
- Missing API key prints a clear error and exits non-zero.
- `_cmd_chat` wires `SeatbeltRunner`, `LocalSeatbeltToolExecutor`, `OpenAICompatClient`, and `ChatSession.run_repl()`.

**Step 2: Run CLI tests to verify new tests fail**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest tests/test_cli.py -v
```
Expected: FAIL (no `chat` subcommand yet).

**Step 3: Add `chat` subcommand to `swe_agent/src/swe_agent/cli.py` and document it in `swe_agent/README.md`**

Add `chat_p = subparsers.add_parser("chat", help="Start an interactive coding session on a local project")` with:
- `--workspace` (default: `Path.cwd()`)
- `--model` (default: `"gemini-3.5-flash"` when Gemini URL/key, or explicit `--model`)
- `--base-url` (default: `_DEFAULT_BASE_URL` or Gemini URL if `GEMINI_API_KEY` is the only key? Keep explicit `--base-url` default `_DEFAULT_BASE_URL` consistent with `run`, or auto-pick Gemini URL when `GEMINI_API_KEY` is set and `--base-url` omitted—document clearly!)
- `--max-context-tokens` (default: `32_000`)
- `--max-steps-per-turn` (default: `20`)
- `--allow-network` (`action="store_true"`)
- `--verbose` (`action="store_true"`)

Update `swe_agent/README.md` with a concise "Interactive Chat (`swe-agent chat`)" section showing usage, Seatbelt guarantees, approval model, and slash commands.

**Step 4: Run full `swe_agent` unit test suite**

Run:
```bash
cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest -q
```
Expected: All existing 116+ tests plus all new Seatbelt, local tools, chat, and CLI tests PASS.

**Step 5: Commit**

```bash
git add swe_agent/src/swe_agent/cli.py swe_agent/README.md swe_agent/tests/test_cli.py
git diff --cached --check
git commit -m "feat(swe_agent): add swe-agent chat CLI subcommand and docs"
```
