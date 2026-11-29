"""Inactive, data-only MCP stdio JSON-RPC codec using the pinned public SDK.

LF terminates every frame; an optional preceding CR is JSON whitespace and counts
against the line cap. Blank lines and nonempty unterminated EOF are corruption.
This is not the native four-byte framing protocol or a transport/session owner.

Engineering wire limits do NOT replace the smaller semantic argument/result and
schema/manual limits. JSON objects, encoded strings and SDK copies allocate extra
memory: these bounds are not an RSS guarantee. Outgoing SessionMessage projection,
method-specific admission and complete normalized result budgeting remain separate
transport/client gates. A future result formatter must reserve SDK envelope and
text/structured duplication overhead within the semantic 64 KiB ToolOutcome cap,
not treat this larger wire cap as permission to exceed it. Only exact plain JSON
dictionaries can be encoded here.
"""

from collections.abc import Iterator
from dataclasses import dataclass, fields
import json
import math
import re
from types import MappingProxyType

from mcp.shared.message import SessionMessage
from mcp.types import (JSONRPCError, JSONRPCMessage, JSONRPCNotification,
                       JSONRPCRequest, JSONRPCResponse)

MAX_CHUNK_BYTES = 8192
MAX_LINE_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 40
MAX_NODES = 262144
MAX_NUMERIC_DIGITS = 1024
MAX_RECEIVE_BYTES = 64 * 1024 * 1024
MAX_MESSAGES = 1024

ERROR_MESSAGES = MappingProxyType({code: code for code in (
    'wire_config', 'wire_plain_data', 'wire_chunk_limit', 'wire_line_limit',
    'wire_structure_limit', 'wire_numeric_limit', 'wire_receive_limit',
    'wire_message_limit', 'wire_json', 'wire_envelope', 'wire_truncated',
    'wire_failed', 'wire_closed', 'wire_busy',
)})


class WireError(ValueError):
    """Fatal codec error with a fixed, input-free code and message."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(ERROR_MESSAGES[code])


def _error(code: str) -> None:
    raise WireError(code) from None


@dataclass(frozen=True, kw_only=True)
class WireLimits:
    """Trusted construction only; every exact-integer limit may only tighten."""

    max_chunk_bytes: int = MAX_CHUNK_BYTES
    max_line_bytes: int = MAX_LINE_BYTES
    max_depth: int = MAX_DEPTH
    max_nodes: int = MAX_NODES
    max_numeric_digits: int = MAX_NUMERIC_DIGITS
    max_receive_bytes: int = MAX_RECEIVE_BYTES
    max_messages: int = MAX_MESSAGES

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or not 1 <= value <= field.default:
                _error('wire_config')


_DEFAULT_LIMITS = WireLimits()
_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?')
_HEX = frozenset('0123456789abcdefABCDEF')


def _limits(limits: WireLimits) -> None:
    if type(limits) is not WireLimits:
        _error('wire_config')


def _lexical_preflight(text: str, limits: WireLimits) -> None:
    """Bound tokens/containers without building the JSON object or numeric values.

    Grammar/duplicate checking belongs to json.loads below. Every container and
    scalar (including object keys) is a node; root depth is zero.
    """
    pos = nodes = 0
    stack: list[str] = []
    while pos < len(text):
        char = text[pos]
        if char in ' \t\r\n,:':
            pos += 1
            continue
        if char in ']}':
            if not stack or stack.pop() != char:
                _error('wire_json')
            pos += 1
            continue
        nodes += 1
        if nodes > limits.max_nodes or len(stack) > limits.max_depth:
            _error('wire_structure_limit')
        if char in '[{':
            stack.append(']' if char == '[' else '}')
            pos += 1
        elif char == '"':
            pos += 1
            while True:
                if pos >= len(text):
                    _error('wire_json')
                char = text[pos]
                pos += 1
                if char == '"':
                    break
                if ord(char) < 32:
                    _error('wire_json')
                if char != '\\':
                    continue
                if pos >= len(text):
                    _error('wire_json')
                escape = text[pos]
                pos += 1
                if escape in '"\\/bfnrt':
                    continue
                if escape != 'u' or pos + 4 > len(text):
                    _error('wire_json')
                digits = text[pos:pos + 4]
                if any(digit not in _HEX for digit in digits):
                    _error('wire_json')
                codepoint = int(digits, 16)
                pos += 4
                if 0xD800 <= codepoint <= 0xDBFF:
                    if text[pos:pos + 2] != '\\u' or pos + 6 > len(text):
                        _error('wire_json')
                    low = text[pos + 2:pos + 6]
                    if any(digit not in _HEX for digit in low) or not 0xDC00 <= int(low, 16) <= 0xDFFF:
                        _error('wire_json')
                    pos += 6
                elif 0xDC00 <= codepoint <= 0xDFFF:
                    _error('wire_json')
        elif char in '-0123456789':
            match = _NUMBER.match(text, pos)
            if match is None:
                _error('wire_json')
            end = match.end()
            if sum('0' <= digit <= '9' for digit in text[pos:end]) > limits.max_numeric_digits:
                _error('wire_numeric_limit')
            pos = end
        else:
            for literal in ('true', 'false', 'null'):
                if text.startswith(literal, pos):
                    pos += len(literal)
                    break
            else:
                _error('wire_json')
    if stack or nodes == 0:
        _error('wire_json')


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            _error('wire_json')
        result[key] = value
    return result


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        _error('wire_json')
    return value


def _reject_constant(text: str) -> None:
    _error('wire_json')


def _validate_envelope(data: object) -> SessionMessage:
    """Select only official generic envelopes, not MCP methods/capabilities.

    SDK's permissive union can otherwise fall back from an invalid request to a
    notification with an extra id. Reserved envelope fields cannot be ambiguous.
    Null error IDs are unsupported by the pinned SDK; IDs must be int or str.
    """
    if type(data) is not dict:
        _error('wire_envelope')
    if 'method' in data:
        if 'result' in data or 'error' in data:
            _error('wire_envelope')
        model = JSONRPCRequest if 'id' in data else JSONRPCNotification
    else:
        if 'id' not in data or ('result' in data) == ('error' in data):
            _error('wire_envelope')
        model = JSONRPCResponse if 'result' in data else JSONRPCError
    if 'id' in data and type(data['id']) not in (int, str):
        _error('wire_envelope')
    try:
        envelope = model.model_validate(data, strict=True)
        return SessionMessage(JSONRPCMessage(envelope))
    except Exception:
        _error('wire_envelope')


def _check_plain(data: object, limits: WireLimits) -> None:
    """Iterative path-aware traversal; sharing counts each occurrence, cycles fail.

    Iterators avoid copying wide containers onto a work stack. An aggregate
    string-byte lower bound prevents shared strings amplifying SDK work before
    the exact compact encoded-byte check. No custom keys are looked up.
    """
    nodes = string_bytes = 0
    ancestors: set[int] = set()
    stack = [(iter((data,)), -1, None)]
    integer_ceiling = 10 ** limits.max_numeric_digits
    while stack:
        iterator, parent_depth, container_id = stack[-1]
        try:
            value = next(iterator)
        except StopIteration:
            stack.pop()
            if container_id is not None:
                ancestors.remove(container_id)
            continue
        depth = parent_depth + 1
        nodes += 1
        if nodes > limits.max_nodes or depth > limits.max_depth:
            _error('wire_structure_limit')
        kind = type(value)
        if value is None or kind is bool:
            continue
        if kind is str:
            if len(value) > limits.max_line_bytes:
                _error('wire_line_limit')
            try:
                string_bytes += len(value.encode('utf-8'))
            except UnicodeError:
                _error('wire_plain_data')
            if string_bytes > limits.max_line_bytes:
                _error('wire_line_limit')
        elif kind is int:
            if not -integer_ceiling < value < integer_ceiling:
                _error('wire_numeric_limit')
        elif kind is float:
            if not math.isfinite(value):
                _error('wire_plain_data')
            if sum('0' <= digit <= '9' for digit in repr(value)) > limits.max_numeric_digits:
                _error('wire_numeric_limit')
        elif kind in (dict, list):
            if id(value) in ancestors:
                _error('wire_structure_limit')
            if len(value) > limits.max_nodes:
                _error('wire_structure_limit')
            ancestors.add(id(value))
            if kind is dict:
                # Validate before later envelope lookups, even for str subclasses.
                for key in value:
                    if type(key) is not str:
                        _error('wire_plain_data')
                children = (child for pair in value.items() for child in pair)
            else:
                children = iter(value)
            stack.append((children, depth, id(value)))
        else:
            _error('wire_plain_data')


def encode_jsonrpc(data: dict, *, limits: WireLimits = _DEFAULT_LIMITS) -> bytes:
    """Return a fully bounded compact UTF-8 LF frame, before any caller writes.

    Only exact builtin JSON data is accepted, not SDK objects or typed URIs.
    Incremental encoding bounds each string and checks aggregate bytes before
    retaining chunks/joining; never uses model_dump_json or whole-object dumps.
    """
    _limits(limits)
    if type(data) is not dict:
        _error('wire_plain_data')
    _check_plain(data, limits)
    _validate_envelope(data)
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    chunks: list[bytes] = []
    size = 0
    try:
        for chunk in encoder.iterencode(data):
            encoded = chunk.encode('utf-8')
            size += len(encoded)
            if size > limits.max_line_bytes:
                _error('wire_line_limit')
            chunks.append(encoded)
    except WireError:
        raise
    except Exception:
        _error('wire_plain_data')
    chunks.append(b'\n')
    return b''.join(chunks)


class JsonRpcLineDecoder:
    """Single-consumer fail-sticky incremental decoder returning SessionMessage.

    Chunk size is checked before copying; line size before bytearray extension.
    Receive bytes include LF/CR and are charged at feed admission. Message count
    is checked before parsing/SDK validation. iter_feed preserves earlier yielded
    messages if a later frame is corrupt; feed's list is returned only on success.

    Exhaust every iterator before another feed or finish. Overlap, finish while
    active, or closing an unfinished iterator poisons the decoder, so unconsumed
    data cannot be silently lost. Check failure/closure both before and after yield.
    Clean finish alone is idempotent. This object is not a thread-safe transport.
    """

    def __init__(self, *, limits: WireLimits = _DEFAULT_LIMITS):
        _limits(limits)
        self._limits = limits
        self._buffer = bytearray()
        self._received = self._messages = 0
        self._failed = self._closed = self._active = False

    def _guard(self) -> None:
        if self._failed:
            _error('wire_failed')
        if self._closed:
            _error('wire_closed')

    def _fail(self, code: str) -> None:
        self._failed = True
        self._buffer.clear()
        _error(code)

    def iter_feed(self, chunk: bytes) -> Iterator[SessionMessage]:
        self._guard()
        if type(chunk) is not bytes:
            self._fail('wire_plain_data')
        if len(chunk) > self._limits.max_chunk_bytes:
            self._fail('wire_chunk_limit')
        if self._active:
            self._fail('wire_busy')
        if self._received + len(chunk) > self._limits.max_receive_bytes:
            self._fail('wire_receive_limit')
        self._received += len(chunk)
        self._active = True
        return self._iterate(chunk)

    def _iterate(self, chunk: bytes) -> Iterator[SessionMessage]:
        complete = False
        try:
            self._guard()
            start = 0
            while start < len(chunk):
                self._guard()
                newline = chunk.find(b'\n', start)
                end = newline if newline >= 0 else len(chunk)
                if len(self._buffer) + end - start > self._limits.max_line_bytes:
                    self._fail('wire_line_limit')
                self._buffer.extend(chunk[start:end])
                if newline < 0:
                    break
                if self._messages >= self._limits.max_messages:
                    self._fail('wire_message_limit')
                try:
                    text = self._buffer.decode('utf-8', errors='strict')
                    self._buffer.clear()
                    _lexical_preflight(text, self._limits)
                    data = json.loads(text, object_pairs_hook=_unique_object,
                                      parse_float=_finite_float, parse_constant=_reject_constant)
                    message = _validate_envelope(data)
                except WireError as error:
                    self._fail(error.code)
                except Exception:
                    self._fail('wire_json')
                self._messages += 1
                self._guard()
                yield message
                self._guard()
                start = newline + 1
            complete = True
        finally:
            self._active = False
            if not complete:
                self._failed = True
                self._buffer.clear()

    def feed(self, chunk: bytes) -> list[SessionMessage]:
        return list(self.iter_feed(chunk))

    def finish(self) -> None:
        if self._failed:
            _error('wire_failed')
        if self._closed:
            return
        if self._active:
            self._fail('wire_busy')
        if self._buffer:
            self._fail('wire_truncated')
        self._closed = True
