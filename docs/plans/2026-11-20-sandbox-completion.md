# Standalone sandbox completion — authoritative checklist

> Execute the approved macOS sandbox design to a testable CLI. Use test-first
> implementation, independent review, explicit-path commits and no push/install.
> Preserve the user's `tests/tools/test_files.py` and `test_workspace.py` edits.

**Goal:** Finish strict-qualified native persistent Python execution and REPL.
**Architecture:** Fixed staged source, direct fatal-limit spawn, self-Seatbelt,
parent-confirmed per-budget kill/control qualification, then nonce-bound activation.
Parent owns admission, bounded transport, deadlines, cancellation and death reasons.
**Tech:** Python3.10 stdlib/ctypes/Seatbelt, existing Pydantic config, pytest.

This checklist supersedes historical bottom checkpoints in older plans. Implemented
contracts/evidence remain in `docs/specs/0004-macos-python-sandbox.md`.

## Current checklist

- [x] Strict config, bounded data protocol, injected session lifecycle.
- [x] Final-answer semantics/helper and parent validation.
- [x] Multi-root policy and identity-aware fresh admission.
- [x] Fatal memory spawn attributes, exclusive child ownership/kernel exit reasons.
- [x] Fixed source staging and actual self-confinement barrier (72c5b0b).
- [x] A. Per-requested-budget memory qualification and bounded native transport.
- [x] B. Confined persistent worker, activation/READY and native backend port.
- [x] C. Multiline CLI/package entry point, usage and failure/reset feedback.
- [x] D. Independent final review, consolidated/native/full regression matrix (known unrelated failures recorded).

## A — qualify actual configured budget, not a claimed capability

New modules `sandbox/native_transport.py`, `sandbox/memory_probe.py`; extend staged
protocol/bootstrap with a bounded fixed `qualify_memory` command (not arbitrary code).
Parent executes two disposable children using the SAME frozen runtime/profile and
spawn path. Generously capped control = configured MiB +128; actual capped probe =
configured MiB. Both touch/retain configured MiB +32 in two threads. Require real
confinement evidence and matching nonce; task_set_phys_footprint_limit attempts to
remove (-1) or raise (1024 MiB) must both return KERN_NO_ACCESS(8). Control must retain
allocations for a bounded interval and complete; actual cap must die with kernel
SIGKILL/namespace1/code7 before completion, never a parent kill/timeout/worker assertion.
No caching across worker generations or environment changes.

Initial **runtime-supported configured range is32..512 physical-footprint MiB**.
Other structurally valid config values refuse startup, never clamp/raise/disable a
limit. This keeps qualification bounded: at most640 MiB cap, sequential children,
no huge allocations for the config schema's1TiB ceiling. Small supported limits may
still refuse if bootstrap cannot start. Includes interpreter/bootstrap/threads,
not RSS/virtual space, aggregate descendants or zero-overshoot allocation limits.

An ordinary-user kernel memlimit getter is privileged on the researched XNU; do not
install a helper or substitute polling. Evidence is an actual *same-budget* fatal
probe plus its control through the identical frozen trusted launch chain, then the
live child's same positive fatal attributes/no exec. Do not claim a privileged
parent readback of the live ledger or certification on arbitrary macOS releases.
Unsuccessful/ambiguous qualification refuses execution before READY.

Bounded selectors transport must handle partial writes, simultaneous stdout/stderr,
byte/event/frame caps, cancellation and deadlines including setup; preserve partial
output; diagnose before reap. No executable commands/permissions from child output.

Tests first: new unit/native qualification, thread retention, removal failure,
ineffective/unknown kill, partial I/O, floods and cancellation. Update parent-only
memory_limit statuses with red regressions; worker cannot assert that status.
Commit A with tests/docs after review; retain public execution barrier until B.

A verification: 186 focused tests passed, including actual 32/64/512 MiB threaded
fatal/control probes and mutation refusal; independent read-only review found no
issues (reviewer ran no tests). Public execution remains gated until B.

## B — activate only after qualification, then execute inside confinement

New `sandbox/python_worker.py`, `sandbox/native_session.py`. Extend startup protocol
with nonce-bound `activate` containing validated bounded import/directory/code/output
settings, then exact `ready` response. Qualified parent alone sends activation after
both probes; child processes no generated code until self-confinement and activation.
Stage only fixed worker/final-answer/probe sources with empty initializers.

Worker: one persistent namespace; guarded builtins/open/import patterns; trusted
stdlib dependencies preload after confinement; no workspace startup hooks. Python
interface guards are defense in depth, not CPython escape proof; kernel policy
independently confines arbitrary OS access. Compile/completeness only in worker,
never parent. Capture bounded streaming output, syntax/runtime feedback, final-answer
single-call/no coercion, tagged SystemExit and KeyboardInterrupt. Ordinary errors
retain mutations; destructive failures invalidate namespace; no replay.

NativeBackend implements start/admit/exchange/close over existing session. Evolve
start port to accept remaining timeout_seconds explicitly (update fakes/docs), so
setup I/O/probes share the submitted deadline; synchronous metadata/kernel stalls
remain documented non-hard-real-time limitations. Check idle output/exit before each
request, revalidate immutable authority, drain/account incremental bytes, classify
memory only from parent NativeExit. Failed cleanup retains ownership/staging and
blocks new native startup until retried; never drop unconfirmed live-child handles.

Tests first: actual persistence/ordinary errors/import/file denials/completeness,
output flood/raw corruption, timeout/cancel/memory partial output and reset, control
flow, admission drift, setup refusal/forged markers, no pre-activation execution,
small budgets never silently increased. Commit reviewed verified B.

B review reproduced and fixed four framing/ownership/deadline defects and a further
pre-callback cleanup-ownership variant with red native regressions. Follow-up
read-only reviews found these resolved. Worker/session/spawn/activation focused
run:87 passed. Actual kernel memory death/reset, timeout/cancel, OS denials, fresh
admission, final answers and control-flow cleanup are covered. No reviewer ran tests.

## C — expose testable CLI

New `sandbox/cli.py` and `student/sandbox.py`; declare `[project.scripts] sandbox` in
pyproject.toml, no dependency change. CLI optional JSON config; missing configured
roots refuse (no auto-creation). Parent-owned private scratch, qualified startup,
byte-bounded multiline input with worker completeness, stdout/stderr/final-answer/
state-loss feedback. EOF/exit/Ctrl-C clean close; remote SystemExit propagates exit
conventions. No source parsing in parent, shell approval change, MCP or Linux.
Provide `--check` for qualification/readiness without task execution. Recovery
requires fresh backend/probes, clears failed input, reports reset, never replays.

Document usage/config/runtime-supported memory range/private API limits. Verify via
`.venv/bin/python sandbox.py config.json` and module/CLI tests. Declare uv entrypoint
without running an unauthorized dependency sync/install; explain first uv run may
sync the local project. Add no virtualenv artifacts to git.

C verification: eleven CLI tests pass, including actual qualification/readiness,
persistence/multiline/final answers, exit/interrupt statuses, reset without replay,
missing-root refusal and bounded invalid-config diagnostics. A cleanup-interrupt
regression was observed red, then corrected to preserve the primary exit status.
Final review additionally reproduced dropped remote-exit output, now displayed only
for the current operation (never stale input-time results); explicit None/zero exit
codes also survive cleanup errors. Follow-up read-only reviews found no issues.
The uv entrypoint is declared; no uv sync/install was run.

## D — completion acceptance (completed for operator testing)

- Final isolated matrix: **920 passed in 21.81s**; CLI alone: 11 passed.
- Final standard `.venv/bin/python -m pytest -q`: **1343 passed, 6 failed, 1 skipped,
  1 warning in 40.62s**. Same documented regex fixture, subprocess package-import
  issue and four cases in untouched user listing tests; not a full-suite pass.
- An earlier full attempt hit a 120s timeout near listing tests; no remaining test/
  sandbox processes were found. Diagnostic retry and final standard run completed.
- Default 512 MiB source CLI --check, multiline function, persisted expression 42,
  final_answer and exit were manually verified using disposable roots/config.
- Final independent source/CLI/security integration reviews and focused follow-ups
  are clear; reviewers inspected source/tests but did not run verification commands.
- Changes remain on feat/agentsmith-sandbox for user testing, with no merge/push,
  dependency sync/install, privileged helper or global settings/service changes.
- Memory range 32..512 MiB/native private-API/cooperating-host/best-effort cleanup
  limitations remain explicit. MCP/Linux/benchmark/provider wiring stays deferred.

Acceptance procedure used:

- Run all affected tests, native denial/memory matrix and standard full suite.
- Keep known regex/readiness-import/four user listing failures separate; no silent
  unrelated fixes or full-suite claim. Read-only independent security/code review;
  red/green accepted corrections and re-review changed blast radius.
- Update this checklist and spec/README after each coherent verified commit.
- Final report includes commit IDs, actual evidence, residual limitations and exact
  user test commands. No claims of full descendant containment or arbitrary-host
  resistance. No push unless publication is requested.
