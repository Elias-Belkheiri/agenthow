# Standalone sandbox final-answer implementation plan

> **For execution:** Use executing-plans and test-driven-development task by task. Continue on `feat/agentsmith-sandbox`; preserve the user's listing-test edits. No install, push or native execution enablement.

**Goal:** Implement the approved final-answer semantics as an isolated worker helper and parent-side data validation.

**Architecture:** Each future worker submission owns a fresh callable capture. It validates one bounded string without coercion and publishes it only after successful execution. Protocol and injected-backend validation independently reject failed results carrying an answer; no parent executes submitted code.

**Tech Stack:** Python 3.10 stdlib, existing bounded protocol, pytest.

---

## Approved design

The user approved on 2026-11-18:

- Accept only strings up to 65536 UTF-8 bytes, with no automatic conversion.
- One successful capture per submission. A second call raises an ordinary error
  without replacing the first answer. If code catches that error and otherwise
  completes, the first answer remains; no last-wins behavior.
- Invalid types/encoding/size raise ordinary errors without capturing an answer.
  Empty strings are valid; no answer is represented by None, not an empty string.
- Any uncaught later execution error suppresses the answer; existing namespace
  and filesystem changes are not rolled back. Timeout, crash and control flow
  likewise cannot publish an answer.
- final_answer captures but does not stop execution. The REPL displays the answer
  and remains open; this helper does not implement that REPL or launch a worker.

Use exact builtin str, rejecting subclasses so validation cannot invoke overridden
encoding/coercion methods. Per-submission helper finalization seals and clears its
capture; saved references cannot affect a later request. This is interface hygiene,
not isolation from CPython introspection or proof that worker output is correct.

Legacy MBPP final_answer behavior remains untouched. Identity-aware admission,
worker confinement, memory qualification and public startup remain gated.

## Task 1: Record the decision

Update this plan and the original design/Task 4. Review diff and commit only the
planning files as `docs: define standalone sandbox final-answer behavior`.

## Task 2: Test before implementation

Create `student/tests/sandbox/test_final_answer.py`.
Modify `student/tests/sandbox/test_protocol.py` and `test_session.py`.

1. Write helper tests for empty/ASCII/Unicode exact byte boundaries, rejected
   types (including hostile coercion and str subclasses), surrogate encoding,
   repeated calls, caught errors retaining the first value, failed execution
   suppressing capture, isolated submissions and sealed old callbacks.
2. Add regression tests proving an error result with an answer is rejected by
   both EventCollector and SandboxSession; valid completed answers remain accepted.
3. Run from student/:
   `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/sandbox/test_final_answer.py tests/sandbox/test_protocol.py tests/sandbox/test_session.py`
   Observe missing helper plus, separately, the two validation failures before code.

## Task 3: Implement the isolated slice

Create `student/src/agent_smith/sandbox/final_answer.py` with
`FinalAnswerCapture.__call__(answer)` and `finish(*, succeeded: bool) -> str | None`.
No eval/exec/compiler or native/backend wiring. Reuse MAX_ANSWER_BYTES from the
stdlib-only protocol module. Check character count before bounded UTF-8 encoding.
Reject repeated capture using RuntimeError; invalid inputs use TypeError/ValueError.
finish requires an exact bool, seals once, returns the answer only on success,
and clears storage on both paths. Reject use after finalization.

Modify `protocol.py` to reject non-None final_answer unless status is completed.
Modify `session.py` to enforce the same invariant for injected trusted backends.
Invalid worker/backend result remains protocol_error with state loss, not an
ordinary execution error. A correctly formed ordinary error retains state.

Run the focused command green, then existing config/protocol/session/native-memory/
contracts/loop regressions using the same isolated options. This is not full suite.
Full suite has a recorded 120s stall with dataless LiteLLM; inspect metadata before
attempting another run; no installation/hydration is authorized.

## Task 4: Review and document

Independent read-only source review; parent verifies accepted fixes with red/green
regressions. Update `docs/specs/0004-macos-python-sandbox.md` and this checkpoint.
Inspect working/staged diff and staged whitespace, commit explicit relevant paths
as `feat: enforce bounded single-call sandbox final answers`. Do not stage the two
user-modified tools tests or agent artifacts. No native enforcement claim.

## Execution checkpoint

- Design decision committed as `fce7b77`.
- Red: missing helper import; four protocol/session regressions accepted answers
  with ordinary error results. Observed before implementation.
- Green: isolated final-answer/protocol/session/native-memory/config/contracts/
  legacy-loop run: **357 passed**. No generated code was executed in the parent.
- Full suite remains blocked by the previously timed-out dependency import;
  LiteLLM __init__.py is still dataless per current metadata. No hydration/install.
- Independent read-only source review found no issues; reviewer ran no tests.
- No native execution enabled. User listing-test edits remain untouched.

## Next gate

Define identity-aware admitted-authority snapshots before enabling persistent
execution. Then proceed to dedicated policy/bootstrap, direct spawning, real RAM
qualification, bounded supervision, worker execution and CLI.
