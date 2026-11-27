# Threaded MCP Client and MBPP Server Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Connect sandbox Python tool wrappers to a threaded official Python MCP client and an MBPP server that executes candidate tests only in fresh native confinement.

**Architecture:** Keep native worker supervision in the trusted parent's current synchronous owner. A single dedicated MCP thread runs one long-lived async SDK owner task; bounded queues connect it to the supervisor. The same MCP test tool serves model requests and final-source verification, with canonical public tests fixed by private server startup configuration.

**Tech Stack:** Python 3.10, official Python `mcp==1.28.0` candidate pin, Pydantic v2, JSON Schema validation, stdlib threads/queues/selectors/framed JSON, existing qualified native macOS sandbox, pytest.

---

## Scope, authority and execution gates

Read [the approved design](2026-11-27-mcp-client-server-design.md) in full before implementation, plus `AGENTS.md`, `student/README.md` and the affected native sandbox contract. This is the detailed replacement for the MCP design/implementation gates in Tasks 6–7 of [the earlier MBPP plan](2026-11-25-mbpp-agent.md). It also supplies the confined testing prerequisite previously outlined there as Task 5. The remaining task loader, prompts, provider accounting, full evaluator CLI and output work stay in that broader plan; do not implement them implicitly here.

User approved the macOS target, SDK choice, dedicated MCP thread, stdio-first generic client, private server task config, fail-fast fresh testing, final verification reuse, fixed discovery and timer semantics. Saving this plan is not authorization to install packages, activate a changed security boundary, use live provider keys, download datasets, start persistent services, publish/push, or delegate new subagents. Ask for package installation approval at Task 0; direct execution remains the default.

Initial unrelated state to preserve: modified `student/tests/tools/test_files.py`, modified `student/tests/tools/test_workspace.py`, untracked `moulinette/`. Do not stage, edit, remove, vendor or normalize them. Never commit agent artifacts, `.env`, local SDK environments or logs.

### Required execution practice for every task

Each task follows these separate actions:

1. Write the named failing tests (or explicit baseline characterization tests).
2. Run the listed command and confirm the expected failure concerns the new contract, not environment/import breakage.
3. Implement the smallest component behind an explicit inactive capability where necessary.
4. Run the listed tests, review diff and limitations, then commit only the component's relevant paths.

Before each commit: inspect `git diff`; stage explicit paths; inspect `git diff --cached`; run `git diff --cached --check`; inspect for credentials. Use the supplied commit message as a suggestion. Never commit a broken intermediate state. Use @test-driven-development, @systematic-debugging for failures, @pydantic for nontrivial schema work, and @verification-before-completion before success claims.

Commands below assume `student/` unless stated otherwise. For dependency-independent fixtures only, use:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q <named-test-files>
```

These are isolated results, not full-suite passes. SDK/native integration tests require their real dependencies and qualified native environment. Environment blockers stop the gate; they do not justify unrestricted execution.

## Task 0: Establish SDK compatibility and installation gate

**Files:** inspect `student/pyproject.toml`, `student/uv.lock`; modify only after installation/lock approval. Add `student/tests/mcp/test_sdk_compatibility.py` once installed.

1. Verify official `mcp==1.28.0` release metadata/source and security advisories. Metadata checked during planning supports Python >=3.10; no wheel/import/lock compatibility has been proven. Pin v1 APIs rather than use latest/v2 examples. Record whether application imports `jsonschema`; if so, declare it directly with an approved resolved pin.
2. Obtain permission before dependency resolution/install. Inspect the proposed lock diff for unrelated upgrades and conflicts with LiteLLM/httpx/Pydantic. Do not hydrate/replace the existing environment automatically if imports are blocked by cloud placeholders.
3. Add smoke tests for `mcp.ClientSession`, `mcp.StdioServerParameters`, `mcp.client.stdio.stdio_client`, `mcp.client.streamable_http.streamable_http_client`, `mcp.server.fastmcp.FastMCP`. Verify expected initialize/list/call methods and versioned context-manager shapes on Python 3.10.
4. Inspect SDK transport buffering, environment merge, stderr drainage, shutdown/cancellation and retry/reconnect behavior. Add characterization tests proving actual behavior; identify whether bounded transport adapters are necessary. Stop for review if hard input bounds or process ownership cannot be maintained; never claim post-parse bounds prevent SDK allocation.
5. Run `.venv/bin/python -m pytest -q tests/mcp/test_sdk_compatibility.py`; expected all smoke/characterization tests pass after an authorized install. Run affected provider dependency tests with mocked HTTP. Commit `build: pin the approved Python MCP SDK` only with reviewed dependency changes.

**Stop conditions:** SDK incompatible/advisory unresolved; lock conflict; no installation authorization; no bounded-transport/ownership solution. Task 1's pure contract work may proceed independently, but SDK runtime activation may not.

## Task 1: Parent-side configuration, commands and test-result contracts

**Create:** `student/src/agent_smith/mcp/__init__.py`, `contracts.py`, `student/tests/mcp/test_contracts.py`.

**Interfaces:** `StdioConnectionConfig`, `HttpConnectionConfig`, immutable copied `ClientCommand`/`ClientCompletion`, `ToolSnapshot`, `ToolOutcome`, `MBPPTestReport` (or MBPP report under `mbpp/contracts.py` to avoid coupling generic MCP to MBPP).

1. Test explicit argv/cwd, finite budgets, bounded counts/bytes, valid HTTP origin, queue identifiers/generation and strict field types. No model-supplied shell command/URL/env reaches trusted config. Test command/result copies cannot be mutated through the caller's original dict/list.
2. Specify result states and fail-fast counters. For every complete report require `total == passed + failed + errored + not_run`; at most one failed/errored assertion; timeout identifies an interrupted index still included in not-completed accounting. Loading errors leave all tests not run. `passed` requires nonempty tests and all tests passed. Separate tool error from transport error and unknown verification.
3. Implement bounded strict models and envelope builders. Keep existing `tools/mbpp.py::TestRunResult` compatible rather than silently turning it into a generic MCP content model.
4. Run isolated `tests/mcp/test_contracts.py tests/tools/test_mbpp.py tests/test_contracts.py`.
5. Commit `feat: define bounded MCP and MBPP test contracts`.

Example new regression (API names are the contract to implement):

```python
def test_empty_tests_are_not_a_verified_pass():
    report = MBPPTestReport(
        status='unverified', total=0, passed=0,
        failed=0, errored=0, not_run=0,
    )
    assert report.status != 'passed'
```

## Task 2: Design and test the native bridge v2 codec before activation

**Create:** `student/src/agent_smith/sandbox/tool_protocol.py`, `student/tests/sandbox/test_tool_protocol.py`.
**Modify narrowly:** `sandbox/protocol.py`, `bootstrap_protocol.py`; corresponding `test_protocol.py`, `test_bootstrap_protocol.py`.

1. Write round-trip/state-machine tests for v2 tool request/response, action ID/call ID/generation, one pending call, response status and JSON payload strings. Preserve strict native v1 decoding when no tools are configured.
2. Test fragmentation/coalescing, malformed length, duplicate keys, unknown fields/versions, stale/repeated IDs, wrong action, two pending calls, completion before tool resolution and events after terminal. Serialized JSON payload supports finite floats and bounded integers/structure; reject NaN/infinity, excessive depth/nodes/bytes and invalid UTF-8. Do not simply broaden v1 `_check_json` globally.
3. Implement pure stdlib codecs/validators and an explicit bridge capability negotiation. Document exact fields and counters. No eval/exec/pickle/dynamic import. No tool dispatch yet.
4. Run isolated `tests/sandbox/test_tool_protocol.py tests/sandbox/test_protocol.py tests/sandbox/test_bootstrap_protocol.py`.
5. Commit `feat: define a versioned sandbox tool-call protocol`.

## Task 3: Fixed native test operation, isolated from action completion

**Create:** `student/src/agent_smith/sandbox/test_worker.py`, `student/tests/sandbox/test_test_worker.py`.
**Modify as required:** `sandbox/python_worker.py`, `protocol.py`, `staging.py`, activation/bootstrap dispatch; affected staging/protocol/activation/worker tests. Enumerate exact edits in the diff before review.

1. Add confined fixed-operation tests for candidate/import compilation, assertions enabled, pass, first failed assertion, exception, candidate load failure, zero tests, timeout and control flow. Include marker writes proving syntax failure does not partially execute code. Pin behavior for `test_imports` before candidate source and tests sharing only that fresh job namespace.
2. Test candidate printing fake reports, calling `final_answer`, redefining similarly named harness variables, altering subsequent tests, and attempting to remove/disable assertions. This is defense in depth under the existing trusted-local scope, not CPython-proof execution. Stop on any case that lets normal candidate code manufacture trusted passes.
3. Implement a fixed staged operation that internally compiles/executes only after confinement. Store harness state/compiled test sequence outside candidate globals; do not reintroduce model-visible `exec`/`compile` or permit test workers to use MCP wrappers. The fixed operation must produce a typed test terminal, not a model final answer. Preserve `KeyboardInterrupt`/`SystemExit` semantics and cleanup ownership.
4. Run isolated `tests/sandbox/test_test_worker.py tests/sandbox/test_protocol.py tests/sandbox/test_staging.py tests/sandbox/test_activation.py tests/sandbox/test_final_answer.py`; then affected real native tests on the qualified host.
5. Commit `feat: add confined fail-fast Python test execution`.

## Task 4: Fresh native test backend and private server task configuration

**Create:** `student/src/agent_smith/mbpp/__init__.py` if absent, `mbpp/testing.py`, `mbpp/server_config.py`, `student/tests/mbpp/test_testing.py`, `test_server_config.py`, `student/tests/integration/test_mbpp_testing.py`.

1. Test immutable canonical tests, owner-only bounded config, invalid file type/encoding/size, no hidden-data lookup, disjoint action/config/test roots, no code execution during config reading and no inherited provider keys. Source args cannot choose paths/policy/import authority.
2. Test fresh worker per call, no previous variables/files in a fresh job's private roots, correct fail-fast counts, timeout/memory/protocol errors, candidate output bounds, no-tests/unverified and unavailable platform refusal. Failed cleanup retains ownership and blocks replacement.
3. Implement native test session lifecycle using Task 3's operation and existing qualified launch/admission/memory setup. Carry cancellation plus configured execution cap clipped to the trusted same-host task deadline. Account for qualification/startup; reject concurrent jobs. Keep test/config roots separate from action roots and stage only fixed required sources.
4. Run isolated `tests/mbpp/test_testing.py tests/mbpp/test_server_config.py tests/integration/test_mbpp_testing.py` plus affected native qualification/ownership tests. Record actual startup/resource cost for two live workers and probes; no aggregate-memory guarantee.
5. Commit `feat: run MBPP public tests in fresh native sessions`.

## Task 5: Generic SDK transport/session adapter with fake and real stdio fixtures

**Create:** `student/src/agent_smith/mcp/client.py`, `transports.py`, `student/tests/mcp/test_client.py`, `test_transports.py`, `student/tests/fixtures/mcp/server_fixture.py`.

1. Test initialization, capability negotiation, discovery/call ordering, paginated discovery, structured/text tool results, MCP `isError`, disconnection and unknown-server tool names. Missing optional capability should not make every server fail.
2. Use an injected async transport/session factory in unit tests. After Task 0 gate passes, use real pinned SDK stdio fixtures. Implement context ownership with one `AsyncExitStack` used by the same async owner task from open through close. Never return a live context manager to the main thread.
3. Characterize actual spawned argv/cwd/env and stderr handling. SDK defaults merge HOME/PATH/etc.; override safe defaults deliberately, never pass `os.environ.copy()`, and do not temporarily mutate process-wide environment. Explicit interpreter/root script paths avoid shell/PATH execution. Make logging bounded and sanitized; stdout protocol corruption is fatal.
4. Implement reviewed input-bounded transport adapters if Task 0 requires them, using SDK session/message APIs, not a new handwritten MCP implementation or global monkeypatch. Add pre-parse oversized-line/message/result tests, malformed JSON/SSE tests and owned-process teardown evidence before claiming bounded operation.
5. Run `.venv/bin/python -m pytest -q tests/mcp/test_client.py tests/mcp/test_transports.py tests/mcp/test_sdk_compatibility.py`; commit `feat: connect to MCP servers through bounded SDK transports`.

## Task 6: Dedicated I/O thread and bounded command bridge

**Create:** `student/src/agent_smith/mcp/runtime.py`, `student/tests/mcp/test_runtime.py`.

**Interface:** `MCPRuntime.start(config, *, deadline)`, `submit(command)` (nonblocking), `poll()` (nonblocking), `cancel(call_id)`, `close(...)`. Thread owns one event loop, one owner task and SDK contexts. Only detached immutable data crosses threads.

1. Test OPENING/READY/BUSY/CLOSING/CLOSED/FAILED lifecycle, queue saturation, one in-flight command, cancellation while queue full, stale generations, late replies, double close, initialization failure and a deliberately delayed SDK operation. Add owner-task identity assertions for transport/session enter and exit.
2. Implement bounded `queue.Queue` mailboxes plus a separate shutdown/cancellation event/control path. Owner async command loop must not call blocking queue reads; use bounded nonblocking checks/wakeup. Main supervisor must never wait on `Future.result()` while a child is active. Optional one child SDK task supports cancellation; the original owner retains contexts.
3. Test bounded close and failed join. Python threads cannot be force-killed: mark cleanup uncertain, preserve references and refuse new runtime, never spawn replacements or claim a daemon thread solved cleanup. Do not reset SDK contexts in a different task after cancellation.
4. Run `.venv/bin/python -m pytest -q tests/mcp/test_runtime.py tests/mcp/test_client.py`.
5. Commit `feat: supervise MCP I/O on one owned thread`.

Example lifecycle invariant:

```python
def test_late_completion_cannot_satisfy_a_new_generation():
    runtime = FakeRuntime(generation=2)
    runtime.receive_completion(generation=1, action_id=3, call_id=1)
    assert runtime.poll() is None
```

## Task 7: Frozen discovery, safe aliases, schemas and manual

**Create:** `student/src/agent_smith/mcp/discovery.py`, `manual.py`, `student/tests/mcp/test_discovery.py`, `test_manual.py`.

1. Test bounded paginated tools, descriptions/schemas, deterministic aliases, invalid identifiers/keywords, duplicate names, collisions with builtins/final_answer/helpers and frozen mappings. A tool-list-change notification invalidates the snapshot; subsequent calls fail explicitly.
2. Validate full advertised argument schemas in the trusted broker without network/file reference resolution. Test finite decimals, enum/required/additionalProperties, local refs, unsupported schema dialect/ref policies and worst-case schema budgets. Use the exact supported JSON Schema dialect with explicit unsupported-schema errors, not silent partial validation.
3. Generate one manual including raw names, Python aliases, signatures, descriptions, argument types, limits and error behavior; descriptions remain untrusted text. Use fixed wrapper factory objects, never `exec` generated signatures or descriptions. Generic content normalization is distinct from MBPP result interpretation.
4. Run isolated fake discovery/manual tests where possible; SDK/schema-validation selections require Task 0 dependencies: `tests/mcp/test_discovery.py tests/mcp/test_manual.py tests/mcp/test_contracts.py`.
5. Commit `feat: derive frozen sandbox tools and manuals from MCP discovery`.

## Task 8: Worker-side wrappers and reentrant protocol reader

**Create:** `student/src/agent_smith/sandbox/tool_bridge.py`, `student/tests/sandbox/test_tool_bridge.py`.
**Modify:** `sandbox/python_worker.py`, `python_bootstrap.py`, `bootstrap_protocol.py`, `staging.py`; `tests/sandbox/test_python_worker` coverage in existing worker/activation suites as appropriate.

1. Test that fixed wrappers emit only declared requests, accept schema-matched positional/keyword bindings where supported, serialize bounded args and wait for a matching response. Reject stale/mismatched response/action/call IDs; forbid nested/concurrent calls and tool use in test operations. Test decimal arguments without widening native v1.
2. Implement one reader owner shared by the top-level worker loop and synchronous wrapper wait; never create two readers racing for stdin. Wrappers return normalized MCP tool content and explicitly surface tool errors. Infrastructure errors abort the affected action; a catchable Python exception must not let the worker silently complete after a poisoned bridge.
3. Inject schema-derived aliases only after verified confinement/activation; preserve final_answer and no-tools startup. Stage fixed stdlib modules only. Verify no MCP/SDK/jsonschema imports or new network/exec permissions in restricted workers.
4. Run isolated `tests/sandbox/test_tool_bridge.py tests/sandbox/test_tool_protocol.py tests/sandbox/test_staging.py tests/sandbox/test_activation.py tests/sandbox/test_python_bootstrap.py tests/sandbox/test_final_answer.py`.
5. Commit `feat: expose fixed Python tool wrappers inside confinement`.

## Task 9: Nonblocking supervisor dispatch and correct timer accounting

**Create:** `student/src/agent_smith/mcp/broker.py`, `student/tests/mcp/test_broker.py`, `student/tests/sandbox/test_tool_timing.py`.
**Modify:** `sandbox/native_transport.py`, `native_session.py`, `session.py`, `protocol.py`; `tests/sandbox/test_native_transport.py`, `test_native_session.py`, `test_session.py`, `test_protocol.py`.

1. Write fake-clock/pipe tests for action -> call -> response -> resume -> terminal, partial stdin writes, saturated pipes, output while a call is pending, protocol violation on premature completion, queue flooding and many calls. Supervisor must still drain/check deadlines while SDK is delayed.
2. Add bounded outbound frame queue and selector write-interest updates. Collector forwards intermediate tool events to nonblocking broker admission; no SDK call or blocking wait inside `drain`. Admission validates snapshot, argument schema, IDs/generation, quota and task remaining before enqueue. Do not trust worker-requested timeout or a child "please pause" message as authority.
3. Thread the task deadline and parent-owned active-time ledger through all three session layers. Existing `SandboxSession._submit` has a fixed wall deadline, so changing `NativeTransport` alone is insufficient. Exclude only the interval for an admitted outstanding external tool request; preserve remaining code time. No-tools paths retain current behavior. Paused active-wall time is not CPU-idle enforcement against hostile child threads.
4. Test: code spins before/after call; repeated calls cannot reset allowance; MCP waits cannot pause the task clock; qualification is charged; late cancelled result discarded; shutdown/checkpoint races; no replay after worker loss; setup/control-flow/cleanup failures retain existing behavior.
5. Run `.venv/bin/python -m pytest -q tests/mcp/test_broker.py tests/sandbox/test_tool_timing.py tests/sandbox/test_native_transport.py tests/sandbox/test_native_session.py tests/sandbox/test_session.py tests/sandbox/test_protocol.py`; commit `feat: dispatch sandbox tool calls without blocking native supervision`.

## Task 10: Root MBPP MCP server and confined tool

**Create:** `mcp_tools_mbpp.py`, `student/src/agent_smith/mbpp/mcp_server.py`, `student/tests/mcp/test_mbpp_server.py`, `student/tests/integration/test_mbpp_mcp.py`.

1. Test import has no startup side effects, root entry works from `student/`, config loads as data before tool admission, advertised `run_tests` schema contains only required `candidate_code`, and fixed tests cannot be replaced through arguments. No provider keys or hidden task lookup.
2. Implement the thin root entry with explicit installed/source-checkout package resolution outside the sandbox; no wildcard sys.path/environment dependence. Use official pinned SDK server APIs. SDK server loop owns discovery/call messages; one dedicated owned test-job thread runs the native backend, with cancellation event and owner-side cleanup. Do not block the SDK loop with native qualification or allow unlimited executor threads.
3. Exercise real SDK stdio through Task 6 runtime, our real server and Task 4 confined backend. Test correct/wrong/error/no-tests/timeout, test-configuration mismatch, concurrent/busy admission, stdout protocol cleanliness, stderr floods, cancellation and failed cleanup. Separate MCP `isError`, MBPP result status and infrastructure termination.
4. Run `.venv/bin/python -m pytest -q tests/mcp/test_mbpp_server.py tests/integration/test_mbpp_mcp.py tests/integration/test_mbpp_testing.py`.
5. Commit `feat: serve confined MBPP testing over MCP`.

## Task 11: Final-source verification reuse and application composition

**Create/extend:** `student/src/agent_smith/mbpp/verification.py`, `student/tests/mbpp/test_verification.py`, `student/tests/integration/test_sandbox_mcp.py`.
**Modify only if approved by broader MBPP execution:** `mbpp/agent.py` if that controller already exists; otherwise expose an integration port and defer full agent/CLI wiring.

1. With fake model/actions, test that sandbox-requested checks and parent final verification invoke the same discovered tool/raw name with the same fixed task tests. Final verification must send exact captured source, not a previous candidate or wrapper action.
2. Integrate action worker bridge with SDK thread and server. Parent may submit the final test after action completion using a distinct controller verification call identity, not a fabricated extra model iteration or stale action ID. `final_answer` ends solving; a failed final check does not call the model again.
3. Preserve the broader plan's unresolved no-public-tests output policy: return typed unverified evidence and leave the evaluator success policy to the MBPP controller design. Do not fabricate a test pass or silently decide a new success policy here. Keep final verification time/diagnostics available for honest task output.
4. Run `.venv/bin/python -m pytest -q tests/mbpp/test_verification.py tests/integration/test_sandbox_mcp.py tests/integration/test_mbpp_mcp.py`; include native no-network/outside-file/import denial regressions.
5. Commit `feat: reuse MCP test execution for final-source verification`.

## Task 12: Resources/prompts and unknown-server compatibility

**Create:** `student/src/agent_smith/mcp/capabilities.py`, `student/tests/mcp/test_capabilities.py`; extend fixture server and `tests/integration/test_sandbox_mcp.py`.

1. Test a non-MBPP server with tools of different names and argument shapes (including decimal values), advertised resources/templates/prompts and absent optional capabilities. No generic client branch may special-case `run_tests`.
2. Expose fixed `mcp_list_resources`, `mcp_read_resource`, `mcp_list_prompts`, `mcp_get_prompt` helpers plus templates discovery, using the same broker, limits and frozen capability policy. Preserve URI/prompt-argument semantics; a URI is not permission to read the parent's filesystem or fetch arbitrary URLs. Bound text/binary outputs and reject unsupported representations explicitly.
3. Reject reserved name collisions, malformed paginated responses and remote schema refs; verify prompt/resource content remains data, not automatic system instruction changes. Include discovered access docs in the manual without sending actual sensitive resources to the model unless explicitly requested/authorized.
4. Run `.venv/bin/python -m pytest -q tests/mcp/test_capabilities.py tests/mcp/test_discovery.py tests/integration/test_sandbox_mcp.py`.
5. Commit `feat: expose generic MCP resources and prompts to sandbox tools`.

## Task 13: Streamable HTTP adapter and transport parity

**Modify:** `mcp/transports.py`, connection config, `student/tests/mcp/test_http.py`, `student/tests/integration/test_mcp_http.py`; local fixture/server startup only.

1. Use a temporary loopback server with explicit cleanup, no persistent services. Prove initialization/discovery/call/results and resources/prompts work without changing broker/worker APIs. Our task-specific HTTP server is operator-started with private config; do not invent a generic task-config MCP method.
2. Test TLS verification configuration, cross-origin redirects rejected, no implicit OAuth/browser/key lookup, no credential forwarding, no reconnect/replay after call failure, disconnected SSE, malformed/oversized results, cancellation and slow streams. HTTP servers may continue effects after parent cancellation; document that honestly rather than claiming remote termination.
3. Validate pinned SDK context-manager tuple shapes and ownership. Use reviewed bounded transport hooks where SDK defaults lack input limits; do not silently accept unlimited SDK buffering.
4. Run `.venv/bin/python -m pytest -q tests/mcp/test_http.py tests/integration/test_mcp_http.py tests/mcp/test_transports.py`.
5. Commit `feat: support MCP streamable HTTP with transport-independent tooling`.

## Task 14: Activation review, regressions and public documentation

**Create:** `docs/specs/0005-mcp-sandbox-bridge.md` as the implemented contract only after gates pass.
**Update:** `student/README.md`, this plan's execution evidence, design status; optionally the HTML guide's status/link wording only to reflect verified implementation.

1. Review all authority boundaries: no keys/SDK in worker, no candidate exec in trusted process, canonical tests protected, no imports/policy widening, exact shell approvals unchanged, old native v1/no-MCP/chat behavior unchanged. Check SDK env, protocol output bounds and server/thread ownership independently from happy-path tests.
2. Run all new MCP/MBPP tests and the affected native sandbox suite. Run the README's isolated command if needed and label it accurately. Then attempt from `student/`:

   ```bash
   .venv/bin/python -m pytest -q
   ```

   Record pre-existing failures including the legacy regex fixture and any cloud/import blockers; do not fix unrelated tests or claim an isolated result is a full-suite pass.
3. Document explicit stdio root-server invocation, HTTP configuration, private task config lifetime, discovery/manual aliases, tool/report schema, timeout/cancellation behavior, startup/resource costs and cleanup limits. Publish no fabricated benchmark results. Broader MBPP evaluator activation and live provider testing stay under the earlier plan and require their own authorization/gates.
4. Inspect/stage only relevant files and commit `docs: document verified threaded MCP sandbox integration` after @verification-before-completion. No push unless requested.

## Execution evidence — 2026-11-27

- **Task 1 implemented and reviewed:** six new pure contract/test files under `student/src/agent_smith/{mcp,mbpp}/` and `student/tests/{mcp,mbpp}/`. Generic MCP values and MBPP test reports remain separate; no SDK imports, process/network activity or runtime activation.
- Specification review passed. Quality review found whole-output JSON serialization could amplify shared strings into roughly 512 MiB before rejecting the 64 KiB payload. A safe parent spy confirmed the path without allocating the oversized output. The fix checks incremental encoded chunks before retention/join; targeted re-review passed with no remaining findings in scope.
- Parent independently ran from `student/`: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mcp/test_contracts.py tests/mbpp/test_contracts.py tests/tools/test_mbpp.py tests/test_contracts.py`: **236 passed in 0.37s**, exit 0. This four-file isolated result is not a full-suite pass, SDK compatibility test or runtime integration result.
- **Task 0 remains gated:** the operator has not yet approved SDK installation or dependency/lock changes. Tasks 2–14 remain unimplemented. Existing unrelated listing-test edits and untracked evaluator files were preserved.

## Execution handoff

Choose direct sequential implementation or explicitly authorize delegated execution. Start with Task 0's compatibility/installation gate and Task 1 contracts. Keep protocol, thread runtime and testing changes inactive until their tests and security-contract review pass; do not turn all components on in a single unreviewed commit.

Success means real SDK stdio and HTTP, unfamiliar-server discovery, Python wrappers, confined fail-fast testing and responsive ownership/deadline behavior have evidence—not merely that a mock returned "passed". This plan is documentation; no package installation, runtime tests or benchmark execution occurred while writing it.
