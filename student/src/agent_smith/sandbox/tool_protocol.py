"""INACTIVE native bridge v2 contracts, not MCP or execution authority.

Nothing here is staged, activated or accepted by the current v1 worker/session.
The pure negotiation helper requires v1 without tools, v2 with tools; it does not
send activation or permit a fallback. Future activation must bind that selection
before code runs. Framing reuses protocol's 4-byte network-order length and 2 MiB
cap, strict native JSON and signed64 integers; only embedded payload TEXT permits
other finite JSON numbers. No parent models, SDK, I/O or schema imports occur.

Exact envelopes (all keys required, no other keys):
  request:  version=2, type='tool_request', id, generation, call_id, name,
            arguments_json
  response: version=2, type='tool_response', id, generation, call_id,
            ok=True, tool_error=<bool>, result_json
        OR: version=2, type='tool_response', id, generation, call_id,
            ok=False, error_code=<[a-z][a-z0-9_]{0,63}>
`id` is the action ID, not the call ID. All three IDs are exact positive signed64
ints; flags are exact bools. `name` is a discovered RAW name (1..1024 UTF-8 bytes),
not a Python alias. `final_answer` is never remote. A completed failed test report
is ok=True, tool_error=False. MCP isError is ok=True, tool_error=True, not an
infrastructure failure. False ok has no result/flag; JSON text 'null' is a real
result, never an absent value.

Arguments must decode to an object; results may be any JSON root. Payload text is
at most 65536 UTF-8 bytes INCLUDING JSON syntax/escaping, BEFORE outer framing's
additional escaping. Strings/keys may be empty and contain escaped controls, but
must encode as UTF-8 (no lone surrogates). Only exact builtin JSON values and
string object keys are accepted; duplicates, NaN/infinity and float overflow are
rejected. Finite floats use Python binary64 semantics (not exact decimal math).
Integers may exceed signed64; numeric tokens have at most 1024 digits, including
exponent digits, checked before conversion. This is a bridge engineering bound,
not an MCP/subject limit. Depth is at most 32 (root=0); at most 8192 nodes count
root, keys and values. Pre-parse nesting and iterative structure checks bound
traversal; serialization retains encoded chunks only within the aggregate cap.

BridgeState is one trusted-constructor action/generation and a detached alias->raw
snapshot (at most 64 tools). Requests use strictly increasing call IDs with one
pending call. Identity, schema-shape, name and ordering violations permanently
poison it, as does an infrastructure response. Tool errors do not. terminal() is
ONLY a trusted integration hook after validating an existing terminal event, not
a new worker command. It seals only with no pending call; there is no reset,
replay, timer or authority update from frames. The future broker must separately
validate supported JSON Schema semantics, task-wide IDs/quotas (4/action,
16/task), deadlines, admission and dispatch. This module grants none of those.
"""

import builtins
import json
import keyword
import math
import re
from types import MappingProxyType

from .protocol import (FrameDecoder, ProtocolError, _identifier, _text_bytes,
                       encode_frame)

MAX_PAYLOAD_BYTES = 65536
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 8192
MAX_NUMBER_DIGITS = 1024
_INTEGER_CEILING = 10**MAX_NUMBER_DIGITS
_IDENTITY = {'version', 'type', 'id', 'generation', 'call_id'}
_RESERVED = frozenset(dir(builtins)) | {
    'final_answer', 'mcp_list_resources', 'mcp_read_resource',
    'mcp_list_resource_templates', 'mcp_list_prompts', 'mcp_get_prompt',
}


def _keys(value: object, names: set[str]) -> None:
    if (type(value) is not dict or any(type(key) is not str for key in value)
            or set(value) != names):
        raise ProtocolError('unexpected tool message fields')


def negotiate_bridge(peer_versions: tuple[int, ...] = (1,), *,
                     tools_configured: bool = False) -> int:
    """Pure compatibility decision, deliberately not wired to activation."""
    if (type(tools_configured) is not bool or type(peer_versions) is not tuple
            or not 1 <= len(peer_versions) <= 2
            or any(type(v) is not int or v not in (1, 2) for v in peer_versions)
            or len(set(peer_versions)) != len(peer_versions)):
        raise ProtocolError('invalid bridge capabilities')
    selected = 2 if tools_configured else 1
    if selected not in peer_versions:
        raise ProtocolError('incompatible bridge protocol')
    return selected


def _unique(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError('duplicate payload key')
        result[key] = value
    return result


def _number_token(text: str) -> None:
    if (len(text) > MAX_NUMBER_DIGITS + 5
            or sum('0' <= c <= '9' for c in text) > MAX_NUMBER_DIGITS):
        raise ProtocolError('payload number exceeds digit limit')


def _integer(text: str) -> int:
    _number_token(text)
    return int(text)


def _float(text: str) -> float:
    _number_token(text)
    value = float(text)
    if not math.isfinite(value):
        raise ProtocolError('nonfinite payload number')
    return value


def _reject_constant(text: str) -> None:
    raise ProtocolError('nonfinite payload number')


def _check_nesting(text: str) -> None:
    # Bound parser recursion before json.loads, respecting escaped string quotes.
    depth = 0
    quoted = escaped = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
            if depth > MAX_JSON_DEPTH + 1:
                raise ProtocolError('payload nesting exceeds limit')
        elif char in ']}':
            depth -= 1


def _object_children(value: dict):
    for key, child in value.items():
        if type(key) is not str:
            raise ProtocolError('payload object keys must be strings')
        yield key
        yield child


def _check_payload(value: object, arguments: bool) -> None:
    if type(arguments) is not bool or (arguments and type(value) is not dict):
        raise ProtocolError('arguments must be a JSON object')
    # Iterator stack is bounded by depth, not container width; cycles hit depth.
    stack = [(iter((value,)), 0)]
    nodes = 0
    while stack:
        children, depth = stack[-1]
        try:
            item = next(children)
        except StopIteration:
            stack.pop()
            continue
        nodes += 1
        if depth > MAX_JSON_DEPTH or nodes > MAX_JSON_NODES:
            raise ProtocolError('payload structure exceeds limits')
        kind = type(item)
        if item is None or kind is bool:
            continue
        if kind is str:
            _text_bytes(item, MAX_PAYLOAD_BYTES)
        elif kind is int:
            # No decimal conversion of an unbounded input integer.
            if not -_INTEGER_CEILING < item < _INTEGER_CEILING:
                raise ProtocolError('payload integer exceeds digit limit')
        elif kind is float:
            if not math.isfinite(item):
                raise ProtocolError('nonfinite payload number')
        elif kind is list:
            stack.append((iter(item), depth + 1))
        elif kind is dict:
            stack.append((_object_children(item), depth + 1))
        else:
            raise ProtocolError('unsupported payload value')


def parse_payload(text: str, *, arguments: bool = False) -> object:
    """Strict bounded JSON text, never source code or a schema import request."""
    _text_bytes(text, MAX_PAYLOAD_BYTES)
    _check_nesting(text)
    try:
        value = json.loads(text, object_pairs_hook=_unique, parse_int=_integer,
                           parse_float=_float, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ProtocolError('invalid JSON payload') from exc
    _check_payload(value, arguments)
    return value


def serialize_payload(value: object, *, arguments: bool = False) -> str:
    """Incrementally bounded encoding; never materialize a whole oversized dump."""
    _check_payload(value, arguments)
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    chunks = []
    remaining = MAX_PAYLOAD_BYTES
    for chunk in encoder.iterencode(value):
        remaining -= len(_text_bytes(chunk, remaining))
        chunks.append(chunk)
    return ''.join(chunks)


def _header(message: dict, kind: str, keys: set[str]) -> None:
    _keys(message, _IDENTITY | keys)
    if (type(message['version']) is not int or message['version'] != 2
            or type(message['type']) is not str or message['type'] != kind):
        raise ProtocolError('unsupported tool protocol version/type')
    for field in ('id', 'generation', 'call_id'):
        _identifier(message[field])


def _raw_name(name: str) -> None:
    _text_bytes(name, 1024)
    if not name or name == 'final_answer':
        raise ProtocolError('invalid remote tool name')


def validate_tool_request(message: dict) -> dict:
    _header(message, 'tool_request', {'name', 'arguments_json'})
    _raw_name(message['name'])
    parse_payload(message['arguments_json'], arguments=True)
    return dict(message)


def validate_tool_response(message: dict) -> dict:
    if type(message) is not dict or type(message.get('ok')) is not bool:
        raise ProtocolError('tool response requires exact boolean ok')
    if message['ok']:
        _header(message, 'tool_response', {'ok', 'tool_error', 'result_json'})
        if type(message['tool_error']) is not bool:
            raise ProtocolError('tool error flag must be boolean')
        parse_payload(message['result_json'])
    else:
        _header(message, 'tool_response', {'ok', 'error_code'})
        code = message['error_code']
        if type(code) is not str or re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code) is None:
            raise ProtocolError('invalid infrastructure error code')
    return dict(message)


def _validate_envelope(message: dict) -> dict:
    if type(message) is not dict or type(message.get('type')) is not str:
        raise ProtocolError('invalid tool frame type')
    if message['type'] == 'tool_request':
        return validate_tool_request(message)
    if message['type'] == 'tool_response':
        return validate_tool_response(message)
    raise ProtocolError('unexpected tool frame type')


def encode_tool_frame(message: dict) -> bytes:
    return encode_frame(_validate_envelope(message))


class ToolFrameDecoder:
    """Strict v2 envelopes over unchanged v1 generic framing; sticky failure."""

    def __init__(self):
        self._decoder = FrameDecoder()
        self._failed = False

    def iter_feed(self, data: bytes):
        if self._failed:
            raise ProtocolError('tool decoder failed')
        try:
            for item in self._decoder.iter_feed(data):
                if self._failed:
                    raise ProtocolError('tool decoder failed')
                yield _validate_envelope(item)
        except ProtocolError:
            self._failed = True
            raise

    def feed(self, data: bytes) -> list[dict]:
        return list(self.iter_feed(data))

    def finish(self) -> None:
        try:
            if self._failed:
                raise ProtocolError('tool decoder failed')
            self._decoder.finish()
        except ProtocolError:
            self._failed = True
            raise


def _tool_snapshot(tools: dict[str, str]):
    if type(tools) is not dict or len(tools) > 64:
        raise ProtocolError('expected at most 64 alias/raw tool mappings')
    for alias, raw in tools.items():
        _text_bytes(alias, 128)
        if (not alias.isascii() or not alias.isidentifier() or keyword.iskeyword(alias)
                or alias.startswith('_') or alias in _RESERVED):
            raise ProtocolError('unsafe or reserved tool alias')
        _raw_name(raw)
    names = frozenset(tools.values())
    if len(names) != len(tools) or any(
            alias in names and alias != raw for alias, raw in tools.items()):
        raise ProtocolError('duplicate or ambiguous alias/raw tool mapping')
    return MappingProxyType(dict(tools))


class BridgeState:
    """One action only; trusted construction is not admission from worker data."""

    def __init__(self, *, generation: int, action_id: int, tools: dict[str, str]):
        _identifier(generation)
        _identifier(action_id)
        self._generation = generation
        self._action_id = action_id
        self._tools = _tool_snapshot(tools)
        self._names = frozenset(self._tools.values())
        self._last_call = 0
        self._pending = None
        self._terminal = self._failed = False

    @property
    def pending_call_id(self) -> int | None:
        return self._pending

    @property
    def failed(self) -> bool:
        return self._failed

    @property
    def terminal_received(self) -> bool:
        return self._terminal and not self._failed

    def _live(self) -> None:
        if self._failed or self._terminal:
            raise ProtocolError('tool action already sealed')

    def _match_action(self, message: dict) -> None:
        if message['generation'] != self._generation or message['id'] != self._action_id:
            raise ProtocolError('tool action/generation mismatch')

    def request(self, message: dict) -> dict:
        try:
            self._live()
            checked = validate_tool_request(message)
            self._match_action(checked)
            if (self._pending is not None or checked['call_id'] <= self._last_call
                    or checked['name'] not in self._names):
                raise ProtocolError('pending, stale or unadmitted tool request')
            self._last_call = self._pending = checked['call_id']
            return checked
        except ProtocolError:
            self._failed = True
            raise

    def response(self, message: dict) -> dict:
        try:
            self._live()
            checked = validate_tool_response(message)
            self._match_action(checked)
            if self._pending is None or checked['call_id'] != self._pending:
                raise ProtocolError('unexpected tool response call ID')
            self._pending = None
            if not checked['ok']:
                self._failed = True
            return checked
        except ProtocolError:
            self._failed = True
            raise

    def terminal(self) -> None:
        """Trusted owner hook AFTER validating terminal data; never a reset."""
        try:
            self._live()
            if self._pending is not None:
                raise ProtocolError('terminal while tool response pending')
            self._terminal = True
        except ProtocolError:
            self._failed = True
            raise
