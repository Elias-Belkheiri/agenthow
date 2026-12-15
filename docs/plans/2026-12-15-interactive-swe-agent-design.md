# Interactive Local AI Agent (`swe-agent chat`) Design

**Date:** 2026-12-15
**Branch:** `feat/swe-agent`
**Status:** Approved

---

## 1. Goal

Turn `swe_agent` from a batch-only SWE-bench Docker runner into a full interactive AI coding agent (`swe-agent chat`) that works directly on local macOS projects while keeping `swe_agent` standalone, fast, and safely confined.

---

## 2. Architecture (Approach A)

Reuse `swe_agent`'s existing `Protocol` boundaries, LLM client, and context manager without modifying the SWE-bench batch loop (`TaskController`):

```text
  Terminal REPL (cli.py: `swe-agent chat`)
        │  readline / input prompt, Ctrl-C handling, slash commands
        ▼
  ChatSession (chat.py)
        ├──▶ OpenAICompatClient (llm/openai_compat.py)  [existing]
        ├──▶ ContextManager (context.py)                [existing]
        └──▶ LocalSeatbeltToolExecutor (tools/local_tools.py)  [implements ToolExecutor]
                  ├── read_file / grep_search / find_files  (path-confined, auto-approved)
                  ├── edit_file / write_file                (diff preview + approval + undo stack)
                  └── bash ──▶ SeatbeltRunner (runtime/seatbelt.py)  (always per-command approval + sandbox-exec)
```

### Module Layout (`swe_agent/src/swe_agent/`)
| Module | Responsibility |
| :--- | :--- |
| `runtime/seatbelt.py` | Fail-closed macOS `sandbox-exec` profile builder and process runner for `bash`. |
| `tools/local_tools.py` | `LocalSeatbeltToolExecutor` implementing `ToolExecutor` for local workspaces, path confinement, diff previews, approval callbacks, and undo stack. |
| `chat.py` | `ChatSession` multi-turn loop, slash commands, Ctrl-C turn cancellation, shared assistant-message serialization helpers. |
| `prompts.py` | `INTERACTIVE_SYSTEM_PROMPT` and workspace context builder (top-level layout, git branch/status). |
| `cli.py` | `swe-agent chat` subcommand (`--workspace`, `--model`, `--base-url`, `--max-context-tokens`, `--max-steps-per-turn`, `--allow-network`, `--verbose`). |

---

## 3. Seatbelt Sandbox (`runtime/seatbelt.py`)

- **Fail-closed:** Verify `/usr/bin/sandbox-exec` exists and `workspace_root` resolves cleanly before running any command. Never fall back to unsandboxed execution.
- **Profile rules:**
  - **Reads:** Allow standard system/runtime locations (`/usr`, `/bin`, `/sbin`, `/System`, `/Library`, `/opt/homebrew`, `/var`, `/private/tmp`, `workspace_root`, active `.venv`/Python), while explicitly denying sensitive host directories (`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gh`, `~/Library/Keychains`).
  - **Writes:** Strictly limited to resolved `workspace_root` and `/private/tmp` (and `TMPDIR` if inside `/var/folders`).
  - **Network:** Denied by default (`(deny network*)`). Opt-in via `--allow-network`.
  - **Execution:** `bash -lc <cmd>` in `workspace_root` with `PAGER=cat GIT_PAGER=cat CI=true`, process-group timeout (`timeout_s`, default `60s`), and `25% head + 75% tail` output truncation (`8192` bytes).

---

## 4. Local Tools & Approval (`tools/local_tools.py`)

All file tools resolve targets with `Path.resolve()` and reject any path (including symlinks) outside `workspace_root`.

### Auto-approved (Read-only)
1. `read_file(path, start_line?, end_line?)` — capped at `250` lines / `16 KB`, with `showing lines X-Y of Z total` header.
2. `grep_search(pattern, path?, glob?, max_results?)` — uses `rg` when available (Python `re` fallback), skipping `.git`, `.venv`, `node_modules`.
3. `find_files(pattern?, path?, max_results?)` — glob/filename search within `workspace_root`, ignoring `.git`, `.venv`, `node_modules`.

### Approval-gated
4. `edit_file(path, old_str, new_str)` — exact unique match, `ast.parse` syntax check for `.py`, colored unified diff preview, prompt `[y]es / [n]o / [a]llow all edits this session`, pushes `(path, previous_content)` to undo stack.
5. `write_file(path, content, overwrite?)` — overwrite guard, colored diff preview, same approval flow, pushes `(path, previous_content_or_None)` to undo stack so `/undo` deletes newly created files.
6. `bash(command, timeout_s?)` — **always** prompts `[y]es / [n]o` with the exact command (never covered by session allow-edits), then executes via `SeatbeltRunner`.

When a user denies a tool call (`n`), the executor returns `ToolResult(is_error=True, content="User denied this action.")` so the model can adapt without crashing the session.

---

## 5. Interactive Loop & Slash Commands (`chat.py`)

### Turn Lifecycle
1. On startup, inspect `workspace_root` (top-level entries, `git branch`, short `git status`) and build `INTERACTIVE_SYSTEM_PROMPT`.
2. For each user message, run up to `max_steps_per_turn` (default `20`):
   - Prepare messages with `ContextManager.prepare(messages)` (observation masking on a copy).
   - Call `LLMClient.chat(prepared_messages, tools=executor.openai_schemas())`.
   - If `resp.tool_calls` is empty: print the assistant response and return to the REPL prompt.
   - If `resp.tool_calls` is present: preserve `extra_content` (Gemini `thought_signature`), handle malformed JSON with self-correction feedback, execute tool calls, append `role="tool"` results, and continue.
3. `SIGINT` (`Ctrl-C`) during a turn cancels only the current turn and returns to the prompt; `Ctrl-C` at the idle prompt prints an exit hint.

### Slash Commands
- `/help` — show commands and usage.
- `/status` — workspace, model, turns/steps, token usage, estimated context `%`, approval mode.
- `/diff` — colorized `git diff` in `workspace_root`.
- `/undo` — revert the last `edit_file` / `write_file` from the undo stack.
- `/compact` — manually compact older tool outputs and report estimated tokens saved.
- `/model <name>` — switch active model on the live client without clearing history.
- `/clear` — reset conversation history (preserving system prompt and workspace info).
- `/exit` / `/quit` — exit cleanly.

---

## 6. Error Handling

- `ContextLengthExceededError`: retry with shrinking `keep_turns` (`6 -> 3 -> 1`).
- `RateLimitError` / `ProviderUnavailableError` / `FatalProviderError`: print a clear diagnostic and return to the REPL prompt without losing conversation history.
- Seatbelt failure: fail-closed error `ToolResult`; never fall back to unsandboxed `bash`.

---

## 7. Testing Strategy

- `swe_agent/tests/test_seatbelt.py` — profile generation, fail-closed missing binary check, real macOS `sandbox-exec` tests confirming writes inside `tmp_path` work, writes outside `tmp_path` fail, and network is blocked by default.
- `swe_agent/tests/test_local_tools.py` — path escape / symlink rejection, `read_file` pagination, `grep_search`, `find_files`, `edit_file` diff + `ast.parse` + undo, `write_file` overwrite + undo deletion, approval modes (`y`/`n`/`a` for edits; `bash` always prompts).
- `swe_agent/tests/test_chat.py` — multi-turn `ChatSession` with `FakeLLMClient`, plain-text reply return, tool loop + user denial recovery, context compaction retry, slash commands (`/status`, `/undo`, `/compact`, `/model`, `/clear`), and `swe-agent chat` CLI parsing.
