# MBPP Agent Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build the V.3 evaluator-compatible MBPP agent, progressing from validated tasks and Python actions to sandbox execution, test-guided repair and independently evaluated solution output.

**Architecture:** Reuse the existing task/output contracts, bounded `LoopRunner`, provider client and qualified native sandbox. Keep generated actions distinct from submitted solution source. Expose discovered MCP tools through a bounded trusted broker, execute all candidate code and test strings in confined workers, and capture completion only through the sandbox's built-in `final_answer`.

**Tech Stack:** Python 3.10, Pydantic v2, pytest, existing LiteLLM provider interface, standard-library extraction/protocol code, current native macOS sandbox. MCP implementation/dependency selection is an explicit approval gate; nothing is installed by this plan.

---

## Agreed flow and corrections

The three checks are separate:

1. **Valid action:** extract an unambiguous action and validate Python syntax. Asking a question is not an executable action.
2. **Successful execution:** compile and execute under the sandbox's restrictions. Syntax validity does not establish safe behavior or successful execution.
3. **Locally verified solution:** test the exact submitted function source against the public task tests in a fresh confined environment. This is evidence, not proof of general correctness; moulinette independently checks all evaluation tests.

Every recoverable failure produces bounded real feedback for a subsequent model iteration. Fatal setup failures, cancellation, task-budget exhaustion and unconfirmed cleanup stop the run. No provider retries, automatic task restarts, provider fallback, unrestricted execution fallback or approve-all.

Submission and execution are different: an action may define a candidate, invoke a tool or call `final_answer(candidate_source)`. `SolutionOutput.solution` contains the submitted Python source, not the orchestration action, markdown, a claimed observation or a test transcript.

### Current evidence and boundaries

Read before executing: `AGENTS.md`, `student/README.md`, `agentsmith.pdf` V.1/V.2/V.3/VI, and `docs/specs/0004-macos-python-sandbox.md`.

- `student/agent_mbpp.py` is a nonexecuting scaffold.
- `student/src/agent_smith/contracts.py` already defines the required models.
- `student/src/agent_smith/loop/runner.py` provides the loop, but its current `success` means a final answer was captured, not that tests passed. Do not silently redefine this shared contract.
- `student/src/agent_smith/loop/extract.py` already checks fences, size and AST syntax. Context-sensitive compilation errors deliberately remain a sandbox responsibility; existing tests enforce this boundary.
- `student/src/agent_smith/sandbox/python_worker.py` compiles generated code inside confinement. Use this rather than moving executable compilation into the trusted parent.
- `student/src/agent_smith/tools/mbpp.py` is an injected test-executor interface, not an MCP server or real test backend.
- `create_native_session` in `sandbox/native_session.py` returns `SandboxSession`; its existing `check_complete` can validate compilation without execution inside confinement.
- Native startup/qualification costs time and memory. Every fresh test worker, including final verification, must fit the single task deadline.
- MCP tools and benchmark/provider integration are deferred. This plan does not claim that native execution already supports RPC callbacks.
- The newly present `moulinette/` is user-owned/untracked. Read it as a compatibility reference, never edit, stage or vendor it. Its `models.py` enforces 10 iterations, 6,000 input tokens, 1,500 output tokens and 120 seconds. Its README currently lists older, conflicting limits; follow the PDF and actual validator, recording the discrepancy.
- Initial worktree includes unrelated modifications in `student/tests/tools/test_files.py` and `student/tests/tools/test_workspace.py`. Preserve them unstaged.

## Approval and compatibility gates

**2026-11-27 architecture update:** The operator confirmed the current macOS host and approved the official Python MCP SDK, a dedicated parent-owned MCP I/O thread, local stdio first with HTTP parity, frozen discovery, private public-test configuration, fail-fast fresh test workers and shared MCP final verification. The [approved MCP design](2026-11-27-mcp-client-server-design.md) and [detailed MCP execution plan](2026-11-27-mcp-client-server.md) supersede the exploratory MCP choices in Tasks 5–7 below. Dependency installation, implementation/security activation and runtime verification remain future gates; the no-public-tests evaluator success policy is not settled by that approval.

Before runtime activation, confirm the target OS/architecture. The existing backend is qualified native macOS only. If examination requires Linux or another unsupported platform, stop for a separately approved sandbox design; never activate the legacy executor or an unconfined subprocess as fallback.

Before MCP implementation, approve a concrete transport/security design and dependency choice. Requirements include stdio and streamable HTTP, unknown-server discovery, tools/resources/prompts exposure, schema-derived manual and sandbox-callable wrappers. An initial Python-only MBPP milestone must not be described as completion of multi-format extraction or the complete project.

No dependency installation, Docker/service setup, dataset download, billable live provider run or global settings change is authorized merely by this planning document.

## Per-task implementation workflow

For each task below:

1. Read applicable skills: @test-driven-development; use @systematic-debugging for failures and @pydantic for nontrivial model changes.
2. Write the named regression tests first; run the affected test selection and confirm the intended failure, not an unrelated import/environment failure.
3. Implement the smallest change to satisfy that component's contract.
4. Run the affected tests and inspect the entire diff; do not claim a full-suite pass from an isolated run.
5. Before committing: inspect `git diff`, stage only named relevant paths, inspect `git diff --cached`, run `git diff --cached --check`, inspect for secrets, then commit with the indicated single-purpose message.

All pytest paths/commands below are relative to `student/`. Use the existing `.venv/bin/python`; do not install missing dependencies to make tests pass without approval. For stdlib/mock-only tests, the isolated form is:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q <test paths>
```

Label these as isolated results. Use normal pytest for provider integration when its dependency imports are available.

## Task 1: Task loader

**Files:**
- Create `student/src/agent_smith/mbpp/__init__.py`.
- Create `student/src/agent_smith/mbpp/tasks.py`.
- Create `student/tests/mbpp/test_tasks.py`.
- Reuse `student/src/agent_smith/contracts.py`; avoid unnecessary shared-schema changes.

**Interface:** `load_task(path: str | Path) -> MBPPTaskInput`.

Read UTF-8 JSON with a documented 1 MiB input-file cap and bounded diagnostics. Validate through `MBPPTaskInput.model_validate_json`. Do not execute `function_definition`, imports or tests. Preserve task contents and list order; do not infer missing tests or fetch datasets.

**Tests first:** valid fixture round-trip; omitted test fields yield independent empty lists; missing description/signature; invalid ID; malformed JSON; invalid UTF-8; missing/unreadable file; oversized file; a test string that would write a marker never executes during loading.

Example core assertion:

```python
payload = {
    'task_id': 42,
    'task_definition': 'Return the maximum of a nonempty list.',
    'function_definition': 'def largest_number(numbers):',
    'test_list': ['assert largest_number([1, 7, 3]) == 7'],
}
path.write_text(json.dumps(payload), encoding='utf-8')
loaded = load_task(path)
assert loaded.task_id == 42
assert loaded.test_list == payload['test_list']
assert loaded.test_imports == []
```

**Verify:** isolated `tests/mbpp/test_tasks.py tests/test_contracts.py`.
**Commit:** `feat: load and validate MBPP task files`.

## Task 2: Task and system prompt builders

**Files:**
- Create `student/src/agent_smith/mbpp/prompts.py`.
- Create `student/tests/mbpp/test_prompts.py`.

**Interfaces:** `build_task_prompt(task) -> str`; `build_system_prompt(tool_manual: str) -> str`.

The task message contains the task description, supplied function definition, public test imports and public tests, clearly separated as data. The system message describes autonomous solving, one Python action per response, real observation feedback, sandbox restrictions and source submission through `final_answer`. Include one short workflow example consistent with the actual tool schema, not invented APIs. Use the discovered manual once Task 7 is available; tests inject a manual meanwhile.

Explain that a source string is distinct from a live function object. Ask for concise actions rather than long reasoning to conserve the cumulative 1,500-token output budget. Do not rely on the prompt as an execution/security boundary. No hidden tests, evaluator source, reference solutions or credentials go into prompts.

**Tests first:** required task fields/order preserved; absent tests explicitly described; supplied manual included exactly; example final answer is source text; no need for file tools or follow-up questions; full system prompt can be recorded unchanged in output.

**Verify:** isolated `tests/mbpp/test_prompts.py tests/mbpp/test_tasks.py`.
**Commit:** `feat: build MBPP task and action prompts`.

## Task 3: Action validation and feedback

**Files:**
- Modify `student/src/agent_smith/loop/extract.py` only if a regression demonstrates missing behavior.
- Extend `student/tests/loop/test_extract.py`.
- Extend `student/tests/loop/test_runner.py`.
- Create `student/tests/mbpp/test_action_validation.py` for sandbox-backed checks.

Retain one bounded Python fenced action for the initial MBPP route. Reject questions/prose without code, ambiguous multiple blocks, empty/malformed blocks and oversized input. Ignore model-authored observations. Keep AST checks nonexecuting; complete compilation and context checks occur inside confinement, via `check_complete` where a separate check is needed or through normal sandbox execution.

Correct the earlier conversation's suggested parent-side compile: current architecture intentionally compiles only in the sandbox. `return 1` at module scope should become syntax feedback before any statement executes; it need not be rejected by the text extractor itself.

**Tests first:** question followed by corrected action; malformed action followed by corrected action; forged "tests passed" prose ignored; top-level return produces sandbox syntax feedback; marker writes are absent when compilation fails; no model response executes in the parent; every correction consumes a loop iteration and provider usage.

**Verify:** isolated `tests/loop/test_extract.py tests/loop/test_runner.py tests/mbpp/test_action_validation.py` (native subset only on a qualified host).
**Commit:** `test: cover MBPP action validation and correction feedback` (use `fix:` only if implementation changes are necessary).

## Task 4: Shared task budget and native execution adapter

**Files:**
- Create `student/src/agent_smith/mbpp/budget.py`.
- Create `student/src/agent_smith/mbpp/execution.py`.
- Create `student/tests/mbpp/test_budget.py`.
- Create `student/tests/mbpp/test_execution.py`.
- Modify `student/src/agent_smith/loop/runner.py` and `student/tests/loop/test_runner.py` narrowly to accept the shared deadline.

**Interfaces:** a parent-owned `TaskBudget` with `remaining_seconds()` and `execution_timeout(configured_cap)`; `NativeActionExecutor.execute(code, *, timeout_seconds) -> ExecutionResult` matching the existing port.

Start one monotonic deadline at evaluator entry, not at the first API request. Pass remaining time through loading/setup, provider requests, native qualification, tool requests, verification and output finalization. Reserve time for final verification/output; do not falsely clamp elapsed metrics to the allowed limit. Never increase a configured sandbox timeout to match the task limit.

Keep the existing cumulative 6,000-input/1,500-output-token checks, counting reasoning exactly once and using provider usage as the accounting source. Preflight the complete serialized prompt/history/manual before requests, explicitly documenting whether a supported tokenizer or conservative upper bound is used. Never describe an estimate as exact tokenization. Bound retained observations to avoid exhausting the next request's input budget.

For execution use `min(remaining_task_time, sandbox_execution_cap)`. Translate `SandboxExecution` output, errors, truncation, namespace loss/reset and captured final answer into bounded observations. Preserve `KeyboardInterrupt`/`SystemExit` propagation and original diagnostics. On control-flow shutdown, do not turn it into an ordinary repair prompt. No automatic replay after namespace loss.

**Tests first:** injected fake session sees exact source; timeout min calculation; qualification consumes the budget; cancellation; setup failure stops; partial output and reset explicitly reported; final answer plus execution error never completes; control-flow propagates; cleanup failure blocks reuse. Add a fake-clock regression proving the runner cannot start a fresh 120-second clock after setup.

**Verify:** isolated `tests/mbpp/test_budget.py tests/mbpp/test_execution.py tests/loop/test_runner.py tests/sandbox/test_session.py`.
**Commit:** `feat: adapt native execution to the shared MBPP task budget`.

## Task 5: Public test execution in fresh confinement

**Files:**
- Create `student/src/agent_smith/mbpp/testing.py`.
- Create `student/tests/mbpp/test_testing.py`.
- Create `student/tests/integration/test_mbpp_testing.py`.
- Reuse `student/src/agent_smith/tools/mbpp.py`; extend its result contract only if needed, with backward-compatible tests in `student/tests/tools/test_mbpp.py`.

**Interface:** `PublicTestRunner.run(candidate_source, test_imports, test_list, *, budget) -> verification result`.

The parent assembles a bounded test job from exact source strings but never evaluates them. Inside a fresh confined worker, execute imports, candidate source and the supplied test statements with assertions enabled. Tests run against a namespace containing only that job, not earlier model actions. Confine imports/tests as well as the candidate. Do not widen imports automatically to satisfy a failing test.

Design the fixed worker-side harness before implementation: the current restricted namespace removes `exec`/`compile`, so simply injecting a script that calls these from model-visible code will not work. A fixed staged test operation may compile source internally after confinement; it must not expose new privileged builtins to candidates or let candidates choose host code. Pin each test and its bookkeeping before candidate execution; distinguish assertion failures, candidate load errors, tool/setup errors, timeouts, crashes and no-tests. Do not infer passes from printed markers or a candidate calling `final_answer` inside a test job. Report trustworthy controller/protocol status separately from untrusted code observations. This remains the documented trusted-local benchmark model, not proof against arbitrary CPython manipulation.

**Tests first:** correct/wrong candidate; syntax error; exception; timeout; empty tests reported as unverified, not "all passed"; missing import; candidate prints fake success; candidate calls `final_answer`; stale variables cannot help; bounded failure output; cleanup; configured path/network restrictions preserved.

**Verify:** isolated `tests/mbpp/test_testing.py tests/tools/test_mbpp.py tests/integration/test_mbpp_testing.py` plus affected protocol/staging/worker suites if a new fixed operation is required.
**Commit:** `feat: execute MBPP public tests in fresh confined workers`.

## Task 6: MCP transport and broker design gate

**Superseded for execution:** Use the approved 2026-11-27 design and detailed plan linked above. Retain this section as historical context; do not create a second conflicting MCP design/spec from it.

**Files:**
- Create `docs/specs/0005-mbpp-agent.md` with a dedicated MCP boundary section before transport implementation.
- Record any prerequisite sandbox RPC design in that spec, with exact changes to staging/protocol/worker/native transport.

This is a blocking design review, not authorization to install an SDK or improvise a network-capable sandbox. Resolve:

- stdio and streamable HTTP lifecycle, discovery and cancellation;
- whether an MCP SDK dependency is approved or a separately reviewed implementation is needed;
- bounded JSON request/result schemas, IDs and tool-call quotas;
- safe tool-name mapping, collisions with `final_answer`/builtins, and schema validation;
- nested test-worker startup while the action worker awaits a tool result: no deadlock, aggregate host-resource budget, startup cost and ownership;
- pausing only the sandbox code timer during external MCP activity, while the parent task deadline still runs;
- fixed worker-side callbacks through parent-owned IPC, without giving generated code network, subprocess or arbitrary parent-call authority;
- dynamic tools/resources/prompts exposure and schema-derived documentation;
- independent server trust/authority: remote actions are outside Seatbelt, and only the configured tool contract authorizes them;
- root server script invoked from `student/` without depending on accidental `sys.path` state.

Use fake transport tests before any real server/network. Obtain approval for boundary/dependency changes; if unresolved, stop at Tasks 1–5 and report an incomplete prototype.

**Commit:** `docs: specify bounded MCP integration for MBPP`.

## Task 7: MCP server, discovery and sandbox wrappers

**Superseded for execution:** Follow the 2026-11-27 detailed MCP plan, including its fixed native test operation and SDK/thread/protocol gates. Its implemented contract will be `docs/specs/0005-mcp-sandbox-bridge.md`; the MBPP evaluator contract remains separate.

**Proposed files (final exact protocol edits are fixed by Task 6):**
- Create `mcp_tools_mbpp.py` at repository root.
- Create `student/src/agent_smith/mcp/__init__.py`, `client.py`, `broker.py`, `manual.py`.
- Create `student/tests/mcp/test_client.py`, `test_broker.py`, `test_manual.py`.
- Create `student/tests/integration/test_mbpp_mcp.py`.
- Modify fixed sandbox bootstrap/protocol/staging modules only as approved in Task 6; add corresponding regression tests.

Recommended tool shape to approve: `run_tests(candidate_code: str)` for the active immutable task. Parent/controller supplies the canonical public test imports/list; the model cannot replace those and claim their result proves the task. Additional model-generated tests, if supported, must be separately labeled. Reuse Task 5 as the confined execution backend. Never implement an MCP endpoint that runs received Python in the trusted server process.

No-argument `run_tests()` appears in generic examples elsewhere; V.3 does not fix a signature. Generate the prompt/manual from the actual chosen schema rather than hardcode inconsistent examples.

**Tests first:** real stdio and local streamable HTTP transport fixtures; unknown server with different tool name; schema/manual updates; missing/malformed arguments; tool errors and truncation; conflicting names; invalid ID/result; bounded tool loops; cancellation/disconnect; no credentials/network available to generated Python; no MCP `final_answer`; importing server does not start processes; server can run from prescribed working directories.

**Verify:** isolated mock transport/broker/manual tests; then approved transport/native integration suites. No dependency sync or external HTTP calls without authorization.
**Commit in coherent slices:** `feat: add bounded MCP discovery and broker`, `feat: expose MBPP tests through sandbox MCP wrappers`.

## Task 8: MBPP controller and final verification

**Files:**
- Create `student/src/agent_smith/mbpp/agent.py`.
- Create `student/tests/mbpp/test_agent.py`.
- Extend `student/tests/loop/test_runner.py` only for intentionally added generic hooks.

Wire task, prompt/manual, provider, action executor and budget. Preserve generic loop success as "completion captured"; the MBPP controller separately records submission and verification status. `final_answer` terminates the solving loop as required by V.2. Do not silently resume the same loop after final submission; model should test candidates before finalizing.

After capture, check that the submitted source supplies the required function name/call interface from the task, without prohibiting valid helper functions or imports. Verify the exact source in fresh confinement with canonical public tests and remaining budget. Never use a previous candidate's pass as evidence for a changed final source. Invalid/failed final source yields failed output with its actual source and diagnostics. No supplied tests means unverified: recommend conservative `success=false` with `verification_unavailable`, preserving the source; explicitly document this policy and obtain confirmation before activation.

**Tests first:** scripted model asks a question, returns malformed code, returns wrong code, consumes real failure feedback, then submits corrected source; final source differs from tested source; missing final answer; empty source; namespace-only dependencies; no tests; final verification timeout; cancellation; cleanup failure; iteration/token/deadline exhaustion; exactly zero automatic API retries.

**Verify:** isolated `tests/mbpp/test_agent.py tests/loop/test_runner.py` with fake model/executors, then real-sandbox integration in Task 10.
**Commit:** `feat: orchestrate bounded MBPP solving and final verification`.

## Task 9: Evaluator CLI and honest output

**Files:**
- Replace scaffold behavior in `student/agent_mbpp.py`.
- Create `student/src/agent_smith/mbpp/output.py`.
- Create `student/tests/mbpp/test_output.py` and `student/tests/test_mbpp_cli.py`.
- Update `student/tests/test_package.py` to replace the intentional scaffold refusal test, not delete safety coverage.
- Reuse provider factory/readiness helpers; keep `student/agent_chat.py` behavior unchanged.

Retain the four required evaluator flags. Add optional `--max-iterations` within 1..10; settle provider selection explicitly without changing the meaning of `--model-name`. Required CLI only supplies URL/model, whereas current provider factory requires a provider name: infer only known supported endpoints or use an explicitly documented configured provider; unknown endpoints fail with a clear configuration error, not an arbitrary provider guess. Supporting arbitrary OpenAI-compatible endpoints is a separate reviewed provider feature, not already guaranteed by this plan.

Qualify sandbox/tool capability before loading credentials or calling a provider. Use isolated temporary task roots, not the repository/virtualenv. Keep output writing in parent code outside model control; reject input/output path collisions. Atomically replace output using a same-directory temporary file. Provider errors are sanitized codes, not credential-bearing exception dumps.

Populate all required metrics from real events; stringify task ID; benchmark is `mbpp`; preserve full system prompt, raw provider text, exact sandbox actions and real observations. Count reasoning exactly once. Totals must reconcile with steps; verification time is included in task elapsed time and verification evidence recorded without inventing an extra model iteration. Do not fabricate token usage for failed requests when unavailable; stop and document unknown accounting rather than claiming a valid-budget run.

For valid loaded tasks, write failed `SolutionOutput` where feasible on runtime failure. Before a task identity is available, return a clear CLI error rather than inventing an ID. Distinguish execution failure from output-write failure. Document exit statuses.

**Tests first:** help/flags; valid end-to-end fake invocation; invalid task prevents provider call; no-credential/setup failures; unknown URL/provider; max-iterations bounds; output schema and totals; atomic output failure; paths collide; no secrets in stderr/output; preserved final source; control-flow cleanup; startup time included.

**Verify:** `tests/mbpp/test_output.py tests/test_mbpp_cli.py tests/test_package.py` plus affected provider tests with mocked HTTP when imports are available.
**Commit:** `feat: implement evaluator-compatible MBPP CLI output`.

## Task 10: Real-observation integration and regression gates

**Files:**
- Create `student/tests/integration/test_mbpp_agent.py`.
- Create `student/tests/fixtures/mbpp/simple_task.json` and small additional synthetic tasks if needed.
- Extend affected sandbox/MCP suites, never unrelated user-modified listing tests.

Use a fake model first with real native sandbox/MCP observations. Cover valid extraction, compile failure, runtime exception, wrong candidate, repair and final source verification. Assert observed failures actually came from execution, not scripted success text. Separate unsupported-host refusal tests from native tests that require a qualified host; no silent fallback/skips presented as verification.

Run all new MBPP/MCP tests, affected provider/loop/sandbox suites and then:

```bash
cd student
.venv/bin/python -m pytest -q
```

Record pre-existing failures and environment blockers honestly, including legacy regex behavior. If dependencies block collection, use README's isolated command plus new independent tests and report exact selections/counts, not a full-suite pass. Use @verification-before-completion before any completion/commit claim.

**Commit:** `test: verify MBPP solving through real sandbox observations`.

## Task 11: Documentation and authorized evaluator validation

**Files:**
- Update `student/README.md`.
- Complete `docs/specs/0005-mbpp-agent.md`.
- Update this plan with actual execution/test evidence as tasks land.

Document evaluator invocation, environment credentials, supported provider/platform selection, task format, MCP startup, action versus solution source, failure policies, cumulative budgets, verification status and trusted-local sandbox limitations. Do not claim full project compliance while unknown-server/transport/multi-format requirements remain incomplete.

After explicit authorization for required dependencies, dataset/network/Docker activity and live provider use, execute the PDF workflow:

```bash
cd moulinette
uv run moulinette_eval dump mbpp --output ../cache/mbpp_task.json
cd ../student
uv run python -m agent_mbpp --task-file ../cache/mbpp_task.json \
  --output ../cache/mbpp_solution.json \
  --model-name "<available-model>" --provider-url "<supported-base-url>"
cd ../moulinette
uv run moulinette_eval validate mbpp ../cache/mbpp_task.json ../cache/mbpp_solution.json
```

These are future operator commands, not commands run while writing the plan. `uv run` may install/sync; confirm authorization first. Check Docker availability without altering services. The agent must never read hidden tests or reference solutions from the evaluator/dataset to improve its answers. Only the evaluator uses them after submission.

One task proves integration only. Assess the 4/5 random-task target separately without cherry-picking/restarting failures, recording per-task results, budgets and environment. Broader model benchmarking/report requirements remain a follow-up project milestone.

**Commit:** `docs: document verified MBPP evaluator workflow`.

## Execution handoff

Execute Tasks 1–5 sequentially with tests and review between commits. Stop at Task 6 for MCP boundary/dependency approval and before runtime activation if platform compatibility is unresolved. Continue Tasks 7–11 only after those gates are satisfied. Planning authorization is not authorization for subagents, package installation, live API use or pushing commits.

**First question for the operator:** Is the intended evaluation environment this native macOS machine, or Linux/another environment?
