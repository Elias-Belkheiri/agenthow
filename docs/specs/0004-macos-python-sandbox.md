# 0004. Standalone macOS Python sandbox foundations

**Status: IN PROGRESS — configuration only; native execution is not enabled.**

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

MCP, Linux, the runnable sandbox CLI, persistent worker and native supervision are
not implemented by this slice. Strict RAM enforcement, persistent authority
comparison and final-answer semantics remain gates. Existing chat approval,
fail-closed setup and best-effort descendant-cleanup limitations are unchanged.
