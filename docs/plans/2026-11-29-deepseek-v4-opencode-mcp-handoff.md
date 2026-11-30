# DeepSeek V4 (OpenCode) MCP Continuation Plan

> **For DeepSeek V4 via OpenCode:** Execute this plan task-by-task with TDD, independent review checkpoints, and narrow commits. Do not enable the application MCP integration as part of the first transport slice.

**Goal:** Continue the MBPP MCP implementation safely from the current reviewed codec/projection state, repair and independently review the uncommitted bounded stdio adapter, then proceed only through explicit, evidence-based gates.

**Architecture:** Keep the official MCP SDK `ClientSession` and message models, with application-owned bounded stdio framing/process ownership. The adapter remains inactive until its lifecycle and late-delivery bugs are fixed and independently reviewed. Later runtime/thread, generic client, worker bridge, MBPP server, and HTTP work remain separate slices; no task may silently activate or shortcut the documented security gates.

**Tech Stack:** Python 3.10; official `mcp==1.30.0`; Pydantic v2; AnyIO 4; Darwin asyncio subprocesses/raw POSIX pipes; pytest; OpenCode invoking DeepSeek V4.

---

## 0. OpenCode and repository safety setup

1. Start OpenCode in `/Users/Elias/Desktop/AgentHoe` with the DeepSeek V4 model selected explicitly. Confirm the model identifier with the operator's OpenCode configuration; do not guess an unavailable model slug, edit global config, add credentials to the repo, or switch provider/model silently.
2. Read `AGENTS.md`, `docs/plans/2026-11-27-mcp-client-server-design.md` in full, this execution plan's Tasks 5–14 and acceptance evidence, `student/README.md`, and `docs/specs/0004-macos-python-sandbox.md` before changing code.
3. Use the existing branch `feat/mcp-contracts`; do not create a worktree or switch branches unless the operator authorizes it. Inspect `git status --short`, branch and current diff before every implementation task.
4. Preserve these unrelated operator changes exactly; never stage them:
   - `student/tests/tools/test_files.py`
   - `student/tests/tools/test_workspace.py`
   - untracked `moulinette/`
5. Current committed work includes `bbd792a` public MBPP test service, `bc257ca` inactive bounded JSON-RPC codec, and `9808f76` bounded official SDK message projection. The tree also has **uncommitted, reviewed-incomplete** files:
   - `student/src/agent_smith/mcp/transports.py`
   - `student/tests/mcp/test_transports.py`
   - `student/tests/fixtures/mcp/bounded_stdio_fixture.py`
6. Do not claim the prior full suite passes. Latest documented full suite: **2230 passed, 6 documented baseline failures, 1 skipped, 7 warnings**. The latest independent focused selection before transport fixes was **440 passed**; it is not a full suite. User listing-test changes and `moulinette/` are unrelated and must remain untouched.
7. No live model-provider requests, dataset download, dependency install, global setting/service change, push, hidden-test access, unrestricted fallback, candidate/import/test source in parent code, fake backend source execution, or full-descendant containment claim.

## 1. First task: reproduce, fix, and review current stdio lifecycle findings

**Files:**
- Modify: `student/src/agent_smith/mcp/transports.py`
- Modify: `student/tests/mcp/test_transports.py`
- Do not edit the codec/contracts/native sandbox unless a reviewer-approved, necessary narrow dependency is identified.

### Known reproduced findings

**A. P1 — delivery can pass after fatal/deadline state.** The rendezvous `_deliver()` checks `_deadline_ok()` before `await self._read_send.send(message)`. A receiver can accept the already-published sender after the deadline callback or `_fail(...)` sets sticky failure but before asynchronous quiescence cancels the sender. Parent's no-process repro observed both:

```text
deadline callback -> _fail('deadline') -> receive_nowait(): message received
_fail('stderr_limit') -> immediate receive_nowait() before quiesce: message received
```

The contract: local forwarding stops at the fatal/deadline transition, not only after eventual quiescence ACK. This does not revoke an SDK request or server-side effect already delivered before the transition.

**B. P2 — late spawn-failure callback can permanently retain an otherwise-clean owner.** With a controlled async spawn coroutine that waits past `startup_timeout`, then raises `OSError`, the spawn task's generic done callback runs before `_spawn_done`. `_task_done` cannot release while child FDs remain; `_spawn_done` closes those FDs but returns without a final release check. Parent repro after spawn failure and FD closure observed:

```text
pending_owners=1, open_fds=0, pending_tasks=0, cleanup_confirmed=False
```

An extra private `_try_release()` call freed it, proving missing callback coordination, not a live resource. Preserve fail-closed behavior while ensuring the final ownership transition is reconsidered after all relevant callbacks update their state.

### TDD steps

1. Add a no-child deterministic regression for A: block a send on the actual AnyIO rendezvous stream, arrange deadline/fatal transition, then attempt receiver admission in the same loop turn before scheduled quiescence. Assert no message is accepted after the transition. Cover both deadline and fatal transport error. Avoid sleep-based timing; use events/loop scheduling and a bounded timeout.
2. Run only the new tests and confirm expected failures against the current implementation. Record exact failures.
3. Implement the smallest admission/closure design that makes failure transition and delivery admission race-safe. Do not merely add another pre-send time check if an already-queued rendezvous sender can still be consumed. Preserve official `ClientSession` stream compatibility, one reader, bounded mailboxes, and no unbounded queues. If a truly atomic local admission boundary cannot be achieved with the current AnyIO stream API, stop and ask the operator before changing the stream contract.
4. Add a deterministic controlled-spawn regression for B: startup timeout returns while the spawn coroutine is retained; release it into failure; wait for all callbacks; confirm no process/FD/task remains and registry is released, or that any genuinely unresolved resource remains retained. Verify no retry or replacement occurs while ownership is uncertain.
5. Run the focused regressions and record RED/GREEN output. Keep test controls bounded; the controlled fake spawn must not launch/evaluate source.
6. Add any additional regression requested by the reviewer, then inspect the entire transport lifecycle for ordered callbacks, owner-task identity, endpoint close, cancellation and retained-reference invariants.

### Review checkpoint

Before committing, obtain **two separate read-only reviews** from fresh independent reviewers (or OpenCode reviewer profiles if the installed setup has them):

1. Specification review against the approved Task 5 handoff in `docs/plans/2026-11-27-mcp-client-server-design.md` and `docs/plans/2026-11-27-mcp-client-server.md`.
2. Security/quality review focused on deadline/fatal delivery races, registry ownership and cleanup control flow.

If OpenCode has no independent reviewer capability, request an operator-approved external review rather than treating DeepSeek's self-review as independent. A review should include concrete bounded repros for any concern; never suppress a reviewer finding without evidence and operator decision.

Then independently run from `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/mcp/test_wire.py tests/mcp/test_transports.py \
  tests/mcp/test_contracts.py tests/mcp/test_sdk_compatibility.py
```

Record exact count, duration, exit code, skipped/warnings and command. This isolated selection is not a full-suite pass. Inspect all diffs, stage only the three transport paths, inspect cached diff/secrets and run `git diff --cached --check`. Commit one coherent fix only after tests and both reviews, with a narrow imperative `fix:` message. Do not stage unrelated changes.

## 2. If transport correction is approved, document Task 5-B2 accurately

Update `docs/plans/2026-11-27-mcp-client-server-design.md` and `docs/plans/2026-11-27-mcp-client-server.md` only after source/review evidence exists. Record:

- actual API and exact Darwin/asyncio-only support;
- actual tested argv/cwd/environment behavior (including platform-injected environment behavior, if observed);
- read/write and stderr limits, fatal-state behavior, cleanup phases and ownership registry semantics;
- which lifecycle behaviors were tested with a real finite trusted fixture versus controlled fake process handles;
- known limitations: cleanup grace is not hard walltime; direct-child/process-group cleanup does not prove escaped descendants or independently sessioned native jobs terminated; unconfirmed cleanup retains references and blocks replacement using the same trusted subsystem registry;
- focused tests as isolated evidence only; no MCP client/thread/application activation.

Commit documentation separately if coherent. Do not update README to claim working MCP usage or mark the architecture complete.

## 3. Next design gate: same-task SDK client/session owner

Do not implement this until the corrected stdio adapter has passed both reviews and required tests. Re-read the complete SDK v1.30 source characterization and compatibility tests; inspect current signatures rather than relying on memory.

**Likely files, subject to a new bounded proposal/review:** `student/src/agent_smith/mcp/client.py`, `student/tests/mcp/test_client.py`.

Before coding, write a small architecture decision covering:

- transport/session entry and exit from one long-lived async owner task, with nested LIFO close and mandatory `quiesce()` before `ClientSession` exits;
- typed SDK operations, request child cancellation while original owner retains contexts, and no automatic list-tools/schema-cache behavior that bypasses frozen discovery/admission;
- **semantic argument/result admission before invoking SDK methods**, because `ClientSession` may call Pydantic `model_dump()` before the transport's bounded encoder sees a generic message;
- unknown-server names and optional capabilities, frozen discovery, strict complete normalized result budget ≤64 KiB including text/structured representation and all application metadata;
- timeout/cancellation semantics: waiter cancellation does not establish remote/server effect cancellation; late replies are discarded only after an explicit correlated state transition; no retries, reconnects or replay;
- how the generic returned values are detached/bounded without leaking SDK objects, resources or metadata.

Write tests before implementation. Test only with finite trusted fixtures and fake injected operations; never execute generated candidate/test source in the trusted client. Obtain separate spec and security/quality reviews and run affected MCP tests. Commit client separately. Application activation remains closed.

## 4. Later tasks remain separate—not implied by this handoff

Follow the approved 2026-11-27 execution plan's remaining tasks in order and with fresh gates:

- **Dedicated owner thread/runtime:** one thread/event loop, bounded command/completion queues, generation/action/call correlation, no blocking waits in native supervision, retained uncertain thread ownership and refusal to replace.
- **Discovery/manual/schema admission:** bounded one-time discovery, exact schema handling without remote `$ref` retrieval, stable aliases, unknown-server compatibility, no silent remapping after tools change.
- **Sandbox bridge/broker/timers:** fixed wrappers only, one shared protocol reader, per-call trusted admission and quotas, late-reply fencing, external wait excluded only from action allowance and never from overall task deadline.
- **MBPP server:** only required `candidate_code` model input; fixed canonical public tests from secure private startup config; fresh confined worker per call; busy rejection; no candidate execution in server/parent/fake backend; cooperative cleanup and abrupt server loss require tests because native processes may start independent sessions.
- **Final-source verification:** same `run_tests` path, no hidden tests and no solver restart after final answer.
- **HTTP:** separate reviewed proof gate for public SDK hooks, redirects/origin/TLS/auth, compressed response amplification, JSON/SSE framing limits, SDK swallowed errors, Last-Event-ID, auto reconnect/resumption and remote effects after cancellation. No SDK fork/private subclass or handwritten HTTP MCP protocol without explicit operator decision.
- **Activation:** only after all dependent reviews, ownership tests, security tests, public contract/docs, native qualification and full affected test evidence. Explicitly ask the operator if a security boundary or HTTP/adaptor choice cannot be met; this plan grants no new permission to activate.

## 5. Verification/reporting checklist for OpenCode

At each checkpoint report:

- branch/HEAD and clean/dirty paths, explicitly identifying unrelated operator changes;
- files changed and exact scope;
- TDD test names and observed RED/GREEN results;
- exact verification command, count, duration, exit code and warning/skip details;
- specification and security/quality review verdicts separately;
- commit ID, if made (never push absent explicit request);
- cleanup/ownership limitations and unclosed gates;
- whether any process/network/provider/source execution occurred.

Never report “all tests pass” for isolated selections, call a reviewer finding fixed before a regression reproduces it, claim a task end-to-end, or call any cleanup full descendant containment.
