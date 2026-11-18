# Native macOS memory adapter implementation plan

> **For execution:** Use the executing-plans and test-driven-development skills task by task. Continue on `feat/agentsmith-sandbox`; do not create a worktree or touch the user's listing-test edits.

**Goal:** Add a tested, stdlib-only spawn-memory attribute adapter without enabling native worker execution.

**Architecture:** Directly spawn an isolated trusted Python bootstrap with active and inactive fatal physical-footprint limits, then self-apply Seatbelt without exec. This plan implements only attribute preparation; actual enforcement qualification, confinement, spawning, and supervision remain separate gates.

**Tech Stack:** Python 3.10, ctypes, macOS libSystem, pytest. No new dependencies or privileges.

---

## Approved design (2026-11-18)

The user approved physical-footprint MiB semantics for the worker and its threads,
including interpreter/bootstrap overhead. This is kernel kill-on-exceed, not RSS,
a virtual-memory ceiling, or a zero-overshoot guarantee. Direct spawn precedes
self-confinement; no generated code is received/compiled/executed before confinement
and enforcement checks. Later exec/fork/spawn must be denied. Unsupported or
unverified enforcement refuses startup, without monitoring/unconfined fallback.
Only confirmed kernel exit reasons authorize a `memory_limit` result. No helper,
install, service change, or push is authorized.

Alternatives: sandbox-exec wrapping is rejected because probes lost the limit at
exec; polling is not strict enforcement. A privileged helper is not needed by the
observed candidate and is not authorized. Private/deprecated APIs need runtime
qualification, not broad macOS compatibility claims.

## Task 1: Record approval and revise Task 4

Files: this plan; `docs/plans/2026-11-12-macos-python-sandbox-design.md`;
`docs/plans/2026-11-12-macos-python-sandbox.md`.

1. Record approval, bootstrap ordering and strict refusal.
2. Keep persistent authority comparison and final-answer semantics unresolved.
3. Keep public/native execution disabled; do not describe attributes as proof.
4. Inspect diff, stage only these paths, inspect cached diff/check, commit
   `docs: approve native sandbox memory architecture`.

## Task 2: Test and implement attribute preparation

Create `student/tests/sandbox/test_native_memory.py` and
`student/src/agent_smith/sandbox/native_memory.py`.

1. Write tests importing `memory_spawn_attributes` and `NativeMemoryError`.
   Fake only the foreign library boundary; test exact signatures and call order,
   flags 0x0c, priority -1, equal active/inactive limits, and unchanged MiB values.
2. Reject non-exact integers, nonpositive limits, and values over 1048576 before
   loading native code. Reject unsupported OS/machine/ABI and missing symbols.
3. Test init/set/destroy errors using returned errno, not ambient ctypes errno;
   never destroy an uninitialized handle. Always destroy after successful init,
   including body failures/interrupts. Cleanup failures must preserve the primary
   exception and remain observable through chaining.
4. Run from `student/`:
   `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/sandbox/test_native_memory.py`
   and observe the missing-module failure before implementation.
5. Implement context-managed opaque attributes. Signature:
   `int posix_spawnattr_setjetsam_ext(void **, short, int, int, int)`;
   init/destroy take `void **` and return int. Bind all signatures before init.
   Yield the opaque `c_void_p` handle only during the context. This is a trusted
   parent seam, not a launcher or enforcement check. Gate initially to Darwin
   arm64, pointer=8, short=2, int=4; this ABI gate is not OS qualification.
6. Run tests green, including a native init/set/destroy-only smoke test on that
   ABI (no allocation flood or application launch). Add foundational regressions.
7. Inspect diff, stage explicit files, inspect cached diff/check, commit
   `feat: prepare fatal macOS worker memory attributes` with accurate docs.

Source: pinned XNU commit `f6217f891ac0bb64f3d375211650a4c1ff8ca1ea`,
`libsyscall/wrappers/spawn/spawn_private.h`, `posix_spawn.c`, and
`bsd/sys/spawn_internal.h`; local SDK spawn.h defines posix_spawnattr_t as void*.
Fatal flags are 0x04/0x08, and limits are signed int MiB. Setter success only
stores attributes: it does not demonstrate live enforcement.

## Execution checkpoint

- Task 1 committed as `8e8956f`.
- Task 2: expected missing-adapter import failure observed before implementation;
  adapter/foundations isolated suite: 321 passed. Adapter/existing native chat
  policy/process isolated regressions: 372 passed. Counts overlap.
- Native attribute-only smoke passed; no new worker or live enforcement claim.
- Independent read-only source review found no issues; reviewer ran no tests.
- Full suite timed out without output after 120 seconds; LiteLLM __init__.py is
  dataless per metadata. No hydration/install performed. Historical failures have
  not been rerun to completion. User listing-test edits remain untouched.

## Later slices (not enabled by this adapter)

- Resolve identity-aware authority snapshots and final-answer semantics before
  enabling generated execution; retain original Task 4 gates.
- Native direct spawn with descriptor/actions cleanup, isolated staged bootstrap,
  self-applied dedicated Seatbelt with no fork/exec grants, actual OS-denial checks.
- Bounded uncapped/capped controls; kernel reason before reaping; sustained/threaded
  allocations and attempted limit removal. Define repeatable qualification and
  unsupported-host refusal. No worker claim or API return code is sufficient.
- Persistent supervision, memory_limit parent-only status, state loss/partial output,
  then persistent execution/CLI, independent review and regression matrix.

No full descendant-containment claim. Existing chat launch/approvals are unchanged.
