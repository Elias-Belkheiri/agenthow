# Sandbox continuation handoff — 2026-11-17

## Start here

Continue in `/Users/Elias/Desktop/AgentHoe` on `feat/agentsmith-sandbox`.
Read `AGENTS.md`, this handoff, and the linked design/contract before editing.
The user asked to save remaining work for a new session, not to implement more
application behavior during this documentation step.

**Current state: foundations implemented; no new native worker or `uv run sandbox`
entry point. A viable memory-enforcement combination was demonstrated in temporary
probes, but has NOT been integrated or approved as the final architecture.**

References:

- [Sandbox design](2026-11-12-macos-python-sandbox-design.md).
- [Original implementation plan and checkpoint](2026-11-12-macos-python-sandbox.md).
- [Implemented foundation contract](../specs/0004-macos-python-sandbox.md).
- [Existing chat security contract](../specs/0003-seatbelt-workspace-tools.md).

This handoff supersedes the earlier assumption that a privileged helper is the
next necessary RAM investigation. It does not turn a prototype into a production
security guarantee or erase the remaining gates in the older documents.

## Scope and decisions

- Native macOS now; Linux later.
- MCP explicitly deferred: no clients, servers, discovery, wrappers, resources,
  prompts, or MCP-derived documentation in this milestone.
- User chose strict memory enforcement, not silent best-effort monitoring.
- User chose a **worker-only memory budget, including threads**, with child
  process creation prohibited. Parent/controller and future MCP servers are outside
  that budget. Do not broaden this into an aggregate process-tree claim.
- Existing chat tools, exact shell approvals, fail-closed admission and security
  scope must remain unchanged.
- Source research and bounded same-user feasibility probes were authorized. No
  sudo, privileged helper installation, dependency installation/upgrades, or global
  setting/service changes were performed by the agent.
- The final proposed bootstrap architecture below was presented; the user then
  requested this handoff instead of approving it. Confirm/adopt the design before
  production implementation; do not infer privileged-helper or limited-mode approval.

## Committed foundations

- `b6ef97e` — planning/design.
- `a681fc5` — strict Pydantic `SandboxConfig` and bounded JSON loader.
- `96a234b` — stdlib framed data protocol, cumulative output/wire/event bounds,
  safe exit-code representation, permanently poisoned collectors after fatal errors.
- `8bec9f2` — injected-backend session lifecycle, with no native/default backend.

Code:

- `student/src/agent_smith/sandbox/config.py`
- `student/src/agent_smith/sandbox/protocol.py`
- `student/src/agent_smith/sandbox/session.py`
- Corresponding `student/tests/sandbox/test_{config,protocol,session}.py`.

Independent source reviews found issues; all accepted findings were reproduced
with red tests, corrected and re-reviewed. Reviewers did not execute the tests.
The parent did. There is no application memory API/launcher implementation yet.

The older `sandbox/executor.py` / `worker.py` remain a separate restricted-Python
legacy path; do not treat them as hardened or silently use them as fallback.
The existing chat `SeatbeltBackend` uses sandbox-exec and is not the new launcher.

## Do not touch the user's pending changes

At handoff the only pre-existing user modifications were:

- `student/tests/tools/test_files.py`
- `student/tests/tools/test_workspace.py`

Do not stage, overwrite, reset or opportunistically fix them. Inspect status again
in the next session rather than assuming it has stayed unchanged.

## RAM investigation: verified observations

Host: macOS 26.6.2, ARM64; Python 3.10.19. Kernel observed:
`Darwin 25.6.0`, `xnu-12377.161.14~5/RELEASE_ARM64_T6000`.
These are single-host observations, not compatibility certification.

### Earlier unsuccessful candidates

- Seatbelt profiles have no RAM-budget setting; Linux cgroups are not native macOS.
- `RLIMIT_AS` at 64 MiB / 512 MiB / 2 GiB was rejected because Python's initial
  virtual address space was about 415 GiB. Existing virtual size + 32 MiB was
  accepted and blocked allocations, but it is an address-space limit, not RAM.
- A same-user `task_set_phys_footprint_limit()` call returned KERN_NO_ACCESS (8).
  Do not copy the legacy worker's silent swallowing of setrlimit errors.

### Working spawn-time candidate

Apple's private `posix_spawnattr_setjetsam_ext()` accepts active/inactive limits
in **MiB**. The tested flags were:

- `POSIX_SPAWN_JETSAM_MEMLIMIT_ACTIVE_FATAL = 0x04`
- `POSIX_SPAWN_JETSAM_MEMLIMIT_INACTIVE_FATAL = 0x08`
- Both limits set to the same positive value; priority `-1` (default alias).

Python stdlib ctypes called the system API; no external security package, compiled
helper or privilege elevation was used. The setter's success alone was NOT taken
as enforcement evidence.

Bounded fixed-code children retained/touched up to 96 MiB of allocations. Parent
watchdogs limited time/output. An uncapped direct Python spawn completed; direct
spawns capped at 32/64 MiB died with SIGKILL and, crucially, the parent's
`proc_pidinfo` exit-reason query reported:

- namespace `1` = `OS_REASON_JETSAM`
- code `7` = `JETSAM_REASON_MEMORY_PERPROCESSLIMIT`
- returned basic-info size 24 bytes, errno 0.

The parent did not kill those limited children. Child `task_info(TASK_VM_INFO)`
observations distinguished physical footprint from resident size.

### Critical negative result: exec loses the budget

**Do not launch `sandbox-exec` with memory attributes and assume Python inherits
the effective limit.** On this host, both 32/64 MiB wrapper-launched cases completed
all 96 MiB of allocations under Seatbelt. A direct-spawn Python control that
exec-replaced itself also completed above the requested 64 MiB budget.

This isolates the exec transition as the observed failure mode; it is not proof
of the exact kernel reset mechanism or of behavior on all macOS releases.
It rules out blindly reusing the current chat launch chain for strict memory.

### Successful combined memory + confinement probe

Sequence tested:

1. Directly spawn the fixed trusted Python bootstrap with fatal memory attributes.
2. In that same process, apply a parameterized Seatbelt profile using
   `sandbox_init_with_parameters()` via ctypes, **without another exec**.
3. The dedicated profile has default deny, narrow runtime/fixture file grants,
   and **no process-exec or process-fork grants**.
4. Run fixed probe code only after self-confinement succeeds.

Observed under this combined sequence:

- Self-confinement API succeeded for all three cases.
- Allowed fixture read succeeded; an existing outside fixture was denied EPERM.
- `fork`, `execve`, and network attempts were denied EPERM.
- Attempt to remove the footprint limit returned KERN_NO_ACCESS (8).
- Uncapped control completed 96 MiB, exit 0.
- 64 MiB case: SIGKILL, Jetsam namespace 1 / code 7; last reported allocation
  52 MiB, physical footprint 63,980,000 bytes.
- 32 MiB case: SIGKILL, same confirmed reason; last reported allocation
  20 MiB, physical footprint 32,096,736 bytes.

Those samples precede death; they are not exact termination footprints or proof
of zero overshoot. All probes ran as UID 501, not root.

## Proposed RAM contract and bootstrap architecture (not yet production-approved)

- Interpret `max_memory_mb` explicitly as a kernel **physical-footprint MiB**
  budget for the worker and its threads, including interpreter/bootstrap overhead.
  It is not RSS, virtual address space, available host memory, or a strict
  never-exceed-by-one-byte allocation ceiling. Kernel kill-on-exceed is the tested
  enforcement behavior, not a userspace memory polling loop.
- Trusted parent admits roots and stages immutable trusted source, chooses limits,
  creates bounded IPC, and directly spawns isolated Python with native attributes.
- Worker environment is minimal; no credentials, user startup hooks, or provider
  initialization. No generated Python is received/executed before confinement
  setup and the agreed actual-enforcement checks complete.
- Bootstrap applies the dedicated Python Seatbelt policy in the already-running
  process. Deny all later exec/fork/process-spawn paths; changing the executable
  image is a demonstrated limit-loss risk. Do not widen existing chat permissions.
- Unsupported API/ABI/platform, rejected attributes, ineffective confinement or
  unverified enforcement refuses startup. No unconfined or monitoring fallback.
- Parent classifies `memory_limit` only from a confirmed kernel reason. Unknown
  SIGKILL remains a crash/unknown termination, never guessed to be an OOM event.
- On confirmed memory death preserve bounded partial output, invalidate namespace,
  reap safely, report state loss and never replay mutations. A new request requires
  fresh admitted setup. Existing best-effort/trusted-local limitations remain;
  no full descendant containment or arbitrary-host resistance claim.

Potential risk needing review: trusted Python runs before self-confinement. This
must be a fixed staged bootstrap with isolated imports, immutable source,
sanitized environment/descriptors and no user-code parsing/compilation. The memory
limit is already present at spawn. READY must not precede confinement/probes.

Both spawn attributes and self-applied Seatbelt interfaces are private/deprecated.
Runtime capability detection and real enforcement tests are mandatory; this is
not a supported-public-API portability guarantee.

## Source evidence and ABI pointers

Upstream XNU reviewed at commit
`f6217f891ac0bb64f3d375211650a4c1ff8ca1ea` (not asserted to match the running kernel):

- [Spawn API declaration](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/libsyscall/wrappers/spawn/spawn_private.h)
- [Attribute setter](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/libsyscall/wrappers/spawn/posix_spawn.c)
- [Spawn flags](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/sys/spawn_internal.h)
- [Kernel exec handling](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/kern/kern_exec.c)
- [Memory-limit enforcement](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/kern/kern_memorystatus.c)
- [Task footprint accounting](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/osfmk/kern/task.c)
- [Exit reason data](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/sys/proc_info_private.h)
- [Kernel exit-reason lookup](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/kern/proc_info.c)

The SDK `sandbox.h` explicitly deprecates sandbox_init interfaces. The private
parameterized signature was checked against Chromium's
[sandbox/mac/seatbelt.cc](https://chromium.googlesource.com/chromium/src/+/lkgr/sandbox/mac/seatbelt.cc).
Prototype signature: `(const char *, uint64_t, const char *const[], char **)`;
parameters are alternating names/values followed by NULL, not one string.

Parent exit diagnosis used `proc_pidinfo(pid, 25, 0, buffer, size)` for
PROC_PIDEXITREASONBASICINFO. Basic-info structure is packed, fields uint32 namespace,
uint64 code, uint64 flags, uint32 reason-buffer-size (24 bytes). Query **before
reaping**: kqueue NOTE_EXIT observes exit while the owned child reserves its PID;
then query reason, drain bounded available output, and waitpid. Do not signal a
PID after reaping or confuse permission/lookup failure with confirmed memory death.

## Temporary probe artifacts (optional, may disappear)

Do not depend on these surviving a session/reboot and do not commit them as
application code or raw session artifacts. The durable findings are above.

- `/tmp/agenthoe-ram-spawn-probe.py` and `...-results.json`: first direct-spawn comparison.
- `/tmp/agenthoe-ram-spawn-probe-v2.py` and `...-v2-results.json`: footprint/reason,
  sandbox-exec chain, and exec replacement comparisons.
- `/tmp/agenthoe-ram-reexec-control.json`: direct unconfined exec replacement.
- `/tmp/agenthoe-ram-self-seatbelt-probe.py` and
  `/tmp/agenthoe-ram-self-seatbelt-results.json`: successful combined sequence.
- `/tmp/agenthoe-ram-*`: pinned source extracts fetched during research.

Prototype result field `confined=false` in the self-seatbelt case means the outer
sandbox-exec wrapper was not used; `self_applied_seatbelt=true` plus setup/denial
observations establish which path was actually tested. Do not misread that field
as the successful case having run without confinement.

## Remaining work, in order

1. **Approve/finalize the design.** Confirm physical-footprint MiB semantics,
   spawn-then-self-confine ordering and fail-closed OS support. Research found a
   candidate; there is no approved implementation plan for it yet. No helper is
   needed by observed probes; do not install one by assumption.
2. **Revise Task 4 and execution design.** Replace the sandbox-exec launch assumption
   for the new worker, document bootstrap trust/readiness, and define a reproducible
   enforcement qualification strategy. An API symbol/return code or worker claim
   alone is not evidence of an effective live budget.
3. **Settle the other existing gates.** Define identity-aware comparison of admitted
   authority across submissions (not path/profile-text equality), and final_answer
   string/repeated-call/subsequent-error semantics. Do not silently choose legacy
   last-wins coercion. Memory feasibility does not resolve these gates.
4. **Plan/test a stdlib native-memory/spawn adapter.** Suggested seam: a separate
   macOS-specific module and tests, no changes to chat's one-shot launch contract.
   Validate exact ctypes signatures/widths, signed bounds, both fatal flags,
   positive MiB values, cleanup of attributes/actions/descriptors and every error
   path. Make platform/ABI support explicit. Do not copy prototypes into production
   without regression tests and review.
5. **Add the dedicated worker policy/bootstrap.** Multi-directory admission,
   protected credentials/runtime separation, no exec/fork grants, trusted staged
   source and controlled imports. Test actual fork/posix_spawn/exec denial, allowed
   file access and outside/network denial, not only Python import guards.
6. **Implement persistent supervision.** Direct spawn, bounded incremental IPC,
   setup/readiness probes, cancellation/deadlines, safe exit observation and reason
   lookup, strict reset/state-loss behavior. Very small limits may kill bootstrap:
   report/refuse; never silently raise the configured budget to get startup working.
7. **Extend parent failure results for memory death.** Add `memory_limit` consistently
   to parent-side failure construction/session transitions; keep worker message
   schemas unable to assert parent-authoritative death reasons. Test partial output,
   unknown SIGKILL, reason-query failure, no replay and fresh restart.
8. **Implement persistent Python execution and multiline REPL.** Completeness
   compilation belongs inside the supervised worker, never the trusted parent.
   Wire package script `sandbox` so `uv run sandbox [config.json]` becomes real.
   Preserve controlled builtins/imports, namespace state, explicit feedback,
   final_answer and correct interrupt/exit propagation. No MCP in this milestone.
9. **Independent review, real regression matrix, docs and commits.** Tests first;
   bounded native memory controls, kernel reason verification, no privilege changes,
   actual confinement, sustained/threaded allocations and attempted limit removal.
   Run affected suites/full suite and record unrelated failures honestly. Update
   public contract/README to reflect only implemented and verified behavior. Commit
   coherent verified slices; do not push without publication permission.

## Last application verification (historical, not rerun for this handoff)

From `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_config.py tests/sandbox/test_protocol.py \
  tests/sandbox/test_session.py tests/test_contracts.py tests/loop/test_runner.py
```

Observed **284 passed**. Full `.venv/bin/python -m pytest -q` completed with
**1042 passed, 6 failed, 1 skipped, 1 warning**. Failures:

- Documented legacy `test_re_module` double-escaped regex fixture.
- Four cases in the two user-modified listing test files listed above.
- `test_readiness_module_does_not_import_sdk`: child interpreter could not import
  the package; the single test passed with per-command `PYTHONPATH="$PWD/src"`.

These are not a full-suite pass. Warning: provider SDK Pydantic ReadOnly qualifier.
Skip: legacy macOS RLIMIT_AS memory test. No live provider validation claimed.

Cloud-evicted files previously blocked pytest imports and Git content review.
The user disabled Desktop iCloud sync and restored the checkout. If operations
stall again, diagnose metadata/import availability without reinstalling packages,
changing services, discarding work or claiming stalled tests passed.

## Suggested next-session prompt

> Read AGENTS.md and docs/plans/2026-11-17-sandbox-session-handoff.md. Continue the
> macOS-only sandbox work on feat/agentsmith-sandbox. Foundations are committed;
> RAM probes found direct spawn with fatal footprint attributes followed by
> self-applied Seatbelt works on this host, while exec/sandbox-exec loses the cap.
> Finalize/approve that design and update the implementation plan before coding.
> Keep MCP deferred, preserve my listing-test edits and existing chat security,
> use test-first implementation and independent review, and do not install or push.
