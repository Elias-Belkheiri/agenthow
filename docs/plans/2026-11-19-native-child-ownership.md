# Native direct-spawn child ownership implementation plan

> **For execution:** Use executing-plans and test-driven-development. Work directly on `feat/agentsmith-sandbox`; preserve user tools-test edits. No installs, privilege changes, services or push.

**Goal:** Directly spawn an admitted trusted Python bootstrap with fatal memory attributes, bounded cleanup, unreaped exit observation and kernel exit diagnosis.

**Architecture:** The parent passes only fixed isolated interpreter/bootstrap argv, a minimal environment and three explicit pipe mappings through Darwin posix_spawn. An owned-child object exposes nonblocking streams and kqueue exit observation, queries the kernel before reaping, and never signals after reaping. No native session factory, user-code execution or public CLI is enabled.

**Tech Stack:** Python 3.10 stdlib ctypes/fcntl/select, existing native-memory and Python-policy modules, pytest. Darwin arm64 ABI only; private APIs require qualification.

---

## Design within the approved architecture

This follows the approved direct-spawn-then-self-confine design, not a new startup
policy. Reusing sandbox-exec is rejected because exec lost the cap in prior probes;
subprocess.Popen cannot apply the tested fatal spawn attributes. No helper or
monitoring fallback is introduced.

- Freshly revalidate a parent-owned PythonPolicy before spawn. Bootstrap and the
  resolved current interpreter must be regular files inside admitted read-only
  runtime roots. Only fixed trusted source may run before self-confinement.
- argv is exactly isolated Python `-I -S -B bootstrap`; no shell, -c model source,
  inherited environment or provider initialization. Cwd/HOME/TMPDIR are scratch;
  PATH=/usr/bin:/bin and LC_ALL=C. No arbitrary user/provider env arguments.
- Use SETSID=0x0400 and CLOEXEC_DEFAULT=0x4000, explicit stdin/stdout/stderr dup2
  actions, and close-on-exec pipes. Normalize source fds above 2 even when parent
  stdio was closed. No child exec after bootstrap starts is implied or allowed.
- Bind complete ctypes signatures before resource allocation. Detect required
  libSystem/libproc symbols and ABI. Check each returned errno, destroy initialized
  attrs/actions on every path, preserve primary failures through cleanup failures.
- kqueue NOTE_EXIT observes without reaping; ESRCH when registering an owned exited
  child also permits exit observation. Only after exit observation query packed
  24-byte PROC_PIDEXITREASONBASICINFO with proc_pidinfo(pid,25,0,...).
- Unknown/failed/short reason queries remain unknown. Only SIGKILL plus namespace=1,
  code=7 establishes per-process memory death. A SIGKILL alone is not OOM evidence.
- Best-effort process-group kill precedes reap, including normal-exit cleanup.
  No signal or diagnosis after reap. One exclusive owner; unrelated reapers must
  not reap these children. No descendant-containment or hard real-time syscall claim.
- close attempts termination/exit observation for at most two seconds. If it cannot
  confirm exit, raise a cleanup error retaining the owned-child reference so a
  caller can retry; never pretend cleanup/reap succeeded or signal a recycled PID.
- The future backend must drain bounded output and implement request deadlines,
  cancellation and readiness checks. This low-level ownership layer does not do
  exchange buffering or treat worker output as authoritative.

## Task 1: Record plan

Review/commit this plan as `docs: plan direct-spawn child ownership`.

## Task 2: Tests first

Create student/tests/sandbox/test_native_spawn.py. Test packed ABI/errno semantics,
positive-only bounded memory inputs, missing capabilities, file-action/attr/pipe
cleanup errors, default-close descriptor policy, minimal fixed argv/environment,
nonblocking parent streams, observation-before-reason-before-reap ordering, unknown
SIGKILL and wrong/short/unavailable reason queries, idempotence/no post-reap signals.
Watch the missing-module red test before implementation.

Native fixtures use only staged fixed code in disposable roots. Readiness and
output collection are bounded in the test harness. Verify actual isolated startup,
no inherited credential marker or inheritable fd, scratch cwd, normal and forced
exit ownership. Compare 256 MiB control with 32/64 MiB children retaining at most
96 MiB touched allocations, also under the admitted self-applied policy. Confirm
kernel memory reason before reaping and bounded partial output. These are tests,
not automatically installed production qualification or public startup.

## Task 3: Implement ownership seam

Create student/src/agent_smith/sandbox/native_spawn.py. Add spawn_bootstrap context
manager, owned-child streams/exit observation/finish/close, immutable NativeExit
with confirmed memory_limit property, and explicit cleanup timeout ownership.
Reuse memory_spawn_attributes, fresh revalidation and dedicated profile admission;
do not modify chat launcher. Keep file-action cleanup/error handling local.

Run from student/:
`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/sandbox/test_native_spawn.py`
Then the consolidated isolated foundation/policy/chat/process matrix documented in
spec 0004, adding test_native_spawn.py. The prior full-suite blocker was dataless
LiteLLM; inspect current metadata and label actual full-suite results accurately.

## Task 4: Independent review and commit

Read-only independent review of ABI, descriptor ownership, cleanup, exit ordering
and test evidence. Reproduce/fix accepted findings with regression tests, rerun.
Update docs/specs/0004-macos-python-sandbox.md and this checkpoint. Inspect working
and cached diffs, stage explicit relevant paths, cached whitespace check, commit
`feat: own direct-spawn Python bootstrap children`.

## Execution checkpoint

- Plan committed as `d7cbdee`; missing-module red test observed before code.
- Added cleanup-skip regression red before fixing all-resource cleanup attempts.
- Independent source review found a spawn-to-owner interrupt handoff orphan risk.
  Reproduced with real successful spawn followed immediately by KeyboardInterrupt;
  fixed using a persistent zero-initialized PID slot and cleanup-only ownership
  recovery. Three native KeyboardInterrupt/SystemExit/RuntimeError cases pass.
  Pinned XNU kern_exec.c confirms PID publication is on its error==0 path; this
  is a gated Darwin assumption, not an arbitrary-platform PID guarantee.
- Follow-up independent read-only review found the P1 resolved and no remaining
  blockers. Reviewer did not run tests.
- Focused ownership tests: 55 passed, including native minimal-env/fd checks,
  postspawn destroy failure, interrupts and kernel-confirmed self-confined 32/64 MiB
  deaths against a 256 MiB control completing 96 MiB touched allocations. These are
  fixed bounded probes, not enabled production startup qualification.
- Final consolidated isolated matrix: 781 passed in 9.29s, not a full-suite pass.
- LiteLLM was no longer dataless on metadata inspection. Full standard suite now
  completed after the fix: 1204 passed, 6 failed, 1 skipped, 1 warning in 27.10s.
  Same historical failures: legacy regex fixture; readiness subprocess cannot
  import local package without per-command PYTHONPATH; four cases in the two
  user-modified tools tests. Those files were not changed/staged. SDK Pydantic
  ReadOnly warning and legacy macOS RLIMIT_AS skip remain.
- No install/hydration/service changes or pushes. Chat launch/approvals unchanged.

## Remaining integration

Trusted staged self-confinement bootstrap/readiness protocol, repeatable production
memory qualification (including sustained/threaded allocation/limit-removal),
persistent native session supervision, parent-only memory_limit outcomes, Python
execution and multiline CLI. No READY or generated compilation before confinement
and qualification. MCP/Linux still deferred.
