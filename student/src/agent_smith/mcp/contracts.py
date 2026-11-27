"""Pure trusted-parent configuration and copied queue/discovery values.

Construction does no I/O and grants no authority. Only operator/controller code
may select connection settings; task/model text must never be promoted to them.
JSON text is separate from the native v1 protocol and supports finite numbers.
These are post-materialization bounds, not transport memory enforcement.
"""

import builtins
from dataclasses import dataclass, field
import ipaddress
import json
import keyword
import math
from pathlib import PurePosixPath
import re
from types import MappingProxyType
from typing import Annotated, Literal, Mapping
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TOOLS = 64
MAX_SCHEMA_MANUAL_BYTES = 262144
MAX_PAYLOAD_BYTES = 65536
MAX_JSON_DEPTH = 32
MAX_JSON_NODES = 8192
MAX_ID = 2**63 - 1


def _text_bytes(value: str, limit: int, label: str) -> int:
    if type(value) is not str:
        raise ValueError(f'{label} must be text')
    try:
        size = len(value.encode('utf-8'))
    except UnicodeError:
        raise ValueError(f'{label} must be valid UTF-8') from None
    if size > limit:
        raise ValueError(f'{label} exceeds byte limit')
    return size


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ValueError('nonfinite JSON number')


def _check_json(value: object, max_bytes: int) -> None:
    # Root depth is zero. Object keys and values both count toward the node cap.
    nodes = 0

    def visit(item: object, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if depth > MAX_JSON_DEPTH or nodes > MAX_JSON_NODES:
            raise ValueError('JSON structure exceeds depth/node limit')
        kind = type(item)
        if item is None or kind is bool:
            return
        if kind is str:
            _text_bytes(item, max_bytes, 'JSON string')
        elif kind is int:
            if item.bit_length() > max_bytes * 4:
                raise ValueError('JSON integer exceeds byte limit')
        elif kind is float:
            if not math.isfinite(item):
                raise ValueError('nonfinite JSON number')
        elif kind is list:
            for child in item:
                visit(child, depth + 1)
        elif kind is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError('JSON object keys must be strings')
                visit(key, depth + 1)
                visit(child, depth + 1)
        else:
            raise ValueError('expected only JSON values')

    visit(value, 0)


def _parse_json(text: str, max_bytes: int = MAX_PAYLOAD_BYTES) -> object:
    _text_bytes(text, max_bytes, 'JSON payload')
    try:
        value = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    except (RecursionError, json.JSONDecodeError):
        raise ValueError('invalid or excessively nested JSON') from None
    _check_json(value, max_bytes)
    return value


def _serialize_json(value: object, max_bytes: int = MAX_PAYLOAD_BYTES) -> str:
    _check_json(value, max_bytes)
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    chunks: list[str] = []
    remaining = max_bytes
    # iterencode must stay incremental (not encode or _one_shot=True). Validation
    # bounds each input string/integer; a string chunk can still expand up to
    # sixfold for control escapes, plus quotes/framing, but never with list size.
    for chunk in encoder.iterencode(value):
        remaining -= _text_bytes(chunk, remaining, 'JSON payload')
        chunks.append(chunk)
    return ''.join(chunks)


def _plain_text(value: str, limit: int, label: str, *, empty: bool = False) -> None:
    _text_bytes(value, limit, label)
    if (not empty and not value) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError(f'invalid {label}')


def _absolute_path(value: str, label: str, *, root: bool = False) -> None:
    _plain_text(value, 4096, label)
    path = PurePosixPath(value)
    if (not path.is_absolute() or value.startswith('//') or '..' in path.parts
            or str(path) != value or (not root and value == '/')):
        raise ValueError(f'{label} must be a canonical absolute path')


@dataclass(frozen=True, kw_only=True)
class _ConnectionLimits:
    startup_timeout_seconds: float = 30.0
    call_timeout_seconds: float = 30.0
    shutdown_timeout_seconds: float = 5.0
    calls_per_action: int = 4
    calls_per_task: int = 16
    max_tools: int = MAX_TOOLS
    max_schema_manual_bytes: int = MAX_SCHEMA_MANUAL_BYTES
    max_payload_bytes: int = MAX_PAYLOAD_BYTES
    max_json_depth: int = MAX_JSON_DEPTH
    max_json_nodes: int = MAX_JSON_NODES

    def __post_init__(self) -> None:
        for name in ('startup_timeout_seconds', 'call_timeout_seconds', 'shutdown_timeout_seconds'):
            value = getattr(self, name)
            if type(value) not in (int, float) or not 0 < value <= 300 or not math.isfinite(value):
                raise ValueError('time budgets must be finite positive numbers at most 300s')
        ceilings = dict(calls_per_action=4, calls_per_task=16, max_tools=MAX_TOOLS,
                        max_schema_manual_bytes=MAX_SCHEMA_MANUAL_BYTES,
                        max_payload_bytes=MAX_PAYLOAD_BYTES, max_json_depth=MAX_JSON_DEPTH,
                        max_json_nodes=MAX_JSON_NODES)
        for name, ceiling in ceilings.items():
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError('configured count/byte limit outside supported range')
        if self.calls_per_action > self.calls_per_task:
            raise ValueError('action call quota exceeds task call quota')


@dataclass(frozen=True, kw_only=True)
class StdioConnectionConfig(_ConnectionLimits):
    """Explicit argv, cwd and copied env; no shell expansion or inherited-env claim.

    Dataclasses deliberately avoid validation errors retaining secret input data.
    Runtime admission must still review the executable and SDK environment merge.
    """

    command: str
    args: tuple[str, ...] | list[str] = field(repr=False)
    cwd: str
    env: Mapping[str, str] = field(repr=False)

    def __post_init__(self) -> None:
        super().__post_init__()
        _absolute_path(self.command, 'command')
        _absolute_path(self.cwd, 'cwd', root=True)
        if type(self.args) not in (list, tuple) or len(self.args) > 128:
            raise ValueError('expected at most 128 explicit arguments')
        for arg in self.args:
            _plain_text(arg, MAX_PAYLOAD_BYTES, 'argument', empty=True)
        if type(self.env) is not dict or len(self.env) > 64:
            raise ValueError('expected at most 64 explicit environment entries')
        for key, value in self.env.items():
            if type(key) is not str or re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]{0,255}', key) is None:
                raise ValueError('invalid environment key')
            _text_bytes(value, MAX_PAYLOAD_BYTES, 'environment value')
            if '\x00' in value:
                raise ValueError('invalid environment value')
        _serialize_json(dict(command=self.command, args=list(self.args), cwd=self.cwd, env=self.env))
        object.__setattr__(self, 'args', tuple(self.args))
        object.__setattr__(self, 'env', MappingProxyType(dict(self.env)))


def _http_url(value: str) -> None:
    _plain_text(value, 4096, 'HTTP URL')
    if any(c.isspace() for c in value) or '\\' in value or '#' in value:
        raise ValueError('invalid HTTP URL')
    if re.search(r'%(?![0-9a-fA-F]{2})', value):
        raise ValueError('invalid HTTP URL encoding')
    try:
        parts = urlsplit(value)
        if (parts.scheme not in ('http', 'https') or not parts.netloc
                or parts.username is not None or parts.password is not None
                or not parts.hostname or (parts.port is not None and not 1 <= parts.port <= 65535)
                or parts.netloc.endswith(':')):
            raise ValueError
        host = parts.hostname
        if ':' in host:
            if '%' in host or re.fullmatch(r'\[[0-9A-Fa-f:.]+\](?::[0-9]+)?', parts.netloc) is None:
                raise ValueError
            ipaddress.IPv6Address(host)
        elif re.fullmatch(r'[0-9.]+', host):
            ipaddress.IPv4Address(host)
        else:
            ascii_host = host.encode('idna').decode('ascii')
            if len(ascii_host) > 253 or any(
                re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) is None
                for label in ascii_host.split('.')
            ):
                raise ValueError
    except (ValueError, UnicodeError):
        raise ValueError('invalid HTTP origin') from None


@dataclass(frozen=True, kw_only=True)
class HttpConnectionConfig(_ConnectionLimits):
    """Operator-selected endpoint and optional bearer secret; no network work.

    TLS verification and no redirects are mandatory. No OAuth, credential
    discovery, retry or cross-origin forwarding is authorized by this value.
    """

    url: str = field(repr=False)
    bearer_token: str | None = field(default=None, repr=False)
    verify_tls: bool = True
    follow_redirects: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        _http_url(self.url)
        if self.verify_tls is not True or self.follow_redirects is not False:
            raise ValueError('TLS verification required; redirects prohibited')
        if self.bearer_token is not None:
            _plain_text(self.bearer_token, 8192, 'bearer token')
            if any(c.isspace() for c in self.bearer_token):
                raise ValueError('invalid bearer token')


class _FrozenValue(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', frozen=True, validate_default=True)


Identifier = Annotated[int, Field(ge=1, le=MAX_ID)]
Operation = Literal['initialize', 'discover', 'close', 'call_tool', 'list_resources',
                    'list_resource_templates', 'read_resource', 'list_prompts', 'get_prompt']
ErrorCode = Annotated[str, Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')]
_LIFECYCLE_OPERATIONS = frozenset(('initialize', 'discover', 'close'))


class _CorrelatedValue(_FrozenValue):
    generation: Identifier
    operation: Operation
    action_id: Identifier | None = None
    call_id: Identifier | None = None

    @model_validator(mode='after')
    def valid_identity(self):
        lifecycle = self.operation in _LIFECYCLE_OPERATIONS
        if lifecycle and (self.action_id is not None or self.call_id is not None):
            raise ValueError('lifecycle operations have no action/call identity')
        if not lifecycle and (self.action_id is None or self.call_id is None):
            raise ValueError('request operations require action and call identity')
        return self


class ClientCommand(_CorrelatedValue):
    """Immutable serialized request; correlation freshness is checked by runtime."""

    payload_json: str

    @field_validator('payload_json')
    @classmethod
    def valid_payload(cls, value: str) -> str:
        if type(_parse_json(value)) is not dict:
            raise ValueError('command payload must be a JSON object')
        return value

    @classmethod
    def from_payload(cls, *, payload: object, **identity: object) -> 'ClientCommand':
        return cls(payload_json=_serialize_json(payload), **identity)


class ToolOutcome(_FrozenValue):
    """MCP isError is a tool error, not transport failure or MBPP test failure.

    Keep the bounded generic content/structured-content JSON intact. No live SDK
    object or MBPP interpretation crosses this contract.
    """

    status: Literal['success', 'tool_error']
    result_json: str

    @field_validator('result_json')
    @classmethod
    def valid_result(cls, value: str) -> str:
        _parse_json(value)
        return value

    @classmethod
    def from_result(cls, *, result: object, **fields: object) -> 'ToolOutcome':
        return cls(result_json=_serialize_json(result), **fields)


class ClientCompletion(_CorrelatedValue):
    """Command completion: success, MCP tool error, or transport failure.

    A successful tool call can contain a failed MBPP report. Result 'null' is
    distinct from absent result; transport failures never carry tool results.
    """

    status: Literal['success', 'tool_error', 'transport_error']
    result_json: str | None = None
    error_code: ErrorCode | None = None

    @field_validator('result_json')
    @classmethod
    def valid_result(cls, value: str | None) -> str | None:
        if value is not None:
            _parse_json(value)
        return value

    @model_validator(mode='after')
    def valid_completion(self):
        if self.status == 'transport_error':
            if self.result_json is not None or self.error_code is None:
                raise ValueError('transport failure needs only an error code')
        elif self.result_json is None or self.error_code is not None:
            raise ValueError('completed commands need a result and no transport error')
        if self.status == 'tool_error' and self.operation != 'call_tool':
            raise ValueError('only call_tool can return an MCP tool error')
        return self

    @classmethod
    def from_result(cls, *, result: object, **fields: object) -> 'ClientCompletion':
        return cls(result_json=_serialize_json(result), **fields)


_RESERVED_ALIASES = frozenset(dir(builtins)) | {
    'final_answer', 'mcp_list_resources', 'mcp_read_resource',
    'mcp_list_resource_templates', 'mcp_list_prompts', 'mcp_get_prompt',
}


class ToolDefinition(_FrozenValue):
    raw_name: str = Field(min_length=1, max_length=1024)
    alias: str = Field(min_length=1, max_length=128)
    description: str = ''
    input_schema_json: str

    @field_validator('alias')
    @classmethod
    def valid_alias(cls, value: str) -> str:
        if (not value.isascii() or not value.isidentifier() or keyword.iskeyword(value)
                or value.startswith('_') or value in _RESERVED_ALIASES):
            raise ValueError('unsafe or reserved Python alias')
        return value

    @field_validator('raw_name', 'description')
    @classmethod
    def bounded_text(cls, value: str) -> str:
        _text_bytes(value, MAX_SCHEMA_MANUAL_BYTES, 'tool text')
        return value

    @field_validator('input_schema_json')
    @classmethod
    def valid_schema(cls, value: str) -> str:
        if type(_parse_json(value, MAX_SCHEMA_MANUAL_BYTES)) not in (dict, bool):
            raise ValueError('JSON schema must be an object or boolean')
        return value

    @classmethod
    def from_schema(cls, *, input_schema: object, **fields: object) -> 'ToolDefinition':
        return cls(input_schema_json=_serialize_json(input_schema, MAX_SCHEMA_MANUAL_BYTES), **fields)


class ToolSnapshot(_FrozenValue):
    """Frozen discovery mapping. No refs are fetched and no aliases are generated.

    This validates shape/budgets, not JSON Schema semantics or support. Local
    references, $defs, unions, etc. remain representable for later admission.
    Runtime must validate supported schemas without fetching remote references.
    """

    server_identity: str = Field(min_length=1, max_length=1024)
    tools: tuple[ToolDefinition, ...] = Field(max_length=MAX_TOOLS)
    manual: str = ''

    @field_validator('tools', mode='before')
    @classmethod
    def copy_tools(cls, value):
        if type(value) in (list, tuple):
            return tuple(value)
        raise ValueError('tools must be a list or tuple')

    @model_validator(mode='after')
    def valid_snapshot(self):
        if len({tool.raw_name for tool in self.tools}) != len(self.tools):
            raise ValueError('duplicate raw tool name')
        if len({tool.alias for tool in self.tools}) != len(self.tools):
            raise ValueError('duplicate tool alias')
        raw_names = {tool.raw_name for tool in self.tools}
        if any(tool.alias in raw_names and tool.alias != tool.raw_name for tool in self.tools):
            raise ValueError('ambiguous raw name/alias mapping')
        size = _text_bytes(self.server_identity, MAX_SCHEMA_MANUAL_BYTES, 'server identity')
        size += _text_bytes(self.manual, MAX_SCHEMA_MANUAL_BYTES, 'manual')
        for tool in self.tools:
            size += sum(_text_bytes(value, MAX_SCHEMA_MANUAL_BYTES, 'tool metadata')
                        for value in (tool.raw_name, tool.alias, tool.description, tool.input_schema_json))
        if size > MAX_SCHEMA_MANUAL_BYTES:
            raise ValueError('combined schema/manual exceeds byte limit')
        return self
