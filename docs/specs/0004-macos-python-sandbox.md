# 0004. Standalone native macOS Python sandbox

**Status: IMPLEMENTED for host-qualified operator testing — native persistent API and standalone REPL. See current acceptance below and the [completion checklist](../plans/2026-11-20-sandbox-completion.md). Private/deprecated APIs and trusted-local limitations apply; no production/portability or full-suite pass claim.**

The agreed architecture and staged implementation are in
[the design](../plans/2026-11-12-macos-python-sandbox-design.md) and
[the implementation plan](../plans/2026-11-12-macos-python-sandbox.md).
This does not replace either the existing chat tools or the legacy MBPP executor.

## Configuration contract

`agent_smith.sandbox.config.SandboxConfig` is a Pydantic v2 external settings
model; `load_config(path)` reads JSON. It does not launch code, resolve/admit
filesystem roots, enforce resource limits, or construct execution authority.
Unknown fields and type coercion are rejected, including bool/string integer
limits. Lists are independent per instance but remain mutable settings, not a
security-policy snapshot. A future controller must snapshot/revalidate settings
before assigning authority.

Fields and supported structural bounds:

- `authorized_imports`: up to 512 distinct module names or terminal `.*` subtree
  patterns, at most 256 characters each. Empty means no permitted imports.
  Defaults follow the PDF example (math, collections, itertools, re, json,
  typing, functools, operator, heapq, bisect, copy, string, random, datetime,
  array, cmath, with the specified submodule patterns).
- `allowed_directories`: up to 32 distinct canonical absolute non-root POSIX
  paths, at most 4096 characters each. No control characters, parent traversal,
  redundant separators/dot segments or trailing separator. Empty permits no
  direct user file access. Defaults are `/testbed` and `/tmp/agent`.
  Missing directories can be represented; later admission must refuse unsafe or
  unavailable roots rather than broaden permissions or create them implicitly.
- `max_execution_time_seconds`: integer 1..300, default 30.
- `max_memory_mb`: integer 1..1048576, default 512. This number is a request,
  **not evidence of RAM enforcement**. The approved meaning for the future native
  worker is physical-footprint MiB including interpreter/bootstrap and threads,
  with strict refusal on unsupported/unverified enforcement; startup is not enabled.
- `max_stdout_bytes`, `max_stderr_bytes`: integer 1..16777216 each, default 65536.
- `max_code_bytes`: integer 1..1048576, default 65536.

JSON loading reads at most 65536 bytes plus one overflow-detection byte. Invalid
UTF-8/JSON, duplicate keys, non-finite constants, excessive parser nesting, invalid
model values and oversized files fail. Filesystem errors propagate to callers.

## Persistent Python authority admission and profile

`agent_smith.sandbox.python_policy.admit_python_policy` freshly admits up to 32
configured writable directories, explicit private scratch and up to 32 read-only
runtime roots. Empty configured directories grant only scratch. Roots must be
existing, safe and disjoint; broad roots, credentials, writable/runtime overlap,
protected external directory aliases, writable hardlinks and indeterminate
metadata are refused. Every writable tree is rescanned, including hidden entries.
It reuses the existing metadata/protection helpers without following ordinary
symlink trees or reading file contents.

The immutable `PythonPolicy` holds canonical role/path sets, protected-target and
unlink sets, and critical path/ancestor lstat identities: device, inode, mode,
owner/group, birth time where available and symlink text/resolution. Explicitly
admitted missing gcloud suffixes and absent known host credentials are recorded;
a missing required root/target is not converted to an optional absence. Ordinary
file contents, unprotected descendant inodes and directory mtime/nlink are not
fingerprinted. Runtime contents must remain trusted and immutable; this does not
recursively verify runtime source, ACLs or every possible filesystem attribute.

`revalidate_python_policy(launch)` re-admits original requested spellings and
compares fresh authority with the immutable launch snapshot, not just profile text.
Changed roots, critical ancestry/permissions, protected targets or deny sets refuse
the submission and require a fresh worker. It never updates launch authority,
restarts a worker or replays code itself. Normal writes/new ordinary files retain
authority, while a fresh scan still rejects new hardlinks/protected alias hazards.
The future native backend must call this before every submission; a fake-backend
lifecycle regression verifies failure before a second exchange and state loss.

The dedicated parameterized default-deny profile permits admitted writable roots,
read-only interpreter/staged/system runtime and narrow startup support, but grants
no fork or exec. Credential/.git protections and hardlink denial share the existing
renderer; chat retains its original process grants and exact approval contract.
The future trusted bootstrap must self-apply this profile without exec; do not
launch it using chat's sandbox-exec chain. A fixed isolated Python probe tests
self-confinement and actual allowed/denied operations. This is not the persistent
worker, memory qualification or public startup. Host cooperation is still required;
admission is not race-proof isolation or full descendant containment.

## Native memory-attribute preparation (not enforcement)

`agent_smith.sandbox.native_memory.memory_spawn_attributes(max_memory_mb)` is a
trusted-parent context manager, not a launcher. It accepts exact integers
1..1048576 MiB, rejects unsupported OS/ABI or unavailable symbols, and binds the
private libSystem spawn API with explicit ctypes widths. Initial support is
Darwin arm64 with 64-bit pointers, 16-bit short and 32-bit int. This ABI gate is
not qualification of any macOS release.

It initializes opaque attributes and sets active/inactive limits equally, with
both fatal flags (0x04 | 0x08) and default priority -1. Return-code failures refuse
the context. After successful initialization it attempts destruction on setup,
body, interrupt and normal exit paths. Cleanup failures are reported, chained
without replacing an existing primary exception. The yielded handle is valid only
inside the trusted caller's context and is cleared afterward; callers must not
mutate it or retain native pointer copies.

This changes no limit on the parent and launches no process. Neither setter
success nor the native attribute smoke test proves enforcement. A separate native
direct-spawn ownership seam now has real kernel-reason probes (below), and staged
self-confinement is implemented. Qualified readiness and repeatable production
memory qualification remain pending.
No existing chat launch/approval behavior changes, no legacy fallback is introduced, and no aggregate-tree/zero-overshoot
claim is made. See the [approved adapter plan](../plans/2026-11-18-native-memory-adapter.md).

## Direct-spawn bootstrap ownership (no generated execution)

`agent_smith.sandbox.native_spawn.spawn_bootstrap` is a context-managed trusted
parent seam for fixed bootstrap source, not a default backend or user-code API.
It freshly revalidates PythonPolicy and requires both resolved current interpreter
and bootstrap to be regular files in admitted read-only runtime roots. Staged/runtime
source must remain immutable under the cooperating-host contract.

It directly calls Darwin posix_spawn with fatal active/inactive MiB attributes,
SETSID, CLOEXEC_DEFAULT and three explicit pipe dup2 actions. Source fds are moved
above stdio if needed. Argv is fixed isolated Python `-I -S -B bootstrap`; cwd and
HOME/TMPDIR are scratch, PATH=/usr/bin:/bin and LC_ALL=C. No arbitrary argv/env,
shell, provider keys or inherited descriptors are forwarded. macOS libSystem may
synthesize __CF_USER_TEXT_ENCODING after launch; tests distinguish this from a
forwarded parent setting. Parent streams are nonblocking; caller must implement
bounded draining/setup data, deadlines, cancellation and readiness.

The exclusive owned-child object observes exit through kqueue NOTE_EXIT without
reaping, queries packed 24-byte proc_pidinfo exit information, then attempts group
cleanup before waitpid. A confirmed SIGKILL plus namespace 1 / code 7 marks
`NativeExit.memory_limit`; absent/short/failed reason queries and unknown SIGKILL
never do. No signals or reason queries occur after this owner reaps. Other reapers
must not reap its children. Group cleanup remains best-effort, not full descendant
containment or hard real-time guarantees for filesystem/kernel stalls.

Initialized native actions/attributes and owned descriptors are cleaned on failure;
primary exceptions survive cleanup failures. A zero-initialized PID output slot
survives the spawn-to-owner handoff, allowing cleanup if ctypes dispatches an
interrupt immediately after successful native creation. This relies on the gated
Darwin implementation publishing the caller PID only on successful spawn (pinned
XNU kern_exec.c error==0 path), not arbitrary-platform PID-output semantics.
If exit cannot be confirmed within the two-second cleanup attempt, NativeCleanupError
retains the child reference for retry; it does not claim the child is gone.
If watch registration fails, cleanup-only WNOHANG reaping never claims memory death.

The test harness sends only bounded fixed-source setup/probes. A 256 MiB capped
control completed 96 MiB touched allocations after self-applied confinement; 32/64
MiB probes were killed with confirmed kernel reason 1/7 and preserved bounded
partial output. These are single-host feasibility/regression results, not automatic
production qualification, zero overshoot, aggregate-tree limits or public startup.
A close-only staged setup/confinement protocol is implemented below. Qualified
readiness, persistent supervision, sustained/threaded qualification/limit-removal,
parent failure mapping and CLI remain pending.

## Staged startup barrier (not execution-ready)

`staging.stage_bootstrap` validates configured roots and interpreter installation,
then creates a private parent-owned runtime outside writable roots. It copies only
protocol.py, bootstrap_protocol.py and python_bootstrap.py, with empty package
initializers. Sources are bounded regular single-link files, not symlinks/dataless
placeholders. Files are frozen to 0400, directories to 0500. The original scratch
spelling is retained for identity-aware revalidation, including alias retargeting.
Same-user hostile host mutation is still excluded; source staging is not code signing.
Caller must close children before stage cleanup, which attempts all owned trees
and preserves primary errors/interrupts without claiming descendant quiescence.

`bootstrap_protocol` accepts strict framed setup data capped at 256 KiB, with a 64 KiB
profile, up to 1024 unique uppercase-identifier parameter pairs and bounded UTF-8
values/absolute fixture paths. Oversized policy refuses setup without dropping
deny rules. The parent chooses every profile/path; none is model authority.
Nonce-linked `{version:1,type:confined,nonce}` is explicitly not READY, a memory
claim or permission update. Split reads/short writes are handled; partial/invalid
frames fail closed. Parent supervision must eventually bound slow/blocking I/O.

Isolated staged Python inserts only its fixed runtime import root, applies
sandbox_init_with_parameters in-process without exec, frees native error buffers,
and verifies real outside read/append denial (EPERM/EACCES only) plus allowed
control write/read. Parent separately checks marker identity and fixed, bounded,
regular single-link no-follow fixture contents. Missing files/unrelated errors,
no-op confinement and a failed allowed control do not count as successful setup.
A broad ineffective profile is refused despite native API success.

After emitting `confined`, only trusted startup commands are accepted: close,
fixed bounded qualification, or nonce-bound activation. Raw execute packets still
fail before activation without compiling source. The qualified parent alone sends
activation after both same-budget probes; worker initialization then emits READY.
No provider modules or credentials are loaded. Diagnostics are fixed bounded text,
not arbitrary exception/native error contents. The confined marker alone is never
execution readiness. See the
[staged-bootstrap plan](../plans/2026-11-20-staged-bootstrap.md).

## Per-budget qualification and parent transport

`qualification.qualify_budget` now runs sequential self-confined fixed two-thread
probes through the frozen runtime/spawn chain for the actual configured budget.
Runtime-supported budgets are **32..512 physical-footprint MiB**; other structurally
valid config values refuse startup without clamping. Control cap is budget+128 MiB;
both children retain/touch budget+32 MiB. At most640 MiB cap is used. Both limit
removal and raising attempts must return KERN_NO_ACCESS before allocation. Require
control completion and actual-budget SIGKILL with kernel namespace1/code7, exact
nonce-linked events, no parent kill/timeout or guessed worker-asserted reason.
This is same-path/same-budget enforcement evidence, not a privileged parent readback
of the live ledger, cross-platform certification or a zero-overshoot guarantee.

`native_transport.NativeTransport` supervises partial nonblocking pipe I/O with
bounded incremental callbacks, wire ceilings, cancellation/deadlines and exit
observation/diagnosis before reap. Parent `memory_limit` failures preserve bounded
partial output and destroy session state; worker result schemas cannot assert them.
Startup is still not execution-ready in slice A. Focused verification:186 passed,
including real32/64/512 MiB probes; independent read-only review found no issues.
The full suite will be rerun after remaining worker integration.

## Qualified native execution API

`native_session.create_native_session(config, cancelled=...)` explicitly constructs
SandboxSession with a frozen settings snapshot and NativeBackend factory. Every new
worker generation runs the same-budget fatal/control qualification, verifies live
confinement fixtures, sends nonce-bound validated activation, then checks exact
READY. No cached qualification, source compilation, task imports or generated
execution in the parent. Startup receives the remaining submission timeout; cleanup
retry time consumes that same allowance, with checkpoints before each native launch.
Synchronous metadata/kernel stalls and bounded cleanup grace remain non-hard-real-time.

The worker owns one namespace and compiles only after confinement/activation.
Multiline completeness is supervised there; ordinary errors retain prior mutations.
Expressions display through bounded stream writers, and classes/functions/imports
persist. Guarded imports match explicit names/subtree patterns even for cached
modules; controlled open rejects descriptors/custom openers and resolves within
configured directories. Empty directories disable direct open. Relative paths use
the first configured directory; private HOME/TMPDIR remain scratch. Guards are
interface defense in depth, not CPython object-graph isolation; Seatbelt independently
denies filesystem/credential/network/fork/exec authority. Worker reports remain
untrusted data and do not establish quiescence or grant parent permissions.

Parent transport bounds partial stdin writes, decoded stdout/stderr, raw stderr,
frames, total wire and event counts. Idle output/exit refuses the next request.
Timeout/cancel/output/protocol/memory/crash failures retain validated partial output,
kill/cleanup best-effort, lose namespace and never replay code. A fresh admitted,
qualified worker is required on the next request, with explicit reset feedback.
Only a confirmed native kernel reason authorizes memory_limit; unknown SIGKILL is
worker_crash. Control-flow terminal data plus clean worker exit propagates tagged
SystemExit/KeyboardInterrupt only after cleanup; malformed trailing frames preserve
partial output as protocol_error. Final-answer events use the normal2MiB execution
frame ceiling so valid64KiB strings remain valid after JSON escaping.

Higher-level child ownership is registered before the native spawn context yields.
Any unreaped cleanup failure (not only timeout) carries its owner; pending ownership
and staging are retained and replacement startup retries/refuses until cleanup can
complete. No recycled PID is signalled. This is not a full containment/quiescence
guarantee; the documented exclusive-reaper/cooperating-host assumptions remain.

## Standalone CLI

From student/, `sandbox.py [config.json] [--check]` is a source-checkout wrapper;
pyproject.toml declares `sandbox = agent_smith.sandbox.cli:main` for uv/package use.
No dependency installation/sync is needed for the tested source wrapper, and none
was performed by the agent. A first uv run may sync/build the local project.

The CLI qualifies startup before reading task input. --check performs qualified
readiness plus empty supervised completeness, then closes without task execution.
Multiline input is byte-bounded and compiled for completeness only in the worker;
blank lines finish compound inputs. Source is never parsed/compiled in the parent.
EOF/exit close cleanly; Ctrl-C maps130, remote SystemExit preserves supported exit
conventions after cleanup. Cleanup failures never replace an existing exit/interrupt;
ordinary successful EOF/close becomes failure if cleanup fails, while explicit
SystemExit codes (including None/zero) remain primary. No arbitrary config
or exception contents are dumped in parent diagnostics.

The REPL displays stdout/stderr, expression values, ordinary errors, final answers,
partial-output/state loss and fresh namespace feedback. Failed input is discarded,
not replayed. Ordinary errors retain mutations; destructive failures require fresh
admission/qualification before the next submission. Missing configured roots refuse
without creation. Existing chat tools/approvals, legacy executor and providers are
unchanged. Full usage and a dedicated-directory quick start are in student/README.md.

## Data protocol contract

`agent_smith.sandbox.protocol` is stdlib-only. It encodes JSON objects as a
four-byte network-order length plus UTF-8 payload. Incremental decoding retains
at most one bounded frame; it rejects duplicate keys, non-integer numbers,
unsupported types, invalid UTF-8, excess nesting/nodes, and signed-64-bit integer
overflow. No executable deserialization, Python parsing, process launch, or tools.

Requests carry version 1, a positive signed-64-bit ID, operation `execute` or
`check_complete`, and source bounded by UTF-8 bytes. Defaults: 64 KiB source,
2 MiB maximum frame. Worker events must match the version/ID/operation and exact
schemas. Parent timeout/crash statuses cannot be asserted by a worker result.

`EventCollector` accounts cumulative decoded stdout/stderr bytes, actual incoming
wire bytes, and event count independently. Defaults: 64 KiB per stream, 4 MiB
wire, 4096 events. Supported ceilings: 16 MiB per stream, 64 MiB wire, 65536 events;
these are limits, not guaranteed output allowances when framing overhead exhausts
a different ceiling first. Stdout is framed protocol; raw stderr is separately
accounted data, never commands. Invalid/raw fd-1 framing fails closed. Invalid or
incomplete raw-stderr UTF-8 is omitted from text rendering; its bytes still count.

A fatal framing/schema/order/output error permanently poisons the collector.
`failure()` can render prior validated partial output with explicit truncation
and state loss; `finish()` cannot turn the failed request back into success.
Native supervision must still kill the worker and detect unexpected idle output;
the collector alone does neither. Child terminal events remain untrusted data.

Remote control flow is data until the controller handles it. Exit codes have tags
for exact builtin None, signed-64-bit int (not bool), or UTF-8 string up to 4096
bytes. Unsupported values use an explicit lossy diagnostic, never user repr/str
or class reconstruction. Final-answer transport is capped at 64 KiB and is valid
only on completed execution results, never error/control-flow/failure results.
Contradictions poison the collector; the injected-backend session independently
rejects them with protocol_error/state loss. Error text is capped at 4096 bytes.

## Final-answer helper (not a runnable worker)

`agent_smith.sandbox.final_answer.FinalAnswerCapture` implements the approved
single-submission interface. Calling it accepts one exact builtin string up to
65536 UTF-8 bytes (empty is valid), without coercion. Types/subclasses, invalid
UTF-8 and oversized strings raise ordinary TypeError/ValueError without capture.
A call after a successful capture raises RuntimeError without overwriting the first.
If caught, that error does not erase the first answer; an uncaught execution error
must suppress it. Capture returns None and does not stop execution.

The future worker must create a fresh instance for each submission and call
`finish(succeeded=...)` with the actual execution outcome in cleanup. It returns
the answer only on success, then seals and clears the capture on both paths.
A finalized callback cannot affect another submission. An exact bool is required;
repeated finalization/calls fail. Namespace/filesystem effects are not rolled back.
This is interface hygiene, not CPython introspection resistance or proof of answer
correctness. The helper itself never executes code. Worker/REPL wiring is still
pending; the planned REPL displays answers without exiting. Legacy MBPP behavior
is unchanged. See the [approved final-answer plan](../plans/2026-11-18-final-answer-contract.md).

## Injected-backend session contract

`agent_smith.sandbox.session.SandboxSession` requires a trusted backend factory;
there is no implicit default backend or legacy fallback. The explicit qualified
native_session factory now supplies the native adapter.
This slice tests lifecycle through fakes, not actual isolation. `execute` and
`check_complete` send validated source as data; they never compile or execute it
in the parent. A backend must implement `start(timeout_seconds=...)`, fresh `admit`, deadline-
bounded `exchange`, and bounded best-effort `close`.

NEW/DEAD sessions establish a fresh backend before submission. Every submission
admit-checks before exchange. Normal execution, ordinary errors and completeness
outcomes return READY. Setup/admission failures, timeout, output limit, cancellation,
crash and invalid results become DEAD with state loss; no automatic replay or
fallback occurs. The first request sent to an established replacement backend
reports `namespace_reset=True`. Explicit close is idempotent, ends CLOSED and
prevents restart. Reentrant calls are rejected.

The caller supplies positive finite timeouts up to 300 seconds (default 30),
including setup/admission time. The controller checks deadlines/cancellation
between trusted port calls and rejects late success. It cannot interrupt a blocked
port call itself: native supervision must satisfy that port contract. Source and
result byte limits are checked. Unexpected status/field combinations fail closed.

Local and remote KeyboardInterrupt/SystemExit invalidate state and attempt cleanup
before propagation. Cleanup failures cannot mask the primary event; `cleanup_failed`
records them without exposing exception text. `last_result` records the current
observation even across replacement sessions. Remote unsupported exit values use
the bounded lossy representation described above; local exceptions propagate by
identity. DEAD/CLOSED describe controller state, not descendant containment.

## Verification and limitations

Focused config/contracts command from `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_config.py tests/test_contracts.py
```

The parent observed the expected missing-module red test before implementation,
then **139 passed** (reconfirmed after the cloud-file interruption). An independent
read-only source review found no configuration defects; it did not run tests.
This is not full-suite validation or native-isolation verification.

Protocol tests were added before implementation. An independent source review
identified non-sticky collector failures; four new regressions reproduced it and
passed after poisoning was made permanent. No native execution is inferred from
these data-only tests. Run `tests/sandbox/test_protocol.py` with the same isolated
pytest options above.

Lifecycle tests also preceded implementation. Independent review identified stale
control-flow observations after replacement and contradictory result fields; nine
new regressions failed before correction, then passed. Follow-up source review
found both resolved and no fix-blast-radius issue; the reviewer did not run tests.

Combined focused foundations/contracts/legacy-loop command from `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_config.py tests/sandbox/test_protocol.py \
  tests/sandbox/test_session.py tests/test_contracts.py tests/loop/test_runner.py
```

Observed **284 passed**. Standard full suite (`.venv/bin/python -m pytest -q`)
completed with **1042 passed, 6 failed, 1 skipped, 1 warning**. Failures were:

- The documented legacy double-escaped regex fixture.
- Four cases in the pre-existing uncommitted listing tests (two file-listing cases
  and two native protected-metadata parameterizations); those files remain untouched.
- `test_readiness_module_does_not_import_sdk`: child interpreter cannot import the
  local package in this environment. The same single test passed when run with
  per-command `PYTHONPATH="$PWD/src"`; no installation or global environment change.

No full-suite pass or native isolation/resource guarantee is claimed. The warning
concerns the provider SDK's Pydantic ReadOnly TypedDict qualifier. The skipped
legacy memory test documents unreliable RLIMIT_AS on macOS.

### 2026-11-18 adapter verification

Tests preceded implementation: the new test module first failed to import the
missing adapter. The isolated adapter/foundations/contracts/legacy-loop command
passed **321 tests**, including native init/set/destroy without spawning. The
isolated adapter plus existing workspace-policy/Seatbelt/process tests passed
**372 tests**. These runs overlap and are not a combined unique count or full-suite
pass. The native smoke test verifies attribute API acceptance only.

Independent read-only source review found no issues in this adapter slice; the
reviewer did not run tests. Reproduce the two isolated runs from `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_native_memory.py tests/sandbox/test_config.py \
  tests/sandbox/test_protocol.py tests/sandbox/test_session.py \
  tests/test_contracts.py tests/loop/test_runner.py
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_native_memory.py tests/sandbox/test_workspace_policy.py \
  tests/sandbox/test_seatbelt_integration.py tests/sandbox/test_process.py
```

A fresh full `.venv/bin/python -m pytest -q` attempt timed out at 120 seconds
without output. Metadata inspection found LiteLLM's `__init__.py` flagged dataless;
this is an environment blocker, not an observed new test failure. No dependency
installation/hydration was performed. Historical full-suite failures above were
not rerun to completion. The user's two listing-test files remain untouched.

### 2026-11-18 final-answer verification

Before implementation, the helper import failed as expected and four new
protocol/session regression cases demonstrated that ordinary error results could
carry an answer. After implementation, the following isolated run passed
**357 tests**, including the native attribute-only smoke test. This overlaps
previous counts; it is not full-suite or runnable-worker verification.

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_final_answer.py tests/sandbox/test_protocol.py \
  tests/sandbox/test_session.py tests/sandbox/test_native_memory.py \
  tests/sandbox/test_config.py tests/test_contracts.py tests/loop/test_runner.py
```

Independent read-only source review found no issues; the reviewer did not run
tests. Parent verification is the isolated 357-test run above.

The full-suite import blocker persists: current metadata still marks LiteLLM's
__init__.py dataless. The earlier full-suite timeout was not rerun for this slice;
no hydration/install was performed and no full-suite pass is claimed.

### Persistent admission verification

Tests preceded implementation (missing-module red), then two new regressions
reproduced incorrectly optional missing critical nodes before correction. Current
isolated policy/workspace-policy/native-Seatbelt/process run: **369 passed**.
The overlapping policy/final-answer/protocol/session/native-memory/config/contracts/
legacy-loop run: **391 passed**. Those two counts overlap. A subsequent single
consolidated invocation of all these tests passed **726 tests**; that is an actual
consolidated result, not a sum. All runs are isolated, not full-suite verification.

The fixed native probe applied Seatbelt in already-running isolated Python and
verified allowed writes to both configured roots/scratch; runtime reads; and actual
outside read/write, runtime write, credential read, .git write, network, fork,
subprocess-spawn and exec denials. No generated code or memory enforcement was
involved in that probe. Existing chat regressions passed unchanged.

Commands from `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_python_policy.py tests/sandbox/test_workspace_policy.py \
  tests/sandbox/test_seatbelt_integration.py tests/sandbox/test_process.py
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_python_policy.py tests/sandbox/test_final_answer.py \
  tests/sandbox/test_protocol.py tests/sandbox/test_session.py \
  tests/sandbox/test_native_memory.py tests/sandbox/test_config.py \
  tests/test_contracts.py tests/loop/test_runner.py
```

Consolidated command (bash, from `student/`):

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_{python_policy,workspace_policy,seatbelt_integration,process,final_answer,protocol,session,native_memory,config}.py \
  tests/test_contracts.py tests/loop/test_runner.py
```

Independent read-only source review succeeded after provider fetch-failure retries
and found no issues; reviewer ran no tests. Parent comparison against the original
compiler at 34284de confirmed identical chat text/parameters for ordinary and
protected fixtures; the ordinary text digest is retained in a regression test.
LiteLLM remains dataless, so the previous full-suite import blocker remains;
no full-suite rerun/hydration/install. User listing-test edits are untouched.

### 2026-11-19 direct-spawn ownership verification

The module import first failed before implementation. A cleanup-error regression
then reproduced skipped pipe closures before correction. Independent review found
a successful-spawn/interrupted-owner-handoff orphan risk; a real native red test
reproduced it. A persistent zero-initialized PID slot now permits cleanup-only
ownership recovery. Three native handoff exceptions preserve identity and reap;
follow-up read-only review found the issue resolved and no remaining blockers.
The reviewers did not execute tests.

Focused ownership tests: **55 passed**. The final consolidated isolated invocation
below passed **781 tests in 9.29s** (actual count, not a sum of overlapping runs):

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_{native_spawn,python_policy,workspace_policy,seatbelt_integration,process,final_answer,protocol,session,native_memory,config}.py \
  tests/test_contracts.py tests/loop/test_runner.py
```

Dependencies became importable without an agent install/hydration operation;
LiteLLM's current metadata no longer showed dataless. After the handoff fix, the
standard full `.venv/bin/python -m pytest -q` completed with **1204 passed, 6 failed,
1 skipped, 1 warning in 27.10s**, not a full-suite pass. Failures match the documented
legacy regex fixture, readiness subprocess local-package import issue, and four
cases in the two untouched user-modified listing-test files. The skip is legacy
macOS RLIMIT_AS; the warning is the SDK Pydantic ReadOnly qualifier. No unrelated
fixture/code changes, installs or global environment changes were made.

### 2026-11-20 staged-bootstrap verification

Three missing-module red imports preceded implementation. Added regressions
reproduced custom message-type equality and loss of original scratch-alias spelling
before correction. Focused protocol/staging/bootstrap tests: **79 passed**.
The consolidated isolated command below passed **860 tests in 9.54s**:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_{bootstrap_protocol,staging,python_bootstrap}.py \
  tests/sandbox/test_{native_spawn,python_policy,workspace_policy,seatbelt_integration,process,final_answer,protocol,session,native_memory,config}.py \
  tests/test_contracts.py tests/loop/test_runner.py
```

Native tests confirm real staged self-confinement and marker/fixture evidence,
ineffective-profile refusal, failed control/EOF handling, and rejection of execute
packets both before setup and at the confinement barrier. Sources remain frozen
even if application source changes; parent cleanup attempts all owned trees and
preserves primary exceptions. This is not execution readiness or memory qualification.
Independent read-only source review found no issues; reviewer did not run tests.

The standard full suite completed with **1283 passed, 6 failed, 1 skipped, 1 warning
in 27.60s**. The failures remain the documented legacy regex, readiness subprocess
package-import test and four cases in the user's two untouched listing-test files.
No unrelated fixes, installs, hydration, global settings or publication occurred.
No full-suite pass is claimed.

## Current completion acceptance — 2026-11-20

The consolidated isolated sandbox/CLI/regression command passed **920 tests in
21.81s**. CLI tests alone: **11 passed**. This is a real consolidated invocation,
not a sum of overlapping slice counts, and is not full-suite validation:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_{activation,native_regressions,native_session,native_transport,qualification,bootstrap_protocol,staging,python_bootstrap,native_spawn,python_policy,workspace_policy,seatbelt_integration,process,final_answer,protocol,session,native_memory,config}.py \
  tests/test_contracts.py tests/loop/test_runner.py tests/test_sandbox_cli.py
```

The final standard full suite completed with **1343 passed, 6 failed, 1 skipped,
1 warning in 40.62s**. Failures remain test_re_module's legacy double-escaped regex;
test_readiness_module_does_not_import_sdk's subprocess package-import issue; two
listing cases in user-modified test_files.py; and the two protected-metadata
parameterizations in user-modified test_workspace.py. Those files were untouched.
No full-suite pass is claimed. The legacy RLIMIT_AS skip and SDK ReadOnly warning
remain. An earlier full attempt timed out at120s near listing tests (not counted
as pass); no leftover processes were observed, and diagnostic/final retries completed.

Independent source/security integration reviews found framing, handoff-ownership,
partial-exit-frame and deadline defects; native red regressions reproduced them
before fixes. CLI review reproduced missing output before remote exit/interrupt;
current-operation output is now displayed exactly once, with stale input-time
results excluded. Cleanup/zero-exit regressions also pass. Follow-up reviews found
no remaining issues; reviewers did not run tests. Parent verification is above.

The default 512 MiB source-checkout CLI was separately tested with --check, multiline
function definition, persisted expression 42, final_answer and exit in disposable
roots. uv/package entrypoint is declared, not invoked through an unauthorized
sync/install. No dependencies, services or global settings were changed; nothing
was pushed. The feature remains on the existing branch for operator testing.

The explicit native API and CLI now implement qualified persistent execution and
supervision. The authoritative completion checklist is fully recorded.
MCP, Linux, benchmark wiring and live providers remain deferred.
Existing chat approval, fail-closed setup and best-effort descendant-cleanup
limitations are unchanged.

## Private fixed-test native slice (Task 3-B)

This is a private testing prerequisite, **not SDK/application MCP activation**.
Existing action-v1 activation/readiness, `SandboxSession`, native factory and REPL
remain unchanged. Staging adds only fixed `test_worker.py` and `test_protocol.py`.
`activate_tests` has exactly the existing `activate` fields (version, type, nonce,
authorized_imports, allowed_directories, max_code_bytes, max_stdout_bytes,
max_stderr_bytes), with a distinct type. The qualified parent requires exactly
`{version:1,type:"ready_tests",nonce,capability:"run_tests"}`. Extra fields, wrong
nonce/capability and cross-mode source requests refuse before source execution.
No arbitrary worker/module/callback selector or tool capability exists.

`FixedTestWorker` uses only the narrow existing import/open/output primitives,
not the action handler or completion namespace. Every import string, candidate
and canonical test compiles before **any** execution, with `dont_inherit=True`
and `optimize=0`. Syntax failures identify import/candidate/test load errors
before progress. Imports then candidate then tests execute in a fresh namespace;
bookkeeping and the compiled canonical tuple remain outside it. Fresh safe
builtins precede each assertion. Typed started/passed events and fail-fast test
reports are separate from printed text; empty tests remain unverified. Candidate
`final_answer` is merely an ordinary symbol. Diagnostics do not invoke exception
str/repr or metaclass-name hooks. This remains trusted-local defense in depth,
not adversarial CPython-proof report authenticity.

`native_tests._NativeTestRun(config, *, task_deadline, cancelled=...).run(job)`
accepts a codec `TestJob` or exact request, freezes it before launch, and permits
one job only. Supplied `allowed_directories` must be explicitly empty; the owner
clones settings with a dedicated fresh private root, never operator directories.
Combined decoded source is additionally bounded by configured `max_code_bytes`
(default 64 KiB), without expanding the codec's per-string/count/aggregate caps.
The backend reuses native qualification, admission, transport, exit attribution
and cleanup; it shares the action backend's pending-ownership registry. Normal
test workers await EOF/close after their terminal and reject a second job.

The absolute monotonic task deadline includes validation, startup/qualification,
admission and finalization; exchange is also clipped to configured execution
time. Parent resource/protocol failures retain validated passed prefixes and
bounded output, never a worker-asserted OOM. Concrete timeout/cancel observations
use typed parent statuses. If timeout/cancellation is observed after a validated
normal terminal during finalization, its report remains observed test evidence:
counts, test index, error code and diagnostic are preserved, while overall
status/error reflect supervision. `verified` requires both overall `passed` and
a validated passing report; report presence alone is not overall run success.
Without a normal validated terminal, parent failures still have `report=None`
and retain only validated progress. Pre-exchange setup/qualification/admission refusal
raises sanitized `NativeTestSetupError`, not a fictional worker crash; malformed
exchange traffic becomes protocol_error. Invalid input raises before launch.
Close always runs. Control flow is recorded in `last_result` before propagation;
cleanup cannot replace a primary exception/control flow. Unconfirmed cleanup
retains backend, private root and owning TemporaryDirectory objects, sets
`cleanup_failed` and blocks replacement through the shared registry. Without a
primary exception, it raises `NativeTestCleanupError` rather than returning even
an observed passing/failed report; `last_result` remains diagnostic evidence.

Each job uses two sequential qualification probes plus one worker. At the tested
64 MiB setting the control cap is 192 MiB and probes touch 96 MiB; these are
per-process budgets, not aggregate host containment. One observed qualified
passing call including cleanup took 0.365 seconds on the operator host, not a
latency guarantee. Existing per-child close has its own two-second grace;
filesystem/kernel stalls are not hard real-time bounded. Best-effort cleanup is
not full descendant containment. Private configuration and service adaptation
are described below; MCP transport hardening and application activation remain
future work.

Parent acceptance for this private slice: the required isolated native/legacy
selection passed **469 tests in 26.43s, no skips**. Full suite: **2008 passed,
6 documented baseline failures, 1 skipped, 7 warnings in 62.32s**—not a full-suite
pass. The baseline regex, readiness subprocess-import and four user listing
failures were not fixed; six source-module collection warnings and the existing
Pydantic warning were reported. See the MCP execution plan for exact evidence
and the two reviewed regression fixes; no MCP integration/benchmark claim.

### Private public-test service prerequisite (Task 4)

`mbpp.server_config.MBPPServerConfig` fixes public test sources, native settings
and the same-host task deadline as detached startup data. Secure file helpers
publish/load an exact bounded private configuration, not executable source.
`mbpp.testing.PublicTestRunner` admits one synchronous candidate at a time and
uses a fresh private native owner per call; it does not connect to MCP or start
a server. The settings/configuration file stay outside candidate authority.

Its immutable layered outcome keeps overall native status/supervision diagnostics
separate from a normal or partial `MBPPTestReport`. Verified success requires
an overall pass and a nonempty passing normal terminal. Finalization timeout or
cancellation preserves validated terminal evidence without converting it to
success or inventing unexecuted tests. Canonical compact UTF-8 result JSON is
bounded to 65,536 bytes including metadata/escaping, with explicit text-only
truncation; this is not an SDK envelope/framing bound. Setup/cleanup/busy/input
errors and control flow remain explicit, not false candidate-test failures.

Parent isolated service selection: **549 passed in 10.88s**. Subsequent full
suite: **2230 passed, the same 6 documented baseline failures, 1 skipped,
7 warnings in 71.87s**—not a full-suite pass. No application MCP activation or
benchmark result is claimed. See the MCP design/plan for exact contracts,
review evidence and the still-closed external-transport hardening gate.
