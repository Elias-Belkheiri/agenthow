# Agent Smith: terminal chat and Python sandbox

Agent Smith chats about code with **sandboxed workspace tools by default** on
native macOS. Benchmark entry points remain separate and are not complete.

The separate **standalone Python sandbox** now has a native macOS REPL and explicit
persistent API. Startup strictly qualifies the configured memory budget before
executing code; unsupported/ambiguous setup refuses without fallback. It uses private/
deprecated macOS interfaces, tested on this host—not arbitrary-platform certification.
MCP, Linux, benchmark/provider integration remain deferred. See the
[contract and verification results](../docs/specs/0004-macos-python-sandbox.md).

A **private fixed-test native mode** now supplies an MBPP prerequisite: fresh
confined source/test execution with fail-fast progress and explicit lifecycle
ownership. A private fixed-test configuration and synchronous service adapter
now supply bounded, layered results without connecting to an MCP server.
It is not a public sandbox command or a working MBPP evaluator/MCP
integration. See the [private-mode contract](../docs/specs/0004-macos-python-sandbox.md#private-fixed-test-native-slice-task-3-b)
and [current execution evidence](../docs/plans/2026-11-27-mcp-client-server.md).

## Standalone Python sandbox quick start

From `student/`, with the existing virtualenv (no package installation needed):

```bash
mkdir -p /tmp/agenthoe-work
printf '%s\n' '{"allowed_directories":["/tmp/agenthoe-work"],"max_memory_mb":64}' > /tmp/agenthoe-sandbox.json
.venv/bin/python sandbox.py /tmp/agenthoe-sandbox.json --check
.venv/bin/python sandbox.py /tmp/agenthoe-sandbox.json
```

The package also declares `uv run sandbox /tmp/agenthoe-sandbox.json`. A first
`uv run` may sync/build the local project; the agent did not run dependency sync
or installation. The source-checkout command above is independently tested.

Try `x = 21`, then `x * 2`, or a multiline function/loop (finish it with a blank
line), and `final_answer("done")`. Use `exit`, EOF or Ctrl-C to close. Expressions
display values; assignments report no output. Ordinary exceptions retain variables
and prior file writes. Final answers accept one builtin string per submission,
up to 64 KiB UTF-8; repeated calls error, and uncaught later errors suppress the answer.

Configuration is optional JSON; defaults require existing `/testbed` and `/tmp/agent`.
Configured roots are **not auto-created**. Relative file paths use the first allowed
directory. Admission scans hidden entries too and refuses hardlinked files, unsafe
credential/runtime overlaps, missing roots and unsupported layouts. Prefer a dedicated
work directory over a repository containing virtualenv/cache hardlinks.

Native runtime memory support is **32..512 MiB physical footprint**, including the
interpreter/bootstrap and all worker threads; default 512. Other values refuse even
though the structural config schema allows larger future budgets. Each new worker
runs sequential same-budget fatal and budget+128 MiB control probes with touched,
retained threaded allocations and attempted limit removal/raising. Qualification
uses at most 640 MiB cap, may briefly consume hundreds of MiB, and counts against
the execution timeout (default 30s). Small budgets can refuse if startup overhead
does not fit. This is kernel kill-on-exceed, not RSS, virtual space, aggregate-tree
memory or zero overshoot.

Timeout, output/protocol failure, cancellation, crash or confirmed memory death
loses namespace and preserves bounded partial output. The next submission requires
fresh admission/qualification and reports reset. Failed input is never replayed;
filesystem mutations are not rolled back. Background task observations remain
untrusted, not permission or proof of quiescence. Cleanup is best-effort; pending
unconfirmed ownership blocks replacement startup. No full containment guarantee.

Import patterns control direct import requests, with restricted builtins/open as
interface defense in depth—not CPython escape-proof isolation. Seatbelt independently
denies outside/credential access, networking and fork/exec. Dependencies/provider
keys stay in the parent; child startup loads only fixed staged stdlib sources.
No shell approvals or chat defaults are changed by this separate entry point.

The authoritative [completion checklist](../docs/plans/2026-11-20-sandbox-completion.md)
records decisions, commits and verification. Final isolated sandbox/CLI matrix:
**920 passed**. Full suite: **1343 passed, 6 documented pre-existing failures,
1 skipped**—not a full-suite pass. Pre-existing listing-test changes were preserved.

> **Existing chat tools: BEST-EFFORT cleanup, not full isolation:** detached descendants may survive
> timeout, cancellation, or normal exit and keep modifying allowed workspace
> files under their old profile. Returning, closing, or `/reset` does not prove
> quiescence; later admission does not update old descendants. There is no hard
> aggregate memory limit, and synchronous filesystem/kernel stalls are not hard
> real-time bounded. The native Seatbelt choice explicitly accepts these limits.

## Start a chat session

From `student/` (examples only; model availability varies):

```bash
uv sync --locked
uv run python agent_chat.py --provider groq --model qwen/qwen3.8-27b --workspace .
```

`--tools sandboxed` is the default. Startup checks admission and actual enforcement
before loading keys or starting the model; unsupported platforms or setup failures
refuse startup, never silently fall back. Explicit legacy read-only selection:

```bash
uv run python agent_chat.py --provider groq --model qwen/qwen3.8-27b --workspace . --tools read-only
```

Read-only mode exposes only read/list/search, without Seatbelt credential filtering;
choose a trusted workspace without sensitive data. In either mode, files read by
tools can be sent to the provider.

Set `GROQ_API_KEY` in your environment or project-root `.env`. Gemini is also
supported with `--provider gemini`, an available Gemini model, and `GEMINI_API_KEY`.
Keys are never printed. `.env` is not shell-executed. Don't share or commit credentials.

The sandboxed tools are `read_file`, `list_files`, `search_code`, `write_file`,
`edit_file`, and `run_shell`. Nonrecursive listing does not descend into dependencies;
listing returns readable matches with `truncated=true` if protected or unreadable
entries were skipped. Read-only mode retains its separate, unfiltered listing.
Writes create/replace files; edits require exactly
one occurrence of nonempty `old_text` (overlapping matches count) or fail with
`edit_conflict`. Structured writes/edits need **no approval** and are direct,
potentially destructive changes: **no rollback, even when a conversation turn fails**.

Shell approval is per exact command, displayed with its canonical workspace.
Both input (stdin) and approval output (stderr) must be TTYs. Only literal `yes`
(case-insensitive, surrounding ASCII whitespace allowed) approves once; EOF,
interrupt, malformed input, or noninteractive use denies. There is no approve-all;
approval never expands sandbox permissions. Piped input cannot approve commands.

One-shot noninteractive task (structured edits work; **shell is always denied**):

```bash
uv run python agent_chat.py --provider groq --model qwen/qwen3.8-27b --workspace . --task "Write a short project summary to SUMMARY.md using write_file."
```

Logs go to stderr and answers to stdout. Without `--task`, the basic line-oriented
REPL accepts questions at `agent>`:

- `/help`: commands and capabilities.
- `/reset`: clear in-memory history and session usage, not files or descendants.
- `/exit`, Ctrl-D (EOF), or Ctrl-C: quit (cleanup remains best-effort).

History contains questions, answers, and tool observations, is bounded, and is not
saved to disk. Failed turns leave history unchanged but retain consumed usage and
filesystem effects. An empty or structurally malformed model response may yield
`invalid_action`; rephrase or reset. Tool argument errors are returned to the model
as linked tool results; tools are never executed from JSON printed in answer text.
There are no automatic provider retries. Reset keeps the same tool runtime snapshot;
restart the application to stage a fresh one.

## Startup troubleshooting

If startup appears stuck before `agent>`, macOS cloud storage may have evicted
files inside `student/.venv`. Importing OpenAI/LiteLLM then waits for file downloads,
not an API response. The CLI checks SDK file metadata before importing them and
refuses startup when it finds dataless cloud placeholders. In Finder, select
`student/.venv`, choose **Download Now** (or **Keep Downloaded**), and wait for the
download to finish before retrying. For a lasting fix, keep the checkout and its
virtualenv outside iCloud-synced Desktop/Documents, or recreate the virtualenv in
a non-cloud-synced location using the locked dependencies. No dependencies are
installed or hydrated automatically. This check targets SDK placeholders; it is
not a hard timeout for every possible filesystem/import stall. Ctrl-C during
startup exits cleanly with status 130 and still attempts tool-runtime cleanup.

## Chat security scope

The backend uses deprecated macOS `/usr/bin/sandbox-exec`, tested on the current
host only, not certified across macOS releases. Default-deny profiles confine all
six tools and descendants; network is denied. A fresh per-call metadata scan
rejects indeterminate admission and regular files with multiple hardlinks across
workspace and scratch, including hidden files. Credential catalogue paths (`.env`
variants, `.ssh`, `.aws`, `.azure`, `.kube`, `.netrc`, `.config/gcloud`) are denied
read/write; `.git` writes are denied. Only regular FILES named `.env.example` or
`.env.sample` are template exceptions, not directories or symlinks. Protected-directory
aliases outside scanned writable namespaces are refused, not recursively followed.

Workers use a private staged source snapshot outside write roots, isolated Python
imports, and a minimal environment without provider keys. PATH is fixed to
`/usr/bin:/bin`; interpreter/runtime support is narrow. Dependency downloads are
unavailable; some build/native tools may need future explicit policy support,
not wider read grants.

This is a **trusted-local, cooperating-host** contract, not adversarial host/kernel
resistance. Host processes must preserve admitted aliases, protected ancestry, and
runtime authority throughout surviving descendants' lifetimes. Unknown/copied
secrets are not discovered. Editing the application's own source can affect future
unsandboxed launches. See [the implemented contract](../docs/specs/0003-seatbelt-workspace-tools.md).

## Model interface

Model requests use **LiteLLM 1.106.6**, pinned in `pyproject.toml` and `uv.lock`.
Python 3.10 is required. The direct SDK connects to your selected provider with
your existing API key; no gateway server or LiteLLM account is needed.

`src/agent_smith/providers/litellm_client.py` implements the existing
`ModelClient.generate()` interface. LiteLLM handles provider request/response
translation. Agent Smith owns the agent loops, history, tool execution, budgets,
and concise error codes. Groq uses LiteLLM's OpenAI-compatible route; Gemini uses
its native Google AI Studio route. This avoids an optional `service_tier` field
assumption in the pinned SDK's Groq-specific parser. CLI model names remain the
provider's literal names, including namespaces such as `openai/gpt-oss-120b`.

- Both SDK retry settings are zero. An HTTP request hook enforces one attempt,
  including SDK message-repair paths; redirects are rejected. There is no key
  rotation or provider fallback in this milestone.
- Raw usage fields are validated before SDK coercion. Completion totals are
  normalized so reasoning tokens count exactly once. Missing or invalid usage
  returns `invalid_usage`; malformed responses return `invalid_response`.
- Chat uses native function calling for both providers: explicit tool schemas,
  assistant `tool_calls`, and linked `tool` results. Ordinary text is a final
  answer, not executable JSON. Choose a model that supports function calling;
  unsupported requests fail without a legacy-protocol fallback. Chat does not
  force JSON output; the benchmark text-generation interface is unchanged.
- Read-only mode advertises only read/list/search; sandboxed mode advertises all
  six tools. Calls are validated and executed sequentially, at most 16 per model
  turn, sharing the remaining deadline. Invalid/duplicate call IDs reject the
  batch before execution. Unknown tools and invalid arguments produce error
  results. Native calls do not bypass sandbox admission or shell approval.
- Native history preserves tool IDs (including Gemini SDK thought signatures).
  Failed turns discard history but keep consumed usage and filesystem effects;
  they do not automatically replay mutations. The existing session-wide 6,000
  input / 1,500 output-token limits and 120-second per-prompt deadline remain.
  Conservative input preflight includes tool schemas and full serialized history,
  so a session can reach `input_token_limit` before the next request. Use `/reset`
  to clear history/usage, not filesystem changes.
- The pinned SDK's optional MCP gateway is explicitly skipped for these local
  function tools. The application, not an SDK agent or gateway, executes tools.
  No new dependency is required.
- SDK development-mode `.env` loading and verbose prompt/error logging are
  disabled. The CLI retains its own environment/`.env` key-loading behavior.
  Bundled model metadata avoids a separate pricing-metadata download.

`--provider-url` accepts a Groq API base such as
`https://api.groq.com/openai/v1` or the legacy full `/chat/completions` endpoint.
For Gemini, use `https://generativelanguage.googleapis.com/v1beta`; the legacy
base ending in `/v1beta/models` is also accepted.

## Tests

Standard full suite, from `student/`:

```bash
python -m pytest
```

The legacy MBPP sandbox's double-escaped regex test fixture has been corrected.
Dataless `.venv` dependency imports can still block full runs; do not confuse
focused passes with full-suite validation. The latest full suite completed with
**2547 passed, 1 skipped, 7 warnings** on this host.

Isolated focused sandbox/tool/CLI/mock-model integration checks (not a full suite):

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_workspace_policy.py tests/sandbox/test_seatbelt_integration.py \
  tests/sandbox/test_process.py tests/tools/test_workspace.py tests/tools/test_approval.py \
  tests/test_chat_cli.py tests/test_chat_repl.py tests/loop/test_chat.py \
  tests/loop/test_session.py tests/integration/test_sandbox_chat.py
```

This disables plugin autoload and omits unrelated root provider fixtures. The
parent independently ran this exact 10-file isolated suite: **504 passed in 12.67s,
no skips**. This is not full-suite or live provider validation. Earlier component
runs (300 filesystem, 35 backend, 136 approval+tools, 33 CLI/loop/integration)
overlap and must not be added to that count. Independent final source/security review
completed with no issues found under the documented trusted-local, best-effort contract;
that review did not independently execute tests or certify production safety.
Provider tests use mocked HTTP; no live provider verification is claimed here.
