# Threaded MCP Client and MBPP Server Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Connect sandbox Python tool wrappers to a threaded official Python MCP client and an MBPP server that executes candidate tests only in fresh native confinement.

**Architecture:** Keep native worker supervision in the trusted parent's current synchronous owner. A single dedicated MCP thread runs one long-lived async SDK owner task; bounded queues connect it to the supervisor. The same MCP test tool serves model requests and final-source verification, with canonical public tests fixed by private server startup configuration.

**Tech Stack:** Python 3.10, official Python `mcp==1.30.0` approved Task 0 pin (replaces vulnerable `1.28.0` candidate), Pydantic v2, JSON Schema validation, stdlib threads/queues/selectors/framed JSON, existing qualified native macOS sandbox, pytest.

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
- **Task 0 dependency/smoke work is implemented; activation gate remains CLOSED.** The operator approved project-local installation and dependency/lock changes. Advisory checks rejected `1.28.0`; the supervisor explicitly approved `1.30.0` within that authorization after same-v1/Python 3.10 checks. At the Task 0 checkpoint, Tasks 2–14 remained unimplemented; Task 2 progress is recorded below. Existing unrelated listing-test edits and untracked evaluator files were preserved. No staging, commit, push or runtime activation occurred in this Task 0 run.

### Task 0 compatibility/security evidence

Checked official PyPI metadata for `mcp/1.28.0`, `mcp/1.30.0`, current latest (`2.3.0`, not selected) and `jsonschema/4.26.0`. Both selected pins require Python >=3.10; the MCP wheel is non-yanked `py3-none-any`. The v1.30.0 tagged client session, stdio, Streamable HTTP, FastMCP, shared session/HTTP utilities and POSIX cleanup sources match the installed wheel byte-for-byte. No v2 examples/APIs were used.

Sources: [PyPI 1.30.0](https://pypi.org/pypi/mcp/1.30.0/json), [PyPI rejected 1.28.0](https://pypi.org/pypi/mcp/1.28.0/json), [jsonschema](https://pypi.org/pypi/jsonschema/4.26.0/json), [official published advisories](https://api.github.com/repos/modelcontextprotocol/python-sdk/security-advisories?per_page=100), [GitHub exact-version query](https://api.github.com/advisories?ecosystem=pip&affects=mcp%401.30.0&per_page=100), and OSV `POST https://api.osv.dev/v1/query` with `{"package":{"name":"mcp","ecosystem":"PyPI"},"version":"1.30.0"}` (also queried 1.28.0).

Advisories affecting the rejected 1.28.0 candidate (v1 ranges; each identifier links to its official advisory):

| Advisory | v1 affected range | v1 patch | Concern |
| --- | --- | --- | --- |
| [GHSA-rwrf-2pqf-9j8j](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-rwrf-2pqf-9j8j) | >=1.10.0,<1.30.0 | 1.30.0 | Client retrieves server-chosen output-schema `$ref` URLs |
| [GHSA-5h93-6whr-6q8j](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-5h93-6whr-6q8j) | >=1.8.0,<1.30.0 | 1.30.0 | HTTP cross-origin redirect header/body disclosure |
| [GHSA-84m7-p3x7-pcfv](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-84m7-p3x7-pcfv) | >=1.8.0,<1.30.0 | 1.30.0 | HTTP server session accumulation |
| [GHSA-qx49-fqc8-xw99](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-qx49-fqc8-xw99) | >=1.9.1,<1.30.0 | 1.30.0 | OAuth credentials sent to server-selected issuer |
| [GHSA-w4fh-qvv9-3v23](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-w4fh-qvv9-3v23) | >=1.10.0,<1.30.0 | 1.30.0 | Server bearer-token audience validation |
| [GHSA-vj7q-gjh5-988w](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-vj7q-gjh5-988w) | <1.28.1 | 1.28.1 | Deprecated WebSocket Host/Origin validation |
| [GHSA-fmmv-w9g8-j3gc](https://github.com/modelcontextprotocol/python-sdk/security/advisories/GHSA-fmmv-w9g8-j3gc) | <1.29.1 | 1.29.1 | Unbounded HTTP server/OAuth request bodies |

PyPI/OSV/GitHub exact-version checks returned no known matches for 1.30.0. All published official repository advisory ranges checked exclude it. **Index completeness is not guaranteed:** the HTTP request-body advisory was present in the official repository but absent from the exact-version 1.28.0 index results; WebSocket appeared again as alias `PYSEC-2026-3483`. OAuth/WebSocket paths are not activated here. PyPI advisory fields for each newly locked transitive version and jsonschema were empty; this was not a complete transitive security audit. Advisory absence does not establish safety or hard input bounds.

### Task 0 dependency delta and verification

- Environment remains `student/.venv`, Python **3.10.19**, existing `/Users/Elias/.local/bin/uv` **0.9.2**. No environment replacement, project rebuild, global installation or cloud hydration. Provider readiness check reported local files, so no import blocker was bypassed.
- Added direct exact pins `mcp==1.30.0` and `jsonschema==4.26.0`. No current application jsonschema import exists; the direct declaration is explicitly required for future schema admission. Existing locked jsonschema, LiteLLM **1.106.6**, httpx **0.28.1**, Pydantic **2.14.1**, OpenAI **2.54.0**, AnyIO **4.16.0** remain unchanged. MCP's httpx >=0.27.1,<1 and Pydantic >=2.11,<3 constraints accept those versions.
- Lock adds MCP plus ten transitive packages: `cffi==2.1.1`, `cryptography==50.0.2`, `httpx-sse==0.4.3`, `pycparser==3.11`, `pyjwt==2.15.1`, `python-multipart==0.0.32`, Windows-only `pywin32==312`, `sse-starlette==3.5.1`, `starlette==1.7.0`, `uvicorn==0.54.0`. These are MCP's HTTP/server/auth dependencies (crypto via PyJWT), not optional application services being started. Ten packages were installed; pywin32 is lock-only on macOS. Parsed before/after lock comparison shows no removed packages or changed existing records except the root project's two direct dependency declarations. No unlocked upgrades.
- **TDD red:** from `student/`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mcp/test_sdk_compatibility.py`: **1 failed**, solely `ModuleNotFoundError: mcp` inside the new smoke test, before dependency edits/install. Further cases are baseline SDK characterization, not application fixes. An initial fixture annotation `-> dict` produced text-only output; inspecting real SDK metadata generation showed `dict[str, Any]` is required for root structured output on Python 3.10. Only the trusted fixture was corrected.
- Resolution: `/Users/Elias/.local/bin/uv lock --python .venv/bin/python`; inspected additive diff, then `/Users/Elias/.local/bin/uv sync --locked --inexact --no-install-project --dry-run --python .venv/bin/python` showed only ten installs, no upgrades/removals. Executed the same sync without `--dry-run`; `/Users/Elias/.local/bin/uv pip check --python .venv/bin/python`: **76 packages checked, compatible**.
- Standard SDK selection: `.venv/bin/python -m pytest -q tests/mcp/test_sdk_compatibility.py`: **16 passed in 6.23s**.
- Required isolated SDK + contract selection: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mcp/test_sdk_compatibility.py tests/mcp/test_contracts.py tests/mbpp/test_contracts.py tests/tools/test_mbpp.py tests/test_contracts.py`: **252 passed in 6.51s**. This is an isolated selection, not a full-suite result.
- Affected mocked provider selection: `.venv/bin/python -m pytest -q tests/providers/test_factory.py tests/providers/test_litellm_client.py tests/providers/test_native_tools.py`: **100 passed in 4.40s**, one Pydantic `ReadOnly` TypedDict warning. Only mocked HTTP/fake credentials; no live provider calls. Counts overlap neither with a claimed full suite nor any newly claimed application MCP integration. Full suite not run in Task 0; unrelated legacy regex fixture untouched.

### Task 0 parent acceptance

Specification and code-quality reviews passed for the dependency/characterization slice only. Parent re-ran the five-file isolated SDK/contracts selection: **252 passed in 6.89s**; mocked-provider selection: **100 passed, 1 warning in 4.56s** (existing Pydantic TypedDict `ReadOnly` warning). Parent `uv pip check` confirmed **76 packages compatible**. Parsed lock comparison confirmed eleven additive package records, zero removals, and no changed pre-existing record except root dependency declarations. Full suite and application MCP runtime integration were not run; activation remains CLOSED for the blockers below.

### Task 0 transport findings — activation blockers

The 16 tests exercise real installed APIs with a tiny trusted finite stdio fixture and HTTPX MockTransport (no external transport network). Every SDK transport/session context enters/exits in one persistent async owner task, with nested LIFO close. Fixture subprocesses use explicit absolute interpreter/script/cwd, Python isolated mode, a 20-second alarm and test-level deadlines; recorded child processes have failure-only kill/reap backstops. No candidate/model code executes.

- Real stdio initialize/list/call returns text plus structured content when typed accordingly. Transport yields **two streams**; HTTP yields **two streams plus session-ID callback**. `ClientSession` read timeout is a `timedelta`. Borrowed HTTP clients remain caller-owned; SDK-created clients close with the transport; session close issues DELETE by default. Tests preserve owner-task identity through exit.
- `env={}` still inherits SDK defaults (POSIX HOME/LOGNAME/PATH/SHELL/TERM/USER). Explicit values override defaults; arbitrary environment variables/provider keys are omitted. Tests observe actual child environment and launch arguments, and inject only a helper-local fake environment for filtering checks, never mutating parent environment.
- **No hard pre-parse stdio line cap:** a finite 70,000-byte text result buffers until newline and is then parsed/yielded, beyond the planned 64 KiB admission budget. EOF drops an unterminated final JSON line. Invalid JSON yields an exception, then transport continues; application must impose fatal-corruption policy. Rendezvous streams do not bound this preceding string allocation.
- **No bounded/sanitized stderr drainage:** SDK passes the supplied real file descriptor directly to the subprocess, not a bounded log consumer. The test observes all 70,000 stderr bytes written to a temporary file without truncation; default stderr likewise has no application logging policy. A file sink is not a disk/memory-limit solution.
- **HTTP response bounds unresolved:** both JSON (`response.aread()`) and SSE event assembly accept finite >64 KiB payloads before application admission; tests assert that behavior without high-memory examples. The 1.30 server request-body fix does not establish client response limits, SSE limits or our stricter budgets.
- **HTTP reconnect policy conflicts with design:** a POST SSE EOF carrying an event ID triggers automatic GET resumption with Last-Event-ID, without reposting the call. The finite test observes four GET resumptions, beyond the nominal two-attempt constant: successful EOF resets counters; source also has recursive resumption. GET streams reconnect automatically. No unconditional bounded reconnect or no-reconnect guarantee is established. Same-origin redirects may be followed; cross-origin redirects are rejected even with caller HTTPX `follow_redirects=True` (tested), but stricter application origin/TLS/auth admission remains future work.
- A timed-out stdio call raises MCP error 408; cancelling only the request child returns locally. Neither automatically stops the trusted server's operation: its completion marker and late reply still arrive, with exactly one invocation/no retry. The public message handler receives the late response as an unknown-request-ID `RuntimeError`. Remote effects cannot be reported cancelled merely because a waiter returned. Explicit cancellation/close/deadline policy remains unresolved.
- **Late-reply close race found during verification:** an intermediate parallel rerun produced **249 passed, 2 failed** in the isolated selection and **14 passed, 1 failed** in the SDK selection: `ExceptionGroup(BrokenResourceError)` from stdio `stdout_reader.send()` after ClientSession closed its receive stream. The server-work marker precedes response delivery; it is not a safe quiescence barrier. Source catches `ClosedResourceError` there, not `BrokenResourceError`. The ordinary cancellation tests now wait for the public late-reply callback (condition-based synchronization, not an SDK patch); a new deterministic test sends a finite reply only after session close and asserts the actual BrokenResourceError group. Its first characterization additionally assumed clean child exit, but AnyIO cancellation may SIGKILL the child: inspection confirmed that cleanup path, and the test now asserts reaping **before** its failure-only backstop without claiming graceful exit. The three cancellation/late-reply cases passed three consecutive runs; final full selections are recorded above. This does not solve production close races or authorize suppressing those errors.
- Normal direct-child close and a child ignoring EOF/SIGTERM are reaped (SIGKILL escalation observed). SDK starts a new process session/group on POSIX, waits two seconds before escalation and uses best-effort process-group cleanup. This is **not full descendant containment**, proof against escaped children or proof of close under every owner cancellation/deadline race. No dedicated runtime thread/join/replacement policy is implemented or tested here.

**Stop gate:** dependencies may remain installed and smoke-tested, but no SDK transport is activated in application code. Independent review must resolve bounded pre-parse stdio/HTTP/SSE adapters, bounded sanitized stderr, reconnect policy and deadline/cancellation/process/thread ownership before runtime activation. Task 2 pure protocol work is separately planned; Task 5 transport implementation is not implicitly authorized by these characterization tests.

### Task 2 parent acceptance

- Added only `student/src/agent_smith/sandbox/tool_protocol.py` and `student/tests/sandbox/test_tool_protocol.py`: inactive stdlib-only v2 envelopes, pure compatibility selection, bounded embedded JSON and per-action call state. Existing native v1 framing/activation, staging, worker, session and transport paths were not modified.
- Exact request/response variants include generation/action/call IDs, raw discovered tool names and separate tool-result/tool-error/infrastructure-error outcomes. Numeric payload tokens have an explicit 1024-digit engineering ceiling. No tool dispatch, schema-semantic admission, deadlines or SDK activation is implemented by this codec.
- Specification review passed. Quality review found a P2 sticky-failure violation when a paused public iterator resumed after another feed poisoned the decoder. A bounded parent repro confirmed it. Per-envelope failure checks and regression cases for framing/envelope poisoning fixed it; targeted re-review passed with no remaining findings in scope.
- Parent independently ran from `student/`: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/sandbox/test_tool_protocol.py tests/sandbox/test_protocol.py tests/sandbox/test_bootstrap_protocol.py tests/mcp/test_contracts.py tests/mbpp/test_contracts.py`: **446 passed in 0.51s**, exit 0. This is an isolated five-file selection, not full-suite or runtime-integration evidence.
- At the Task 2 checkpoint, Tasks 3–14 remained unimplemented; Task 3-A1 progress is recorded below. SDK transport hardening/ownership activation gate remains CLOSED. User-owned listing-test edits and evaluator files remain untouched.

### Task 3-A1 parent acceptance — inactive fixed-test protocol

- Task 3 was split into an independently reviewed pure codec/collector slice, then a future fixed worker/native-integration slice. Added only `student/src/agent_smith/sandbox/test_protocol.py` and `student/tests/sandbox/test_test_protocol.py`; no worker, staging, bootstrap, session or transport changes. This is **not completion of Task 3**.
- Independent private test-mode v1 envelopes carry immutable bounded source jobs, test-started/test-passed progress, output, normal fail-fast reports and typed control flow. Collector validates trusted total and contiguous progress. Parent-failure snapshots preserve completed passes and the actually active test, including all-passes-before-missing-terminal without inventing unfinished tests or verified success. `test_load_error` identifies invalid canonical test-source compilation before progress.
- The first writer stopped at a provider usage limit after leaving two files; a same-mechanism recovery preserved and self-reviewed them. Specification review passed. Quality review found a P2 in-process custom-key-hook issue before exact string-key rejection; parent confirmed it with bounded repros. Bounded key-type checks were moved before outer/nested lookup, regression tests added, and targeted re-review passed. This was not a wire-worker escape.
- Parent independently ran from `student/`: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/sandbox/test_test_protocol.py tests/sandbox/test_protocol.py tests/sandbox/test_bootstrap_protocol.py tests/sandbox/test_tool_protocol.py tests/mbpp/test_contracts.py`: **493 passed in 0.34s**, exit 0. Isolated data-contract tests only; no native execution, full-suite or application MCP integration claim.
- Next prerequisites: correct parent `MBPPTestReport` mapping for pre-progress `test_load_error`, interruption between tests and all-passes-before-terminal failure; then implement/review the fixed worker and explicitly selected private native test mode with actual confinement tests. No public testing or MCP authority is enabled. The Task 0 transport-hardening activation gate remains CLOSED.

### Task 3-A2 parent acceptance — truthful report states

- `MBPPTestReport` now admits pre-progress `test_load_error`, parent interruptions between tests with no observed active index, and parent interruptions after all pass events but before a final report. Counts remain truthful and overall status remains `timeout`/`infrastructure_error`, never a verified pass. If an active index exists, it must still be the next uncompleted test.
- Added regression tests before changing the validator; preserved strict counters, fail-fast accounting, diagnostics and immutable snapshots. Updated only the inactive test-protocol module's explanatory docstring outside the model/tests. Runtime mapping adapter and native execution remain pending.
- Specification and independent quality reviews passed with no findings. Parent independently ran the seven-file isolated selection (`tests/mbpp/test_contracts.py`, `tests/sandbox/test_test_protocol.py`, `tests/sandbox/test_protocol.py`, `tests/sandbox/test_tool_protocol.py`, `tests/mcp/test_contracts.py`, `tests/tools/test_mbpp.py`, `tests/test_contracts.py`): **697 passed in 0.63s**, exit 0. This is not full-suite or native-integration evidence.
- Task 3 is still partial: fixed worker/private native mode and qualified execution tests have not been implemented. SDK transport-hardening activation gate remains CLOSED; unrelated user changes remain untouched.

### Task 3-B parent acceptance — 2026-11-28 private native execution

- Added fixed `sandbox/test_worker.py` and private `sandbox/native_tests.py`, with explicit `activate_tests` / nonce-bound `ready_tests` (`capability: run_tests`), fixed staging additions and narrow default-preserving backend hooks. Public action activation/readiness, `SandboxSession`, native factory and REPL stay unchanged; no SDK/application MCP activation.
- The worker compiles all sources before any execution, keeps harness machinery outside candidate globals, refreshes safe assertion builtins, emits typed fail-fast progress/reports and propagates recorded control flow. The private one-shot owner creates fresh roots, retains ownership on uncertain cleanup, distinguishes setup refusal from exchange failure and checks finalization against the task deadline. Existing native cleanup grace is not a hard real-time or full-descendant guarantee.
- Specification review found a P1 empty exception-name diagnostic, confirmed in actual confinement; a fixed nonempty fallback and load/test-phase regressions corrected it. Security/quality review found a P1 post-finalization timeout erasing observed failed/errored counts; retaining immutable terminal evidence separately from overall status and requiring both passing statuses for `verified` corrected it. Targeted re-reviews passed; no remaining findings in reviewed scope.
- Parent independently ran the required eleven-file isolated native/legacy selection from Task 3-B: **469 passed in 26.43s**, no skips, exit 0. It includes real qualified confined execution and pure ownership/protocol tests; it is not a full-suite or MCP integration result.
- Parent full `.venv/bin/python -m pytest -q`: **2008 passed, 6 failed, 1 skipped, 7 warnings in 62.32s**, exit 1 — **not a full-suite pass**. All six failures match the baseline recorded in `docs/plans/2026-11-20-sandbox-completion.md` and spec 0004: legacy double-escaped `test_re_module`; readiness subprocess unable to import the source-checkout package; two user file-listing cases and two user workspace-listing cases. Those files/behaviors were not changed. Warnings include six pytest collection warnings for test-named source modules/classes and the existing Pydantic TypedDict `ReadOnly` warning; no warning-free claim.
- The fixed/private native Task 3 execution prerequisite is now implemented. Task 4 server configuration/report adaptation, SDK hardening and MCP runtime integration remain pending. Overall timeout/cancellation and retained terminal test evidence are distinct; future adapters must not flatten them into contradictory counts or verified success. The Task 0 transport-hardening activation gate remains CLOSED.

### Task 4-A parent acceptance — 2026-11-29 private startup configuration

- Added `mbpp/server_config.py` and `tests/mbpp/test_server_config.py` only, plus this evidence. Frozen `MBPPServerConfig` holds copied canonical public sources and a revalidated sandbox snapshot; public accessors return detached copies. Exact six-field v1 JSON includes task identity, sources, private-root-only settings and a finite same-host deadline. Constructors perform no filesystem/clock/network/execution work.
- File helpers require existing owner-only directories and regular single-link owner-only files, reject final symlinks/dataless/nonregular inputs, bound reads/JSON allocation and serialized size, publish exclusively without overwriting, and close descriptors/remove only owned partial inodes on failure. Directory ancestry remains trusted; no ACL/race-proof/lifecycle guarantee. Caller owns the directory until server shutdown is confirmed.
- Specification review passed. Quality review found a P2 path-bearing `RuntimeError` from Python 3.10 ancestor symlink loops, confirmed for both APIs in a temporary directory. A resolution-only redacted `OSError` translation and actual-loop/nonresolution-error regressions corrected it; targeted re-review passed.
- Parent independently ran `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mbpp/test_server_config.py tests/mbpp/test_contracts.py tests/test_contracts.py tests/sandbox/test_config.py tests/sandbox/test_test_protocol.py` from `student/`: **530 passed in 0.46s**, exit 0. This isolated data/file-contract selection is not a full-suite, native-execution or MCP-runtime result.
- Task 4 report adaptation remains pending, as do the actual MCP server/client, sandbox bridge and lifecycle composition. No SDK connection or server starts from these helpers. Overall supervision status and retained terminal evidence must remain separate in the forthcoming adapter; Task 0 transport-hardening activation gate remains CLOSED. User changes remain untouched.

### Task 4-B parent acceptance — 2026-11-29 public-test service adaptation

- Added only `mbpp/testing.py`, its fake-owner unit tests and qualified native integration tests, plus parent documentation. `PublicTestRunner(config).run(candidate_code, *, cancelled=None)` binds immutable canonical tests/policy/deadline, validates before fresh owner creation, admits one synchronous job without queuing, preserves lifecycle observations and propagates explicit service errors/control flow. No SDK/server/client/worker-bridge activation.
- Approved layered `MBPPTestOutcome` separates overall status/supervision cause from observed or partial `MBPPTestReport`; verification is computed from nonempty terminal pass plus overall pass. A timeout/cancellation after terminal retains real failure/error counts without claiming success. Entire canonical compact UTF-8 outcome JSON is at most 65,536 bytes, including metadata/escaping; text-only truncation is explicit and future SDK envelopes need separate budgeting.
- Specification and independent security/quality reviews passed with no findings. Parent required seven-file isolated service/config/native selection: **549 passed in 10.88s**, exit 0, including real qualified native execution. This is not full-suite or application MCP evidence.
- Parent full `.venv/bin/python -m pytest -q`: **2230 passed, 6 documented baseline failures, 1 skipped, 7 warnings in 71.87s**, exit 1 — **not a full-suite pass**. Same regex, readiness subprocess import and four untouched user listing cases as the prior full run; same six source collection warnings and existing Pydantic warning. No unrelated fixes or user-file staging.
- Task 4's private configuration/native-test service prerequisite is implemented. Task 5 transport hardening is the next gate: pre-parse stdio/HTTP/SSE and stderr bounds, no automatic reconnect/replay, and explicit ownership/cancellation/close semantics must be designed/reviewed before SDK transport activation. The actual threaded client, server, sandbox bridge, evaluator integration and live benchmarking remain pending.

### Task 5-A parent acceptance — 2026-11-29 inactive bounded stdio wire codec

- The source-backed transport design review accepted public SDK `ClientSession`/`SessionMessage` plus an application-owned bounded stdio adapter: default SDK stdio accumulates input before parsing and does not bound stderr. HTTP public-hook parity remains an evidence gate, not implied permission to fork/patch SDK or write a replacement HTTP protocol.
- Added only `mcp/wire.py` and its data-codec tests. APIs: exact frozen tighten-only `WireLimits`; `JsonRpcLineDecoder.iter_feed/feed/finish`; plain-dictionary `encode_jsonrpc`; sanitized `WireError`. No process, SDK session, thread, server, native bridge or application connection is activated.
- Adopted engineering ceilings: 8 KiB chunks; 2 MiB line excluding LF (CR counts); depth 40/root zero, 262,144 nodes including keys, 1,024 numeric digits; receive lifetime 64 MiB including framing / 1,024 messages. These do not widen semantic 64 KiB argument/result or 256 KiB discovery/manual caps. Encoding is incremental; lexical preflight precedes JSON/SDK materialization. No RSS bound is claimed.
- Parent resolved the worker's envelope question: choose the official request/notification/response/error class by reserved-field presence, validate strictly, then wrap in the official SDK message. This prevents permissive union fallback for invalid IDs without implementing MCP methods. Existing finite trusted SDK regression fixtures were explicitly authorized; no new process activation was needed by the codec.
- Worker reported missing-module RED then GREEN. Separate specification and security/quality reviews both found no issues and approved **inactive codec only**. Parent read both new files and independently ran `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mcp/test_wire.py tests/mcp/test_contracts.py tests/mcp/test_sdk_compatibility.py`: **229 passed in 7.40s**, exit 0. This is isolated evidence, not a full-suite pass; full suite was not rerun for this slice (prior Task 4-B full evidence above).
- Next: outgoing SDK-object projection and owned stdio/process/stderr teardown, then generic typed session and Task 6 thread. Still blocked: HTTP/SSE/reconnect proof; complete normalized SDK-result budgeting (pre-envelope 64 KiB is not sufficient); cooperative native-job cleanup and abrupt MBPP-server-loss evidence. Existing semantic contracts stay unchanged. Activation remains **CLOSED**; unrelated user changes remain untouched.

### Task 5-B1 parent acceptance — 2026-11-29 bounded outgoing SDK projection

- Extended only `mcp/wire.py` and its tests, plus parent documentation. `encode_session_message` projects exact SDK generic envelopes and exact error data without reading metadata values or invoking dumps/serialization hooks. Fixed public field schemas plus bounded raw Pydantic storage are an explicit pinned-layout assumption, not a general model serializer. Plain encoder admission and existing wire/semantic caps remain unchanged.
- Preflight checks original root identity/required/reserved fields before optional-None omission, bounds physical keys/counts (including excluded extras), and checks the lazy projected graph before shallow dictionary materialization. Invalid constructed/copied/mutated models cannot become a different envelope kind. Nested SDK/URI/custom objects stay unsupported at this generic boundary; typed SDK operation conversion occurs earlier.
- Specification review passed. Initial security/quality review **blocked** on a concrete custom session-key hook: `object.__getattribute__(message, 'message')` could invoke a hostile string-key comparison before rejection. Parent confirmed the bounded repro (`calls == ['key_eq']`); the initial missing-source-path import attempt did not execute the repro, then temporary `PYTHONPATH=src` enabled it.
- Parent added four regression cases before changing implementation and observed **4 expected failures**. The minimal correction validates exact raw session dictionary, bounded physical field count and all key types/names before looking up the message; metadata values remain unread. Independent security re-review approved the correction and inactive projection with no remaining findings.
- Parent independently ran `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mcp/test_wire.py tests/mcp/test_contracts.py tests/mcp/test_sdk_compatibility.py` after the correction: **396 passed in 7.44s**, exit 0. Isolated result only; full suite not rerun for this slice. No unrelated edits staged.
- Next is owned bounded stdio/process/stderr transport with quiescent delivery and confirmed/uncertain cleanup ownership. Earlier SDK operation serialization still requires semantic admission **before invocation**; this projection does not solve that boundary. Generic client, thread, server, HTTP, normalized SDK-result budget and nested native-job cleanup evidence remain pending. Actual application activation stays **CLOSED**.

### Task 5-B2 parent acceptance — 2026-11-29 bounded owned stdio adapter

- Added only `mcp/transports.py`, `tests/mcp/test_transports.py`, and a finite trusted stdio fixture; no client/thread/server/worker/native integration. The adapter uses explicit Darwin asyncio subprocess launch plus owned raw pipes, official SDK-compatible rendezvous streams, bounded wire codec/projection, count-only stderr, fatal-state admission revocation, and same-owner quiescence/cleanup. It fails closed off the supported backend.
- Parent confirmed the two handoff findings before accepting the correction: an already-queued rendezvous send could be received after `_fail`/deadline but before scheduled quiescence; a late spawn exception closed child FDs but did not recheck registry release. TDD regressions cover both. Fix closes SDK receive admission synchronously in the fatal transition, and late spawn failure closes inherited child FDs then retries final release. A receiver that already consumed a message before the failure transition cannot be undone; remote effects are not claimed cancelled.
- Specification review and separate security/quality review found no remaining issues. Both approved only the inactive stdio adapter, not application activation. Parent independently ran from `student/`: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q tests/mcp/test_wire.py tests/mcp/test_transports.py tests/mcp/test_contracts.py tests/mcp/test_sdk_compatibility.py`: **443 passed in 10.22s**, exit 0. Isolated evidence, not full-suite or end-to-end evaluator evidence.
- Cleanup remains cooperative/best-effort, not hard wall-time or full descendant containment. Future runtime must retain the same owner registry/event loop through uncertain cleanup; independently sessioned native test jobs need their own cooperative cleanup/loss tests. SDK operation serialization/admission before the transport, typed generic client, thread runtime, broker/worker integration, MBPP server, HTTP and normalized 64 KiB SDK-result budget remain pending. No SDK connection or application tool activation.

## Execution handoff

Choose direct sequential implementation or explicitly authorize delegated execution. Start with Task 0's compatibility/installation gate and Task 1 contracts. Keep protocol, thread runtime and testing changes inactive until their tests and security-contract review pass; do not turn all components on in a single unreviewed commit.

Success means real SDK stdio and HTTP, unfamiliar-server discovery, Python wrappers, confined fail-fast testing and responsive ownership/deadline behavior have evidence—not merely that a mock returned "passed". The original plan was documentation-only. Subsequent authorized installation and compatibility-test evidence is recorded above; it is not evidence of application MCP activation, full-suite success or benchmark execution.
