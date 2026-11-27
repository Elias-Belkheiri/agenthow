"""Pinned v1 SDK characterization, not runtime activation or memory-safety proof."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from importlib.metadata import version
import json
import os
from pathlib import Path
import signal
import socket
import sys
from types import SimpleNamespace

import anyio
import httpx
import pytest


FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures/mcp/sdk_stdio_fixture.py'
WIRE_TEXT_BYTES = 70000  # Safely exceeds the planned 64 KiB admission budget.


def test_pinned_v1_imports_and_session_api_on_python310():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.server.fastmcp import FastMCP

    assert sys.version_info[:2] == (3, 10)
    assert version('mcp') == '1.30.0'
    assert version('jsonschema') == '4.26.0'
    for name in ('initialize', 'list_tools', 'call_tool'):
        assert callable(getattr(ClientSession, name))
    assert callable(StdioServerParameters)
    assert callable(stdio_client)
    assert callable(streamable_http_client)
    assert callable(FastMCP)


@pytest.fixture
def spawned(monkeypatch):
    """Observe real SDK launches; kill/reap only these fixtures on test failure."""
    processes = []
    original = anyio.open_process

    async def record(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append((process, kwargs))
        return process

    monkeypatch.setattr(anyio, 'open_process', record)
    return processes


@asynccontextmanager
async def fixture_stdio(root, mode, spawned, *, env=None, cleanup_observations=None):
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    owner = asyncio.current_task()
    params = StdioServerParameters(command=sys.executable,
                                   args=['-I', str(FIXTURE), mode, str(root)],
                                   cwd=root, env=env)
    with (root / 'stderr').open('w+') as errlog:
        try:
            async with stdio_client(params, errlog=errlog) as streams:
                assert len(streams) == 2
                yield streams
            assert asyncio.current_task() is owner
            assert spawned[-1][0].returncode is not None
        finally:
            if cleanup_observations is not None:
                cleanup_observations.extend(process.returncode for process, _ in spawned)
            # This backstop is not evidence of SDK cleanup: the assertion above is.
            for process, _ in spawned:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    with anyio.CancelScope(shield=True), anyio.fail_after(3):
                        await process.wait()


async def wait_path(path):
    with anyio.fail_after(5):
        while not path.exists():
            await anyio.sleep(0.01)


@pytest.mark.parametrize('empty_env', [False, True])
def test_stdio_initialize_list_call_env_merge_and_owner_close(tmp_path, spawned, empty_env):
    from mcp import ClientSession
    from mcp.client.stdio import get_default_environment

    defaults = get_default_environment()
    explicit = {} if empty_env else {'HOME': str(tmp_path), 'TASK0_MARKER': 'explicit'}

    async def scenario():
        with anyio.fail_after(12):
            owner = asyncio.current_task()
            async with fixture_stdio(tmp_path, 'fastmcp', spawned,
                                     env=explicit) as streams:
                async with ClientSession(*streams, read_timeout_seconds=timedelta(seconds=3)) as session:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name == 'task0-trusted-fixture'
                    assert initialized.capabilities.tools is not None
                    tools = await session.list_tools()
                    assert {t.name for t in tools.tools} == {'describe', 'slow'}
                    result = await session.call_tool('describe', {})
                    assert not result.isError
                    data = result.structuredContent
                    assert data['pid'] == spawned[0][0].pid
                    assert data['cwd'] == str(tmp_path)
                    assert data['argv'] == [str(FIXTURE), 'fastmcp', str(tmp_path)]
                    assert data['env']['HOME'] == explicit.get('HOME', defaults.get('HOME'))
                    assert data['env']['TASK0_MARKER'] == explicit.get('TASK0_MARKER')
                    for key in ('PATH', 'LOGNAME', 'SHELL', 'TERM', 'USER'):
                        assert data['env'][key] == defaults.get(key)
                    assert data['env']['OPENAI_API_KEY'] is None
                    assert data['env']['TASK0_NOT_INHERITED'] is None
                    assert json.loads(result.content[0].text) == data
                    assert asyncio.current_task() is owner
                assert asyncio.current_task() is owner
            assert spawned[0][1]['start_new_session'] is True
            assert spawned[0][1]['env'] == defaults | explicit

    asyncio.run(scenario())


def test_stdio_empty_env_retains_defaults_without_inheriting_arbitrary_keys(monkeypatch):
    import mcp.client.stdio as stdio

    # Inject only the helper's module view; never mutate the parent's environment.
    monkeypatch.setattr(stdio, 'os', SimpleNamespace(environ={
        'HOME': '/task0/home', 'TASK0_NOT_INHERITED': 'not-a-credential',
        'OPENAI_API_KEY': 'fake-not-a-key', 'SHELL': '() ignored shell function',
    }))
    defaults = stdio.get_default_environment()
    assert defaults['HOME'] == '/task0/home'
    assert 'TASK0_NOT_INHERITED' not in defaults
    assert 'OPENAI_API_KEY' not in defaults
    assert 'SHELL' not in defaults


def test_stdio_buffers_large_line_passes_stderr_fd_and_drops_unterminated_eof(tmp_path, spawned):
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage, JSONRPCRequest

    async def scenario():
        with anyio.fail_after(10):
            async with fixture_stdio(tmp_path, 'wire', spawned, env={}) as (read, write):
                await wait_path(tmp_path / 'ready')
                # The SDK has no application-budget line cap. No newline => no message yet.
                with anyio.move_on_after(0.05) as pending:
                    await read.receive()
                assert pending.cancel_called
                assert (tmp_path / 'stderr').stat().st_size == WIRE_TEXT_BYTES
                assert hasattr(spawned[0][1]['stderr'], 'fileno')
                await write.send(SessionMessage(JSONRPCMessage(
                    JSONRPCRequest(jsonrpc='2.0', id=0, method='release'))))
                first = await read.receive()
                assert len(first.message.root.result['text']) == WIRE_TEXT_BYTES
                # Parse errors are yielded, not a fatal transport-close policy.
                assert isinstance(await read.receive(), Exception)
                assert (await read.receive()).message.root.id == 2
                with pytest.raises(anyio.EndOfStream):
                    await read.receive()

    asyncio.run(scenario())


def test_stdio_stubborn_direct_child_is_killed_and_reaped_on_owner_close(tmp_path, spawned):
    async def scenario():
        with anyio.fail_after(12):
            async with fixture_stdio(tmp_path, 'stubborn', spawned):
                await wait_path(tmp_path / 'ready')
            assert spawned[0][0].returncode == -signal.SIGKILL
            # No assertion about escaped descendants: the fixture never spawns any.

    asyncio.run(scenario())


@pytest.mark.parametrize('cancellation', ['request-timeout', 'caller-cancel'])
def test_stdio_request_timeout_or_cancel_does_not_retry_or_stop_server_work(
        tmp_path, spawned, cancellation):
    from mcp import ClientSession, McpError

    async def scenario():
        with anyio.fail_after(12):
            late_reply = anyio.Event()
            messages = []

            async def observe(message):
                messages.append(message)
                if isinstance(message, RuntimeError) and 'unknown request ID' in str(message):
                    late_reply.set()

            async with fixture_stdio(tmp_path, 'fastmcp', spawned) as streams:
                async with ClientSession(*streams, read_timeout_seconds=timedelta(seconds=3),
                                         message_handler=observe) as session:
                    await session.initialize()
                    await session.list_tools()
                    if cancellation == 'request-timeout':
                        with pytest.raises(McpError) as exc:
                            await session.call_tool('slow', {},
                                                    read_timeout_seconds=timedelta(seconds=0.1))
                        assert exc.value.error.code == 408
                    else:
                        # Only the request child is cancelled; SDK contexts stay in this owner.
                        async def request():
                            await session.call_tool('slow', {})

                        async with anyio.create_task_group() as group:
                            group.start_soon(request)
                            await wait_path(tmp_path / 'started')
                            group.cancel_scope.cancel()
                    await wait_path(tmp_path / 'completed')
                    # Work completion is not reply delivery. Closing at the marker races
                    # stdout_reader.send() against the session's closed receive stream.
                    with anyio.fail_after(3):
                        await late_reply.wait()
                    assert len(messages) == 1
                    assert (tmp_path / 'calls').read_text() == 'slow\n'

    asyncio.run(scenario())


def test_stdio_late_reply_after_session_close_surfaces_broken_resource_error(tmp_path, spawned):
    from exceptiongroup import ExceptionGroup
    from mcp import ClientSession

    async def scenario():
        cleanup_observations = []
        with anyio.fail_after(8):
            with pytest.raises(ExceptionGroup) as exc:
                async with fixture_stdio(tmp_path, 'late-reply', spawned,
                                         cleanup_observations=cleanup_observations) as streams:
                    async with ClientSession(*streams):
                        await wait_path(tmp_path / 'ready')
                    # Deterministically send only after the session has closed its streams.
                    (tmp_path / 'release').touch()
                    await anyio.sleep_forever()
            matching, rest = exc.value.split(anyio.BrokenResourceError)
            assert matching is not None and rest is None
            # AnyIO may kill the process during cancellation; clean exit is not promised.
            assert len(cleanup_observations) == 1
            assert cleanup_observations[0] is not None  # Before the failure-only backstop.

    asyncio.run(scenario())


class Chunks(httpx.AsyncByteStream):
    """Finite wire chunks, to observe pre-parse materialization without large allocation."""

    def __init__(self, *chunks):
        self.chunks = chunks
        self.consumed = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            self.consumed += len(chunk)
            yield chunk


@pytest.mark.parametrize('remote_schema', [False, True])
def test_http_tuple_initialize_list_call_delete_and_caller_owned_client(monkeypatch, remote_schema):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    seen = []

    def forbidden_network(*args, **kwargs):
        raise AssertionError('SDK must not retrieve remote schema references')

    monkeypatch.setattr(socket.socket, 'connect', forbidden_network)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden_network)

    async def handle(request):
        seen.append(request)
        if request.method == 'DELETE':
            return httpx.Response(204)
        if request.method == 'GET':
            return httpx.Response(405)
        body = json.loads(request.content)
        method = body['method']
        if method.startswith('notifications/'):
            return httpx.Response(202)
        result = {
            'initialize': {'protocolVersion': body.get('params', {}).get('protocolVersion'),
                           'capabilities': {'tools': {}}, 'serverInfo': {'name': 'mock-http', 'version': '1'}},
            'tools/list': {'tools': [{'name': 'echo', 'inputSchema': {'type': 'object'}}]},
            'tools/call': {'content': [{'type': 'text', 'text': 'ok'}], 'isError': False},
        }[method]
        if remote_schema and method == 'tools/list':
            result['tools'][0]['outputSchema'] = {'$ref': 'https://untrusted.invalid/schema'}
        if remote_schema and method == 'tools/call':
            result['structuredContent'] = {}
        return httpx.Response(200, headers={'mcp-session-id': 'task0-session'},
                              json={'jsonrpc': '2.0', 'id': body['id'], 'result': result})

    async def scenario():
        with anyio.fail_after(5):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                owner = asyncio.current_task()
                async with streamable_http_client('https://fixture.invalid/mcp', http_client=client) as streams:
                    assert len(streams) == 3
                    read, write, get_session_id = streams
                    assert get_session_id() is None
                    async with ClientSession(read, write) as session:
                        assert (await session.initialize()).serverInfo.name == 'mock-http'
                        assert get_session_id() == 'task0-session'
                        assert (await session.list_tools()).tools[0].name == 'echo'
                        if remote_schema:
                            with pytest.raises(RuntimeError, match='Invalid schema for tool echo'):
                                await session.call_tool('echo', {})
                        else:
                            assert (await session.call_tool('echo', {})).content[0].text == 'ok'
                    assert asyncio.current_task() is owner
                assert asyncio.current_task() is owner
                assert not client.is_closed
            assert client.is_closed
        assert seen[-1].method == 'DELETE'
        assert seen[-1].headers['mcp-session-id'] == 'task0-session'
        assert [json.loads(r.content)['method'] for r in seen if r.method == 'POST'] == [
            'initialize', 'notifications/initialized', 'tools/list', 'tools/call']

    asyncio.run(scenario())


@pytest.mark.parametrize('content_type', ['application/json', 'text/event-stream'])
def test_http_json_and_sse_materialize_beyond_application_budget(content_type):
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage, JSONRPCRequest

    payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'text': 'x' * WIRE_TEXT_BYTES}}).encode()
    wire = payload if content_type == 'application/json' else b'data: ' + payload + b'\n\n'
    chunks = Chunks(wire[:35000], wire[35000:])

    async def scenario():
        with anyio.fail_after(5):
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda r: httpx.Response(200, headers={'content-type': content_type}, stream=chunks))) as client:
                async with streamable_http_client('https://fixture.invalid/mcp', http_client=client) as (read, write, _):
                    await write.send(SessionMessage(JSONRPCMessage(
                        JSONRPCRequest(jsonrpc='2.0', id=1, method='tools/list'))))
                    message = await read.receive()
                    assert len(message.message.root.result['text']) == WIRE_TEXT_BYTES
                    assert chunks.consumed == len(wire)

    asyncio.run(scenario())


def test_http_sse_eof_resumes_with_get_without_reposting_call():
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage, JSONRPCRequest

    seen = []

    async def handle(request):
        seen.append(request)
        if len(seen) <= 4:
            # Successful EOF resets the SDK retry counter: exceed its nominal two attempts.
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=b'id: event-1\nretry: 1\ndata: \n\n')
        return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                              content=b'data: {"jsonrpc":"2.0","id":1,"result":{}}\n\n')

    async def scenario():
        with anyio.fail_after(5):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                async with streamable_http_client('https://fixture.invalid/mcp', http_client=client) as (read, write, _):
                    await write.send(SessionMessage(JSONRPCMessage(
                        JSONRPCRequest(jsonrpc='2.0', id=1, method='tools/call'))))
                    assert (await read.receive()).message.root.id == 1
        assert [r.method for r in seen] == ['POST', 'GET', 'GET', 'GET', 'GET']
        assert seen[1].headers['last-event-id'] == 'event-1'

    asyncio.run(scenario())


def test_http_internally_created_client_is_closed_by_transport(monkeypatch):
    import mcp.client.streamable_http as transport

    async def scenario():
        with anyio.fail_after(5):
            client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(202)))
            monkeypatch.setattr(transport, 'create_mcp_http_client', lambda: client)
            async with transport.streamable_http_client('https://fixture.invalid/mcp'):
                assert not client.is_closed
            assert client.is_closed

    asyncio.run(scenario())


def test_http_cross_origin_redirect_fails_without_follow_or_post_retry():
    from exceptiongroup import ExceptionGroup
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCMessage, JSONRPCRequest

    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(307, headers={'location': 'https://other.invalid/mcp'})

    async def scenario():
        with anyio.fail_after(5):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
                with pytest.raises(ExceptionGroup) as exc:
                    async with streamable_http_client('https://fixture.invalid/mcp', http_client=client) as (read, write, _):
                        await write.send(SessionMessage(JSONRPCMessage(
                            JSONRPCRequest(jsonrpc='2.0', id=1, method='tools/call'))))
                        await read.receive()
                matching, rest = exc.value.split(httpx.HTTPStatusError)
                assert matching is not None and rest is None
        assert len(seen) == 1
        assert seen[0].method == 'POST'
        assert seen[0].url.host == 'fixture.invalid'

    asyncio.run(scenario())
