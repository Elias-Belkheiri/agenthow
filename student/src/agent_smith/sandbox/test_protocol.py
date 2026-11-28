"""INACTIVE private fixed-test v1 codec; no worker, execution or activation.

This is NOT action-v1 or tool-bridge-v2. It only reuses protocol.py's generic
4-byte network-order length framing (2 MiB JSON body, strict native JSON,
signed64 integers, depth32/root=0 and 8192 nodes including object keys).
Exact envelopes, all keys required, no additional keys:
  job: version=1, id, op='run_tests', candidate_code, test_imports, test_list
  progress: version=1, id, type='test_started'|'test_passed', index
  output: version=1, id, type='stdout'|'stderr', text
  report: version=1, id, type='test_report', status, total, passed, failed,
          errored, not_run, test_index, error_code, error
  control: version=1, id, type='control_flow', kind, code
IDs are exact positive signed64 ints; indices are one-based. Job source is
UTF-8 data only: candidate and each string <=65536 bytes, imports <=64, tests
<=512, combined decoded source <=262144 bytes. Empty strings/lists are valid.
The aggregate source bound is checked BEFORE generic serialization: even worst
case JSON escaping fits the separate 2 MiB frame ceiling. No unbounded source
iterables, whole-job serialization before validation, paths or policy fields.

Reports allow passed (nonempty/all passed), unverified (empty), failed
(assertion_failed), error (test_error, candidate_load_error, import_load_error,
test_load_error). Failure/error requires nonempty UTF-8 error <=4096 bytes;
passed/unverified require null error/error_code/test_index. Load errors precede
ALL progress and leave every test not_run. A per-test failure/error completes
one outstanding started index. All counters must agree with the trusted job
and validated contiguous started/passed prefix, not child-claimed totals.

verified=True requires BOTH overall status='passed' and a complete nonempty
validated passing report. report=None represents parent failure without a normal
validated terminal or typed control flow, preserving only validated passed
progress and active index; interrupted tests remain not_run. A native owner may
retain a completed validated report after finalization timeout/cancellation:
report counts/index/diagnostic are observational evidence, NOT overall run-success
authority. Overall status/error reflect supervision and verified remains false.
All passes followed by missing terminal is still unverified infrastructure
failure with not_run=0, never an invented unfinished test. MBPPTestReport can
represent parent failure states and test_load_error; runtime mapping remains
pending, and this module imports no parent models. ControlFlow is data; native
integration must preserve KeyboardInterrupt/SystemExit semantics.

Collector settings are trusted parent-only: default 64 KiB/stream, 4 MiB total
wire (including raw stderr), 4096 events; configurable ceilings match generic
native bounds (16 MiB/stream, 64 MiB wire, 65536 events). Output chunks <=64 KiB.
Streams retain at most their byte cap; invalid/truncated UTF-8 is omitted on
rendering. Parsing/state/output failures are sticky. Prior validated progress
and bounded output survive later corruption; no worker may claim parent OOM,
timeout, cancellation or other supervisory authority. No confinement or
adversarial CPython-proof result authenticity is established by this codec.
"""

from dataclasses import dataclass

from .protocol import (
    ControlFlow, FrameDecoder, MAX_ERROR_BYTES, MAX_EVENTS, MAX_FRAME_BYTES,
    MAX_OUTPUT_BYTES, MAX_WIRE_BYTES, OutputLimitExceeded, ProtocolError,
    _identifier, _limit, _text_bytes, decode_exit_code, encode_frame,
)

MAX_STRING_BYTES = 65536
MAX_JOB_SOURCE_BYTES = 262144
MAX_IMPORTS = 64
MAX_TESTS = 512
_HEADER = {'version', 'id', 'type'}
_REPORT_FIELDS = {'status', 'total', 'passed', 'failed', 'errored', 'not_run',
                  'test_index', 'error_code', 'error'}
_LOAD_ERRORS = frozenset({'candidate_load_error', 'import_load_error', 'test_load_error'})
_PARENT_FAILURES = frozenset({'memory_limit', 'timeout', 'output_limit',
                              'worker_crash', 'protocol_error', 'cancelled'})


def _keys(value: object, names: set[str]) -> None:
    if (type(value) is not dict or len(value) != len(names)
            or any(type(key) is not str for key in value) or set(value) != names):
        raise ProtocolError('unexpected test message fields')


def _identity(message: dict) -> None:
    if type(message['version']) is not int or message['version'] != 1:
        raise ProtocolError('unsupported test protocol version')
    _identifier(message['id'])


@dataclass(frozen=True)
class TestJob:
    """Detached immutable source snapshot returned by validate_test_request."""

    id: int
    candidate_code: str
    test_imports: tuple[str, ...]
    test_list: tuple[str, ...]

    def as_request(self) -> dict:
        return dict(version=1, id=self.id, op='run_tests',
                    candidate_code=self.candidate_code,
                    test_imports=list(self.test_imports), test_list=list(self.test_list))


def validate_test_request(message: dict) -> TestJob:
    _keys(message, {'version', 'id', 'op', 'candidate_code', 'test_imports', 'test_list'})
    _identity(message)
    if type(message['op']) is not str or message['op'] != 'run_tests':
        raise ProtocolError('unsupported test operation')
    size = len(_text_bytes(message['candidate_code'], MAX_STRING_BYTES))
    for name, maximum in (('test_imports', MAX_IMPORTS), ('test_list', MAX_TESTS)):
        values = message[name]
        if type(values) is not list or len(values) > maximum:
            raise ProtocolError('invalid source list or count')
        for text in values:
            size += len(_text_bytes(text, MAX_STRING_BYTES))
            if size > MAX_JOB_SOURCE_BYTES:
                raise ProtocolError('combined test job source exceeds limit')
    return TestJob(message['id'], message['candidate_code'],
                   tuple(message['test_imports']), tuple(message['test_list']))


@dataclass(frozen=True)
class TestReport:
    """Normal terminal data; collector additionally checks against trusted progress."""

    status: str
    total: int
    passed: int
    failed: int
    errored: int
    not_run: int
    test_index: int | None
    error_code: str | None
    error: str | None


def _diagnostic(value: object) -> None:
    if not _text_bytes(value, MAX_ERROR_BYTES):
        raise ProtocolError('failure requires nonempty diagnostic')


def _report(message: dict) -> TestReport:
    _keys(message, _HEADER | _REPORT_FIELDS)
    for field in ('total', 'passed', 'failed', 'errored', 'not_run'):
        if type(message[field]) is not int or not 0 <= message[field] <= MAX_TESTS:
            raise ProtocolError('invalid test counter')
    result = TestReport(**{key: message[key] for key in _REPORT_FIELDS})
    if (result.total != result.passed + result.failed + result.errored + result.not_run
            or result.failed + result.errored > 1):
        raise ProtocolError('inconsistent fail-fast counters')
    if (result.test_index is not None
            and (type(result.test_index) is not int or not 1 <= result.test_index <= result.total)):
        raise ProtocolError('invalid test index')
    if type(result.status) is not str:
        raise ProtocolError('invalid report status')
    if result.status in ('passed', 'unverified'):
        if ((result.status == 'passed' and (not result.total or result.passed != result.total))
                or (result.status == 'unverified' and result.total != 0)
                or result.test_index is not None or result.error_code is not None
                or result.error is not None):
            raise ProtocolError('invalid pass/empty report')
    elif result.status in ('failed', 'error'):
        _diagnostic(result.error)
        if type(result.error_code) is not str:
            raise ProtocolError('missing failure code')
        if result.status == 'error' and result.error_code in _LOAD_ERRORS:
            if (result.passed or result.failed or result.errored
                    or result.test_index is not None or result.not_run != result.total):
                raise ProtocolError('load error after test completion')
        elif not (result.test_index == result.passed + 1
                  and ((result.status == 'failed' and result.error_code == 'assertion_failed'
                        and result.failed == 1 and result.errored == 0)
                       or (result.status == 'error' and result.error_code == 'test_error'
                           and result.errored == 1 and result.failed == 0))):
            raise ProtocolError('invalid per-test failure')
    else:
        raise ProtocolError('worker cannot claim parent failure')
    return result


def _control(message: dict) -> ControlFlow:
    _keys(message, _HEADER | {'kind', 'code'})
    if type(message['kind']) is not str:
        raise ProtocolError('invalid control-flow kind')
    if message['kind'] == 'keyboard_interrupt' and message['code'] is None:
        return ControlFlow('keyboard_interrupt')
    if message['kind'] == 'system_exit':
        payload = message['code']
        if (type(payload) is not dict or len(payload) > 2
                or any(type(key) is not str for key in payload)
                or type(payload.get('tag')) is not str):
            raise ProtocolError('invalid exit-code payload')
        _keys(payload, {'tag', 'value'} if payload['tag'] in ('integer', 'string') else {'tag'})
        code, lossy = decode_exit_code(payload)
        return ControlFlow('system_exit', code, lossy)
    raise ProtocolError('invalid control-flow event')


def _envelope(message: dict) -> dict:
    if type(message) is not dict:
        raise ProtocolError('test message must be object')
    if (len(message) > len(_HEADER) + len(_REPORT_FIELDS)
            or any(type(key) is not str for key in message)):
        raise ProtocolError('unexpected test message fields')
    if 'op' in message:
        return validate_test_request(message).as_request()
    if type(message.get('type')) is not str:
        raise ProtocolError('missing test event type')
    kind = message['type']
    if kind in ('test_started', 'test_passed'):
        _keys(message, _HEADER | {'index'})
        if type(message['index']) is not int or not 1 <= message['index'] <= MAX_TESTS:
            raise ProtocolError('invalid progress index')
    elif kind in ('stdout', 'stderr'):
        _keys(message, _HEADER | {'text'})
        _text_bytes(message['text'], MAX_STRING_BYTES)
    elif kind == 'test_report':
        _report(message)
    elif kind == 'control_flow':
        _control(message)
    else:
        raise ProtocolError('unexpected test event type')
    _identity(message)
    copy = dict(message)
    if kind == 'control_flow' and type(copy['code']) is dict:
        copy['code'] = dict(copy['code'])
    return copy


def encode_test_frame(message: dict) -> bytes:
    """Validate bounded typed data before calling generic framing/serialization."""
    return encode_frame(_envelope(message))


class TestFrameDecoder:
    """Typed framing with sticky failure, including suspended public iterators."""

    def __init__(self, *, max_frame_bytes: int = MAX_FRAME_BYTES):
        self._decoder = FrameDecoder(max_frame_bytes=max_frame_bytes)
        self._failed = self._closed = False

    def _live(self) -> None:
        if self._failed or self._closed:
            raise ProtocolError('test decoder failed or closed')

    def iter_feed(self, data: bytes):
        try:
            self._live()
            for message in self._decoder.iter_feed(data):
                self._live()
                yield _envelope(message)
                # Check BEFORE resuming generic parsing: another feed may have
                # poisoned its length state while this generator was paused.
                self._live()
        except ProtocolError:
            self._failed = True
            raise

    def feed(self, data: bytes) -> list[dict]:
        return list(self.iter_feed(data))

    def finish(self) -> None:
        try:
            self._live()
            self._decoder.finish()
            self._closed = True
        except ProtocolError:
            self._failed = True
            raise


@dataclass(frozen=True)
class TestExecution:
    """Validated observations, with overall status separate from terminal evidence.

    A native owner may retain report after a finalization timeout/cancellation;
    report presence alone never establishes overall success or confinement.
    """

    status: str
    total: int
    passed_prefix: int
    active_index: int | None
    report: TestReport | None = None
    stdout: str = ''
    stderr: str = ''
    error: str | None = None
    truncated: bool = False
    control_flow: ControlFlow | None = None

    @property
    def passed(self) -> int:
        return self.report.passed if self.report is not None else self.passed_prefix

    @property
    def failed(self) -> int:
        return self.report.failed if self.report is not None else 0

    @property
    def errored(self) -> int:
        return self.report.errored if self.report is not None else 0

    @property
    def not_run(self) -> int:
        return self.report.not_run if self.report is not None else self.total - self.passed_prefix

    @property
    def verified(self) -> bool:
        return (self.status == 'passed' and self.report is not None
                and self.report.status == 'passed')


class TestEventCollector:
    """One immutable trusted job; one pending test; no execution or native hooks."""

    def __init__(self, request: dict, *, stdout_bytes: int = 65536,
                 stderr_bytes: int = 65536, max_frame_bytes: int = MAX_FRAME_BYTES,
                 max_wire_bytes: int = 4 * 1024 * 1024, max_events: int = 4096):
        self._job = validate_test_request(request)
        self._caps = {'stdout': _limit(stdout_bytes, MAX_OUTPUT_BYTES),
                      'stderr': _limit(stderr_bytes, MAX_OUTPUT_BYTES)}
        self._wire_cap = _limit(max_wire_bytes, MAX_WIRE_BYTES)
        self._event_cap = _limit(max_events, MAX_EVENTS)
        self._decoder = TestFrameDecoder(max_frame_bytes=max_frame_bytes)
        self._output = {'stdout': bytearray(), 'stderr': bytearray()}
        self._wire = self._events = self._passed = 0
        self._active = self._report = self._control_flow = None
        self._sealed = self._failed = False

    @property
    def terminal_received(self) -> bool:
        return (self._report is not None or self._control_flow is not None) and not self._failed

    def _account(self, data: bytes) -> None:
        if self._failed or self._sealed or type(data) is not bytes:
            raise ProtocolError('test collector closed or invalid input')
        self._wire += len(data)
        if self._wire > self._wire_cap:
            raise OutputLimitExceeded('test transport byte limit exceeded')

    def _append(self, name: str, data: bytes) -> None:
        remaining = self._caps[name] - len(self._output[name])
        self._output[name].extend(data[:remaining])
        if len(data) > remaining:
            raise OutputLimitExceeded('test output byte limit exceeded')

    def feed(self, data: bytes) -> None:
        try:
            self._account(data)
            for message in self._decoder.iter_feed(data):
                if self.terminal_received:
                    raise ProtocolError('test event after terminal')
                self._events += 1
                if self._events > self._event_cap:
                    raise OutputLimitExceeded('test event count limit exceeded')
                if message['id'] != self._job.id or 'op' in message:
                    raise ProtocolError('unexpected test ID or request')
                kind = message['type']
                if kind in ('stdout', 'stderr'):
                    self._append(kind, _text_bytes(message['text'], MAX_STRING_BYTES))
                elif kind == 'test_started':
                    index = message['index']
                    if (self._active is not None or index != self._passed + 1
                            or index > len(self._job.test_list)):
                        raise ProtocolError('noncontiguous/concurrent test start')
                    self._active = index
                elif kind == 'test_passed':
                    if self._active is None or message['index'] != self._active:
                        raise ProtocolError('premature or mismatched test pass')
                    self._passed += 1
                    self._active = None
                elif kind == 'test_report':
                    report = _report(message)
                    if report.total != len(self._job.test_list) or report.passed != self._passed:
                        raise ProtocolError('report disagrees with trusted total/prefix')
                    if report.status in ('passed', 'unverified'):
                        valid = self._active is None
                    elif report.error_code in _LOAD_ERRORS:
                        valid = self._active is None and self._passed == 0
                    else:
                        valid = self._active is not None and report.test_index == self._active
                    if not valid:
                        raise ProtocolError('report disagrees with test start progress')
                    self._report = report
                elif kind == 'control_flow':
                    self._control_flow = _control(message)
        except ProtocolError:
            self._failed = True
            raise

    def feed_stderr(self, data: bytes) -> None:
        try:
            self._account(data)
            self._append('stderr', data)
        except ProtocolError:
            self._failed = True
            raise

    def _snapshot(self, status: str, *, normal: bool = False,
                  error: str | None = None, truncated: bool = False) -> TestExecution:
        report = self._report if normal else None
        return TestExecution(
            status=status, total=len(self._job.test_list), passed_prefix=self._passed,
            active_index=None if report is not None else self._active, report=report,
            stdout=self._output['stdout'].decode('utf-8', errors='ignore'),
            stderr=self._output['stderr'].decode('utf-8', errors='ignore'),
            error=report.error if report is not None else error, truncated=truncated,
            control_flow=self._control_flow if normal else None)

    def finish(self) -> TestExecution:
        try:
            if self._failed or self._sealed:
                raise ProtocolError('test collector already failed/finalized')
            self._decoder.finish()
            if not self.terminal_received:
                raise ProtocolError('missing test terminal report/control flow')
        except ProtocolError:
            self._failed = True
            raise
        self._sealed = True
        return self._snapshot(self._report.status if self._report is not None else 'control_flow',
                              normal=True)

    def failure(self, status: str, error: str) -> TestExecution:
        """Trusted parent observation, never a child event or inferred test failure."""
        if type(status) is not str or status not in _PARENT_FAILURES:
            raise ProtocolError('invalid parent test failure status')
        _diagnostic(error)
        self._failed = self._sealed = True
        return self._snapshot(status, error=error, truncated=True)
