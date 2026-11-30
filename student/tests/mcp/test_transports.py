"""Owned bounded stdio: finite trusted peers, never candidate execution."""

import asyncio
from dataclasses import replace
from datetime import timedelta
import os
from pathlib import Path
import signal
import sys

import anyio
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage, JSONRPCRequest, ListToolsResult
import pytest

from agent_smith.mcp.contracts import StdioConnectionConfig
from agent_smith.mcp import transports
from agent_smith.mcp.wire import WireLimits

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures/mcp/bounded_stdio_fixture.py'


def config(root, mode='normal', *args, **limits):
    return StdioConnectionConfig(command=sys.executable,
                                 args=['-I', '-S', str(FIXTURE), mode, *args],
                                 cwd=str(root), env={}, **limits)


def message(method='echo', **params):
    return SessionMessage(JSONRPCMessage(JSONRPCRequest(
        jsonrpc='2.0', id=0, method=method, params=params or None)))


def owner(cfg, *, deadline=None, pending=None, **kwargs):
    return transports.OwnedStdioTransport(
        cfg, deadline=asyncio.get_running_loop().time() + 5 if deadline is None else deadline,
        pending=transports.PendingStdioOwners() if pending is None else pending, **kwargs)


@pytest.fixture
def spawned(monkeypatch):
    processes = []
    original = transports._spawn_process
    async def record(*args, **kwargs):
        process = await original(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(transports, '_spawn_process', record)
    yield processes
    for process in processes:
        if process.returncode is None:
            # Failure-only backstop is not cleanup evidence. Fixture alarm also
            # bounds the peer; successful scenarios assert reap in their loop.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise AssertionError('fixture was not reaped before loop exit')


def run(coroutine, processes=()):
    async def protected():
        try:
            return await coroutine
        finally:
            # Runs on the SAME live loop even after assertions fail. Successful
            # scenarios already assert reap before this failure-only backstop.
            for process in processes:
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await asyncio.wait_for(process.wait(), 3)
    return asyncio.run(protected())


def test_real_sdk_exact_launch_env_and_same_owner(tmp_path, spawned):
    before = dict(os.environ)
    assert 'PYTEST_CURRENT_TEST' in before  # Actual private parent-only marker.
    async def scenario():
        task = asyncio.current_task()
        # Darwin/libSystem and CPython can inject these when omitted. Supply
        # explicit safe values so actual child equality, not just kwargs, is tested.
        explicit = {'LC_CTYPE': 'UTF-8', '__CF_USER_TEXT_ENCODING': '0x1F5:0x0:0x0',
                    'TASK5_EXPLICIT': 'present'}
        transport = owner(replace(config(tmp_path), env=explicit))
        assert transport.state == 'OPENING'
        async with transport:
            assert transport.owner_task is task and transport.state == 'READY'
            async with ClientSession(*transport.streams,
                                     read_timeout_seconds=timedelta(seconds=2)) as session:
                try:
                    initialized = await session.initialize()
                    assert initialized.serverInfo.name == 'bounded-trusted-fixture'
                    tools = await session.list_tools()
                    assert type(tools) is ListToolsResult
                    assert tools.tools[0].name == 'describe'
                    data = (await session.call_tool('describe', {})).structuredContent
                    assert data['argv'] == [str(FIXTURE), 'normal']
                    assert data['cwd'] == str(tmp_path)
                    assert data['env'] == explicit
                    assert 'PYTEST_CURRENT_TEST' not in data['env']
                    assert 'OPENAI_API_KEY' not in data['env']
                    assert data['sid'] == data['pid'] == spawned[0].pid
                finally:
                    await transport.quiesce()
                    assert transport.state == 'CLOSING'
                    assert transport.observations.forwarding_quiescent
            assert asyncio.current_task() is task
        assert transport.state == 'CLOSED' and transport.observations.cleanup_confirmed
        assert transport.observations.returncode == 0
        assert not transport.pending.owners and transport.owner_task is task
    run(scenario(), spawned)
    assert dict(os.environ) == before


def test_launch_kwargs_and_only_parent_ends_nonblocking(tmp_path, monkeypatch, spawned):
    async def scenario():
        seen = {}
        original = transports._spawn_process
        async def inspect(*args, **kwargs):
            seen.update(kwargs)
            seen['args'] = args
            assert all(os.get_blocking(kwargs[key]) for key in ('stdin', 'stdout', 'stderr'))
            return await original(*args, **kwargs)
        monkeypatch.setattr(transports, '_spawn_process', inspect)
        cfg = config(tmp_path)
        transport = owner(cfg)
        async with transport:
            assert all(not os.get_blocking(fd) for fd in transport._parent_fds.values())
            assert transport.streams[0].statistics().max_buffer_size == 0
            assert transport.streams[1].statistics().max_buffer_size == 0
            await transport.quiesce()
        assert seen['args'] == (cfg.command, *cfg.args)
        assert seen['env'] == {} and seen['cwd'] == str(tmp_path)
        assert seen['start_new_session'] is True and seen['close_fds'] is True
        assert len(spawned) == 1
    run(scenario(), spawned)


def test_fragmentation_utf8_and_read_bounds(tmp_path, monkeypatch, spawned):
    async def scenario():
        sizes = []
        original = transports._read
        def read(fd, size):
            sizes.append(size)
            return original(fd, size)
        monkeypatch.setattr(transports, '_read', read)
        transport = owner(config(tmp_path, 'fragmented'))
        async with transport:
            await transport.streams[1].send(message())
            assert (await transport.streams[0].receive()).message.root.result['text'] == 'é雪'
            await transport.quiesce()
        assert sizes and max(sizes) <= 8192
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


@pytest.mark.parametrize('mode,code', [('malformed', 'wire_json'), ('utf8', 'wire_json'),
                                     ('truncated', 'wire_truncated'),
                                     ('oversized', 'wire_line_limit')])
def test_corrupt_stdout_sticky_failure(tmp_path, spawned, mode, code):
    async def scenario():
        transport = owner(config(tmp_path, mode))
        with pytest.raises(transports.StdioTransportError, match=code):
            async with transport:
                assert await asyncio.wait_for(transport.wait_failure(), 3) == code
        assert transport.failure_code == code and transport.observations.cleanup_confirmed
        assert spawned[0].returncode is not None
    run(scenario(), spawned)


@pytest.mark.parametrize('count', [65536, 65537])
def test_stderr_count_only(tmp_path, spawned, count, capsys):
    async def scenario():
        transport = owner(config(tmp_path, 'stderr', str(count)))
        async def run():
            async with transport:
                for _ in range(300):
                    if transport.observations.stderr_bytes == count:
                        break
                    await asyncio.sleep(.005)
                assert transport.observations.stderr_bytes == count
                assert transport.failure_code == ('stderr_limit' if count > 65536 else None)
                await transport.quiesce()
        if count > 65536:
            with pytest.raises(transports.StdioTransportError, match='stderr_limit'):
                await run()
        else:
            await run()
        assert transport.observations.cleanup_confirmed
        assert not hasattr(transport.observations, 'stderr_text')
    run(scenario(), spawned)
    captured = capsys.readouterr()
    assert captured.out == captured.err == ''


def test_deadline_independent_of_stalled_stdin_no_replacement(tmp_path, spawned):
    async def scenario():
        pending = transports.PendingStdioOwners()
        transport = owner(config(tmp_path, 'blocked', shutdown_timeout_seconds=.5),
                          deadline=asyncio.get_running_loop().time() + .12, pending=pending)
        with pytest.raises(transports.StdioTransportError, match='deadline'):
            async with transport:
                with pytest.raises(transports.StdioTransportError, match='owner_pending'):
                    async with owner(config(tmp_path), pending=pending):
                        pass
                await transport.streams[1].send(message(text='x' * 100000))
                await asyncio.wait_for(transport.wait_failure(), 1)
        assert transport.observations.cleanup_confirmed
        assert transport.observations.close_elapsed_seconds < 1
        assert not pending.owners
    run(scenario(), spawned)


def test_late_reply_quiesce_ack_before_sdk_exit(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path, 'late'))
        task = asyncio.current_task()
        started = asyncio.Event()
        async def logging_callback(params):
            assert params.data == 'late-ready'
            started.set()
        async with transport:
            async with ClientSession(*transport.streams, logging_callback=logging_callback) as session:
                await session.initialize()
                # Public notification proves the fixture received this typed
                # request. It will reply ONLY after quiesce closes stdin.
                request = asyncio.create_task(session.list_tools())
                await asyncio.wait_for(started.wait(), 1)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
                await transport.quiesce()
                assert transport.observations.forwarding_quiescent
                assert all(task.done() for task in transport._forward_tasks)
            assert asyncio.current_task() is task
            await asyncio.wait_for(asyncio.shield(transport._wait_task), 1)
            assert spawned[0].returncode == 0  # Late response really wrote; no backstop.
        assert transport.failure_code is None and transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_blocked_delivery_cancelled_and_joined(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path))
        async with transport:
            await transport.streams[1].send(message())
            for _ in range(100):
                if transport._delivery_task is not None:
                    break
                await asyncio.sleep(.005)
            assert transport._delivery_task is not None and not transport._delivery_task.done()
            await transport.quiesce()
            assert transport._delivery_task.done()
        assert transport.failure_code is None and transport.observations.cleanup_confirmed
    run(scenario(), spawned)


@pytest.mark.parametrize('close_endpoint,code', [(False, 'wire_envelope'), (True, 'sdk_pipe')])
def test_projection_and_unexpected_endpoint_failure(tmp_path, spawned, close_endpoint, code):
    async def scenario():
        transport = owner(config(tmp_path))
        with pytest.raises(transports.StdioTransportError, match=code):
            async with transport:
                if close_endpoint:
                    transport.streams[0].close()
                    await transport.streams[1].send(message())
                else:
                    await transport.streams[1].send(object())
                await asyncio.wait_for(transport.wait_failure(), 1)
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_term_ignore_kill_reap(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path, 'stubborn', shutdown_timeout_seconds=.5))
        async with transport:
            await transport.streams[0].receive()
            await transport.quiesce()
        assert spawned[0].returncode == -signal.SIGKILL
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


@pytest.mark.parametrize('primary', [ValueError('primary'), KeyboardInterrupt(), SystemExit(7)])
def test_cleanup_preserves_primary_controlflow(tmp_path, spawned, primary):
    async def scenario():
        transport = owner(config(tmp_path, 'malformed'))
        with pytest.raises(type(primary)) as caught:
            async with transport:
                await transport.wait_failure()
                raise primary
        assert caught.value is primary
        assert transport.failure_code == 'wire_json' and transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_context_owner_identity_and_idempotent_quiesce(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path))
        async with transport:
            with pytest.raises(transports.StdioTransportError, match='owner_task'):
                await asyncio.create_task(transport.quiesce())
            await transport.quiesce()
            end = transport._cleanup_end
            await transport.quiesce()
            assert transport._cleanup_end == end
    run(scenario(), spawned)


def test_unsupported_platform_fails_before_spawn(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(transports, '_platform', 'linux')
        transport = owner(config(tmp_path))
        with pytest.raises(transports.StdioTransportError, match='unsupported_backend'):
            async with transport:
                pass
        assert not transport.pending.owners
    run(scenario())


class ControlledProcess:
    """Safe fake handle only: does not launch or evaluate any source."""
    pid = 123456789
    returncode = None
    def __init__(self):
        self.exited = asyncio.Event()
    async def wait(self):
        await self.exited.wait()
        return self.returncode
    def reap(self):
        self.returncode = -signal.SIGKILL
        self.exited.set()


def test_delayed_startup_handle_retained_across_timeout_and_replacement(tmp_path, monkeypatch):
    async def scenario():
        release = asyncio.Event()
        process = ControlledProcess()
        launches = []
        async def spawn(*args, **kwargs):
            launches.append(kwargs)
            await release.wait()
            return process
        monkeypatch.setattr(transports, '_spawn_process', spawn)
        monkeypatch.setattr(transports.os, 'killpg', lambda pid, sig: process.reap())
        pending = transports.PendingStdioOwners()
        cfg = config(tmp_path, startup_timeout_seconds=.02, shutdown_timeout_seconds=.1)
        transport = owner(cfg, pending=pending)
        start = asyncio.get_running_loop().time()
        with pytest.raises(transports.StdioTransportError, match='startup_timeout'):
            async with transport:
                pass
        assert asyncio.get_running_loop().time() - start < .5
        assert pending.owners == (transport,)
        assert not transport.observations.cleanup_confirmed
        assert transport._spawn_task is not None and not transport._spawn_task.done()
        assert transport._child_fds and len(launches) == 1
        with pytest.raises(transports.StdioTransportError, match='owner_pending'):
            async with owner(cfg, pending=pending):
                pass
        release.set()
        for _ in range(100):
            if not pending.owners:
                break
            await asyncio.sleep(.005)
        assert process.returncode is not None
        assert transport.observations.cleanup_confirmed and not pending.owners
        assert len(launches) == 1
    run(scenario())


def test_startup_cancellation_retains_child_until_handle_and_reap(tmp_path, monkeypatch, spawned):
    async def scenario():
        original = transports._spawn_process
        launched = asyncio.Event()
        release = asyncio.Event()
        async def delayed(*args, **kwargs):
            process = await original(*args, **kwargs)
            launched.set()
            await release.wait()
            return process
        monkeypatch.setattr(transports, '_spawn_process', delayed)
        transport = owner(config(tmp_path, 'blocked', shutdown_timeout_seconds=.2))
        async def own():
            async with transport:
                pytest.fail('cancelled startup entered body')
        task = asyncio.create_task(own())
        await launched.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert transport.pending.owners == (transport,)
        assert not transport.observations.cleanup_confirmed
        release.set()
        for _ in range(100):
            if transport.observations.cleanup_confirmed:
                break
            await asyncio.sleep(.005)
        assert transport.observations.cleanup_confirmed
        assert spawned[0].returncode == -signal.SIGKILL
    run(scenario(), spawned)


def test_cancel_owner_and_repeated_cancel_during_close_never_orphans(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path, 'stubborn', shutdown_timeout_seconds=.4))
        entered = asyncio.Event()
        async def own():
            async with transport:
                await transport.streams[0].receive()
                entered.set()
                await asyncio.Event().wait()
        task = asyncio.create_task(own())
        await entered.wait()
        task.cancel()
        for _ in range(5):
            await asyncio.sleep(.015)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert transport.observations.cleanup_confirmed
        assert not transport.pending.owners and spawned[0].returncode == -signal.SIGKILL
    run(scenario(), spawned)


def test_unjoined_task_retains_pipes_owner_and_primary(tmp_path, spawned):
    async def scenario():
        release = asyncio.Event()
        entered = asyncio.Event()
        transport = owner(config(tmp_path, shutdown_timeout_seconds=.15))
        async def resistant():
            entered.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
        primary = ValueError('original')
        with pytest.raises(ValueError) as caught:
            async with transport:
                transport._task(resistant(), 'controlled-resistant')
                await entered.wait()
                raise primary
        assert caught.value is primary
        assert not transport.observations.cleanup_confirmed
        assert transport.pending.owners == (transport,) and transport._fds
        with pytest.raises(transports.StdioTransportError, match='owner_pending'):
            async with owner(config(tmp_path), pending=transport.pending):
                pass
        # Keep the loop alive, release controlled uncertainty, explicitly finish
        # retained descriptors. No candidate or noncooperative real child exists.
        release.set()
        await asyncio.sleep(.01)
        assert all(task.done() for task in transport._tasks)
        for fd in tuple(transport._fds):
            transport._close_fd(fd)
        transport._try_release()
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_pipe_setup_and_spawn_failure_close_all_owned_fds(tmp_path, monkeypatch):
    async def scenario():
        async def fail(*args, **kwargs):
            raise OSError('secret must not escape')
        monkeypatch.setattr(transports, '_spawn_process', fail)
        transport = owner(config(tmp_path))
        with pytest.raises(transports.StdioTransportError, match='spawn') as caught:
            async with transport:
                pass
        assert 'secret' not in str(caught.value)
        assert not transport._fds and not transport.pending.owners
    run(scenario())


def test_task_deadline_before_any_spawn(tmp_path, monkeypatch):
    async def scenario():
        transport = owner(config(tmp_path), deadline=asyncio.get_running_loop().time() - 1)
        with pytest.raises(transports.StdioTransportError, match='deadline'):
            async with transport:
                pass
        assert transport._spawn_task is None and transport.observations.cleanup_confirmed
    run(scenario())


def test_process_exit_wakes_failure_even_while_delivery_blocked(tmp_path, monkeypatch, spawned):
    async def scenario():
        transport = owner(config(tmp_path))
        with pytest.raises(transports.StdioTransportError, match='process_exit'):
            async with transport:
                await transport.streams[1].send(message())
                for _ in range(100):
                    if transport._delivery_task is not None:
                        break
                    await asyncio.sleep(.005)
                assert transport._delivery_task is not None
                os.killpg(spawned[0].pid, signal.SIGKILL)
                assert await asyncio.wait_for(transport.wait_failure(), .5) == 'process_exit'
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_stderr_retains_no_previous_raw_read_while_waiting(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path, 'stderr', '1024'))
        async with transport:
            for _ in range(100):
                if transport.observations.stderr_bytes == 1024:
                    break
                await asyncio.sleep(.005)
            task = next(task for task in transport._tasks if task.get_name() == 'mcp-stdio-stderr')
            values = task.get_coro().cr_frame.f_locals.values()
            assert not any(isinstance(value, (bytes, bytearray)) for value in values)
            await transport.quiesce()
    run(scenario(), spawned)


def test_partial_pipe_setup_failure_is_sanitized_and_retained_until_closed(tmp_path, monkeypatch):
    async def scenario():
        original = transports.os.pipe
        fds = []
        def pipe():
            if fds:
                raise OSError('private setup diagnostic')
            pair = original()
            fds.extend(pair)
            return pair
        monkeypatch.setattr(transports.os, 'pipe', pipe)
        transport = owner(config(tmp_path))
        with pytest.raises(transports.StdioTransportError, match='pipe_setup'):
            async with transport:
                pass
        assert transport.observations.cleanup_confirmed and not transport.pending.owners
        for fd in fds:
            with pytest.raises(OSError):
                os.fstat(fd)
    run(scenario())


def test_normal_shutdown_idempotent(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path))
        async with transport:
            await transport.quiesce()
        end = transport._cleanup_end
        await transport.quiesce()
        await transport.__aexit__(None, None, None)
        assert transport.state == 'CLOSED' and transport._cleanup_end == end
        assert transport.failure_code is None
    run(scenario(), spawned)


def test_wire_limits_can_only_tighten_without_semantic_cap_changes(tmp_path, spawned):
    async def scenario():
        cfg = config(tmp_path)
        transport = owner(cfg, wire_limits=WireLimits(max_line_bytes=64, max_chunk_bytes=16))
        with pytest.raises(transports.StdioTransportError, match='wire_line_limit'):
            async with transport:
                await transport.streams[1].send(message(text='x' * 65))
                await transport.wait_failure()
        assert cfg.max_payload_bytes == 65536
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_original_deadline_also_applies_during_startup(tmp_path, monkeypatch):
    async def scenario():
        release = asyncio.Event()
        process = ControlledProcess()
        async def spawn(*args, **kwargs):
            await release.wait()
            return process
        monkeypatch.setattr(transports, '_spawn_process', spawn)
        monkeypatch.setattr(transports.os, 'killpg', lambda pid, sig: process.reap())
        transport = owner(config(tmp_path, shutdown_timeout_seconds=.08),
                          deadline=asyncio.get_running_loop().time() + .02)
        with pytest.raises(transports.StdioTransportError, match='deadline'):
            async with transport:
                pass
        assert transport.pending.owners == (transport,)
        release.set()
        for _ in range(100):
            if not transport.pending.owners:
                break
            await asyncio.sleep(.005)
        assert transport.observations.cleanup_confirmed
    run(scenario())


def test_anyio_owner_cancellation_preserves_session_scope_order(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path))
        task = asyncio.current_task()
        with anyio.CancelScope() as scope:
            async with transport:
                async with ClientSession(*transport.streams) as session:
                    try:
                        await session.initialize()
                        scope.cancel()
                        await anyio.sleep(0)
                    finally:
                        await transport.quiesce()
                        assert transport.owner_task is task
        assert scope.cancelled_caught
        assert transport.observations.cleanup_confirmed
        assert transport.state == 'CLOSED'
    run(scenario(), spawned)


def test_pipe_close_uncertainty_retains_registry_and_is_not_success(tmp_path, monkeypatch, spawned):
    async def scenario():
        original = transports.os.close
        transport = owner(config(tmp_path, shutdown_timeout_seconds=.2))
        held_fd = None
        def close(fd):
            if fd == held_fd:
                raise OSError('private close diagnostic')
            original(fd)
        monkeypatch.setattr(transports.os, 'close', close)
        with pytest.raises(transports.StdioTransportError, match='pipe_close'):
            async with transport:
                held_fd = transport._parent_fds['stdout']
                await transport.quiesce()
        assert transport.pending.owners == (transport,)
        assert held_fd in transport._fds and not transport.observations.cleanup_confirmed
        with pytest.raises(transports.StdioTransportError, match='owner_pending'):
            async with owner(config(tmp_path), pending=transport.pending):
                pass
        held_fd = None
        for fd in tuple(transport._fds):
            transport._close_fd(fd)
        transport._try_release()
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


@pytest.mark.parametrize('with_primary', [False, True])
def test_unconfirmed_reap_no_signals_after_observed_exit_and_primary_preserved(tmp_path, monkeypatch,
                                                                            with_primary):
    async def scenario():
        release = asyncio.Event()
        class ReapUnconfirmed(ControlledProcess):
            async def wait(self):
                await release.wait()
                return self.returncode
        process = ReapUnconfirmed()
        child_fds = []
        async def spawn(*args, **kwargs):
            # Model a child holding no stdout/stderr writer without launching.
            # Retain duplicate descriptors explicitly, close them in test finally.
            child_fds.extend(os.dup(kwargs[name]) for name in ('stdout', 'stderr'))
            return process
        signals = []
        def signal_process(pid, sig):
            signals.append(sig)
            process.returncode = 0  # Exit observed, but wait ACK deliberately held.
        monkeypatch.setattr(transports, '_spawn_process', spawn)
        monkeypatch.setattr(transports.os, 'killpg', signal_process)
        transport = owner(config(tmp_path, shutdown_timeout_seconds=.15))
        primary = LookupError('primary')
        expected = LookupError if with_primary else transports.StdioTransportError
        try:
            with pytest.raises(expected) as caught:
                async with transport:
                    await transport.quiesce()
                    if with_primary:
                        raise primary
            if with_primary:
                assert caught.value is primary
            assert signals == [signal.SIGTERM]  # Never signal after returncode observed.
            assert not transport.observations.cleanup_confirmed
            assert transport.pending.owners == (transport,)
            assert not transport._wait_task.done()
        finally:
            release.set()
            for fd in child_fds:
                os.close(fd)
            for _ in range(100):
                if not transport.pending.owners:
                    break
                await asyncio.sleep(.005)
        assert transport.observations.cleanup_confirmed
    run(scenario())


def test_deadline_wakes_independently_of_blocked_delivery(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path, shutdown_timeout_seconds=.2),
                          deadline=asyncio.get_running_loop().time() + .1)
        with pytest.raises(transports.StdioTransportError, match='deadline'):
            async with transport:
                await transport.streams[1].send(message())
                assert await asyncio.wait_for(transport.wait_failure(), .5) == 'deadline'
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_cancellation_arriving_only_during_close_is_not_swallowed(tmp_path, spawned):
    async def scenario():
        transport = owner(config(tmp_path, 'stubborn', shutdown_timeout_seconds=.3))
        closing = asyncio.Event()
        async def own():
            async with transport:
                await transport.streams[0].receive()
                await transport.quiesce()
                closing.set()
        task = asyncio.create_task(own())
        await closing.wait()
        await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


def test_raw_read_always_yields_even_when_fd_is_continuously_ready(tmp_path, monkeypatch):
    async def scenario():
        transport = owner(config(tmp_path))
        transport._loop = asyncio.get_running_loop()
        tick = asyncio.Event()
        transport._loop.call_soon(tick.set)
        monkeypatch.setattr(transports, '_read', lambda fd, size: b'x')
        assert await transport._receive(123456789, 8192) == b'x'
        assert tick.is_set()
    run(scenario())


def test_eof_grace_does_not_consume_unused_quiesce_budget(tmp_path, spawned, monkeypatch):
    async def scenario():
        transport = owner(config(tmp_path, 'stubborn', shutdown_timeout_seconds=.5))
        signals = []
        original = transport._signal
        def record(sig):
            signals.append((sig, asyncio.get_running_loop().time()))
            original(sig)
        monkeypatch.setattr(transport, '_signal', record)
        async with transport:
            await transport.streams[0].receive()
            await transport.quiesce()
        term_time = next(when for sig, when in signals if sig == signal.SIGTERM)
        assert term_time - transport._closing_started < .17
        assert transport.observations.cleanup_confirmed
    run(scenario(), spawned)


@pytest.mark.parametrize('with_primary', [False, True])
def test_cleanup_exception_is_fatal_but_never_masks_primary(tmp_path, monkeypatch, spawned, with_primary):
    async def scenario():
        transport = owner(config(tmp_path, shutdown_timeout_seconds=.2))
        primary = ArithmeticError('primary')
        expected = ArithmeticError if with_primary else transports.StdioTransportError
        with pytest.raises(expected) as caught:
            async with transport:
                original = transport._close_fd
                stdin = transport._parent_fds['stdin']
                raised = False
                def fail_once(fd):
                    nonlocal raised
                    if fd == stdin and not raised:
                        raised = True
                        raise RuntimeError('private cleanup diagnostic')
                    original(fd)
                monkeypatch.setattr(transport, '_close_fd', fail_once)
                if with_primary:
                    raise primary
        if with_primary:
            assert caught.value is primary
        else:
            assert str(caught.value) == 'cleanup_error'
        assert transport.failure_code == 'cleanup_error'
        assert transport.observations.cleanup_confirmed
        assert all(task.done() for task in transport._tasks | transport._control_tasks)
    run(scenario(), spawned)


def test_startup_failure_still_drains_after_handle_arrives_within_cleanup_grace(tmp_path,
                                                                              monkeypatch, spawned):
    async def scenario():
        original = transports._spawn_process
        launched = asyncio.Event()
        release = asyncio.Event()
        async def delayed(*args, **kwargs):
            process = await original(*args, **kwargs)
            launched.set()
            await release.wait()
            return process
        monkeypatch.setattr(transports, '_spawn_process', delayed)
        transport = owner(config(tmp_path, 'stderr', '65537', startup_timeout_seconds=.02,
                                 shutdown_timeout_seconds=.4))
        async def own():
            with pytest.raises(transports.StdioTransportError, match='startup_timeout'):
                async with transport:
                    pass
        task = asyncio.create_task(own())
        await launched.wait()
        await asyncio.sleep(.04)
        release.set()
        await task
        assert transport.observations.stderr_bytes == 65537
        assert transport.observations.cleanup_confirmed
        assert spawned[0].returncode == 0
    run(scenario(), spawned)


def test_delivery_child_rechecks_original_deadline_before_sdk_send(tmp_path):
    async def scenario():
        transport = owner(config(tmp_path), deadline=asyncio.get_running_loop().time() - 1)
        transport._loop = asyncio.get_running_loop()
        transport.state = 'READY'
        await transport._deliver(message())
        assert transport.failure_code == 'deadline'
        assert transport.streams[0].statistics().tasks_waiting_send == 0
    run(scenario())


@pytest.mark.parametrize('transition,code', [('deadline', 'deadline'), ('fatal', 'stderr_limit')])
def test_failure_transition_revokes_queued_delivery_before_receiver_admission(
        tmp_path, transition, code):
    async def scenario():
        loop = asyncio.get_running_loop()
        transport = owner(config(tmp_path), deadline=loop.time() + 5)
        transport._loop = loop
        transport.state = 'READY'
        delivery = asyncio.create_task(transport._deliver(message()))
        for _ in range(100):
            if transport._read_send.statistics().tasks_waiting_send == 1:
                break
            await asyncio.sleep(0)
        assert transport._read_send.statistics().tasks_waiting_send == 1

        if transition == 'deadline':
            transport.deadline = loop.time() - 1
            assert transport._deadline_ok() is False
        else:
            transport._fail('stderr_limit')
        assert transport.failure_code == code

        # Same loop turn, before the scheduled quiesce has run: the transition
        # must already have revoked the parked rendezvous sender.
        with pytest.raises(anyio.ClosedResourceError):
            transport.streams[0].receive_nowait()
        with pytest.raises(anyio.ClosedResourceError):
            await asyncio.wait_for(transport.streams[0].receive(), .5)
        with pytest.raises(anyio.BrokenResourceError):
            await asyncio.wait_for(delivery, .5)
        assert transport.streams[0].statistics().tasks_waiting_receive == 0
    run(scenario())


def test_late_spawn_failure_after_startup_timeout_releases_owner(tmp_path, monkeypatch):
    async def scenario():
        release = asyncio.Event()
        launches = []
        async def spawn(*args, **kwargs):
            launches.append(kwargs)
            await release.wait()
            raise OSError('private spawn diagnostic')
        monkeypatch.setattr(transports, '_spawn_process', spawn)
        pending = transports.PendingStdioOwners()
        cfg = config(tmp_path, startup_timeout_seconds=.02, shutdown_timeout_seconds=.1)
        transport = owner(cfg, pending=pending)
        with pytest.raises(transports.StdioTransportError, match='startup_timeout'):
            async with transport:
                pass
        assert pending.owners == (transport,)
        assert not transport.observations.cleanup_confirmed
        assert transport._child_fds and len(launches) == 1
        with pytest.raises(transports.StdioTransportError, match='owner_pending'):
            async with owner(cfg, pending=pending):
                pass

        release.set()
        for _ in range(100):
            if transport.observations.cleanup_confirmed:
                break
            await asyncio.sleep(.005)
        assert transport.failure_code == 'startup_timeout'
        assert transport.observations.cleanup_confirmed
        assert transport.observations.open_fds == 0
        assert transport.observations.pending_tasks == 0
        assert not pending.owners
        assert not transport._fds
        assert transport._spawn_task.done() and len(launches) == 1
    run(scenario())
