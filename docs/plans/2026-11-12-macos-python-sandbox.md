# Native macOS Python Sandbox Implementation Plan

> **Continuation:** Read the [2026-11-17 session handoff](2026-11-17-sandbox-session-handoff.md)
> before resuming. New RAM probes demonstrated a candidate direct-spawn/self-Seatbelt
> sequence and exposed limit loss across exec; the remaining execution tasks below
> need design revision before implementation. No native RAM feature is integrated.

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a standalone persistent Python sandbox REPL for macOS, without MCP or changes to the existing chat execution path.

**Architecture:** A trusted session controller supervises a persistent, stdlib-only Python worker launched under default-deny Seatbelt. The worker owns execution state; parent-side framing, admission, deadlines and output accounting never accept model-controlled authority. Strict RAM enforcement is an unresolved gate, not an implicit best-effort fallback.

**Tech Stack:** Python 3.10, uv, Pydantic v2 configuration, stdlib subprocess/selectors/JSON/codeop, macOS sandbox-exec, pytest.

---

## Read first and preserve

- Approved design: `docs/plans/2026-11-12-macos-python-sandbox-design.md`.
- Repository rules: `AGENTS.md`.
- Existing contract: `docs/specs/0003-seatbelt-workspace-tools.md`.
- Baseline/isolated testing guidance: `student/README.md`.
- Relevant skills: @test-driven-development, @systematic-debugging,
  @verification-before-completion; read the repository Pydantic skill before
  implementing configuration models.

Work on `feat/agentsmith-sandbox`; no additional worktree is authorized or needed.
Do not modify/stage the pre-existing changes in
`student/tests/tools/test_files.py` or `student/tests/tools/test_workspace.py`.
No dependency installation/upgrades, sudo, privileged helper, new service, Linux
backend, MCP feature, benchmark wiring, or chat protocol change is authorized.
The user subsequently approved downloading existing dependency files; this is not
permission to install or change global settings.

This is a staged plan. Tasks 1–3 define foundational contracts. Task 4 is an explicit
approval checkpoint: do not claim that executable/public startup is fully planned
until memory policy and persistent-admission mechanics are settled. Subsequent
tasks describe the agreed implementation direction and acceptance cases; revise
the relevant details after that checkpoint, not by silently choosing a fallback.

## Verification and commit procedure (every task)

1. Write the listed regression cases before implementation.
2. Run the focused tests and confirm failure for the intended missing behavior.
   An import/cloud stall is a blocker, not a successful red test.
3. Implement only that task, run its tests and the specified related regressions.
4. Inspect `git diff -- <explicit task paths>` and whitespace checks. Stage only
   those paths, inspect `git diff --cached`, run `git diff --cached --check`, then
   make the named coherent commit. Never stage unrelated user files.
5. Record exact commands/results; do not claim the full suite passed from isolated
   results. If verification is blocked, stop before committing implementation.

Use `.venv/bin/python -m pytest -q <paths>` from `student/`. For stdlib-only new
components, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ... --noconftest` may avoid unrelated
fixtures, but does not repair unavailable pytest itself. The initial reconnaissance
could not run even isolated tests because of evicted dependencies. Obtain user
approval for any environment remediation; do not trigger mass hydration silently.

### Task 1: Lock configuration semantics

**Files**
- Create `student/src/agent_smith/sandbox/config.py`.
- Create `student/tests/sandbox/test_config.py`.

**Step 1 — failing tests:** cover PDF field defaults, JSON loading, explicit import
names and subtree patterns, rejection of unknown keys, booleans/strings as integer
limits, nonpositive/oversized limits, invalid JSON, malformed module patterns,
relative/empty directory entries and unsupported root layouts. Keep structural
config validation separate from filesystem admission so the default `/testbed`
need not exist merely to construct a model.

Example intended model behavior:

```python
import pytest
from pydantic import ValidationError
from agent_smith.sandbox.config import SandboxConfig


def test_pdf_limits():
    config = SandboxConfig()
    assert config.max_execution_time_seconds == 30
    assert config.max_memory_mb == 512


@pytest.mark.parametrize('value', [0, -1, True, '30'])
def test_timeout_requires_positive_integer(value):
    with pytest.raises(ValidationError):
        SandboxConfig(max_execution_time_seconds=value)
```

**Step 2 — red:** run `tests/sandbox/test_config.py`; expect missing implementation,
not a dependency-import stall.

**Step 3 — implementation:** use Pydantic strict validation and `extra='forbid'`;
PDF defaults for authorized imports and directories; positive timeout/memory;
explicit finite output/request bounds. Document chosen supported ceilings in the
same task. A successful model parse does not establish RAM enforcement or admit
any filesystem directory. Load JSON as data, never executable configuration.

**Step 4 — green:** run new config tests and `tests/test_contracts.py`.

**Step 5 — commit:** `feat: define standalone sandbox configuration`.

### Task 2: Define bounded execution messages and results

**Files**
- Create `student/src/agent_smith/sandbox/protocol.py`.
- Create `student/tests/sandbox/test_protocol.py`.

**Step 1 — failing tests:** split/coalesced frames, explicit version and request ID,
strict schemas, duplicate JSON keys, invalid UTF-8, oversized length headers,
oversized code/error/final-answer fields, unsolicited/duplicate terminal events,
stdout/stderr chunks, explicit truncation/state loss, `check_complete` versus
`execute` requests, complete/incomplete/syntax-error responses, and control-flow
event data. Test many valid chunks exceeding cumulative output bytes, UTF-8
crossing byte caps, empty-event floods, raw fd-1 framing corruption, raw stderr,
malformed framing after valid partial output and unexpected idle output. Assert
bounded retained buffers and explicit state loss, not merely an error label.

**Step 2 — red:** run `tests/sandbox/test_protocol.py`.

**Step 3 — implementation:** stdlib-only length-prefixed JSON transport and typed
internal results, without pickle or dynamic class/function deserialization. Bound
bytes before buffering; track per-request ordering. Stdin carries parent request
frames; stdout carries worker event frames (including output from Python stream
writers); stderr is separately drained raw output. Parent-owned cumulative decoded
output, actual transport bytes and event-count ceilings apply independently of
frame/field bounds. Raw stdout bypass is treated as protocol input and malformed
bytes kill the session, retaining already validated output; no raw-output fallback.
Count raw stderr against both stderr and transport ceilings. Unexpected idle output
fails the session. Parent observations own timeout/exit/output-limit status. Worker
events cannot change policy, select argv, launch a parent command or dispatch a
tool. A forged well-formed event is still untrusted data, not proof of security.

Suggested result shape (internal names may change together with tests):

```python
@dataclass(frozen=True)
class SandboxExecution:
    status: str
    stdout: str
    stderr: str
    error: str | None
    final_answer: str | None
    truncated: bool
    state_lost: bool
```

Control-flow payloads are separate typed events. `SystemExit.code` supports tags
for exact builtin None, signed 64-bit int (not bool), and UTF-8 strings at most
4096 bytes. Unsupported/oversized values use an explicit `unsupported` tag; never
call user `repr`/`str`. Test None/0/7/"7", huge integers/strings and objects with
raising or blocking representation methods (those methods must never be called).
After invalidation/cleanup, supported values propagate through SystemExit without
losing their type; unsupported values propagate via a fixed diagnostic with an
explicit lossy flag. CLI maps None to zero, integers to process exit semantics,
strings/unsupported values to safely displayed diagnostics and status one.

**Step 4 — green:** run protocol/config tests; all malformed-input cases must fail
without allocating unbounded buffers.

**Step 5 — commit:** `feat: define bounded sandbox execution protocol`.

### Task 3: Specify persistent-session ports and controller state transitions

**Files**
- Create `student/src/agent_smith/sandbox/session.py`.
- Create `student/tests/sandbox/test_session.py`.

**Step 1 — failing tests using a fake transport/backend:** NEW → READY → RUNNING →
READY; ordinary errors retain state. Add an outcome-to-state matrix before coding:
complete/incomplete/syntax error/ordinary exception → READY; timeout/output-limit/
crash/protocol failure/cancellation/local or remote interrupt/exit → DEAD, state
lost. Explicit close → CLOSED. Test bounded partial output on output-limit;
fresh setup/reset feedback on later requests; idempotent close; CLOSED rejects
requests; no replay; no execution before admission/enforcement. For local and
worker-reported KeyboardInterrupt/SystemExit, verify DEAD is set before cleanup,
cleanup is attempted before propagation, and cleanup failure cannot mask the
original control-flow exception. Test completeness timeout/crash without execution.

**Step 2 — red:** run `tests/sandbox/test_session.py`.

**Step 3 — implementation:** define an injected persistent backend port distinct
from the current one-shot `ProcessBackend`. Implement authority-neutral controller
state logic with fake backends only. No public native startup or legacy executor
fallback. Encode reset notifications/state-loss feedback before accepting the next
request. Keep transport/protocol parsing separate from OS supervision.

**Step 4 — green:** run config/protocol/session tests and
`tests/loop/test_runner.py` to check existing interfaces remain unchanged.

**Step 5 — commit:** `feat: define persistent sandbox session lifecycle`.

### Task 4: Resolve gates before enabling native execution

**Files**
- Update `docs/plans/2026-11-12-macos-python-sandbox-design.md`.
- Update this implementation plan with the approved decisions.

**Step 1 — RAM architecture approved 2026-11-18:** use worker-and-threads
physical-footprint MiB, including interpreter/bootstrap overhead. Direct spawn
with active/inactive fatal attributes, then self-apply dedicated Seatbelt without
another exec. Deny later exec/fork/spawn. Unsupported/unverified enforcement refuses
startup; no monitoring fallback. Attribute success is not enforcement evidence.
Follow the [native memory adapter plan](2026-11-18-native-memory-adapter.md) for the
first non-executing slice. Public/native execution remains gated on real qualification,
trusted bootstrap readiness, and Steps 2–3 below. No helper is authorized.

**Step 2 — revalidation policy approved:** freshly rescan and compare admitted
authority against the immutable launch snapshot before every submission. Refuse
changed roots/protected targets/critical ancestry and require a fresh worker,
without replay. Fingerprint canonical role/path sets plus critical identities,
permissions and symlink resolution, not just profile text; normal file edits are
not authority changes. Follow the [persistent admission plan](2026-11-18-persistent-admission.md).
No cached admission, unconfined fallback, broad grants or race-proof claims.

**Step 3 — final-answer behavior approved 2026-11-18:** accept one exact builtin
string per submission, capped at 65536 UTF-8 bytes; no coercion. Repeated calls
raise ordinary errors without overwriting the first. Only successful execution
publishes an answer; uncaught later errors suppress it without rollback. Capture
does not stop execution or exit the REPL. Use fresh per-submission captures and
seal finalized callbacks. Follow the [final-answer plan](2026-11-18-final-answer-contract.md)
for the isolated helper and parent-validation slice; leave legacy behavior alone.

**Step 4:** review and document these decisions before implementing Tasks 5–9.
No privileged mechanism is authorized by this plan.

**Step 5 — commit:** `docs: resolve native sandbox execution gates` only after
approval. If still unresolved, keep these tasks blocked and continue only work
that cannot expose generated execution.

### Task 5: Admit multiple roots and compile a Python-worker profile

**Files**
- Create `student/src/agent_smith/sandbox/python_policy.py`.
- Create `student/tests/sandbox/test_python_policy.py`.
- Reuse, or minimally refactor with regressions, `sandbox/workspace_policy.py`
  and `sandbox/seatbelt.py`; do not change existing chat semantics.

**Step 1 — failing tests:** multiple disjoint allowed directories; separate
read-only staged/runtime roots; missing/unsafe roots; runtime overlap; parameters
rather than SBPL interpolation; protected credentials; `.git` write denial;
symlink aliases; writable hardlinks; metadata failure; and fresh admission between
submissions. Include changed-protected-target/identity cases from Task 4.

**Step 2 — red:** run `tests/sandbox/test_python_policy.py`.

**Step 3 — implementation:** dedicated admitted Python policy snapshot and
parameterized profile. Maintain the existing default-deny/credential/link
restrictions and trusted-local assumptions. Admit the private scratch area
explicitly; do not silently grant `/tmp` as a whole. Keep runtime reads narrow.
Do not expose model-selected profile text, parameters or roots.

**Step 4 — green:** new tests plus `tests/sandbox/test_workspace_policy.py` and
`tests/sandbox/test_seatbelt_integration.py`.

**Step 5 — commit:** `feat: confine Python workers to admitted directories`.

### Task 6: Implement persistent native supervision

**Files**
- Create `student/src/agent_smith/sandbox/native_session.py`.
- Create `student/tests/sandbox/test_native_session.py`.
- Reference `sandbox/process.py` and `sandbox/backend.py`; avoid unrelated rewrites.

**Step 1 — failing tests:** persistent child exchange; sanitized environment;
isolated interpreter; enforcement probe refusal on ineffective confinement;
per-submission admission; bounded incremental I/O; wall-clock execution deadline;
partial output on timeout; output cap terminates worker; malformed response;
worker exit and cancellation; best-effort group cleanup on every exit path.

**Step 2 — red:** run `tests/sandbox/test_native_session.py`.

**Step 3 — implementation:** staged immutable worker source outside writable roots,
`-I -S -B` interpreter launch, minimal environment, closed unrelated descriptors,
nonblocking transport/output supervision, process-group cleanup and leader reaping.
Directly spawn with fatal memory attributes; self-apply Seatbelt in the trusted
bootstrap before accepting/compiling generated code, without an exec transition.
Do not reuse chat's sandbox-exec launch chain. Use real outside canary/control
checks rather than accepting failed interpreter startup as evidence of denial.
Qualify effective memory enforcement with bounded controls and kernel exit reasons;
query the owned child's reason before reaping, and never guess memory death from
SIGKILL alone. Apply Task 4's approved memory policy; unsupported strict enforcement
must not be swallowed. Never reuse an obsolete authority
snapshot or relaunch outside Seatbelt. Shutdown and restart do not prove full
process-tree quiescence.

**Step 4 — green:** new tests plus existing `tests/sandbox/test_process.py` and
`tests/sandbox/test_seatbelt_integration.py`. Test partial bytes, not just error
labels; retained buffers must stay bounded during an output flood.

**Step 5 — commit:** `feat: supervise persistent Seatbelt Python sessions`.

### Task 7: Implement restricted persistent execution inside the worker

**Files**
- Create `student/src/agent_smith/sandbox/python_worker.py`.
- Create `student/tests/sandbox/test_python_worker.py`.
- Do not repurpose the legacy `sandbox/worker.py` silently.

**Step 1 — failing tests:** variables/functions/classes/imports survive; ordinary
exception retains earlier assignment; configured imports/submodules accepted;
unauthorized import and dangerous builtin rejected; file restrictions; bounded
stdout/stderr streaming; final-answer policy from Task 4; control-flow events;
syntax failures; supervised codeop completeness without statement execution;
bounded error formatting; no provider/application startup imports. Include
completeness-request timeout/crash and disabled parent compilation regressions.

Example integration expectations once the session fixture is safely admitted:

```python
def test_namespace_survives(session):
    first = session.execute('value = 21')
    assert first.error is None
    second = session.execute('print(value * 2)')
    assert second.stdout == '42\n'


def test_exception_does_not_rollback(session):
    result = session.execute('value = 21\nraise ValueError("stop")')
    assert result.error is not None
    assert session.execute('print(value)').stdout == '21\n'
```

**Step 2 — red:** run `tests/sandbox/test_python_worker.py`.

**Step 3 — implementation:** initialize one globals dictionary with explicit
restricted `__builtins__`, `__name__`, and sandbox-owned `final_answer`; execute each
request against that dictionary. Preload only validated permitted modules and
handle their dependency loading deliberately. Never imply Python guards defeat
all introspection. Stream bounded text without an unbounded `StringIO`; terminate
on oversized execution results. Serialize control-flow events separately so the
controller propagates them. A worker death loses state; never pickle it for replay.

**Step 4 — green:** worker/native-session/protocol tests plus unchanged legacy
`tests/sandbox/test_isolation.py` (record its known regex failure honestly).

**Step 5 — commit:** `feat: execute persistent Python in confined workers`.

### Task 8: Add the standalone multiline sandbox CLI

**Files**
- Create `student/src/agent_smith/sandbox/cli.py`.
- Create `student/tests/test_sandbox_cli.py`.
- Modify `student/pyproject.toml` to add `[project.scripts]` with
  `sandbox = 'agent_smith.sandbox.cli:main'`.

**Step 1 — failing tests:** no-argument defaults; custom JSON; missing/invalid
config; no MCP flags; multiline blocks; repeated submissions; display output,
errors and final answers; state-loss notification; no replay; EOF/exit/Ctrl-C;
SystemExit handling; setup/memory-policy failure prevents execution; no credential
loading or provider imports; existing chat flags unaffected.

**Step 2 — red:** run `tests/test_sandbox_cli.py`.

**Step 3 — implementation:** stdlib argparse and byte-bounded input accumulation;
never invoke parent-side compile/ast/codeop on submitted Python. Request supervised
worker-side `check_complete` operations and render complete/incomplete/syntax-error
feedback. Compilation consumes worker time/resource budgets even without executing
statements. Fake-backend tests must establish parent compilation is never called,
oversized input is rejected before transport, and completeness timeout/crash never
executes/replays buffered input. Flush partial output, display reset messages and
close in finally. No limited-memory option unless approved at Task 4. No persistent
transcript storage or shell escape feature.

**Step 4 — green:** new CLI tests plus `tests/test_chat_cli.py` and
`tests/test_chat_repl.py`. Verify packaging through the already available local
environment; do not let a smoke command install dependencies without authorization.

**Step 5 — commit:** `feat: add standalone Python sandbox REPL`.

### Task 9: Prove native behavior end to end

**Files**
- Create `student/tests/integration/test_python_sandbox.py`.
- Add focused cases to the new native-session/policy suites as needed.

**Step 1 — failing regression matrix:** allowed workspace operations succeed;
outside read/write and loopback/outbound attempts are denied by the OS; protected
credentials remain inaccessible; environment has no fixture API key; symlink and
hardlink attempts cannot widen access; failed admission never executes a marker;
partial output survives timeout; output flood is bounded; restart loses old names
without replay; fresh admission detects changed authority; close/cancellation
perform best-effort cleanup. Use fixture secrets and controlled local fixtures,
not real credentials or external network services.

**Step 2 — red:** run `tests/integration/test_python_sandbox.py` on macOS and verify
failures concern the intended missing behaviors.

**Step 3:** implement only fixes justified by those cases. Include Python-guard
bypass scenarios reaching OS operations so tests do not equate blocked imports
with kernel-level denial. Report unsupported host capabilities separately from
permission denials; missing files/startup failures cannot count as security passes.
Strict RAM acceptance remains conditional on Task 4's approved resolution.

**Step 4 — green:** run the new sandbox suites, README's exact isolated chat
regression command, and the full `.venv/bin/python -m pytest -q` if available.
Record all pre-existing failures, user-test failures and blockers separately.
Do not fix the user listing tests or legacy regex fixture opportunistically.

**Step 5 — commit:** `test: verify native Python sandbox boundaries`.

### Task 10: Publish the implemented contract and limitations

**Files**
- Create `docs/specs/0004-macos-python-sandbox.md`.
- Modify `student/README.md` and root `README.md`.
- Update the design/plan status to distinguish implemented, deferred and blocked.

**Step 1:** cross-check every public claim against source and fresh test evidence.
Document exact config fields/defaults, directory setup, invocation, multiline input,
state lifetime, final-answer semantics, error/control-flow handling, reset after
worker death, lack of rollback and memory-policy status.

**Step 2:** explicitly state MCP and Linux are absent; no benchmark completion or
full PDF/security-suite pass is implied. Preserve deprecated Seatbelt,
trusted-cooperating-host, non-hard-real-time and best-effort descendant limitations.

**Step 3:** include reproducible focused/full test commands and exact observed
results. A cloud-import blocker, skipped native test or legacy fixture failure must
remain visible. Do not paste secrets/session artifacts into docs.

**Step 4:** review the full relevant diff and staged whitespace; verify documentation
commands without installing packages or contacting providers.

**Step 5 — commit:** `docs: document native Python sandbox usage and limits`.

## Handoff and remaining work

The user subsequently authorized independent-process review, iteration and
implementation. An independent read-only review returned OK with notes for fake-only
foundations and BLOCK for native execution pending the documented gates. Its four
accepted corrections (confined completeness compilation, destructive lifecycle
transitions, cumulative/channel bounds, tagged exit codes) are incorporated above.
No application implementation or test execution is claimed by these plan edits.

Implement directly in reviewed task-sized steps, using bounded independent review
where authorized. After the download-approval request the user said to continue;
macOS Foundation requested downloads for existing pytest/Pydantic dependency files,
with no installation or upgrades. Task 1 subsequently reached the expected missing
module RED and 139 isolated config/contracts tests passed. Provider availability
and full-suite/native execution are not established by that result. Never push
without publication permission. MCP, Linux, benchmark adapters and the deferred
memory decision are not silently bundled into this milestone.

## Implementation checkpoint

**Historical checkpoint below.** Current progress and remaining work are tracked
in [the authoritative completion checklist](2026-11-20-sandbox-completion.md).
Later committed slices supersede the old "Next is Task 4" note.

Tasks 1–3 are implemented as foundations, not as a runnable native sandbox.

- Task 1: strict Pydantic settings/JSON loader, with expected missing-module RED
  before implementation. Independent source review found no defects. Config plus
  existing contracts reconfirmed **139 passed in 0.21s** after files became local.
- Task 2: framed stdlib data protocol, cumulative output/wire/event accounting,
  representation-safe exit tags and explicit state-loss results. Expected
  missing-module RED preceded implementation. Review found non-sticky collector
  errors; four regressions reproduced it and passed after correction. Later
  independent source review confirmed the poisoning fix.
- Task 3: injected-backend-only lifecycle, no default/native launcher. Expected
  missing-module RED preceded implementation. Review found historical control-flow
  observations masking current events and contradictory result fields; nine RED
  regressions preceded the fixes. Targeted follow-up found both resolved, no
  fix-blast-radius defects, and fake-only scope preserved. Reviewers did not run
  verification commands; results below are parent execution evidence.
- Combined isolated config/protocol/session/contracts/legacy-loop command in
  `docs/specs/0004-macos-python-sandbox.md`: **284 passed**.
- Standard full suite completed: **1042 passed, 6 failed, 1 skipped, 1 warning**.
  Failures: known legacy regex fixture, four pre-existing uncommitted listing
  cases, and a child-interpreter package import failure in the readiness test.
  The single readiness test passed with per-command `PYTHONPATH="$PWD/src"`.
  No unrelated tests or packaging settings were changed; no full-suite pass claimed.
- Earlier cloud placeholders blocked dependency imports and staged Git content
  review. After the user disabled Desktop iCloud synchronization and restored the
  checkout, tests and Git review became responsive. Historical failed attempts are
  not counted as RED/GREEN evidence. No dependencies were installed/upgraded and
  the agent did not change global settings/services.
- Planning and configuration commits: `b6ef97e`, `a681fc5`; protocol: `96a234b`.
  No native worker/CLI or MCP was added; user listing tests remain untouched.
- Next is Task 4: obtain decisions on RAM/startup policy and final-answer semantics,
  and settle persistent authority identity comparisons before native execution.
  Do not infer limited-memory mode or approval for a privileged helper.
