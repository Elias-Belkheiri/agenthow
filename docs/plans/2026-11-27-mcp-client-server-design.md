# MCP client, server and sandbox bridge design

**Status:** Architecture approved. SDK installation/characterization, pure contracts, private native test mode, fixed startup configuration and the synchronous public-test service are implemented. The actual MCP transport/client/server and action-worker tool integration remain future work, blocked on transport hardening review. This is not an end-to-end MBPP evaluator. See the execution plan for verified scope and known baseline failures.

**Target:** The operator's current qualified native macOS machine, Python 3.10. Unsupported platforms refuse execution. This does not add Linux support.

**Related:** [MBPP implementation plan](2026-11-25-mbpp-agent.md), [execution illustration](../mbpp-execution-flow.html), [native sandbox contract](../specs/0004-macos-python-sandbox.md), [MCP execution plan](2026-11-27-mcp-client-server.md).

## 1. Approved decisions

1. Use the official Python MCP SDK outside the restricted worker.
2. Start with a local stdio server; add streamable HTTP behind the same generic client interface.
3. Put the SDK event loop in one dedicated parent-owned thread, leaving the existing native worker supervisor synchronous and responsive.
4. The sandbox subsystem owns the MCP integration; generated Python sees only fixed-code callable wrappers, not SDK objects, credentials, networking or process-launch capabilities.
5. Discover once at startup. Freeze the validated tool set for the task and derive both manual and wrappers from that snapshot. A tools-changed notification invalidates the snapshot and stops subsequent calls; no silent remapping.
6. Allow one synchronous tool call at a time, correlated to the active action and call IDs. No automatic call retry, reconnection/replay, provider fallback or task restart.
7. Our root `mcp_tools_mbpp.py` server receives immutable public tests through a private startup configuration file. It exposes `run_tests(candidate_code: str)`.
8. Each test call runs imports, exact candidate source and canonical public assertions in a fresh confined test worker. Stop at the first assertion failure or execution error; record unexecuted tests.
9. Both model-requested testing and controller-requested final verification use the same MCP `run_tests` path. `final_answer` is sandbox-provided, never MCP. Capture ends solving; a failed final verification does not restart it.
10. Exclude external tool waiting from the action's code-execution allowance without resetting that allowance. The single overall task deadline never pauses.

These decisions satisfy the intended architecture, not evidence that the requirements are implemented or tested. Resources/prompts exposure, unknown-server compatibility and both transports are acceptance work, not optional claims of completion.

## 2. Processes, threads and authority

```text
Trusted application process
  Controller + native worker supervisor (current synchronous owner)
    - task, provider keys/calls, admission, task deadline, output
    - parses bounded worker events; validates external action requests
    - enqueues commands and polls bounded completion messages
           | bounded command/completion queues
  One dedicated MCP I/O thread
    One long-lived async owner task
      SDK transport -> ClientSession -> discovery/calls/cancellation/close
           | stdio initially / streamable HTTP later
Independent configured MCP server
  Our MBPP server: fixed public test configuration, no provider credentials
    One bounded native test-execution owner at a time
           | native confinement and bounded execution protocol
    Fresh confined test worker

Separate persistent confined action worker
  Generated Python -> fixed wrapper -> parent-controlled pipe -> supervisor
```

The local MCP server is an independent security domain, not confined merely because an action called it. Our own server deliberately delegates all candidate/import/assertion execution into confinement. An unknown configured server has its own authority; the action sandbox cannot make its actions safe. Operator configuration selects/authorizes the server, not model text.

The action worker and test worker get disjoint private writable roots. The canonical test configuration, staged runtime and parent credentials are outside action/test writable authority. No hidden tests, reference solutions or evaluator internals are loaded by the solving agent.

Only one test job may be live per local MBPP server. Per-process memory qualification remains unchanged; simultaneous action/test workers and qualification probes can consume substantial host memory. This is not a hard aggregate memory limit. Host-capacity testing is an activation gate.

## 3. SDK choice and lifecycle

Research performed 2026-11-27 identified official `mcp==1.28.0` as a concrete v1 candidate with PyPI `Requires-Python: >=3.10`. Version-tagged source contains `ClientSession`, `stdio_client`, `streamable_http_client` and `FastMCP`. The latest package metadata was 2.3.0 at research time; do not mix latest/v2 examples with the pinned v1 API.

The initial **`mcp==1.28.0` candidate was rejected at Task 0**: official advisories include client remote-schema retrieval and cross-origin redirect vulnerabilities. The supervisor approved the safety-driven same-v1 substitution **`mcp==1.30.0`** after checking Python >=3.10 metadata, version-tagged sources and advisory ranges. Task 0 installed that exact pin and direct `jsonschema==4.26.0` (the existing locked version, needed for future schema admission), without changing existing dependency versions. Real Python 3.10 smoke/characterization and mocked provider tests passed; no relevant known advisory matched 1.30.0 in the checked sources. This is neither an audit nor evidence of bounded transport safety. Activation remains blocked on pre-parse bounds, stderr handling, reconnect policy and cancellation/ownership review; see the execution plan.

All transport/session context entry and exit occurs in **the same long-lived async owner task**, in the dedicated thread, with LIFO cleanup (`ClientSession` before transport). AnyIO task/cancel-scope ownership must not be split across unrelated `run_coroutine_threadsafe` submissions. A persistent command loop dispatches requests; cancellation may require one supervised child task, but ownership/close remains with the original owner task.

The main supervisor never calls `Future.result()` or blocking `Queue.get()` while native code is active. It checks completion queues on every bounded selector tick, continuing to drain pipes and check cancellation. Queue saturation returns a bounded explicit error; it cannot create another thread or unbounded backlog.

### Inactive bounded stdio wire prerequisite (Task 5-A)

The reviewed implementation in `mcp/wire.py` uses public SDK JSON-RPC envelope
models and `SessionMessage`, not a replacement MCP method implementation. The
future stdio adapter must use bounded application-owned pipes; wrapping the
SDK's already-parsed stdio output cannot impose pre-parse limits.

`WireLimits` accepts only exact positive integers that tighten these ceilings:
8 KiB read chunks, 2 MiB complete JSON lines excluding LF, depth 40 (root zero),
262,144 nodes including keys, 1,024 numeric digits, and receive-lifetime limits
of 64 MiB including framing / 1,024 messages. CRLF is accepted with CR counted
against the line cap. These are engineering wire limits, **not increases** to
the 64 KiB semantic argument/result or 256 KiB aggregate discovery/manual caps.
JSON objects, encoder strings and SDK copies allocate additional bounded memory;
the frame cap is not an RSS guarantee.

`JsonRpcLineDecoder` checks framing/UTF-8 and lexical budgets before JSON/SDK
materialization. It rejects duplicate keys, nonfinite numbers, lone surrogates,
blank lines and nonempty unterminated EOF. Presence-selected official envelope
classes prevent the SDK union from treating an invalid request ID as a
notification. Strict supported IDs are strings/integers, never bool/float/null;
null error IDs are unsupported by the pinned SDK. Failures are sticky, messages
sanitized, and overlapping/abandoned active iterators fail closed. Clean finish
alone is idempotent. `encode_jsonrpc` accepts exact plain JSON dictionaries and
returns bounded compact UTF-8 plus LF; it does not project arbitrary SDK objects.

`encode_session_message` now projects only exact public SDK `SessionMessage` /
`JSONRPCMessage` and the four generic envelope classes; exact `ErrorData` is
supported only at the error envelope's error field. It never reads metadata
values or calls SDK dumps/serialization hooks. Physical session/model storage
and keys are bounded and checked before field lookup/copy; actual root identity
and required/reserved fields are checked before optional-None omission. A lazy
internal graph preflight precedes shallow projection; nested payloads stay exact
plain JSON. This deliberately depends on pinned Pydantic raw field/extra storage
with public field-layout checks and fail-closed rejection on incompatible layout.
It is not a general SDK/Pydantic/URI serializer.

The SDK can serialize typed operation data **before** the transport receives a
generic message. This helper does not bound that earlier operation: semantic
admission before SDK invocation remains a separate client gate.

### Inactive owned stdio adapter (Task 5-B2)

The reviewed `mcp/transports.py` is Darwin/asyncio-only and starts one explicit
argv/cwd/environment subprocess with application-owned POSIX pipe descriptors.
Only the parent pipe ends are nonblocking; public asyncio FD readiness APIs keep
reads bounded rather than relying on hidden StreamReader buffers. The SDK receives
rendezvous memory streams containing official `SessionMessage` objects. The
existing strict wire decoder and outbound SDK-message projection remain the only
framing/projection paths; this adapter does not implement MCP methods or a client.

Stderr is continuously drained in bounded chunks, counted only, and fails closed
past 65,536 bytes. Fatal protocol/pipe/process/stderr errors close SDK receive
admission synchronously, before asynchronous quiescence can run. Quiescence
cancels and joins delivery/read/write pumps before SDK session exit; teardown
then performs bounded discard drains, EOF/TERM/KILL/reap and descriptor/task
cleanup. The original task deadline stops admission and cannot yield success;
a separate fixed shutdown grace is cleanup only. No retry or reconnection exists.

`PendingStdioOwners` retains unresolved startup, process, task and descriptor
ownership and refuses replacement through that same trusted registry. A late
spawn failure closes child pipe descriptors and retries final release. The future
runtime must retain one registry and keep its event loop alive while owners remain
pending; independent trusted callers can deliberately create independent
registries. A cleanup grace is not a hard wall-time guarantee, and direct-child
reaping/process-group signals do not prove arbitrary descendants or an
independently sessioned native test job stopped.

Independent specification and security/quality reviews approved this inactive
adapter and both lifecycle regressions. Parent isolated selection:
`tests/mcp/test_wire.py tests/mcp/test_transports.py tests/mcp/test_contracts.py
tests/mcp/test_sdk_compatibility.py`: **443 passed in 10.22s**. This is not a
full-suite pass or application integration result.

Remaining gates: semantic admission before SDK operations (which may serialize
before transport), transport-independent typed client, dedicated-thread
ownership, broker/action-worker integration, MBPP server/job loss handling and
complete normalized SDK result budgeting. HTTP requires a separate public-hook
proof gate for JSON/SSE/compression/redirect/reconnect bounds; no SDK fork is
implied.
The eventual MBPP server must budget its **complete normalized SDK result**
within 64 KiB, reserving wrapper/representation overhead and trimming only
explicitly marked report text. A 64 KiB pre-envelope outcome cannot be assumed
to fit unchanged; larger wire framing does not resolve this acceptance gate.
Killing an MCP server process group also does not prove its independently
sessioned native test job stopped: cooperative cleanup and abrupt server loss
need separate evidence, retained uncertainty and no replacement on unconfirmed
cleanup. No full-descendant containment claim is made.

Python cannot safely kill an arbitrary stuck thread. A bounded failed join means cleanup is unconfirmed: mark the runtime unusable, retain ownership and refuse replacement startup. Do not label a daemon-thread exit as confirmed cleanup. SDK shutdown behavior must be validated before activation; process-wide hard termination, if needed operationally, is not a thread-containment guarantee.

## 4. Startup and discovery

1. Trusted controller validates one task and snapshots its public imports/assertions.
2. Create a private owner-only task directory/configuration outside worker roots; enforce file size/type/permissions and validate contents again in the server. Test strings are data at loading time.
3. Start the configured interpreter and root server script using an explicit argv/cwd, no shell. SDK/venv imports must work from `student/` and other documented cwd values, without installing the root script as a package or adding workspace to confined imports.
4. Use a minimal server environment. The pinned SDK merges `server.env` with its own default environment (including HOME/PATH); an empty env argument does not mean an empty process environment. Override safe defaults explicitly, avoid provider keys, use explicit interpreter/script paths and verify actual child inheritance in tests. Never temporarily mutate global `os.environ` in a multithreaded process.
5. SDK performs initialization and capability negotiation. Discover paginated tools and, when advertised, resources, resource templates and prompts. Unsupported optional capabilities are absent, not failed initialization.
6. Bound and validate tool/schema/description data before use. Do not fetch remote JSON Schema `$ref` targets; use local, resource-limited validation or reject unsupported schemas explicitly.
7. Freeze server identity, raw names, safe Python aliases and schemas. Reserve `final_answer`, builtins, internal transport symbols and bridge helper names. Valid nonreserved Python names may be exposed directly; other names get deterministic collision-free aliases recorded in the manual. Duplicate/ambiguous mappings fail startup. Server text is never interpolated into executable Python.
8. Inject wrappers only into the action worker after confined readiness. No SDK, jsonschema or Pydantic is staged into the restricted runtime. Read-only schema/manual data and fixed stdlib wrapper code are staged/activated under the existing trust boundary.

Tool descriptions and outputs are untrusted content, not controller instructions. Discovery is not permission to access a new host path, launch a command or obtain a credential. Provider prompts include only the intended public data/manual.

## 5. Three distinct protocols

**Native worker protocol:** current four-byte length-prefixed bounded JSON frames. Existing v1 accepts only signed-64-bit integers, strings, booleans, lists, objects and null, and has strict event kinds. It cannot directly carry arbitrary MCP JSON numbers or tool events.

**New bridge extension:** negotiate an explicit v2 bridge capability/version during activation, preserving strict v1 behavior when tools are absent. Keep action IDs distinct from call IDs. Use a separately validated bounded JSON text payload for general tool arguments/results, allowing finite numeric values without widening v1's bootstrap protocol or treating strings as executable source. No NaN/infinity, duplicate keys, recursive/unbounded structures or pickle. Tests must prove that protocol/activation mismatches fail before generated code runs.

Illustrative v2 frames (exact schema is fixed in execution Task 2):

```json
{"version":2,"id":3,"type":"tool_request","call_id":1,"name":"run_tests","arguments_json":"{\"candidate_code\":\"def square(x): return x*x\"}"}
```

```json
{"version":2,"id":3,"type":"tool_response","call_id":1,"ok":true,"result_json":"{\"status\":\"failed\",\"passed\":0,\"failed\":1,\"not_run\":1}"}
```

A true `ok` means the request completed with a tool result, not that a candidate passed. A failed assertion is ordinary MBPP result data. An MCP tool error (`isError`) is not a transport failure; keep it explicit. Malformed framing, stale IDs, unexpected events, tool-set invalidation and disconnected transport are infrastructure failures and stop affected execution. Worker messages remain untrusted requests and never expand authority.

**MCP protocol:** official SDK manages initialization and JSON-RPC `tools/list`, `tools/call`, resources and prompts operations over the selected transport. Internal worker frames are not MCP messages. The SDK connection itself never crosses into the worker.

## 6. Calls and responsiveness

The action worker's fixed wrapper validates serialization, emits a request frame and waits for one matching reply using the inherited input pipe. It must not consume a later action request while waiting. Tool responses resume the suspended action; they are not new execute submissions. The top-level worker reader and wrapper cannot race for stdin.

The supervisor validates current action, monotonic unique call ID, frozen name/alias mapping, schema, size, quota and budget before admitting a call. It enqueues an immutable copied command tagged with the runtime generation. All responses are matched against generation/action/call; late replies after cancellation are discarded and cannot satisfy a newer call.

`NativeTransport.pump` currently writes only one initial payload. It must gain bounded queued outbound frames and nonblocking partial-write handling, registering write interest when replies become available. Parsing a tool request must enqueue work and return immediately: no SDK I/O inside a pipe-drain callback. The `EventCollector` must recognize intermediate tool events without accepting them as a terminal result. Unexpected completion while a call is pending is a protocol violation.

Server-side native test execution must also not block the MCP server's SDK loop. Our server uses one owned test-execution thread/job with a cancellation event passed to native supervision; close of the native session remains with that job's owner. A bounded busy response rejects concurrent calls. No unbounded threadpool or extra jobs on retry.

## 7. Test tool contract

Input is one required string `candidate_code`; no model-controlled task IDs, paths, imports, official tests, executable command or server selection. Server owns the fixed tests and launch policy.

The implemented Task 4 service returns a **layered immutable `MBPPTestOutcome`**, rather than flattening supervisory failure into test bookkeeping:

- `task_id`, overall native `status`, computed read-only `verified`, and `terminal_received` (a real normal terminal report, not control flow).
- Nested `report: MBPPTestReport` carries `status`, `total`, `passed`, `failed`, `errored`, `not_run`, `test_index`, `error_code`, bounded `failure_details`, `stdout`, `stderr` and `truncated`. Assertion failure counts as failed; an exception during a test counts as errored. Candidate/import/test-source load failures precede progress and leave every test not run.
- Optional `supervision_error_code` / `supervision_error` describe overall timeout, cancellation, memory/output limit, protocol failure or crash separately. They are absent on ordinary terminal outcomes. Setup/cleanup/busy/invalid-input errors remain explicit service exceptions; native control flow propagates, not ordinary test-result data.

With no normal terminal, the nested partial report records only validated passes and an actually observed active index; interrupted tests remain not completed. With a validated terminal followed by timeout/cancellation during finalization, preserve its actual pass/fail/error counts and diagnostic, while the outer failure keeps `verified=false`. A completed failed assertion must never be relabeled not-run. Empty tests yield `unverified`, never a verified pass. Overall and report status must both be passing, with a nonempty terminal, for `verified=true`.

`PublicTestRunner(config).run(candidate_code, *, cancelled=None)` binds fixed configuration/deadline, admits one synchronous call at a time and creates one fresh native owner per valid call. Complete canonical compact UTF-8 outcome JSON is capped at **65,536 bytes including metadata and escaping**. Only diagnostic/stdout/stderr text may be shortened, in that retention priority, with explicit truncation and valid code-point boundaries; identity/status/counters/index are unchanged. This cap is **before** future SDK envelope/framing or text/structured-content duplication, which require separate budgeting. No MCP server/client starts from this service.

Pin bookkeeping/compile/test machinery in a fixed staged worker operation, not model-visible `exec`/`compile` helpers. Execute candidate/import/tests only after confinement, with assertions enabled. Candidate `print('passed')`, a call to `final_answer`, redefining a harness-like global, or a swallowed exception must not become a test result. Do not claim adversarial CPython-proof testing; the documented trusted-local limitations remain.

Use SDK structured tool content/output schema where supported by the pinned version, with a consistent bounded text rendering for providers/clients that use textual tool content. Preserve generic MCP content types in a discriminated representation; do not silently stringify arbitrary results as MBPP reports. Reject or reference unsupported large binary content without writing arbitrary server-supplied paths. `final_answer` cannot be called recursively by test candidates to complete the action worker.

## 8. Timers, limits and cleanup

Use one parent-owned absolute task deadline (MBPP: 120 seconds from entry). The action's code timer is an active-wall-time allowance, not a CPU accounting or proof that a malicious child is idle while waiting. Pause only for an admitted outstanding call; resume its remaining allowance after reply. Startup/admission and finalization remain budgeted. The action worker must not issue unrelated traffic while logically waiting.

This requires coordinated changes to `SandboxSession`, `NativeBackend` and `NativeTransport`: the existing fixed outer session deadline would otherwise terminate a worker during valid tool waiting. Merely extending the transport deadline is incorrect. No-tools sessions keep their existing timeout behavior. A fresh test worker has an independent configured execution cap, clipped to task remaining time; no nested tool access or `final_answer` completion capability in test mode.

The local server receives a trusted same-host monotonic task deadline in its private config. Parent still owns enforcement and cancellation. A remote HTTP server is not assumed to share that clock or honor cancellation: apply parent deadlines, request cancellation, and report remote effects as potentially ongoing. No task-specific configuration protocol is invented for arbitrary servers; our MBPP HTTP server is operator-started with its own fixed config.

Initial engineering defaults, separate from subject limits: 64 discovered tools; 256 KiB combined manual/schema budget; 64 KiB candidate/argument/result payloads; bounded JSON depth 32 and node count 8192; 4 calls/action and 16/task; one in-flight request, one bounded completion and one independent shutdown/cancellation signal. Limits are trusted settings and may be made stricter. Resource/prompt access shares the same quotas and deadlines. Truncation is explicit; an over-limit structured result must return an error or an explicitly truncated typed envelope, never malformed JSON.

SDK transports may buffer data before application checks. Confirm/enforce pre-materialization wire bounds and stderr limits, or use a reviewed bounded transport adapter with SDK types/session. Post-parse size checks alone are not hard memory enforcement for untrusted servers. Stop activation if an adapter/security contract is unresolved; do not monkeypatch the SDK globally or claim its defaults provide these bounds.

Close sequence: stop admitting calls, signal cancellation through a separate control path, ask SDK/server to cancel where supported, finish native cleanup, close session/transport in owner task, confirm thread termination, then remove private task files. Retain references/files needed for diagnosis if ownership is unconfirmed. No replacement runtime on unknown cleanup. All cleanup is best-effort, not full descendant containment. Normal shutdown is idempotent.

## 9. Resources, prompts, HTTP and scope

Broader subject compliance requires more than `run_tests`. Expose discovered resources/templates/prompts through fixed documented helpers (e.g. `mcp_list_resources`, `mcp_read_resource`, `mcp_list_prompts`, `mcp_get_prompt`) and preserve URI/argument/result semantics. Their names are reserved, their operations use the same broker, and only the configured server is contacted. Resource URIs are not host paths or permission to fetch arbitrary URLs. MCP prompt content remains untrusted data until an explicit controller policy chooses its use; it cannot rewrite the system prompt automatically.

The HTTP adapter must preserve the same contracts: operator-selected endpoint, TLS verification, no silent redirect/credential forwarding to other origins, no automatic OAuth browser interaction/key discovery, no automatic call replay/reconnect. Local loopback HTTP is used for integration tests; no services/global settings are changed. Optional transport credentials belong only to trusted configuration, never generated code, logs or schema manuals.

This design does not implement native provider function calling as a substitute for sandbox Python tool calls, Linux support, an arbitrary remote MBPP task-configuration endpoint, general shell tools, hidden-test access, an aggregate memory limit or the remainder of SWE-bench.

## 10. Acceptance evidence and sources

Required gates: fake transport/unit tests; real SDK stdio fixtures; protocol/worker integration without SDK imports in confinement; real native MBPP tests; responsive cancellation/deadline races; unknown tools/resources/prompts fixtures; streamable HTTP; affected native/chat/provider regressions. Full-suite results must be distinguished from isolated suites and pre-existing failures. One successful MBPP task is not the 4/5 random-task threshold.

Version-specific sources (initial planning used v1.28.0; Task 0 rechecked the approved v1.30.0 substitution):

- Rejected candidate metadata: https://pypi.org/pypi/mcp/1.28.0/json
- Installed version metadata: https://pypi.org/pypi/mcp/1.30.0/json
- Official advisories: https://github.com/modelcontextprotocol/python-sdk/security/advisories
- Exact-version advisory queries: https://api.osv.dev/v1/query and https://api.github.com/advisories?ecosystem=pip&affects=mcp%401.30.0
- Official versioned client session: https://github.com/modelcontextprotocol/python-sdk/blob/v1.30.0/src/mcp/client/session.py
- Stdio transport (including environment merge): https://github.com/modelcontextprotocol/python-sdk/blob/v1.30.0/src/mcp/client/stdio/__init__.py
- HTTP transport: https://github.com/modelcontextprotocol/python-sdk/blob/v1.30.0/src/mcp/client/streamable_http.py
- FastMCP server: https://github.com/modelcontextprotocol/python-sdk/blob/v1.30.0/src/mcp/server/fastmcp/server.py
- AnyIO cancellation/task ownership: https://anyio.readthedocs.io/en/stable/cancellation.html

No live provider, dataset download, SDK install, runtime activation or full-suite execution occurred while initially writing this design. The separately authorized Task 0 SDK installation/verification is recorded in the execution plan; it does not authorize runtime activation. Additional transport hardening and unsupported schema handling remain explicit review gates.
