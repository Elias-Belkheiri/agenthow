"""Inactive typed MCP client over the bounded transport; trusted fixture only."""

import asyncio
from dataclasses import replace
from pathlib import Path
import sys

from mcp import ClientSession
from mcp.types import ClientRequest, CallToolRequest
import pytest

from agent_smith.mcp import contracts
from agent_smith.mcp import transports
from agent_smith.mcp.client import DiscoveredTool, MCPClient, MCPClientError
from agent_smith.mcp.contracts import ClientCommand, StdioConnectionConfig

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures/mcp/bounded_stdio_fixture.py'


def config(root, mode='normal', **limits):
    return StdioConnectionConfig(command=sys.executable,
        args=['-I', '-S', str(FIXTURE), mode], cwd=str(root), env={}, **limits)


def command(*, operation='call_tool', payload=None):
    return ClientCommand.from_payload(generation=1, operation=operation,
        action_id=1 if operation not in ('initialize', 'discover', 'close') else None,
        call_id=1 if operation not in ('initialize', 'discover', 'close') else None,
        payload={} if payload is None else payload)


def test_client_keeps_owner_order_freezes_names_and_uses_explicit_typed_requests(tmp_path,
                                                                                  monkeypatch):
    async def scenario():
        observed = []
        original = ClientSession.send_request
        async def record(self, request, result_type, *args, **kwargs):
            observed.append(type(request.root))
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', record)
        pending = transports.PendingStdioOwners()
        transport = transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 8, pending=pending)
        task = asyncio.current_task()
        client = MCPClient(transport)
        async with client:
            assert client.owner_task is task
            initialized = await client.initialize(generation=1)
            assert initialized.status == 'success'
            tools = await client.discover(generation=1)
            assert tools == (DiscoveredTool(raw_name='describe', description='',
                input_schema_json='{"type":"object"}', output_schema_json=None),)
            completion = await client.call_tool(command(payload={
                'name': 'describe', 'arguments': {'x': 1}}))
            assert completion.status == 'success'
            assert completion.operation == 'call_tool'
            assert completion.action_id == completion.call_id == 1
            assert '"structuredContent"' in completion.result_json
            assert observed == [
                __import__('mcp.types', fromlist=['InitializeRequest']).InitializeRequest,
                __import__('mcp.types', fromlist=['ListToolsRequest']).ListToolsRequest,
                CallToolRequest,
            ]
            # Unknown raw names are accepted only when in this frozen snapshot.
            with pytest.raises(MCPClientError, match='tool_not_discovered'):
                await client.call_tool(command(payload={'name': 'not-in-snapshot',
                                                        'arguments': {}}))
        assert client.owner_task is task and not pending.owners
    asyncio.run(scenario())


def test_client_admits_complete_sdk_request_before_model_dump(tmp_path, monkeypatch):
    async def scenario():
        transport = transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners())
        client = MCPClient(transport)
        calls = []
        original = ClientSession.send_request
        async def record(self, request, result_type, *args, **kwargs):
            calls.append(request)
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', record)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            # 64 KiB alone fits the old payload field; the full JSON-RPC
            # envelope must be rejected before SDK send_request/model_dump.
            oversized = {'source': 'x' * (contracts.MAX_PAYLOAD_BYTES - 80)}
            with pytest.raises(MCPClientError, match='request_limit'):
                await client.call_tool(command(payload={'name': 'describe',
                                                         'arguments': oversized}))
            assert len(calls) == 2  # initialize and discovery only
    asyncio.run(scenario())


def test_client_does_not_implicitly_redicover_or_use_sdk_call_tool_cache(tmp_path, monkeypatch):
    async def scenario():
        transport = transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners())
        client = MCPClient(transport)
        requests = []
        original = ClientSession.send_request
        async def record(self, request, result_type, *args, **kwargs):
            requests.append(type(request.root))
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', record)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            client._session._tool_output_schemas.clear()
            await client.call_tool(command(payload={'name': 'describe', 'arguments': {}}))
        from mcp.types import InitializeRequest, ListToolsRequest
        assert requests == [InitializeRequest, ListToolsRequest, CallToolRequest]
    asyncio.run(scenario())


def test_client_snapshot_is_invalidated_by_server_notification(tmp_path):
    async def scenario():
        transport = transports.OwnedStdioTransport(config(tmp_path, 'changed'),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners())
        client = MCPClient(transport)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            for _ in range(100):
                if client._snapshot_invalid:
                    break
                await asyncio.sleep(.005)
            assert client._snapshot_invalid
            with pytest.raises(MCPClientError, match='snapshot_invalid'):
                await client.call_tool(command(payload={'name': 'describe', 'arguments': {}}))
    asyncio.run(scenario())


def test_client_optional_tools_capability_and_paginated_discovery(tmp_path):
    async def no_tools():
        client = MCPClient(transports.OwnedStdioTransport(config(tmp_path, 'no-tools'),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        async with client:
            await client.initialize(generation=1)
            assert await client.discover(generation=1) == ()
    asyncio.run(no_tools())

    async def paginated():
        client = MCPClient(transports.OwnedStdioTransport(config(tmp_path, 'paginate'),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        async with client:
            await client.initialize(generation=1)
            tools = await client.discover(generation=1)
            assert tuple(tool.raw_name for tool in tools) == ('describe', 'second')
    asyncio.run(paginated())


def test_client_rejects_corrupt_command_identity_before_sdk_send(tmp_path, monkeypatch):
    async def scenario():
        client = MCPClient(transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        calls = []
        original = ClientSession.send_request
        async def record(self, request, result_type, *args, **kwargs):
            calls.append(request)
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', record)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            invalid = ClientCommand.model_construct(generation=1, operation='call_tool',
                action_id=1, call_id=2**63, payload_json='{"name":"describe","arguments":{}}')
            with pytest.raises(MCPClientError, match='command_payload'):
                await client.call_tool(invalid)
            assert len(calls) == 2
    asyncio.run(scenario())


@pytest.mark.parametrize('mode,limit,code', [
    ('paginate', {'max_tools': 1}, 'tool_limit'),
    ('schema-large', {}, 'schema_limit'),
    ('normal', {'max_schema_manual_bytes': 48}, 'schema_limit'),
])
def test_discovery_enforces_configured_limits_and_sanitizes_schema_overflow(
        tmp_path, mode, limit, code):
    async def scenario():
        transport = transports.OwnedStdioTransport(config(tmp_path, mode, **limit),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners())
        client = MCPClient(transport)
        with pytest.raises(MCPClientError, match=code):
            async with client:
                await client.initialize(generation=1)
                await client.discover(generation=1)
    asyncio.run(scenario())


def test_call_uses_configured_payload_limit_before_sdk_request(tmp_path, monkeypatch):
    async def scenario():
        client = MCPClient(transports.OwnedStdioTransport(
            config(tmp_path, max_payload_bytes=128),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        calls = []
        original = ClientSession.send_request
        async def record(self, request, result_type, *args, **kwargs):
            calls.append(request)
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', record)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            with pytest.raises(MCPClientError, match='request_limit'):
                await client.call_tool(command(payload={'name': 'describe',
                    'arguments': {'source': 'x' * 180}}))
            assert len(calls) == 2
    asyncio.run(scenario())


def test_cancelling_inflight_call_propagates_once_and_owner_still_closes(tmp_path,
                                                                         monkeypatch):
    async def scenario():
        client = MCPClient(transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        started = asyncio.Event()
        requests = []
        original = ClientSession.send_request
        async def block_call(self, request, result_type, *args, **kwargs):
            if isinstance(request.root, CallToolRequest):
                requests.append(request)
                started.set()
                asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                await asyncio.Event().wait()
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', block_call)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            with pytest.raises(asyncio.CancelledError):
                await client.call_tool(command(payload={
                    'name': 'describe', 'arguments': {}}))
            assert started.is_set() and len(requests) == 1
        assert client._transport.observations.cleanup_confirmed
    asyncio.run(scenario())


def test_disconnection_is_sanitized_without_retry_and_owner_closes(tmp_path,
                                                                   monkeypatch):
    import os
    import signal
    async def scenario():
        client = MCPClient(transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        calls = []
        original = ClientSession.send_request
        async def record(self, request, result_type, *args, **kwargs):
            calls.append(request)
            return await original(self, request, result_type, *args, **kwargs)
        monkeypatch.setattr(ClientSession, 'send_request', record)
        with pytest.raises(MCPClientError, match='mcp_request_error'):
            async with client:
                await client.initialize(generation=1)
                await client.discover(generation=1)
                os.killpg(client._transport._process.pid, signal.SIGKILL)
                await asyncio.wait_for(client._transport.wait_failure(), 1)
                await client.call_tool(command(payload={'name': 'describe', 'arguments': {}}))
        assert len(calls) == 3  # No implicit rediscovery or retry.
        assert client._transport.observations.cleanup_confirmed
    asyncio.run(scenario())


def test_client_preserves_tool_error_and_rejects_oversized_result(tmp_path):
    async def call(mode):
        client = MCPClient(transports.OwnedStdioTransport(config(tmp_path, mode),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners()))
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            return await client.call_tool(command(payload={'name': 'describe', 'arguments': {}}))
    error = asyncio.run(call('tool-error'))
    assert error.status == 'tool_error'
    assert 'tool failed' in error.result_json
    with pytest.raises(MCPClientError, match='result_limit'):
        asyncio.run(call('large-result'))


def test_client_closes_session_only_after_transport_quiescence(tmp_path, monkeypatch):
    async def scenario():
        order = []
        transport = transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners())
        original_quiesce = transport.quiesce
        async def quiesce():
            order.append('quiesce')
            await original_quiesce()
        monkeypatch.setattr(transport, 'quiesce', quiesce)
        original_exit = ClientSession.__aexit__
        async def session_exit(self, *args):
            order.append('session_exit')
            return await original_exit(self, *args)
        monkeypatch.setattr(ClientSession, '__aexit__', session_exit)
        client = MCPClient(transport)
        async with client:
            pass
        assert order == ['quiesce', 'session_exit']
        assert transport.observations.cleanup_confirmed
    asyncio.run(scenario())


def test_call_command_requires_exact_bounded_payload_before_sdk(tmp_path):
    async def scenario():
        transport = transports.OwnedStdioTransport(config(tmp_path),
            deadline=asyncio.get_running_loop().time() + 5,
            pending=transports.PendingStdioOwners())
        client = MCPClient(transport)
        async with client:
            await client.initialize(generation=1)
            await client.discover(generation=1)
            with pytest.raises(MCPClientError, match='command_payload'):
                await client.call_tool(command(payload={'name': 'describe', 'arguments': []}))
    asyncio.run(scenario())
