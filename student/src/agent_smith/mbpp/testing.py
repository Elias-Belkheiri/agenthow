"""Synchronous public-test service, NOT an MCP server/client or SDK activation.

PublicTestRunner(config).run(candidate_code, *, cancelled=None) binds all tests,
imports, policy and the original absolute task deadline to a detached startup
snapshot. Only candidate_code is eventual model-tool input; cancelled is trusted
parent plumbing. Each admitted call uses a fresh qualified one-shot native owner.
There is no execution in this module, retry, worker reuse or unrestricted fallback.
Setup/cleanup, invalid arguments and busy admission raise, not candidate reports;
KeyboardInterrupt/SystemExit propagate with last_execution retained.

Output is layered: task_id, overall native status, derived verified,
terminal_received, report, supervision_error_code and supervision_error. A normal
terminal's report remains observational evidence even after finalization timeout
or cancellation. Without a terminal, only validated passes/actually active index
are reported; interrupted tests remain not_run. Supervision diagnostics never
replace the terminal diagnostic or masquerade as candidate failure.

The COMPLETE canonical outcome JSON (to_json_bytes, compact UTF-8, no ASCII
escaping) is <=65536 bytes, INCLUDING metadata and JSON escaping. Only terminal
diagnostic, stdout and stderr may be shortened, in that priority order, on code
point boundaries, setting report.truncated. Identity/status/counts/index are never
shortened. This is NOT an SDK envelope/framing budget: a future MCP adapter must
budget its own envelope and any text/structured-content duplication separately.
All output is untrusted data. Native cleanup is best-effort, not full descendant
containment; unconfirmed cleanup retains ownership and refuses replacement.
"""
from collections.abc import Callable
import json
from threading import Lock
from typing import Annotated, Literal

from pydantic import (BaseModel, ConfigDict, Field, computed_field, field_validator,
                      model_validator)

from agent_smith.mbpp.contracts import MBPPTestReport
from agent_smith.mbpp.server_config import MBPPServerConfig
from agent_smith.sandbox.native_tests import _NativeTestRun, NativeTestCleanupError
from agent_smith.sandbox.test_protocol import TestExecution, validate_test_request

MAX_OUTCOME_BYTES = 65536
_PARENT_FAILURES = frozenset({'timeout', 'cancelled', 'memory_limit', 'output_limit',
                              'protocol_error', 'worker_crash'})
_TERMINAL_STATUSES = frozenset({'passed', 'failed', 'error', 'unverified'})
NativeStatus = Literal['passed', 'failed', 'error', 'unverified', 'timeout', 'cancelled',
                       'memory_limit', 'output_limit', 'protocol_error', 'worker_crash']
ParentFailure = Literal['timeout', 'cancelled', 'memory_limit', 'output_limit',
                        'protocol_error', 'worker_crash']


def _canonical_bytes(data: dict) -> bytes:
    # All callers preflight text before serialization. Chunks and their retained
    # total are bounded; never dump native multi-MiB streams and then measure.
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    chunks = []
    remaining = MAX_OUTCOME_BYTES
    for chunk in encoder.iterencode(data):
        encoded = chunk.encode('utf-8')
        remaining -= len(encoded)
        if remaining < 0:
            raise ValueError('Complete test outcome exceeds JSON byte limit.')
        chunks.append(encoded)
    return b''.join(chunks)


class MBPPTestOutcome(BaseModel):
    """Immutable layered observations; serialization schema includes verified.

    verified is read-only/computed, never accepted as a constructor argument.
    terminal_received means an actual normal terminal report, not control flow.
    """

    model_config = ConfigDict(strict=True, extra='forbid', frozen=True, validate_default=True)

    task_id: Annotated[int, Field(ge=1, le=2**63-1)]
    status: NativeStatus
    terminal_received: bool
    report: MBPPTestReport
    supervision_error_code: ParentFailure | None = None
    supervision_error: str | None = Field(default=None, max_length=4096)

    @field_validator('report', mode='before')
    @classmethod
    def copy_report(cls, value):
        if type(value) is MBPPTestReport:
            # Do not trust model_construct/model_copy or an existing model's
            # validation history. Revalidate and detach the bounded plain data.
            value = dict(value.__dict__)
        return MBPPTestReport.model_validate(value)

    @computed_field
    @property
    def verified(self) -> bool:
        return (self.status == 'passed' and self.terminal_received
                and self.report.status == 'passed' and self.report.total > 0)

    @model_validator(mode='after')
    def consistent_outcome(self):
        if self.terminal_received:
            if self.report.status not in _TERMINAL_STATUSES:
                raise ValueError('Terminal evidence must be a normal test report.')
            if self.status not in _PARENT_FAILURES and self.status != self.report.status:
                raise ValueError('Normal overall and terminal statuses must agree.')
        else:
            expected = 'timeout' if self.status == 'timeout' else 'infrastructure_error'
            if (self.status not in _PARENT_FAILURES or self.report.status != expected
                    or self.report.error_code != self.status):
                raise ValueError('Missing terminal requires explicit partial parent-failure evidence.')
        if self.status in _PARENT_FAILURES:
            if self.supervision_error_code != self.status or not self.supervision_error:
                raise ValueError('Parent failure requires its supervision cause and diagnostic.')
        elif self.supervision_error_code is not None or self.supervision_error is not None:
            raise ValueError('Normal terminal cannot contain supervision failure metadata.')
        if self.supervision_error is not None:
            try:
                size = len(self.supervision_error.encode('utf-8'))
            except UnicodeError:
                raise ValueError('Supervision diagnostic must be UTF-8.') from None
            if size > 4096:
                raise ValueError('Supervision diagnostic exceeds byte limit.')
        self.to_json_bytes()  # Includes all nested text, metadata and escaping.
        return self

    def to_json_bytes(self) -> bytes:
        """Canonical complete outcome, <=64 KiB before any SDK framing."""
        return _canonical_bytes(self.model_dump(mode='json'))


class PublicTestBusyError(RuntimeError):
    """One test job is already admitted; no queue or extra owner was created."""


def _never_cancelled() -> bool:
    return False


def _take_json_text(text: str, budget: int) -> tuple[str, int, bool]:
    """Copy only a JSON-encoded-byte-bounded prefix, without encoding the tail.

    Cost excludes the surrounding quotes already present in the empty envelope.
    Iteration stops at the first discarded code point, even for huge streams.
    """
    used = end = 0
    for char in text:
        point = ord(char)
        if 0xD800 <= point <= 0xDFFF:
            raise ValueError('Native diagnostics must be UTF-8.')
        if char in ('"', '\\', '\b', '\f', '\n', '\r', '\t'):
            cost = 2
        elif point < 32:
            cost = 6
        else:
            cost = 1 if point < 128 else 2 if point < 2048 else 3 if point < 65536 else 4
        if used + cost > budget:
            return text[:end], used, True
        used += cost
        end += 1
    return text[:end], used, False


def _outcome(task_id: int, execution: TestExecution) -> MBPPTestOutcome:
    terminal = execution.report
    parent_failure = execution.status in _PARENT_FAILURES
    if terminal is not None:
        fields = dict(status=terminal.status, total=terminal.total, passed=terminal.passed,
            failed=terminal.failed, errored=terminal.errored, not_run=terminal.not_run,
            test_index=terminal.test_index, error_code=terminal.error_code)
        diagnostic = terminal.error
    else:
        fields = dict(status='timeout' if execution.status == 'timeout' else 'infrastructure_error',
            total=execution.total, passed=execution.passed_prefix, failed=0, errored=0,
            not_run=execution.total-execution.passed_prefix, test_index=execution.active_index,
            error_code=execution.status)
        diagnostic = None
    fields.update(stdout='', stderr='', failure_details=('',) if diagnostic is not None else (),
                  truncated=execution.truncated)
    metadata = dict(task_id=task_id, status=execution.status, terminal_received=terminal is not None,
        supervision_error_code=execution.status if parent_failure else None,
        supervision_error=execution.error if parent_failure else None)
    # Validate bounded metadata and empty bookkeeping BEFORE touching large output.
    base = MBPPTestOutcome(**metadata, report=MBPPTestReport(**fields))
    remaining = MAX_OUTCOME_BYTES-len(base.to_json_bytes())
    for name, text in (('failure_details', diagnostic), ('stdout', execution.stdout),
                       ('stderr', execution.stderr)):
        if text is None:
            continue
        copied, used, discarded = _take_json_text(text, remaining)
        fields[name] = (copied,) if name == 'failure_details' else copied
        remaining -= used
        fields['truncated'] |= discarded
    # false -> true shortens JSON by one byte; budgeting against the original
    # flag is conservative. No second oversized serialization/retry is needed.
    return MBPPTestOutcome(**metadata, report=MBPPTestReport(**fields))


class PublicTestRunner:
    """One synchronous admitted call at a time, one fresh native owner per call.

    Constructor is data-only. last_execution is an observation, NOT a successful
    service result after setup/control-flow/cleanup failure. Only last_outcome
    records a completed adaptation. Retain this runner on cleanup uncertainty;
    the existing native pending registry also retains the actual owners.
    """

    def __init__(self, config: MBPPServerConfig):
        if type(config) is not MBPPServerConfig:
            raise ValueError('Expected validated MBPP server configuration.')
        self._config = MBPPServerConfig(version=config.version, task_id=config.task_id,
            test_imports=config.test_imports, test_list=config.test_list,
            sandbox=json.loads(config._sandbox_json), task_deadline=config.task_deadline)
        self._source_bytes = sum(len(text.encode('utf-8')) for values in
            (self._config.test_imports, self._config.test_list) for text in values)
        self._lock = Lock()
        self._next_job_id = 1
        self._owner: _NativeTestRun | None = None
        self._last_execution: TestExecution | None = None
        self._last_outcome: MBPPTestOutcome | None = None

    @property
    def last_execution(self) -> TestExecution | None:
        return self._last_execution

    @property
    def last_outcome(self) -> MBPPTestOutcome | None:
        return self._last_outcome

    @property
    def cleanup_failed(self) -> bool:
        return self._owner is not None and self._owner.cleanup_failed

    def run(self, candidate_code: str, *, cancelled: Callable[[], bool] | None = None) -> MBPPTestOutcome:
        if not self._lock.acquire(blocking=False):
            raise PublicTestBusyError('A public test job is already running.')
        try:
            # Refusal preserves the uncertain owner's observations/references.
            if self.cleanup_failed:
                raise NativeTestCleanupError('Native test cleanup is unconfirmed.')
            self._last_execution = self._last_outcome = None
            if cancelled is not None and not callable(cancelled):
                raise ValueError('Cancellation must be a trusted callback.')
            if self._next_job_id >= 2**63:
                raise RuntimeError('Public test job identifiers exhausted.')
            cfg = self._config
            job = validate_test_request(dict(version=1, id=self._next_job_id, op='run_tests',
                candidate_code=candidate_code, test_imports=list(cfg.test_imports),
                test_list=list(cfg.test_list)))
            sandbox = cfg.sandbox
            if self._source_bytes + len(job.candidate_code.encode('utf-8')) > sandbox.max_code_bytes:
                raise ValueError('Combined test source exceeds configured byte limit.')
            self._next_job_id += 1
            # Assignment only after construction succeeds; retain the previous
            # confirmed-clean owner if constructor itself raises control flow.
            owner = _NativeTestRun(sandbox, task_deadline=cfg.task_deadline,
                                   cancelled=_never_cancelled if cancelled is None else cancelled)
            self._owner = owner
            try:
                execution = owner.run(job)
            finally:
                self._last_execution = owner.last_result
            # The actual owner already propagates these. Defense here prevents
            # an accidental returned control observation becoming ordinary data.
            if execution.control_flow is not None:
                if execution.control_flow.kind == 'keyboard_interrupt':
                    raise KeyboardInterrupt
                raise SystemExit(execution.control_flow.code)
            if owner.cleanup_failed:
                raise NativeTestCleanupError('Native test cleanup is unconfirmed.')
            outcome = _outcome(cfg.task_id, execution)
            self._last_outcome = outcome
            return outcome
        finally:
            self._lock.release()
