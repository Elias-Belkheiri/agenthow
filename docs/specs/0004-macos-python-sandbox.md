# 0004. Standalone macOS Python sandbox foundations

**Status: IN PROGRESS — configuration and data protocol; native execution is not enabled.**

The agreed architecture and staged implementation are in
[the design](../plans/2026-11-12-macos-python-sandbox-design.md) and
[the implementation plan](../plans/2026-11-12-macos-python-sandbox.md).
This does not replace either the existing chat tools or the legacy MBPP executor.

## Configuration contract

`agent_smith.sandbox.config.SandboxConfig` is a Pydantic v2 external settings
model; `load_config(path)` reads JSON. It does not launch code, resolve/admit
filesystem roots, enforce resource limits, or construct execution authority.
Unknown fields and type coercion are rejected, including bool/string integer
limits. Lists are independent per instance but remain mutable settings, not a
security-policy snapshot. A future controller must snapshot/revalidate settings
before assigning authority.

Fields and supported structural bounds:

- `authorized_imports`: up to 512 distinct module names or terminal `.*` subtree
  patterns, at most 256 characters each. Empty means no permitted imports.
  Defaults follow the PDF example (math, collections, itertools, re, json,
  typing, functools, operator, heapq, bisect, copy, string, random, datetime,
  array, cmath, with the specified submodule patterns).
- `allowed_directories`: up to 32 distinct canonical absolute non-root POSIX
  paths, at most 4096 characters each. No control characters, parent traversal,
  redundant separators/dot segments or trailing separator. Empty permits no
  direct user file access. Defaults are `/testbed` and `/tmp/agent`.
  Missing directories can be represented; later admission must refuse unsafe or
  unavailable roots rather than broaden permissions or create them implicitly.
- `max_execution_time_seconds`: integer 1..300, default 30.
- `max_memory_mb`: integer 1..1048576, default 512. This number is a request,
  **not evidence of RAM enforcement**; native startup policy remains unresolved.
- `max_stdout_bytes`, `max_stderr_bytes`: integer 1..16777216 each, default 65536.
- `max_code_bytes`: integer 1..1048576, default 65536.

JSON loading reads at most 65536 bytes plus one overflow-detection byte. Invalid
UTF-8/JSON, duplicate keys, non-finite constants, excessive parser nesting, invalid
model values and oversized files fail. Filesystem errors propagate to callers.

## Data protocol contract

`agent_smith.sandbox.protocol` is stdlib-only. It encodes JSON objects as a
four-byte network-order length plus UTF-8 payload. Incremental decoding retains
at most one bounded frame; it rejects duplicate keys, non-integer numbers,
unsupported types, invalid UTF-8, excess nesting/nodes, and signed-64-bit integer
overflow. No executable deserialization, Python parsing, process launch, or tools.

Requests carry version 1, a positive signed-64-bit ID, operation `execute` or
`check_complete`, and source bounded by UTF-8 bytes. Defaults: 64 KiB source,
2 MiB maximum frame. Worker events must match the version/ID/operation and exact
schemas. Parent timeout/crash statuses cannot be asserted by a worker result.

`EventCollector` accounts cumulative decoded stdout/stderr bytes, actual incoming
wire bytes, and event count independently. Defaults: 64 KiB per stream, 4 MiB
wire, 4096 events. Supported ceilings: 16 MiB per stream, 64 MiB wire, 65536 events;
these are limits, not guaranteed output allowances when framing overhead exhausts
a different ceiling first. Stdout is framed protocol; raw stderr is separately
accounted data, never commands. Invalid/raw fd-1 framing fails closed. Invalid or
incomplete raw-stderr UTF-8 is omitted from text rendering; its bytes still count.

A fatal framing/schema/order/output error permanently poisons the collector.
`failure()` can render prior validated partial output with explicit truncation
and state loss; `finish()` cannot turn the failed request back into success.
Native supervision must still kill the worker and detect unexpected idle output;
the collector alone does neither. Child terminal events remain untrusted data.

Remote control flow is data until the controller handles it. Exit codes have tags
for exact builtin None, signed-64-bit int (not bool), or UTF-8 string up to 4096
bytes. Unsupported values use an explicit lossy diagnostic, never user repr/str
or class reconstruction. Final-answer transport is capped at 64 KiB; its execution
semantics remain a later gate. Error text is capped at 4096 bytes.

## Verification and limitations

Focused config/contracts command from `student/`:

```bash
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 .venv/bin/python -m pytest --noconftest -q \
  tests/sandbox/test_config.py tests/test_contracts.py
```

The parent observed the expected missing-module red test before implementation,
then **139 passed** (reconfirmed after the cloud-file interruption). An independent
read-only source review found no configuration defects; it did not run tests.
This is not full-suite validation or native-isolation verification.

Protocol tests were added before implementation. An independent source review
identified non-sticky collector failures; four new regressions reproduced it and
passed after poisoning was made permanent. No native execution is inferred from
these data-only tests. Run `tests/sandbox/test_protocol.py` with the same isolated
pytest options above.

MCP, Linux, the runnable sandbox CLI, persistent worker and native supervision are
not implemented by this slice. Strict RAM enforcement, persistent authority
comparison and final-answer semantics remain gates. Existing chat approval,
fail-closed setup and best-effort descendant-cleanup limitations are unchanged.
