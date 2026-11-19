# Persistent Python admission implementation plan

> **For execution:** Use executing-plans and test-driven-development. Continue on `feat/agentsmith-sandbox`; preserve the user's listing-test edits. No install, push, privileged helper or public native startup.

**Goal:** Implement multi-directory Python-worker admission, identity-aware revalidation and a dedicated no-fork/no-exec profile.

**Architecture:** Trusted parent admission rescans all writable roots before each submission. Immutable launch authority contains canonical role/path sets plus identity metadata for critical roots, protected targets and ancestry. Any changed/indeterminate authority refuses the request; only a later fresh worker may continue, with no replay.

**Tech Stack:** Python 3.10 stdlib, existing metadata-only admission and Seatbelt compiler, pytest. Native tests use fixed probe code, never generated code.

---

## Approved decision and mechanics

The user approved rechecking before every submission, refusing changed root or
protected-target identities/ancestry, and requiring a fresh worker without replay.
Ordinary file editing does not itself require a reset. Equality of path strings
or profile text is insufficient. Cache-only admission is rejected; restarting
unconditionally would discard useful namespace state on every request.

- Multiple disjoint configured writable roots, plus explicit private scratch;
  interpreter/staging are separately admitted read-only runtime roots.
- Preserve existing root, credential, .git, symlink, hardlink, overlap and
  indeterminate-metadata refusals. Reuse metadata helpers, not chat's launch chain.
- Snapshot critical paths and all lexical ancestors with lstat identity
  (device/inode/type), owner/group/mode and symlink text. Follow critical symlinks
  into canonical target paths and include their ancestry/identities too.
- Explicitly admitted missing protected suffixes use absence records and existing
  parent ancestry; permission errors, loops and non-directory ancestry refuse.
  Newly appearing/disappearing/replaced targets differ. Preserve canonical role
  lists and deny-target/protected-unlink sets as authority, not just identities.
- Do not fingerprint ordinary file contents, directory mtime/size, or every
  ordinary descendant inode: normal writes/new files should keep authority stable.
  The entire writable tree is nevertheless freshly scanned for hardlinks and
  protected aliases on each revalidation.
- revalidate_python_policy(launch) re-admits the original requested spellings,
  compares against launch authority, and raises on drift. It never updates the
  launch snapshot, kills/restarts a worker or resends code itself. The existing
  session port already invalidates on admission failure; native integration later
  must use this seam and perform best-effort cleanup.
- Dedicated default-deny profile has no process-fork/process-exec grants; does
  not change chat approvals/launch. Parameters, never raw path interpolation.
  Share only the protected-path rule renderer with chat, with regression tests.

This is trusted-local admission filtering, not race-proof isolation, recursive
runtime immutability verification, full descendant containment, or proof of RAM
enforcement. Host cooperation and immutable staged/runtime source remain required.
Very conservative critical ancestry/permission changes may force restart.

## Task 1: Record approval and revise Task 4

Update this plan and original design/Task 4; commit only reviewed planning files
as `docs: define persistent Python authority revalidation`.

## Task 2: Tests first

Create `student/tests/sandbox/test_python_policy.py`.

1. Fixtures: two writable roots, scratch, runtime and outside under temporary roots.
2. Test zero/multiple directories; parameterization; immutable snapshot; no fork/exec
   grants; runtime read-only; overlap/broad/missing/credential root refusals.
3. Revalidate normal writes/new files successfully. Keep replaced nodes alive by
   rename to avoid inode reuse in fixtures. Test same-path replaced root/runtime/
   protected target and parent; root symlink retarget; newly added protected nodes;
   missing gcloud suffix appearance; existing external protected file replacement.
4. Hardlinks in every writable root; fresh scans; metadata errors; protected aliases
   across configured roots; protected directory aliases outside scanned roots.
5. Add a Darwin-only subprocess probe applying the dedicated profile inside fixed
   isolated Python via sandbox_init_with_parameters (no exec after confinement).
   Check allowed writes, outside/runtime/credential/.git/network/process denials;
   use existing disposable fixtures only and bounded subprocess time/output.
6. Run isolated test_python_policy.py and observe missing-module red before code.

## Task 3: Implement

Create `student/src/agent_smith/sandbox/python_policy.py` with immutable
PythonPolicy, admit_python_policy and revalidate_python_policy. Reuse private
metadata helpers from workspace_policy.py without changing that module's chat
behavior. Store original requested spellings for fresh resolution and explicit
canonical authority/identity evidence. Any metadata failure refuses admission.

Minimally extract the protection-rule renderer in
`student/src/agent_smith/sandbox/seatbelt.py` for reuse. Keep the existing chat
profile byte-for-byte equivalent. Dedicated Python base profile keeps narrow
system runtime/sysctl/dev-null rules, never fork/exec grants.

Run from student/:
`PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/sandbox/test_python_policy.py tests/sandbox/test_workspace_policy.py tests/sandbox/test_seatbelt_integration.py tests/sandbox/test_process.py`
Then foundation/final-answer/native-memory regressions. Label both isolated.
Full suite remains blocked by dataless LiteLLM; no hydration/install.

## Task 4: Review, document, commit

Independent read-only review; reproduce accepted defects with red tests, fix and
rerun affected suites. Update docs/specs/0004-macos-python-sandbox.md and this plan
with evidence and limits. Inspect working/staged diffs and staged whitespace,
stage explicit relevant paths only, commit as
`feat: admit and revalidate persistent Python worker authority`.

## Execution checkpoint

- Planning approval committed as `34284de`.
- Missing-module red observed before implementation. Two additional regressions
  reproduced vanished required nodes being treated as optional; corrected with
  explicit missing-target evidence from the shared closure. Chat output unchanged.
- Isolated Python-policy/workspace-policy/native-Seatbelt/process: 369 passed.
- Overlapping policy/foundations/final-answer/native-memory/contracts/legacy-loop:
  391 passed. Includes fixed native self-confinement and fake-session drift tests.
- Final consolidated invocation of both sets: 726 passed in 8.78s (actual unique
  invocation count, not a sum). Includes the frozen chat-rendering digest.
- Independent read-only source review succeeded after fetch-failure retries:
  no issues found; reviewer ran no tests. Parent compared old/new chat rendering
  for ordinary/protected fixtures: exact text/parameter match. Frozen ordinary
  text digest retained as a regression.
- LiteLLM metadata remains dataless; full suite not rerun after the prior timeout.
  No hydration/install, service change or push. User listing-test edits untouched.

Native worker, RAM qualification, supervision and CLI remain disabled/pending.
