"""Authority-neutral persistent session controller over an injected trusted port.

There is no implicit backend and no generated-code execution here. The explicit
native_session factory supplies qualified native execution; this controller alone
cannot establish confinement or resource enforcement.
"""

from dataclasses import replace
from enum import Enum
import math
import time
from typing import Callable, Protocol

from .protocol import (
    ControlFlow, MAX_ANSWER_BYTES, MAX_CODE_BYTES, MAX_ERROR_BYTES, MAX_OUTPUT_BYTES,
    ProtocolError, SandboxExecution, UNSUPPORTED_EXIT, decode_exit_code,
    encode_exit_code, make_request,
)


class SessionState(Enum):
    NEW = 'new'
    READY = 'ready'
    RUNNING = 'running'
    DEAD = 'dead'
    CLOSED = 'closed'


class PersistentBackend(Protocol):
    """Trusted port, NOT a worker-provided object or model-selectable authority.

    start must establish approved isolation; admit must freshly revalidate before
    each submission. exchange owns bounded I/O/deadlines; close is bounded and
    best-effort, not a guarantee of descendant quiescence. NativeBackend supplies
    this port explicitly, never through a legacy/unconfined fallback.
    """

    def start(self, *, timeout_seconds: float) -> None: ...
    def admit(self) -> None: ...
    def exchange(self, request: dict, *, timeout_seconds: float) -> SandboxExecution: ...
    def close(self) -> None: ...


class _Stopped(Exception):
    def __init__(self, status: str):
        self.status = status


_FAILURES = frozenset({'memory_limit', 'timeout', 'output_limit', 'worker_crash', 'protocol_error', 'cancelled'})


def _bounded_text(value: object, maximum: int) -> None:
    if type(value) is not str or len(value) > maximum:
        raise ProtocolError('invalid backend text')
    try:
        if len(value.encode('utf-8')) > maximum:
            raise ProtocolError('oversized backend text')
    except UnicodeError as exc:
        raise ProtocolError('invalid backend UTF-8') from exc


class SandboxSession:
    """Sequential sessions, no retries/replay and no parent-side Python parsing.

    Results expose state loss and namespace_reset on the first request sent to a
    replacement backend. last_result retains observations before control-flow
    propagation. DEAD/CLOSED describe controller state, not descendant containment.
    """

    def __init__(self, factory: Callable[[], PersistentBackend], *,
                 max_code_bytes: int = 65536, max_stdout_bytes: int = 65536,
                 max_stderr_bytes: int = 65536,
                 default_timeout_seconds: float = 30, max_timeout_seconds: float = 300,
                 clock: Callable[[], float] = time.monotonic,
                 cancelled: Callable[[], bool] = lambda: False):
        if not callable(factory) or not callable(clock) or not callable(cancelled):
            raise TypeError('factory, clock and cancelled must be trusted callables')
        for value, maximum in ((max_code_bytes, MAX_CODE_BYTES),
                               (max_stdout_bytes, MAX_OUTPUT_BYTES),
                               (max_stderr_bytes, MAX_OUTPUT_BYTES)):
            if type(value) is not int or not 0 < value <= maximum:
                raise ValueError('invalid session byte limit')
        if (type(default_timeout_seconds) not in (int, float)
                or type(max_timeout_seconds) not in (int, float)
                or not 0 < default_timeout_seconds <= max_timeout_seconds <= 300):
            raise ValueError('invalid default/maximum timeout')
        self._default_timeout, self._max_timeout = default_timeout_seconds, max_timeout_seconds
        self._factory, self._clock, self._cancelled = factory, clock, cancelled
        self._code_cap = max_code_bytes
        self._stdout_cap, self._stderr_cap = max_stdout_bytes, max_stderr_bytes
        self._backend = None
        self._state = SessionState.NEW
        self._generation = self._request_id = 0
        self._busy = False
        self._cleanup_failed = False
        self.last_result: SandboxExecution | None = None

    @property
    def state(self) -> SessionState:
        return self._state

    @property
    def cleanup_failed(self) -> bool:
        return self._cleanup_failed

    def _dispose(self) -> BaseException | None:
        backend, self._backend = self._backend, None
        if backend is not None:
            try:
                backend.close()
            except BaseException as exc:
                # Preserve the primary failure/control-flow outcome, including
                # when cleanup itself raises KeyboardInterrupt or SystemExit.
                self._cleanup_failed = True
                return exc
        return None

    def _invalidate(self) -> None:
        self._state = SessionState.DEAD
        self._dispose()

    def close(self) -> None:
        if self._busy:
            raise RuntimeError('session is running')
        if self._state is SessionState.CLOSED:
            return
        self._state = SessionState.CLOSED
        self._busy = True
        try:
            cleanup_error = self._dispose()
            if cleanup_error is not None and not isinstance(cleanup_error, Exception):
                raise cleanup_error
        finally:
            self._busy = False

    def execute(self, code: str, *, timeout_seconds: float | None = None) -> SandboxExecution:
        return self._submit('execute', code, timeout_seconds)

    def check_complete(self, code: str, *, timeout_seconds: float | None = None) -> SandboxExecution:
        return self._submit('check_complete', code, timeout_seconds)

    def _validate(self, outcome: SandboxExecution, operation: str) -> None:
        if type(outcome) is not SandboxExecution:
            raise ProtocolError('invalid backend result')
        statuses = {'completed', 'error'} if operation == 'execute' else {'complete', 'incomplete', 'syntax_error'}
        if type(outcome.status) is not str or outcome.status not in statuses | _FAILURES | {'control_flow'}:
            raise ProtocolError('invalid backend status')
        _bounded_text(outcome.stdout, self._stdout_cap)
        _bounded_text(outcome.stderr, self._stderr_cap)
        for value, maximum in ((outcome.error, MAX_ERROR_BYTES), (outcome.final_answer, MAX_ANSWER_BYTES)):
            if value is not None:
                _bounded_text(value, maximum)
        if any(type(flag) is not bool for flag in
               (outcome.truncated, outcome.state_lost, outcome.namespace_reset)) or outcome.namespace_reset:
            raise ProtocolError('invalid backend flags')
        if outcome.status in statuses and (outcome.state_lost or outcome.truncated):
            raise ProtocolError('nonterminal result claimed state/output loss')
        if outcome.status in ('error', 'syntax_error') and outcome.error is None:
            raise ProtocolError('error result lacks feedback')
        if outcome.status in ('completed', 'complete', 'incomplete', 'control_flow') and outcome.error is not None:
            raise ProtocolError('non-error result includes error feedback')
        if outcome.status != 'completed' and outcome.final_answer is not None:
            raise ProtocolError('unexpected final-answer data')
        control = outcome.control_flow
        if outcome.status != 'control_flow':
            if control is not None:
                raise ProtocolError('unexpected control-flow data')
            return
        if type(control) is not ControlFlow or type(control.kind) is not str or type(control.lossy) is not bool:
            raise ProtocolError('invalid control-flow data')
        if control.kind == 'keyboard_interrupt':
            if control.code is not None or control.lossy:
                raise ProtocolError('invalid interrupt data')
        elif control.kind == 'system_exit':
            encoded = encode_exit_code(control.code)
            if encoded['tag'] == 'unsupported':
                raise ProtocolError('invalid decoded exit code')
            if control.lossy and (type(control.code) is not str or control.code != UNSUPPORTED_EXIT):
                raise ProtocolError('invalid lossy exit diagnostic')
        else:
            raise ProtocolError('unknown control-flow kind')

    def _failure(self, status: str, reset: bool, previous: SandboxExecution | None = None) -> SandboxExecution:
        self._invalidate()
        result = SandboxExecution(status, stdout=previous.stdout if previous else '',
                                  stderr=previous.stderr if previous else '',
                                  error=f'Sandbox {status}.', truncated=True,
                                  state_lost=True, namespace_reset=reset)
        self.last_result = result
        return result

    def _submit(self, operation: str, code: str, timeout_seconds: float) -> SandboxExecution:
        if self._busy:
            raise RuntimeError('session is running')
        if self._state is SessionState.CLOSED:
            raise RuntimeError('session is closed')
        if timeout_seconds is None:
            timeout_seconds = self._default_timeout
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 0 < timeout_seconds <= self._max_timeout):
            raise ValueError('timeout must be finite and in (0, 300]')
        request = make_request(self._request_id + 1, operation, code, max_code_bytes=self._code_cap)
        self._request_id += 1
        deadline = self._clock() + timeout_seconds
        reset = False
        exchanged = False
        recorded_control = False
        self._busy = True
        self._state = SessionState.RUNNING

        def checkpoint():
            if self._cancelled():
                raise _Stopped('cancelled')
            if self._clock() >= deadline:
                raise _Stopped('timeout')

        try:
            checkpoint()
            if self._backend is None:
                self._backend = self._factory()
                checkpoint()
                self._backend.start(timeout_seconds=deadline - self._clock())
                reset = self._generation > 0
                self._generation += 1
            checkpoint()
            self._backend.admit()
            checkpoint()
            exchanged = True
            outcome = self._backend.exchange(request, timeout_seconds=deadline - self._clock())
            self._validate(outcome, operation)
            try:
                checkpoint()
            except _Stopped as exc:
                return self._failure(exc.status, reset, outcome)
            if outcome.status in _FAILURES:
                return self._failure(outcome.status, reset, outcome)
            result = replace(outcome, namespace_reset=reset)
            self.last_result = result
            if result.control_flow is not None:
                recorded_control = True
                self._invalidate()
                self.last_result = replace(result, state_lost=True)
                if result.control_flow.kind == 'keyboard_interrupt':
                    raise KeyboardInterrupt
                raise SystemExit(result.control_flow.code)
            self._state = SessionState.READY
            return result
        except _Stopped as exc:
            return self._failure(exc.status, reset)
        except ProtocolError:
            return self._failure('protocol_error', reset)
        except Exception:
            return self._failure('worker_crash' if exchanged else 'setup_error', reset)
        except BaseException as exc:
            self._invalidate()
            # Remote events already populated last_result; local control flow
            # must not be swallowed or stringified by the controller.
            if not recorded_control:
                control = None
                if isinstance(exc, KeyboardInterrupt):
                    control = ControlFlow('keyboard_interrupt')
                elif isinstance(exc, SystemExit):
                    value, lossy = decode_exit_code(encode_exit_code(exc.code))
                    control = ControlFlow('system_exit', value, lossy)
                self.last_result = SandboxExecution('control_flow' if control else 'worker_crash',
                                                    state_lost=True, control_flow=control,
                                                    namespace_reset=reset)
            raise
        finally:
            self._busy = False
