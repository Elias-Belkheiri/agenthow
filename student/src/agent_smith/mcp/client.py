"""Inactive transport-independent owner wrapper for the pinned MCP v1 SDK.

This is deliberately async and same-task only; it does not create a thread,
application runtime, sandbox bridge or server. The owner enters transport then
ClientSession, and quiesces transport before exiting ClientSession. Calls accept
only bounded serialized ClientCommand values. Schema semantics/admission belong
to the trusted future broker and MUST happen before this client invokes SDK
methods (which serialize typed requests before the transport sees them).
"""

import asyncio
from dataclasses import dataclass
from datetime import timedelta
import sys

from mcp import ClientSession, McpError
from mcp.types import (CallToolRequest, CallToolRequestParams, CallToolResult,
                       ClientRequest, InitializeRequest, InitializeResult,
                       ListToolsRequest, ListToolsResult, PaginatedRequestParams,
                       ServerNotification, ToolListChangedNotification)
from pydantic import BaseModel, ConfigDict, Field

from .contracts import (MAX_ID, MAX_JSON_DEPTH, MAX_JSON_NODES, MAX_PAYLOAD_BYTES,
                        MAX_SCHEMA_MANUAL_BYTES, ClientCommand, ClientCompletion,
                        _parse_json, _serialize_json)
from .transports import OwnedStdioTransport, StdioTransportError
from .wire import WireError, WireLimits, encode_jsonrpc


_MESSAGES = {
    'client_state': 'client_state', 'owner_task': 'owner_task',
    'command_payload': 'command_payload', 'request_limit': 'request_limit',
    'result_limit': 'result_limit', 'tool_not_discovered': 'tool_not_discovered',
    'snapshot_invalid': 'snapshot_invalid', 'snapshot_frozen': 'snapshot_frozen',
    'tool_limit': 'tool_limit', 'duplicate_tool': 'duplicate_tool',
    'schema_limit': 'schema_limit', 'mcp_request_error': 'mcp_request_error',
    'request_timeout': 'request_timeout', 'unsupported_operation': 'unsupported_operation',
}


class MCPClientError(RuntimeError):
    """Fixed sanitized error; never retains SDK/server exception text."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(_MESSAGES[code])


class DiscoveredTool(BaseModel):
    """Detached bounded tool metadata; alias generation belongs to discovery."""

    model_config = ConfigDict(strict=True, frozen=True, extra='forbid')
    raw_name: str = Field(min_length=1, max_length=1024)
    description: str
    input_schema_json: str
    output_schema_json: str | None = None


class _ClientSession(ClientSession):
    """Use the SDK's documented notification hook to invalidate frozen tools."""

    def __init__(self, *args, client: 'MCPClient', **kwargs):
        super().__init__(*args, **kwargs)
        self._client_owner = client

    async def _received_notification(self, notification: ServerNotification) -> None:
        if isinstance(notification.root, ToolListChangedNotification):
            self._client_owner._snapshot_invalid = True


@dataclass(frozen=True)
class _Snapshot:
    tools: tuple[DiscoveredTool, ...]
    names: frozenset[str]
    json: str


class MCPClient:
    """One owner-task SDK context over an injected bounded transport."""

    def __init__(self, transport: OwnedStdioTransport):
        if type(transport) is not OwnedStdioTransport:
            raise MCPClientError('client_state')
        self._transport = transport
        self._session: _ClientSession | None = None
        self.owner_task: asyncio.Task | None = None
        self._entered = False
        self._initialized = False
        self._generation: int | None = None
        self._snapshot: _Snapshot | None = None
        self._snapshot_invalid = False

    def _check_owner(self) -> None:
        if not self._entered or asyncio.current_task() is not self.owner_task:
            raise MCPClientError('owner_task')

    async def __aenter__(self) -> 'MCPClient':
        if self._entered:
            raise MCPClientError('client_state')
        self.owner_task = asyncio.current_task()
        try:
            await self._transport.__aenter__()
            self._session = _ClientSession(*self._transport.streams, client=self)
            await self._session.__aenter__()
            self._entered = True
            return self
        except BaseException:
            try:
                await self._transport.__aexit__(*sys.exc_info())
            except BaseException:
                pass
            raise

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self._check_owner()
        primary = exc
        cleanup_error: BaseException | None = None
        try:
            await self._transport.quiesce()
        except BaseException as error:
            cleanup_error = error
        try:
            assert self._session is not None
            await self._session.__aexit__(exc_type, exc, tb)
        except BaseException as error:
            if primary is None and cleanup_error is None:
                cleanup_error = error
        try:
            await self._transport.__aexit__(exc_type, exc, tb)
        except BaseException as error:
            if primary is None and cleanup_error is None:
                cleanup_error = error
        self._entered = False
        if primary is None and cleanup_error is not None:
            raise cleanup_error
        return False

    async def initialize(self, *, generation: int) -> ClientCompletion:
        self._check_owner()
        if (self._initialized or type(generation) is not int
                or not 1 <= generation <= MAX_ID):
            raise MCPClientError('client_state')
        assert self._session is not None
        try:
            result = await self._session.initialize()
        except McpError as error:
            raise MCPClientError('request_timeout' if error.error.code == 408
                                 else 'mcp_request_error') from None
        except Exception:
            raise MCPClientError('mcp_request_error') from None
        self._generation = generation
        self._initialized = True
        data = result.model_dump(mode='json', by_alias=True, exclude_none=True)
        return self._lifecycle_completion('initialize', generation, data)

    async def discover(self, *, generation: int) -> tuple[DiscoveredTool, ...]:
        self._check_owner()
        if (not self._initialized or type(generation) is not int
                or not 1 <= generation <= MAX_ID or generation != self._generation):
            raise MCPClientError('client_state')
        if self._snapshot is not None:
            raise MCPClientError('snapshot_frozen')
        assert self._session is not None
        capabilities = self._session.get_server_capabilities()
        if capabilities is None:
            raise MCPClientError('client_state')
        if capabilities.tools is None:
            self._snapshot = _Snapshot((), frozenset(), '[]')
            return ()
        cursor = None
        seen_cursors: set[str] = set()
        names: set[str] = set()
        tools: list[DiscoveredTool] = []
        aggregate = 0
        try:
            while True:
                params = None if cursor is None else PaginatedRequestParams(cursor=cursor)
                wire_limits = WireLimits(max_line_bytes=MAX_SCHEMA_MANUAL_BYTES,
                    max_depth=MAX_JSON_DEPTH, max_nodes=MAX_JSON_NODES)
                request_data = {'jsonrpc': '2.0', 'id': MAX_ID, 'method': 'tools/list'}
                if cursor is not None:
                    request_data['params'] = {'cursor': cursor}
                try:
                    encode_jsonrpc(request_data, limits=wire_limits)
                except WireError:
                    raise MCPClientError('schema_limit') from None
                request = ClientRequest(ListToolsRequest(params=params))
                result = await self._session.send_request(request, ListToolsResult)
                for tool in result.tools:
                    if len(tools) >= self._transport.config.max_tools:
                        raise MCPClientError('tool_limit')
                    if type(tool.name) is not str or not tool.name or tool.name in names:
                        raise MCPClientError('duplicate_tool')
                    description = tool.description or ''
                    try:
                        input_schema_json = _serialize_json(
                            tool.inputSchema, self._transport.config.max_schema_manual_bytes)
                        output_schema_json = (None if tool.outputSchema is None else
                            _serialize_json(tool.outputSchema,
                                            self._transport.config.max_schema_manual_bytes))
                    except (ValueError, TypeError):
                        raise MCPClientError('schema_limit') from None
                    entry = DiscoveredTool(raw_name=tool.name, description=description,
                        input_schema_json=input_schema_json, output_schema_json=output_schema_json)
                    aggregate += sum(len(value.encode('utf-8')) for value in
                        (entry.raw_name, entry.description, entry.input_schema_json,
                         entry.output_schema_json or ''))
                    if aggregate > self._transport.config.max_schema_manual_bytes:
                        raise MCPClientError('schema_limit')
                    names.add(entry.raw_name)
                    tools.append(entry)
                cursor = result.nextCursor
                if cursor is None:
                    break
                if type(cursor) is not str or not cursor or cursor in seen_cursors:
                    raise MCPClientError('client_state')
                seen_cursors.add(cursor)
                if len(seen_cursors) >= self._transport.config.max_tools:
                    raise MCPClientError('tool_limit')
        except MCPClientError:
            raise
        except McpError as error:
            raise MCPClientError('request_timeout' if error.error.code == 408
                                 else 'mcp_request_error') from None
        except Exception:
            raise MCPClientError('mcp_request_error') from None
        safe_tools = tuple(tools)
        try:
            snapshot_json = _serialize_json(
                [tool.model_dump(mode='json') for tool in safe_tools],
                self._transport.config.max_schema_manual_bytes)
        except (ValueError, TypeError):
            raise MCPClientError('schema_limit') from None
        self._snapshot = _Snapshot(safe_tools, frozenset(names), snapshot_json)
        return safe_tools

    async def call_tool(self, command: ClientCommand) -> ClientCompletion:
        self._check_owner()
        if not self._initialized or self._generation is None or self._snapshot is None:
            raise MCPClientError('client_state')
        if self._snapshot_invalid:
            raise MCPClientError('snapshot_invalid')
        if type(command) is not ClientCommand:
            raise MCPClientError('command_payload')
        try:
            values = object.__getattribute__(command, '__dict__')
            if type(values) is not dict or len(values) != 5:
                raise MCPClientError('command_payload')
            for key in values:
                if type(key) is not str:
                    raise MCPClientError('command_payload')
            expected = {'generation', 'operation', 'action_id', 'call_id', 'payload_json'}
            if set(values) != expected:
                raise MCPClientError('command_payload')
            if (type(values['generation']) is not int or values['generation'] != self._generation
                    or type(values['operation']) is not str or values['operation'] != 'call_tool'
                    or type(values['action_id']) is not int or type(values['call_id']) is not int
                    or not 1 <= values['action_id'] <= MAX_ID
                    or not 1 <= values['call_id'] <= MAX_ID):
                raise MCPClientError('command_payload')
            payload_text = values['payload_json']
            if type(payload_text) is not str:
                raise MCPClientError('command_payload')
            payload = _parse_json(payload_text)
            if type(payload) is not dict or set(payload) != {'name', 'arguments'}:
                raise MCPClientError('command_payload')
            name, arguments = payload['name'], payload['arguments']
            if type(name) is not str or type(arguments) is not dict:
                raise MCPClientError('command_payload')
            if name not in self._snapshot.names:
                raise MCPClientError('tool_not_discovered')
            # Preflight the COMPLETE future SDK request envelope before its
            # send_request() calls model_dump(). Reserve the largest supported
            # JSON-RPC id; the fixed SDK owner starts at zero and has bounded calls.
            wire_limits = WireLimits(max_line_bytes=self._transport.config.max_payload_bytes,
                max_depth=self._transport.config.max_json_depth,
                max_nodes=self._transport.config.max_json_nodes)
            encode_jsonrpc({'jsonrpc': '2.0', 'id': 2**63-1, 'method': 'tools/call',
                'params': {'name': name, 'arguments': arguments}}, limits=wire_limits)
            call_id, action_id = values['call_id'], values['action_id']
            params = CallToolRequestParams(name=name, arguments=arguments)
            request = ClientRequest(CallToolRequest(params=params))
        except MCPClientError:
            raise
        except (ValueError, TypeError, KeyError):
            raise MCPClientError('request_limit') from None
        assert self._session is not None
        try:
            result = await self._session.send_request(request, CallToolResult,
                request_read_timeout_seconds=timedelta(
                    seconds=self._transport.config.call_timeout_seconds))
        except McpError as error:
            raise MCPClientError('request_timeout' if error.error.code == 408
                                 else 'mcp_request_error') from None
        except Exception:
            raise MCPClientError('mcp_request_error') from None
        if type(result) is not CallToolResult or type(result.isError) is not bool:
            raise MCPClientError('mcp_request_error')
        try:
            # SDK-parsed inbound frames are already capped by the transport's
            # 2 MiB wire limit. Normalize the exact SDK result once, then the
            # semantic ToolOutcome validator enforces the smaller complete cap.
            normalized = result.model_dump(mode='json', by_alias=True, exclude_none=True)
            return ClientCompletion.from_result(result=normalized,
                generation=self._generation, operation='call_tool', action_id=action_id,
                call_id=call_id, status='tool_error' if result.isError else 'success')
        except Exception:
            raise MCPClientError('result_limit') from None

    def _lifecycle_completion(self, operation: str, generation: int,
                              result: dict) -> ClientCompletion:
        try:
            return ClientCompletion.from_result(result=result, generation=generation,
                operation=operation, status='success')
        except Exception:
            raise MCPClientError('result_limit') from None
