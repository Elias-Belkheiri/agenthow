# Native macOS persistent Python sandbox design

## Status and scope

Design sections approved conversationally on branch `feat/agentsmith-sandbox`.
Implementation is proceeding in foundational slices only. Native worker startup
is not enabled. This is not a claim of full `agentsmith.pdf` compliance.

Build native macOS execution first; Linux is deferred. MCP is explicitly out of
scope: no clients, transports, discovery, wrappers, tools, resources, prompts, or
MCP-derived manual. Existing terminal chat and its approval contract stay intact.

The PDF source is `agentsmith.pdf`, V.2 (printed pages 13–18), with execution
feedback requirements on printed page 11 and security evaluation on pages 33–35.

## Existing implementation

- `sandbox/executor.py`, `worker.py`, and `policy.py`: legacy one-shot restricted
  Python execution, separate from Seatbelt. Not a hostile-code isolation boundary.
- `sandbox/backend.py`, `process.py`, `seatbelt.py`, and `workspace_policy.py`:
  bounded native chat execution, default-deny confinement, fresh admission and
  actual-enforcement probes. See `docs/specs/0003-seatbelt-workspace-tools.md`.
- `loop/runner.py`: Python-action executor port, observations, final answers and
  MBPP budgets. `agent_mbpp.py` remains a scaffold.
- Chat uses native function calling, not generated-Python execution.

Do not silently route the new feature through the unconfined legacy executor.

## Architecture

### Trusted controller

A parent-side session controller validates configuration, admits directories,
stages a stdlib-only worker outside writable roots, launches it under Seatbelt,
and supervises bounded execution requests and responses. It owns deadlines,
shutdown, and immutable execution authority. It never executes generated Python.
Provider calls and credentials remain in trusted application code; the worker
inherits neither provider keys nor arbitrary environment variables/descriptors.

A controller is not an agent loop: it executes submitted code and returns an
observation; the agent loop decides which code to submit next. This milestone
exposes a standalone REPL, without wiring benchmark or chat entry points.

### Persistent worker and namespace

One confined Python worker per session owns one globals dictionary. Generated
code executes with that same dictionary for globals and locals. The dictionary
contains restricted builtins, `__name__`, and sandbox-provided `final_answer`.
Variables, functions, classes, and imports persist while that worker lives.
This Python namespace is not Linux kernel namespace isolation.

Import hooks, a restricted builtin dictionary, and guarded file access define
the intended Python interface. They are defense in depth, not proof against
CPython introspection escapes. Seatbelt must independently deny prohibited OS
access. Worker-reported observations/final answers are untrusted task data, not
permission to perform privileged parent operations.

### Execution backend

Add persistent-session supervision rather than stretching the existing one-shot
`ProcessBackend.execute()` into undocumented lifetime semantics. Reuse admission,
profile compilation, environment hardening, staged source isolation, enforcement
probes, and bounded nonblocking I/O concepts where compatible. Do not widen the
existing chat profile or change shell approvals to accommodate this feature.

The new profile must explicitly support multiple configured allowed directories,
with separately admitted read-only interpreter/staged runtime support. Runtime
support is not an additional writable workspace. Keep existing credential and
hardlink protections; unsupported directory layouts fail closed.

Seatbelt authority is fixed at process launch. Configuration changes require a
new session. Preserve per-submission admission: recheck writable roots before
sending another execution request. If changed filesystem identities/protected
aliases require different compiled authority, do not keep using the old worker;
fail closed and require restart, without replay. The user approved this policy;
see the [persistent admission plan](2026-11-18-persistent-admission.md) for canonical
role/target sets plus critical path/ancestor device/inode/type and permission/link
metadata. Ordinary file edits do not themselves invalidate authority, but every
submission must rescan for hardlinks/protected aliases. This is admission filtering
under a cooperating-host contract, not race-proof isolation. Native execution
remains disabled until the policy is implemented, reviewed and integrated.

## Lifecycle

- Ordinary exceptions return an error and retain existing namespace state.
  Earlier assignments and filesystem effects are not rolled back.
- Timeout, output-limit termination, and worker crash destroy worker state. Return
  explicit partial-output/state-loss feedback. Never replay submitted code.
- The REPL creates a fresh admitted/probed worker before its next execution after
  such a failure. Report the reset; recovery never authorizes unconfined execution.
- `final_answer` accepts one exact builtin string per submission, up to 65536
  UTF-8 bytes, without coercion. Empty strings are valid. A second call raises an
  ordinary error without overwriting the first; caught errors do not end execution.
  Invalid calls capture nothing. Publish the captured answer only if the submission
  completes successfully; any uncaught later error suppresses it, without rollback.
  Capture does not stop execution. In this milestone's REPL, display the answer
  without exiting. Each submission gets a fresh capture; finalized callbacks cannot
  affect later requests. See the [approved final-answer plan](2026-11-18-final-answer-contract.md).
  Do not expose it through MCP. Final answers are not trusted correctness proofs.
- Treat `KeyboardInterrupt` and `SystemExit` as explicit control-flow events, not
  ordinary swallowed execution errors. The controller/API must propagate them to
  the caller, only after invalidating the session and attempting cleanup. The CLI
  maps them to shutdown behavior. Preserve supported `SystemExit.code` types via
  the tagged representation below; never call arbitrary user representations.
- `exit`, EOF, and terminal Ctrl-C shut down the REPL cleanly.
- Worker/group termination and cleanup remain best-effort. Detached descendants
  may survive with old permissions. Session close, reset, scratch removal, and
  subsequent admission do not prove quiescence. Host cooperation must last through
  surviving descendants' lifetimes; do not advertise full descendant containment.

## Configuration and CLI

Provide `uv run sandbox [config.json]` from `student/` through a package script.
No MCP flags in this milestone. No changes to `agent_chat.py` defaults.

A Pydantic `SandboxConfig`, loaded from JSON, contains the PDF's field names:

- `authorized_imports`: explicit names and subtree patterns such as `collections.*`.
- `allowed_directories`: sandbox-visible admitted directories; PDF example
  defaults `/testbed` and `/tmp/agent` do not grant access to host paths elsewhere.
- `max_execution_time_seconds`: default 30, positive and finite within supported bounds.
- `max_memory_mb`: default 512; no enforcement claim while the blocker below remains.
- Explicit bounded stdout/stderr output settings.

Validate configuration before launch, reject unknown fields, unsafe roots, invalid
patterns/types and ambiguous layouts. Never silently broaden permissions or turn
zero/invalid limits into disabled limits. Do not auto-create arbitrary configured
workspaces; report missing roots. A separately owned private scratch directory
may be managed by the controller.

The parent accumulates byte-bounded multiline input but never parses/compiles
submitted Python. A supervised `check_complete` request runs stdlib `codeop` inside
the confined worker under the execution deadline and approved resource policy.
Completeness compilation does not execute statements, but can consume resources;
it must not escape worker supervision. Responses distinguish complete, incomplete,
and syntax error. Compilation timeout/crash destroys state just like execution;
never replay buffered input automatically. Display stdout, stderr, errors, final
answers, truncation and namespace resets. MCP documentation is deferred.

## Results and transport

Use bounded, explicitly framed data messages with request IDs and protocol
version. Limit request bytes, frame bytes, total output bytes and response field
sizes. Validate types, duplicate keys, ordering, IDs, terminal events and framing;
malformed transport terminates the worker and reports state loss. Never deserialize
pickle or executable objects. Do not confuse user stdout with controller commands.
No controller-side tool dispatch is present in this milestone.

Transport layout: stdin carries framed parent requests (`check_complete` or
`execute`); stdout carries framed worker events, including output chunks produced
by worker-installed Python stream writers; stderr is a separately drained raw
byte channel. Parent accounting bounds both decoded output totals and actual
transport bytes/event counts, not just individual frames. Count raw stderr against
stderr's output cap as well as transport accounting. A direct fd-1 write bypassing
Python writers is untrusted protocol input: malformed bytes terminate the worker
with explicit protocol/state-loss feedback, preserving previously valid output.
Never parse raw stderr as control data or fall back to treating malformed stdout
as trusted messages. Framing cannot make child reports authentic; no response may
grant authority. Unexpected idle output fails the session rather than accumulate
without a request budget. Define finite frame/event/transport ceilings together
with config/protocol tests before native supervision is enabled.

`SystemExit.code` uses tags for exact builtin None, signed 64-bit int (excluding
bool), or UTF-8 string up to 4096 bytes. Unsupported/oversized values produce an
explicit `unsupported` tag, not implicit coercion or repr. For supported values,
the controller raises `SystemExit` with the decoded value after cleanup. For an
unsupported value, it raises `SystemExit` with a fixed bounded diagnostic and
marks the event as lossy; no claim of exact object preservation. CLI behavior is
standard: None maps to zero, integers follow process exit conventions, strings
and unsupported-value diagnostics print safely and map to status one. No arbitrary
class reconstruction or user-defined `__str__`/`__repr__` in serialization.

Outcome-to-state contract: successful completeness checks/execution and ordinary
syntax/runtime errors return READY with state retained. Timeout, output limit,
worker exit/crash, malformed protocol, explicit cancellation, and local or remote
KeyboardInterrupt/SystemExit transition to DEAD with state lost. Invalidate state
before attempting bounded best-effort cleanup, then propagate control flow; cleanup
errors must not replace the original interrupt/exit. Explicit close ends CLOSED.
A later API request from DEAD requires fresh admission/setup and explicit reset
feedback; CLOSED never restarts.

Execution results distinguish completion, ordinary error, timeout, output limit,
worker crash, and control-flow events. Include captured stdout/stderr, explicit
truncation/partial-output flags, state-loss information, and captured final answer.
Bound final-answer/error payloads as well as printed output. Do not buffer arbitrary
output in `StringIO` and truncate only after execution.

The controller is authoritative for deadlines, output caps and process exit;
worker protocol fields cannot establish stronger security guarantees. A future
adapter may map results to the existing `ExecutionResult` without discarding
important feedback; benchmark wiring is deferred.

## Strict memory enforcement: architecture approved, integration still gated

**2026-11-18 approval:** The user approved the architecture described in the
[native memory adapter plan](2026-11-18-native-memory-adapter.md): worker-and-threads
physical-footprint MiB including interpreter overhead; direct spawn with both
fatal limits followed by in-process self-applied Seatbelt, with no later exec/fork.
Unsupported or unverified enforcement refuses startup; no monitoring-only fallback.
Only a confirmed kernel reason may produce `memory_limit`. This is kill-on-exceed,
not RSS or zero overshoot. No privileged helper is authorized. Trusted bootstrap
staging, minimal environment/descriptors, and actual enforcement/confinement
qualification must precede generated-code compilation/execution and READY.

This approval supersedes the deferred RAM/startup decision below, not its historical
observations. Native startup remains disabled; persistent admission comparison
and final-answer semantics have separate approved implementation plans.
The adapter slice alone proves no limit.

**Research update:** See the [2026-11-17 continuation handoff](2026-11-17-sandbox-session-handoff.md).
Direct-spawn fatal footprint attributes plus self-applied Seatbelt worked in
bounded same-user probes; an exec transition lost the limit. That architecture
was approved on 2026-11-18 but is not integrated. The observations below are
historical context, not a conclusion that privileged helpers are required.

The user chose strict enforcement and subsequently deferred the decision about
how to achieve it. Do not replace it with monitoring, silently disable it, or claim
this milestone passes the PDF memory tests.

Local disposable subprocess observations (macOS 26.6.2, ARM64, Python 3.10.19):

- `RLIMIT_AS` limits of 64 MiB, 512 MiB, and 2 GiB were rejected. Soft-only 512 MiB
  was also rejected. The starting virtual address space was approximately 415 GiB,
  while reported peak resident memory was approximately 16 MiB.
- Existing virtual size plus 32 MiB was accepted. A 32 MiB touched allocation failed
  with `MemoryError`; a 64 MiB anonymous mapping failed with ENOMEM. This establishes
  observed address-space enforcement, not a RAM budget.
- Existing virtual size plus 512 MiB was accepted as a soft address-space limit;
  physical-memory enforcement was not established by that probe.
- A self-targeted 512 MB `task_set_phys_footprint_limit` call from an ordinary child
  returned `KERN_NO_ACCESS` (8). No privileged helper was installed or tested.
- Seatbelt has no RAM-budget setting. Linux cgroups are unavailable natively.

The existing legacy worker ignores resource-limit setting errors; do not copy that
behavior. Startup behavior for the unresolved RAM limit (strict refusal versus an
explicitly approved limited mode) is NOT decided. Production/public worker startup
and any compliance declaration remain gated until that policy is approved. Pure
configuration/protocol components and explicitly labelled isolated investigation
fixtures can be developed without deciding this policy.

Sources: Apple's XNU `osfmk/kern/task.c`, `osfmk/mach/task.defs`, and
`bsd/kern/kern_memorystatus.c`; Chromium's macOS sandbox design documentation.
Current upstream source is supporting context, not proof about all macOS versions.

## Verification and acceptance

Regression tests precede implementation. Cover namespace persistence; ordinary
errors without rollback; final answers; control-flow propagation; multiline REPL;
configuration validation; real allowed/denied file operations; protected paths,
symlink/hardlink cases; actual network attempts; incremental bounded output;
partial timeout output; state-loss/restart behavior; malformed protocol; sanitized
environment; fresh admission; and setup failures without fallback.

Run existing chat security/approval regressions unchanged. Do not alter the user's
uncommitted listing tests. Full suite: `cd student && .venv/bin/python -m pytest -q`.
Use the README's explicitly isolated command when dependency imports are blocked,
and label results as isolated, not a full-suite pass.

During reconnaissance both attempted isolated baseline commands exceeded 90s
without results. Metadata confirmed cloud-evicted files in pytest, Pydantic, HTTPX,
OpenAI and LiteLLM. No dependency installation/hydration was authorized. Legacy
`test_re_module` has a documented pre-existing regex-fixture failure. Neither is
permission to fix unrelated files or claim an unrun test passed.

## Independent review disposition

An independent read-only review identified four contract gaps, verified against
the plan, local Python 3.10 `codeop.py`, and existing pipe-byte supervision:

- Move completeness compilation into supervised confinement (accepted).
- Specify destructive output-limit/control-flow lifecycle transitions (accepted).
- Specify cumulative byte/event bounds and raw-output bypass behavior (accepted).
- Define tagged supported SystemExit codes and explicit lossy handling (accepted).

These are planning corrections, not proof of native execution behavior. The user
subsequently approved continuing after the dependency-download approval request.
Existing pytest/Pydantic dependency files were requested through macOS Foundation,
without installation/upgrades. The configuration slice reached an expected
missing-module red test, then 139 isolated config/contracts tests passed. This is
not a full-suite or native-isolation pass. Strict memory policy and persistent
authority comparison remain execution gates.

Strict memory compliance remains blocked, MCP remains deferred, and native cleanup
remains best-effort even when the other tests pass.
