"""PRIVATE one-shot native test owner; not an MCP/application activation API.

_NativeTestRun(config, *, task_deadline, cancelled=...).run(job_or_request)
accepts a validated TestJob or exact private codec request, returning TestExecution.
The supplied config must explicitly have allowed_directories=[]; each owner
creates one dedicated writable root and a fresh qualified backend for ONE job.
max_code_bytes caps combined decoded source (in addition to the codec ceilings).
Startup/qualification/admission refusal raises NativeTestSetupError, not a
fictional worker crash. Invalid input raises before launch. Cleanup uncertainty
raises NativeTestCleanupError unless a primary exception/control flow exists.
last_result records observations, not an overall success when cleanup_failed.
A validated terminal report survives finalization timeout/cancellation as observed
test evidence; overall status/error and verified still reflect supervision.

An absolute same-host monotonic deadline includes validation, qualification,
startup, admission, exchange and finalization; execution also has the configured
cap. Close ALWAYS runs, with the existing native per-child two-second grace.
Filesystem/native cleanup is best-effort, not a hard real-time bound or full
descendant containment. Failed cleanup retains both TemporaryDirectory owners
and backend staging through the SAME pending registry as action sessions.
No retries, replay, tools, SDK waiting, unrestricted fallback or aggregate memory
containment. Concurrent native owner use is outside the existing single-writer
contract; a server must serialize admission separately.
"""
from dataclasses import replace
import math
import tempfile
import time

from . import native_session
from .bootstrap_protocol import validate_tests_ready
from .config import SandboxConfig
from .protocol import ControlFlow, ProtocolError, decode_exit_code, encode_exit_code
from .session import _Stopped
from .test_protocol import (MAX_IMPORTS, MAX_TESTS, TestJob, TestExecution, TestEventCollector,
                            encode_test_frame, validate_test_request)


class NativeTestSetupError(RuntimeError):
    """Native test startup/admission refused; no execution success is claimed."""


class NativeTestCleanupError(RuntimeError):
    """Cleanup unconfirmed; retained owners block replacement native startup."""


class _NativeTestBackend(native_session.NativeBackend):
    def _activation_message(self):
        return {**super()._activation_message(), 'type': 'activate_tests'}

    def _validate_ready(self, messages):
        if len(messages) != 1:
            raise ProtocolError('unexpected fixed-test readiness events')
        validate_tests_ready(messages[0], self._stage.nonce)

    def _prepare_exchange(self, request):
        # Freeze before encoding/collector creation. Trusted totals come ONLY
        # from this validated snapshot, never from any child report.
        frozen = validate_test_request(request).as_request()
        collector = TestEventCollector(frozen, stdout_bytes=self.config.max_stdout_bytes,
            stderr_bytes=self.config.max_stderr_bytes, max_wire_bytes=64*1024*1024,
            max_events=65536)
        return frozen, collector

    def _encode_request(self, request):
        return encode_test_frame(request)


class _NativeTestRun:
    def __init__(self, config: SandboxConfig, *, task_deadline: float, cancelled=lambda: False):
        self._config = SandboxConfig.model_validate(config.model_dump())
        if self._config.allowed_directories:
            raise ValueError('native tests require explicit private-root-only configuration')
        if (type(task_deadline) not in (int, float) or not math.isfinite(task_deadline)
                or not callable(cancelled)):
            raise ValueError('finite absolute deadline and trusted cancellation callback required')
        self._deadline, self._cancelled = task_deadline, cancelled
        self._used = False
        self._backend = self._root_context = None
        self.last_result: TestExecution | None = None
        self.cleanup_failed = False

    def _checkpoint(self):
        if self._cancelled():
            raise _Stopped('cancelled')
        if time.monotonic() >= self._deadline:
            raise _Stopped('timeout')

    def close(self):
        # Keep the owner and TemporaryDirectory alive until backend confirms
        # cleanup. NativeBackend also retains its own child/staging references.
        try:
            if self._backend is not None:
                self._backend.close()
                self._backend = None
            if self._root_context is not None:
                self._root_context.cleanup()
                self._root_context = None
        except BaseException:
            self.cleanup_failed = True
            if self not in native_session._PENDING:
                native_session._PENDING.append(self)
            raise
        if self in native_session._PENDING:
            native_session._PENDING.remove(self)

    def _failure(self, collector, status):
        prior = self.last_result
        if prior is None:
            return collector.failure(status, 'Native test execution stopped.')
        # A completed validated terminal remains test evidence even when the
        # owner's final checkpoint fails. Overall status is authoritative.
        return replace(prior, status=status, control_flow=None,
                       error='Native test execution stopped.', truncated=True)

    def run(self, job: TestJob | dict) -> TestExecution:
        if self._used:
            raise RuntimeError('native test owner accepts one job only')
        self._used = True
        collector = None
        primary = cleanup = None
        exchanged = False
        try:
            # A frozen dataclass can also be hand-constructed. Check canonical
            # tuple shapes/counts before as_request materializes bounded lists.
            if type(job) is TestJob:
                for values, maximum in ((job.test_imports, MAX_IMPORTS), (job.test_list, MAX_TESTS)):
                    if type(values) is not tuple or len(values) > maximum:
                        raise ProtocolError('invalid immutable test source tuple/count')
                job = job.as_request()
            frozen = validate_test_request(job)
            request = frozen.as_request()
            if sum(len(text.encode('utf-8')) for text in
                   (frozen.candidate_code, *frozen.test_imports, *frozen.test_list)) > self._config.max_code_bytes:
                raise ProtocolError('configured test source budget exceeded')
            collector = TestEventCollector(request, stdout_bytes=self._config.max_stdout_bytes,
                                           stderr_bytes=self._config.max_stderr_bytes)
            self._checkpoint()
            native_session._pending_cleanup()
            self._checkpoint()
            self._root_context = tempfile.TemporaryDirectory(prefix='python-tests-')
            config = SandboxConfig.model_validate({**self._config.model_dump(),
                          'allowed_directories': [self._root_context.name]})
            self._backend = _NativeTestBackend(config, self._cancelled)
            self._checkpoint()
            self._backend.start(timeout_seconds=self._deadline-time.monotonic())
            self._checkpoint()
            self._backend.admit()
            self._checkpoint()
            exchanged = True
            self.last_result = self._backend.exchange(request, timeout_seconds=min(
                self._config.max_execution_time_seconds, self._deadline-time.monotonic()))
        except _Stopped as exc:
            self.last_result = self._failure(collector, exc.status)
        except ProtocolError as exc:
            if collector is None:
                primary = exc  # Invalid job: no launch and no fabricated result.
            elif exchanged:
                self.last_result = self._failure(collector, 'protocol_error')
            else:
                primary = NativeTestSetupError('Native test setup/admission refused.')
                primary.__cause__ = exc
        except Exception as exc:
            if exchanged:
                self.last_result = self._failure(collector, 'worker_crash')
            else:
                primary = NativeTestSetupError('Native test setup/admission refused.')
                primary.__cause__ = exc
        except BaseException as exc:
            primary = exc
            control = None
            if isinstance(exc, KeyboardInterrupt):
                control = ControlFlow('keyboard_interrupt')
            elif isinstance(exc, SystemExit):
                code, lossy = decode_exit_code(encode_exit_code(exc.code))
                control = ControlFlow('system_exit', code, lossy)
            if control is not None and collector is not None:
                self.last_result = TestExecution('control_flow', len(frozen.test_list), 0, None,
                                                 control_flow=control)
        finally:
            try:
                self.close()
            except BaseException as exc:
                cleanup = exc
        if primary is not None:
            raise primary
        # Remote control flow is primary even if cleanup is unconfirmed or the
        # deadline expired during close. Save last_result before propagating it.
        if self.last_result is not None and self.last_result.control_flow is not None:
            if self.last_result.control_flow.kind == 'keyboard_interrupt':
                raise KeyboardInterrupt
            raise SystemExit(self.last_result.control_flow.code)
        if cleanup is not None:
            raise NativeTestCleanupError('Native test cleanup is unconfirmed.') from None
        try:
            self._checkpoint()
        except _Stopped as exc:
            self.last_result = self._failure(collector, exc.status)
        return self.last_result
