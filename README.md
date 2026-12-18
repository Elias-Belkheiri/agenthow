# AgentHoe / Agent Smith

A repository containing two macOS-focused AI coding agent systems:

1. **[`swe_agent/`](swe_agent/README.md)** — A standalone SWE-bench coding agent & fresh-container Docker evaluator, V.7 multi-model benchmark runner (`pass@k`, `pass^k`, `Avg@k`), interactive local macOS Seatbelt terminal coding agent (`swe-agent chat`), and 20-task deterministic local evaluation suite (`swe-agent eval-suite`).
2. **[`student/`](student/README.md)** — Agent Smith: a Python 3.10 terminal coding chat agent with native macOS Seatbelt-confined workspace tools, exact per-command shell approval, a read-only mode, and a standalone macOS Seatbelt Python sandbox (`sandbox.py`).

---

## Repository Layout

| Path | Purpose |
| :--- | :--- |
| [`swe_agent/`](swe_agent/) | Standalone SWE-bench agent, Docker evaluator, V.7 benchmark runner, interactive Seatbelt CLI (`chat`), and 20-task `eval-suite` |
| [`student/`](student/) | Agent Smith terminal chat (`agent_chat.py`), LiteLLM provider client, and standalone macOS Python sandbox (`sandbox.py`) |
| [`docs/specs/`](docs/specs/) | Architecture and security contracts ([0001](docs/specs/0001-stack-and-architecture.md)–[0004](docs/specs/0004-macos-python-sandbox.md)) |
| [`docs/plans/`](docs/plans/) | Design documents and implementation plans |
| [`docs/scope/scope.md`](docs/scope/scope.md) | Project scope and roadmap notes |
| [`AGENTS.md`](AGENTS.md) | Repository safety, verification, and git workflow rules |

---

## `swe_agent/` Quick Start & CLI

### Setup

Create `swe_agent/.env` (gitignored) with your provider API key(s):

```env
GEMINI_API_KEY=...
# Optional alternatives / rotation:
# GROQ_API_KEY=...
# OPENROUTER_API_KEY=...
# OPENAI_API_KEY=...
# SWE_AGENT_API_KEYS=key1,key2
```

All commands below run from `swe_agent/` using its virtualenv:

```bash
cd swe_agent
```

### Interactive Local Agent (`chat`)

Runs an interactive multi-turn terminal REPL against a local workspace with macOS Seatbelt confinement (no Docker required):

```bash
PYTHONPATH=src .venv/bin/python -m swe_agent.cli chat --workspace /path/to/project
```

Supports `/help`, `/status`, `/diff`, `/undo`, `/compact`, `/model [name]`, `/clear`, and `/exit` / `/quit`.

### SWE-bench Batch Runner, Evaluator & Cleanup (`run`, `eval`, `cleanup`)

Requires a running Docker daemon:

```bash
# Solve & evaluate specific SWE-bench Verified instances
PYTHONPATH=src .venv/bin/python -m swe_agent.cli run \
  --base-url https://generativelanguage.googleapis.com/v1beta/openai \
  --model gemini-3.5-flash \
  --max-context-tokens 32000 \
  --run-id my-run \
  --instances sympy__sympy-14711,sympy__sympy-13480 \
  --verbose

# Resume an interrupted run
PYTHONPATH=src .venv/bin/python -m swe_agent.cli run --resume my-run --instances sympy__sympy-14711,sympy__sympy-13480 --verbose

# Re-evaluate saved patches in fresh containers
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval --run-id my-run --verbose

# Remove orphaned swe-agent containers
PYTHONPATH=src .venv/bin/python -m swe_agent.cli cleanup
```

### V.7 Multi-Model Benchmark (`benchmark`)

Runs configured models from `benchmark_config.json` (skipping completed runs) and generates `BENCHMARK_REPORT.md` (with multi-trial `pass@1`, `pass@k`, `pass^k`, and `Avg@k` when `trials > 1` in config):

```bash
PYTHONPATH=src .venv/bin/python -m swe_agent.cli benchmark --config benchmark_config.json --output BENCHMARK_REPORT.md --verbose
PYTHONPATH=src .venv/bin/python -m swe_agent.cli benchmark --report-only --config benchmark_config.json --output BENCHMARK_REPORT.md
```

### Deterministic Local Eval Suite (`eval-suite`)

20 balanced tasks (12 regression + 8 capability) grading `ChatSession` + `LocalSeatbeltToolExecutor` + `SeatbeltRunner`:

```bash
# List all 20 eval tasks
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite --list

# Verify eval integrity (Dummy 0% + Oracle 100%, no API key required)
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite --mode verify

# Run live multi-trial evaluation in parallel
PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite \
  --mode live \
  --model gemini-3.5-flash \
  --trials 3 \
  --workers 4 \
  --suite all \
  --run-id gemini-3.5-flash-k3
```

See [`swe_agent/README.md`](swe_agent/README.md) and [`swe_agent/BENCHMARK_REPORT.md`](swe_agent/BENCHMARK_REPORT.md) for architecture details and benchmark results.

---

## `student/` Quick Start (Agent Smith)

From `student/` using the existing virtualenv (see [`student/README.md`](student/README.md) for full setup, LiteLLM provider config, and troubleshooting):

```bash
cd student

# Standalone macOS Seatbelt Python sandbox
mkdir -p /tmp/agenthoe-work
printf '%s\n' '{"allowed_directories":["/tmp/agenthoe-work"],"max_memory_mb":64}' > /tmp/agenthoe-sandbox.json
.venv/bin/python sandbox.py /tmp/agenthoe-sandbox.json --check
.venv/bin/python sandbox.py /tmp/agenthoe-sandbox.json

# Terminal coding chat with Seatbelt-sandboxed workspace tools (default)
.venv/bin/python agent_chat.py --provider groq --model qwen/qwen3.8-27b --workspace .
```

---

## Security Model & Limitations

- **Fail-closed macOS Seatbelt confinement:** Both `swe-agent chat` (`SeatbeltRunner`) and `student/` workspace tools execute shell/sandbox commands under `/usr/bin/sandbox-exec` and refuse to run if Seatbelt or workspace admission fails—never falling back to unsandboxed execution.
- **Path-confined file tools:** File reads, edits, writes, globs, and searches resolve symlinks and reject paths escaping the configured workspace. Sensitive credential locations (e.g., `.env*` excluding `.env.example`/`.env.sample`, `~/.ssh`, `~/.aws`) are denied.
- **Exact per-command shell approval:** Shell execution requires explicit per-command user approval and is never covered by session-wide edit auto-approval.
- **Network denied by default:** `swe-agent chat` blocks outbound network access in Seatbelt bash commands unless `--allow-network` is explicitly passed; `student/` sandboxed tools deny network access.
- **Best-effort native cleanup:** Native macOS process cleanup is **best-effort**, not full descendant containment—detached child processes can survive timeout or cancellation and continue accessing permitted files under their launched profile.

---

## Testing & Verification

| Suite | Command | Verified Result |
| :--- | :--- | :--- |
| `swe_agent` unit suite (non-Docker) | `cd swe_agent && PYTHONPATH=src .venv/bin/python -m pytest -m "not docker" -q` | `174 passed, 3 deselected` |
| `swe_agent` eval-suite integrity | `cd swe_agent && PYTHONPATH=src .venv/bin/python -m swe_agent.cli eval-suite --mode verify` | Dummy `0.0%` (20 tasks), Oracle `100.0%` (20 tasks) |
| `student` full test suite | `cd student && .venv/bin/python -m pytest -q` | `2549 passed, 1 skipped, 7 warnings` |

Note: Docker integration tests in `swe_agent` (`pytest -m docker`) require a running Docker daemon and were deselected in the non-Docker unit run above.

---

## Documentation Links

- [`swe_agent/README.md`](swe_agent/README.md) — Architecture, design rationale, CLI reference, and local evals
- [`swe_agent/BENCHMARK_REPORT.md`](swe_agent/BENCHMARK_REPORT.md) — V.7 model benchmark & 32k vs 16k compaction ablation report
- [`student/README.md`](student/README.md) — Agent Smith chat, LiteLLM integration, and Python sandbox guide
- [`docs/specs/0003-seatbelt-workspace-tools.md`](docs/specs/0003-seatbelt-workspace-tools.md) — Implemented Seatbelt workspace tools contract
- [`docs/specs/0004-macos-python-sandbox.md`](docs/specs/0004-macos-python-sandbox.md) — Standalone macOS Python sandbox contract
- [`docs/scope/scope.md`](docs/scope/scope.md) — Project scope
- [`AGENTS.md`](AGENTS.md) — Repository & contributor instructions
