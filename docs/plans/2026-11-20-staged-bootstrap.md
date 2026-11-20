# Staged self-confinement bootstrap implementation plan

> **For execution:** Use executing-plans and test-driven-development. Continue on `feat/agentsmith-sandbox`; preserve the user's listing-test edits. No installs, privilege/service changes, global settings or push.

**Goal:** Stage fixed stdlib bootstrap source and prove self-confinement through a bounded setup protocol, without enabling generated execution or READY.

**Architecture:** Trusted parent copies a fixed source whitelist outside admitted writable roots and creates disposable allowed/control and outside-canary fixtures. Direct-spawned isolated Python validates a bounded setup frame, self-applies the dedicated Seatbelt policy without exec, checks actual read/append denial plus allowed write/read, then emits only a nonce-linked `confined` event. It accepts only a close message afterward; memory qualification/activation and persistent request supervision remain gates.

**Tech Stack:** Python 3.10 stdlib, existing bounded frame protocol, native spawn and identity-aware admission, pytest. No provider initialization in child.

---

## Scope within approved design

This implements the already-approved fixed trusted bootstrap/self-confinement
ordering. Reusing mutable workspace imports is rejected; claiming READY from an
API return code or worker boolean is rejected. Actual memory qualification and
bounded persistent supervision must precede a future execution-ready event.

### Parent staging

Create `student/src/agent_smith/sandbox/staging.py` and tests/test_staging.py under
tests/sandbox. Validate roots/interpreter installation before writes under scratch.
Private runtime must be disjoint from all configured writable roots, scratch and
interpreter installation. Copy only protocol.py, bootstrap_protocol.py and
python_bootstrap.py with empty package initializers. Bound source reads; reject
symlink/nonregular sources. Freeze files to0400/directories0500; this is a trusted
local source snapshot, not resistance to malicious same-user host processes.

Create private control subdirectory under admitted scratch and an existing
host-readable/writable outside canary in a separate private tree outside every
readable/writable runtime/root. Nonce is32 lowercase hex characters. Final policy
is admitted after staging/fixture creation. A frozen stage record supplies the
setup message and checks exactly the matching `confined` marker plus bounded,
regular, non-symlink control/canary contents. Fixed parent paths only; child fields
cannot select parent file reads. Context cleanup is best-effort, attempts all owned
trees and preserves original exceptions. Caller must close child before staging.

### Bounded setup data

Create `student/src/agent_smith/sandbox/bootstrap_protocol.py` and
`student/tests/sandbox/test_bootstrap_protocol.py`.

Use existing strict framed JSON, capped at256KiB per setup frame; profile at64KiB;
at most1024 unique parameter pairs, uppercase ASCII identifier keys <=64 bytes,
nonempty UTF-8 values/absolute fixture paths <=4096 bytes, no NUL. Oversized policy
refuses setup, never drops deny rules. Schema:
`{version:1,type:setup,nonce,profile,parameters,outside,control}`.
Exact confined marker `{version:1,type:confined,nonce}` and close message
`{version:1,type:bootstrap_close}`. No code, module path, executable object,
parent-authoritative memory status, permission update or execution-ready flag.
Read exactly one bounded frame (including split reads); partial/invalid data fails
closed. Writes handle short writes. Slow/blocking child reads require the future
parent supervisor's deadlines; no hard real-time claim.

### Fixed child bootstrap

Create `student/src/agent_smith/sandbox/python_bootstrap.py` and
`student/tests/sandbox/test_python_bootstrap.py`.

Resolve only its fixed staged import root under isolated Python, import stdlib and
the staged protocol, then read setup data. Bind sandbox_init_with_parameters and
sandbox_free_error exactly before applying profile; missing/rejected API refuses.
Free native errors without serializing their arbitrary text. Apply in-process,
with no subsequent exec. Only after actual outside read/append return EPERM/EACCES
and control write/read succeeds emit the confined marker. Unconfined/no-op setup,
wrong errno, missing fixtures or failed allowed control cannot count as denial.
Parent confirms fixture existence/contents independently. No eval/exec/codeop or
workspace imports, execution protocol, READY or user requests in this slice.
Only a strict close frame ends successfully; EOF/unexpected requests refuse.
Failures emit a fixed bounded diagnostic, not config/exception/secret text.

## Execution steps

1. Commit reviewed plan: `docs: plan staged self-confinement bootstrap`.
2. Write pure protocol/staging/bootstrap tests first; observe missing-module red.
   Cover types, duplicate keys/params, UTF-8/byte caps, short reads/writes, source
   isolation and cleanup, setup ordering/API errors/freeing, ineffective confinement,
   no generated execution, and parent marker/fixture validation failures.
3. Implement minimal modules. Native tests use stage_bootstrap + spawn_bootstrap
   with a bounded fixed harness. Confirm actual confined marker/control/canary;
   broad ineffective profile refuses; raw execute requests never create a marker
   file; staged sources survive application-source changes without reimporting it.
4. Run focused isolated tests, then prior consolidated matrix with the new tests.
   Run standard full suite; record the six documented pre-existing failures, not a
   blanket pass. Do not fix the user's test edits or unrelated regex/import tests.
5. Independent read-only review, red/green accepted fixes, update spec0004/README
   and this checkpoint. Inspect working/cached diffs and cached whitespace, stage
   explicit relevant paths and commit `feat: stage and self-confine trusted Python bootstraps`.

## Execution checkpoint

- Plan committed as `ae22c0f`. Three missing-module red imports observed before code.
- Exact message-type regression reproduced custom equality invocation before fix.
- Scratch-alias regression reproduced staging losing the original configured
  spelling; rebuilt policies now preserve it for fresh revalidation.
- Focused setup/staging/bootstrap: 79 passed. Actual consolidated isolated
  matrix: 860 passed in 9.54s. Native fixtures confirm staged real confinement,
  ineffective-profile refusal, allowed-control/EOF failures and no task execution.
- Standard full suite: 1283 passed, 6 failed, 1 skipped, 1 warning in 27.60s. Same
  documented regex fixture, readiness subprocess package-import issue and four
  cases in the untouched user-modified tools tests. No full-suite pass claimed.
- Independent read-only source review found no issues; reviewer inspected tests
  but did not execute them. No installs, hydration operations, service/settings
  changes or push. Public execution remains disabled.

## Remaining gates

Production memory qualification (sustained/threaded allocations, attempted removal,
configured-budget support and refusal), qualified activation/readiness, bounded
persistent supervision/admission, parent-only memory_limit outcomes, execution
namespace/import interface and multiline sandbox CLI. No public backend, MCP or
Linux in this slice. No full descendant containment or arbitrary-host guarantee.
