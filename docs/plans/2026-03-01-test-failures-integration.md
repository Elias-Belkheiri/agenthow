# Test Failures and Integration Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Resolve reproducible failures, verify the full suite, then integrate only reviewed work into main and push normally.

**Architecture:** Keep MCP validation in the inactive owner before SDK requests; preserve bounded, fail-closed file traversal while returning readable results when child directories are inaccessible. Keep benchmark fixtures separate from production behavior and leave unrelated untracked moulinette files untouched.

**Tech Stack:** Python 3.10, pytest, MCP Python SDK, native macOS Seatbelt.

---

### Task 1: MCP client limits and ownership

**Files:** `student/src/agent_smith/mcp/client.py`, `student/tests/mcp/test_client.py`, `student/tests/fixtures/mcp/bounded_stdio_fixture.py`.

1. Reproduce failing client cases with `.venv/bin/python -m pytest -q tests/mcp/test_client.py` from `student/`.
2. Apply configured limits to discovery and outgoing request preflight, sanitize serialization limit failures, and preserve same-task ownership on cancellation (adjust the test to cancel the owning task, not a second task).
3. Run focused MCP tests; inspect changes, stage explicit paths and commit.

### Task 2: File listing traversal

**Files:** `student/src/agent_smith/tools/contracts.py`, `student/src/agent_smith/tools/files.py`, `student/src/agent_smith/tools/search.py`, `student/tests/tools/test_files.py`, `student/tests/tools/test_workspace.py`.

1. Reproduce existing failing regression tests and review glob/scan-cap behavior.
2. Avoid descending on nonrecursive patterns; report inaccessible child directories as truncation without losing readable files; omit protected credential paths in native listings while retaining fail-closed direct reads/search.
3. Run affected tool tests, inspect diff, stage explicit paths and commit.

### Task 3: Remaining suite failures

**Files:** `student/tests/test_provider_readiness.py`, `student/tests/sandbox/test_isolation.py` (only after root-cause confirmation).

1. Reproduce each failure independently, compare the test with the intended contract, and make the narrowest regression correction.
2. Run focused tests and commit reviewed changes.

### Task 4: Integration

1. Run `.venv/bin/python -m pytest -q` from `student/`; report any remaining failure honestly.
2. Inspect complete staged diff, secret-sensitive paths and `git diff --cached --check`; commit verified plan/docs if applicable.
3. Fetch/check remote main and branch ancestry, merge normally into main without discarding user changes, rerun full suite, push main without force and verify remote commit.
