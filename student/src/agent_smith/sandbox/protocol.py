"""Bounded stdlib-only data protocol; no execution or controller-side commands.

stdin: framed requests. stdout: framed worker events. stderr: raw bytes.
Worker statements are untrusted observations, never execution authority. Native
supervision (not implemented here) must enforce deadlines and handle idle I/O.
"""

from dataclasses import dataclass
import json
import struct

MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_CODE_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_WIRE_BYTES = 64 * 1024 * 1024
MAX_EVENTS = 65536
MAX_ERROR_BYTES = 4096
MAX_ANSWER_BYTES = 65536
UNSUPPORTED_EXIT = 'Remote SystemExit code was unsupported or exceeded its size limit.'


class ProtocolError(ValueError):
    """Malformed/inconsistent transport; discard the worker, not prior output."""


class OutputLimitExceeded(ProtocolError):
    """A parent-owned cumulative output, wire, or event ceiling was exceeded."""


def _limit(value: int, maximum: int) -> int:
    if type(value) is not int or not 0 < value <= maximum:
        raise ProtocolError('invalid protocol limit')
    return value


def _text_bytes(value: object, maximum: int) -> bytes:
    if type(value) is not str or len(value) > maximum:
        raise ProtocolError('invalid or oversized text')
    try:
        data = value.encode('utf-8')
    except UnicodeError as exc:
        raise ProtocolError('invalid UTF-8 text') from exc
    if len(data) > maximum:
        raise ProtocolError('text exceeds byte limit')
    return data


def _identifier(value: object) -> None:
    if type(value) is not int or not 1 <= value < 2**63:
        raise ProtocolError('invalid request ID')


def _keys(value: object, names: set[str]) -> None:
    if type(value) is not dict or set(value) != names:
        raise ProtocolError('unexpected message fields')


def _unique(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError('duplicate JSON key')
        result[key] = value
    return result


def _integer(text: str) -> int:
    if len(text) > 20:
        raise ProtocolError('oversized JSON integer')
    value = int(text)
    if not -2**63 <= value < 2**63:
        raise ProtocolError('JSON integer outside signed 64-bit range')
    return value


def _reject_number(text: str) -> None:
    raise ProtocolError('non-integer JSON numbers are not supported')


def _check_json(value: object, depth: int = 0, budget: list | None = None) -> None:
    if budget is None:
        budget = [8192]
    budget[0] -= 1
    if depth > 32 or budget[0] < 0:
        raise ProtocolError('JSON structure exceeds limits')
    kind = type(value)
    if kind is str:
        _text_bytes(value, MAX_FRAME_BYTES)
    elif kind is int:
        if not -2**63 <= value < 2**63:
            raise ProtocolError('JSON integer outside signed 64-bit range')
    elif value is None or kind is bool:
        return
    elif kind is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ProtocolError('JSON keys must be strings')
            _check_json(key, depth + 1, budget)
            _check_json(item, depth + 1, budget)
    elif kind is list:
        for item in value:
            _check_json(item, depth + 1, budget)
    else:
        raise ProtocolError('unsupported JSON value')


def encode_frame(message: dict, *, max_frame_bytes: int = MAX_FRAME_BYTES) -> bytes:
    _limit(max_frame_bytes, MAX_FRAME_BYTES)
    if type(message) is not dict:
        raise ProtocolError('message must be an object')
    _check_json(message)
    data = json.dumps(message, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if not 0 < len(data) <= max_frame_bytes:
        raise ProtocolError('frame exceeds byte limit')
    return struct.pack('!I', len(data)) + data


class FrameDecoder:
    """Incremental parser retaining at most one bounded frame, with no raw fallback."""

    def __init__(self, *, max_frame_bytes: int = MAX_FRAME_BYTES):
        self._maximum = _limit(max_frame_bytes, MAX_FRAME_BYTES)
        self._buffer = bytearray()
        self._size = None
        self._failed = False

    def iter_feed(self, data: bytes):
        """Yield frames eagerly so later corruption cannot erase earlier output."""
        if self._failed or type(data) is not bytes:
            raise ProtocolError('decoder failed or input is not bytes')
        view = memoryview(data)
        offset = 0
        try:
            while offset < len(view):
                needed = (4 if self._size is None else self._size) - len(self._buffer)
                count = min(needed, len(view) - offset)
                self._buffer.extend(view[offset:offset + count])
                offset += count
                if len(self._buffer) < (4 if self._size is None else self._size):
                    continue
                if self._size is None:
                    self._size = struct.unpack('!I', self._buffer)[0]
                    self._buffer.clear()
                    if not 0 < self._size <= self._maximum:
                        raise ProtocolError('invalid frame length')
                    continue
                try:
                    item = json.loads(self._buffer.decode('utf-8'), object_pairs_hook=_unique,
                                      parse_int=_integer, parse_float=_reject_number,
                                      parse_constant=_reject_number)
                    if type(item) is not dict:
                        raise ProtocolError('frame must be an object')
                    _check_json(item)
                except (ValueError, UnicodeError, RecursionError) as exc:
                    raise ProtocolError('invalid JSON frame') from exc
                self._buffer.clear()
                self._size = None
                yield item
        except ProtocolError:
            self._failed = True
            self._buffer.clear()
            raise

    def feed(self, data: bytes) -> list[dict]:
        return list(self.iter_feed(data))

    def finish(self) -> None:
        if self._failed or self._size is not None or self._buffer:
            raise ProtocolError('failed or incomplete frame at EOF')


def make_request(request_id: int, operation: str, code: str, *,
                 max_code_bytes: int = 65536) -> dict:
    return validate_request({'version': 1, 'id': request_id, 'op': operation, 'code': code},
                            max_code_bytes=max_code_bytes)


def validate_request(request: dict, *, max_code_bytes: int = 65536) -> dict:
    _limit(max_code_bytes, MAX_CODE_BYTES)
    _keys(request, {'version', 'id', 'op', 'code'})
    if type(request['version']) is not int or request['version'] != 1:
        raise ProtocolError('unsupported protocol version')
    _identifier(request['id'])
    if type(request['op']) is not str or request['op'] not in ('execute', 'check_complete'):
        raise ProtocolError('unsupported operation')
    _text_bytes(request['code'], max_code_bytes)
    return dict(request)


def encode_exit_code(code: object) -> dict:
    if code is None:
        return {'tag': 'none'}
    if type(code) is int and -2**63 <= code < 2**63:
        return {'tag': 'integer', 'value': code}
    if type(code) is str:
        try:
            _text_bytes(code, MAX_ERROR_BYTES)
            return {'tag': 'string', 'value': code}
        except ProtocolError:
            pass
    return {'tag': 'unsupported'}


def decode_exit_code(payload: dict) -> tuple[object, bool]:
    if type(payload) is not dict or type(payload.get('tag')) is not str:
        raise ProtocolError('invalid exit code')
    tag = payload['tag']
    _keys(payload, {'tag', 'value'} if tag in ('integer', 'string') else {'tag'})
    if tag == 'none':
        return None, False
    if tag == 'unsupported':
        return UNSUPPORTED_EXIT, True
    value = payload.get('value')
    if tag == 'integer' and type(value) is int and -2**63 <= value < 2**63:
        return value, False
    if tag == 'string':
        _text_bytes(value, MAX_ERROR_BYTES)
        return value, False
    raise ProtocolError('invalid exit code tag/value')


@dataclass(frozen=True)
class ControlFlow:
    kind: str
    code: object = None
    lossy: bool = False


@dataclass(frozen=True)
class SandboxExecution:
    status: str
    stdout: str = ''
    stderr: str = ''
    error: str | None = None
    final_answer: str | None = None
    truncated: bool = False
    state_lost: bool = False
    control_flow: ControlFlow | None = None
    namespace_reset: bool = False


class EventCollector:
    """Per-request cumulative accounting. Exceptions require worker termination.

    Raw stderr is bounded before decoding; invalid/trailing UTF-8 bytes are omitted
    when rendering observations, never expanded beyond the retained byte ceiling.
    """

    def __init__(self, request_id: int, *, operation: str = 'execute',
                 stdout_bytes: int = 65536, stderr_bytes: int = 65536,
                 max_frame_bytes: int = MAX_FRAME_BYTES,
                 max_wire_bytes: int = 4 * 1024 * 1024, max_events: int = 4096):
        _identifier(request_id)
        if type(operation) is not str or operation not in ('execute', 'check_complete'):
            raise ProtocolError('unsupported operation')
        self._id = request_id
        self._operation = operation
        self._caps = {'stdout': _limit(stdout_bytes, MAX_OUTPUT_BYTES),
                      'stderr': _limit(stderr_bytes, MAX_OUTPUT_BYTES)}
        self._wire_cap = _limit(max_wire_bytes, MAX_WIRE_BYTES)
        self._event_cap = _limit(max_events, MAX_EVENTS)
        self._decoder = FrameDecoder(max_frame_bytes=max_frame_bytes)
        self._output = {'stdout': bytearray(), 'stderr': bytearray()}
        self._wire = self._events = 0
        self._terminal = None
        self._sealed = False
        self._failed = False

    @property
    def terminal_received(self) -> bool:
        return self._terminal is not None and not self._failed

    def _account(self, data: bytes) -> None:
        if self._sealed or self._failed or type(data) is not bytes:
            raise ProtocolError('closed collector or invalid input')
        self._wire += len(data)
        if self._wire > self._wire_cap:
            raise OutputLimitExceeded('transport byte limit exceeded')

    def _append(self, name: str, data: bytes) -> None:
        remaining = self._caps[name] - len(self._output[name])
        self._output[name].extend(data[:remaining])
        if len(data) > remaining:
            raise OutputLimitExceeded('output byte limit exceeded')

    def feed(self, data: bytes) -> None:
        try:
            self._feed(data)
        except ProtocolError:
            self._failed = True
            raise

    def _feed(self, data: bytes) -> None:
        self._account(data)
        for event in self._decoder.iter_feed(data):
            if self._terminal is not None:
                raise ProtocolError('event after terminal result')
            self._events += 1
            if self._events > self._event_cap:
                raise OutputLimitExceeded('event count limit exceeded')
            if type(event.get('version')) is not int or event['version'] != 1:
                raise ProtocolError('unsupported protocol version')
            _identifier(event.get('id'))
            if event['id'] != self._id or type(event.get('type')) is not str:
                raise ProtocolError('unexpected event ID/type')
            kind = event['type']
            if kind in ('stdout', 'stderr'):
                _keys(event, {'version', 'id', 'type', 'text'})
                self._append(kind, _text_bytes(event['text'], MAX_FRAME_BYTES))
            elif kind == 'result' and self._operation == 'execute':
                _keys(event, {'version', 'id', 'type', 'status', 'error', 'final_answer'})
                status = event['status']
                if type(status) is not str or status not in ('completed', 'error'):
                    raise ProtocolError('invalid worker result status')
                if status == 'error':
                    _text_bytes(event['error'], MAX_ERROR_BYTES)
                elif event['error'] is not None:
                    raise ProtocolError('successful result has error')
                if event['final_answer'] is not None:
                    if status != 'completed':
                        raise ProtocolError('failed execution has final answer')
                    _text_bytes(event['final_answer'], MAX_ANSWER_BYTES)
                self._terminal = SandboxExecution(status, error=event['error'],
                                                  final_answer=event['final_answer'])
            elif kind == 'completeness' and self._operation == 'check_complete':
                _keys(event, {'version', 'id', 'type', 'status', 'error'})
                status = event['status']
                if type(status) is not str or status not in ('complete', 'incomplete', 'syntax_error'):
                    raise ProtocolError('invalid completeness status')
                if status == 'syntax_error':
                    _text_bytes(event['error'], MAX_ERROR_BYTES)
                elif event['error'] is not None:
                    raise ProtocolError('non-error completeness has error')
                self._terminal = SandboxExecution(status, error=event['error'])
            elif kind == 'control_flow':
                _keys(event, {'version', 'id', 'type', 'kind', 'code'})
                if event['kind'] == 'system_exit':
                    code, lossy = decode_exit_code(event['code'])
                    control = ControlFlow('system_exit', code, lossy)
                elif event['kind'] == 'keyboard_interrupt' and event['code'] is None:
                    control = ControlFlow('keyboard_interrupt')
                else:
                    raise ProtocolError('invalid control-flow event')
                self._terminal = SandboxExecution('control_flow', state_lost=True, control_flow=control)
            else:
                raise ProtocolError('unexpected event')

    def feed_stderr(self, data: bytes) -> None:
        try:
            self._account(data)
            self._append('stderr', data)
        except ProtocolError:
            self._failed = True
            raise

    def _streams(self) -> dict:
        return {name: data.decode('utf-8', errors='ignore') for name, data in self._output.items()}

    def finish(self) -> SandboxExecution:
        if self._failed or self._sealed:
            raise ProtocolError('collector already failed or finalized')
        try:
            self._decoder.finish()
            if self._terminal is None:
                raise ProtocolError('missing terminal event')
        except ProtocolError:
            self._failed = True
            raise
        self._sealed = True
        terminal = self._terminal
        return SandboxExecution(terminal.status, **self._streams(), error=terminal.error,
                                final_answer=terminal.final_answer, state_lost=terminal.state_lost,
                                control_flow=terminal.control_flow)

    def failure(self, status: str, error: str) -> SandboxExecution:
        if status not in ('memory_limit', 'timeout', 'output_limit', 'worker_crash', 'protocol_error', 'cancelled'):
            raise ProtocolError('invalid parent failure status')
        _text_bytes(error, MAX_ERROR_BYTES)
        self._sealed = True
        self._failed = True
        return SandboxExecution(status, **self._streams(), error=error,
                                truncated=True, state_lost=True)
