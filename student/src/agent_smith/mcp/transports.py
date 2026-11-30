"""Inactive Darwin/asyncio owned stdio adapter for the official MCP session.

One long-lived owner must enter this transport, then ClientSession, quiesce in a
finally BEFORE exiting ClientSession, then exit the transport. Cancel request
children, not that context owner. No application/thread/client activation lives
here. Semantic admission before SDK calls remains a separate integration gate.

The future runtime must retain ONE PendingStdioOwners across failed runtime and
thread replacement, keeping its event loop alive while owners remain pending.
Independent trusted callers can deliberately create independent registries; this
is not a process-global containment mechanism. Direct-child reaping / best-effort
process-group signals do not prove an independently sessioned native job stopped.
"""

import asyncio
from dataclasses import dataclass
import math
import os
import signal
import sys

import anyio
from mcp.shared.message import SessionMessage

from .contracts import StdioConnectionConfig
from .wire import JsonRpcLineDecoder, WireError, WireLimits, encode_session_message

_platform = sys.platform
_spawn_process = asyncio.create_subprocess_exec
_read = os.read
_STDERR_LIMIT = 65536


class StdioTransportError(RuntimeError):
    """Fixed input-free code only; never retains server text or launch secrets."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PendingStdioOwners:
    """Subsystem-lifetime ownership, including unresolved startup/tasks/pipes."""

    def __init__(self):
        self._owners: set[OwnedStdioTransport] = set()

    @property
    def owners(self) -> tuple['OwnedStdioTransport', ...]:
        return tuple(self._owners)

    def _claim(self, owner: 'OwnedStdioTransport') -> None:
        if self._owners:
            raise StdioTransportError('owner_pending')
        self._owners.add(owner)


@dataclass(frozen=True)
class StdioObservations:
    stderr_bytes: int
    forwarding_quiescent: bool
    cleanup_confirmed: bool
    pid: int | None
    returncode: int | None
    open_fds: int
    pending_tasks: int
    close_elapsed_seconds: float


class OwnedStdioTransport:
    """One launch, rendezvous SDK mailboxes, owned raw pipes, bounded cleanup.

    Only parent pipe ends are nonblocking. Public FD readiness APIs avoid hidden
    StreamReader prebuffering and permit public os.close rather than private
    process transports or AnyIO Process.aclose's opaque shielded waits.
    Cleanup gets its own fixed bounded grace, never extra solving time. These
    cooperative bounds are not hard walltime guarantees against kernel stalls.
    """

    def __init__(self, config: StdioConnectionConfig, *, deadline: float,
                 pending: PendingStdioOwners, wire_limits: WireLimits = WireLimits()):
        if (type(config) is not StdioConnectionConfig or type(pending) is not PendingStdioOwners
                or type(wire_limits) is not WireLimits or type(deadline) not in (int, float)
                or not math.isfinite(deadline)):
            raise StdioTransportError('transport_config')
        self.config = config
        self.deadline = deadline
        self.pending = pending
        self.wire_limits = wire_limits
        self.state = 'OPENING'
        self.owner_task: asyncio.Task | None = None
        self.failure_code: str | None = None
        self.failure_event = asyncio.Event()
        self._loop = None
        self._process = None
        self._spawn_task = None
        self._wait_task = None
        self._quiesce_task = None
        self._cleanup_task = None
        self._delivery_task = None
        self._stderr_task = None
        self._stdout_drain_task = None
        self._forward_tasks: list[asyncio.Task] = []
        self._tasks: set[asyncio.Task] = set()
        self._control_tasks: set[asyncio.Task] = set()
        self._parent_fds: dict[str, int] = {}
        self._child_fds: set[int] = set()
        self._child_by_name: dict[str, int] = {}
        self._fds: set[int] = set()
        self._stderr_bytes = 0
        self._quiescent = False
        self._cleanup_confirmed = False
        self._closing_started = None
        self._cleanup_end = None
        self._claimed = False
        self._read_send, self._read_receive = anyio.create_memory_object_stream[SessionMessage | Exception](0)
        self._write_send, self._write_receive = anyio.create_memory_object_stream[SessionMessage](0)
        self.streams = (self._read_receive, self._write_send)

    @property
    def observations(self) -> StdioObservations:
        elapsed = 0.0
        if self._closing_started is not None:
            elapsed = (self._closed_at if self._cleanup_confirmed else self._loop.time()) - self._closing_started
        return StdioObservations(
            self._stderr_bytes, self._quiescent, self._cleanup_confirmed,
            None if self._process is None else self._process.pid,
            None if self._process is None else self._process.returncode,
            len(self._fds), sum(not task.done() for task in self._tasks | self._control_tasks), elapsed)

    async def wait_failure(self) -> str:
        await self.failure_event.wait()
        return self.failure_code

    def _task(self, coroutine, name: str) -> asyncio.Task:
        task = self._loop.create_task(coroutine, name='mcp-stdio-' + name)
        self._tasks.add(task)
        # Retrieve every exception, even when a bounded join cannot finish.
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task) -> None:
        if not task.cancelled() and task.exception() is not None:
            if task is self._spawn_task:
                self._fail('spawn')
            elif task is self._delivery_task:
                if self.state != 'CLOSING':
                    self._fail('sdk_pipe')
            else:
                self._fail('owned_task')
        self._try_release()

    def _control_task(self, coroutine, name: str) -> asyncio.Task:
        task = self._loop.create_task(coroutine, name='mcp-stdio-' + name)
        self._control_tasks.add(task)
        task.add_done_callback(self._control_done)
        return task

    def _control_done(self, task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._fail('cleanup_error')
        self._try_release()

    def _begin_close(self) -> None:
        if self._closing_started is None:
            self._closing_started = self._loop.time()
            self._cleanup_end = self._closing_started + self.config.shutdown_timeout_seconds
        if self.state != 'CLOSED':
            self.state = 'CLOSING'

    def _fail(self, code: str) -> None:
        if self.failure_code is None:
            self.failure_code = code
            self.failure_event.set()
        # Revoke receiver admission in the SAME loop turn as the transition.
        # A rendezvous sender parked before the failure would otherwise be
        # consumable by a receive_nowait() before asynchronous quiescence.
        self._read_receive.close()
        if self._claimed:
            self._begin_close()
            # Independent failure path: never wait for the SDK to read an error.
            self._write_receive.close()
            self._ensure_quiesce()

    def _deadline_ok(self) -> bool:
        if self._loop.time() >= self.deadline:
            self._fail('deadline')
            return False
        return self.state == 'READY' and self.failure_code is None

    def _pipe(self, name: str, parent_reads: bool) -> None:
        read_fd, write_fd = os.pipe()
        # Track both before any subsequent operation can raise or await.
        self._fds.update((read_fd, write_fd))
        parent, child = (read_fd, write_fd) if parent_reads else (write_fd, read_fd)
        self._parent_fds[name] = parent
        self._child_fds.add(child)
        self._child_by_name[name] = child
        os.set_blocking(parent, False)

    def _close_fd(self, fd: int) -> None:
        if fd not in self._fds:
            return
        try:
            os.close(fd)
        except OSError:
            self._fail('pipe_close')
            return
        self._fds.remove(fd)
        self._child_fds.discard(fd)
        for name, value in tuple(self._parent_fds.items()):
            if value == fd:
                del self._parent_fds[name]

    async def __aenter__(self):
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            raise StdioTransportError('unsupported_backend') from None
        if _platform != 'darwin':
            raise StdioTransportError('unsupported_backend')
        if self.owner_task is not None:
            raise StdioTransportError('owner_reentry')
        self.owner_task = asyncio.current_task()
        self.pending._claim(self)
        self._claimed = True
        try:
            if self._loop.time() >= self.deadline:
                self._fail('deadline')
                raise StdioTransportError('deadline')
            self._pipe('stdin', False)
            self._pipe('stdout', True)
            self._pipe('stderr', True)
            stdin = self._child_by_name['stdin']
            stdout = self._child_by_name['stdout']
            stderr = self._child_by_name['stderr']
            self._spawn_task = self._task(_spawn_process(
                self.config.command, *self.config.args, stdin=stdin, stdout=stdout, stderr=stderr,
                env=dict(self.config.env), cwd=self.config.cwd,
                start_new_session=True, close_fds=True), 'spawn')
            self._spawn_task.add_done_callback(self._spawn_done)
            startup_end = min(self.deadline, self._loop.time() + self.config.startup_timeout_seconds)
            if not await self._join((self._spawn_task,), startup_end):
                self._fail('deadline' if self._loop.time() >= self.deadline else 'startup_timeout')
                raise StdioTransportError(self.failure_code)
            if self._spawn_task.cancelled() or self._spawn_task.exception() is not None:
                self._fail('spawn')
                raise StdioTransportError(self.failure_code)
            if self._process is None:
                self._adopt_process()
            if self._loop.time() >= self.deadline:
                self._fail('deadline')
            if self.failure_code is not None:
                raise StdioTransportError(self.failure_code)
            self.state = 'READY'
            self._forward_tasks.extend((self._task(self._stdout(), 'stdout'),
                                        self._task(self._stdin(), 'stdin')))
            self._stderr_task = self._task(self._stderr(), 'stderr')
            self._task(self._watch_deadline(), 'deadline')
            return self
        except BaseException as error:
            ordinary_setup_error = isinstance(error, Exception) and not isinstance(error, StdioTransportError)
            if ordinary_setup_error:
                self._fail('pipe_setup')
            self._begin_close()
            await self._finish_cleanup()
            if ordinary_setup_error:
                raise StdioTransportError(self.failure_code) from None
            raise

    def _adopt_process(self) -> None:
        if self._process is not None:
            return
        self._process = self._spawn_task.result()
        for fd in tuple(self._child_fds):
            self._close_fd(fd)
        self._wait_task = self._task(self._wait_process(), 'reap')
        self._start_drains()

    def _start_drains(self) -> None:
        if (self._process is None or not self._quiescent or self._cleanup_end is None
                or self._loop.time() >= self._cleanup_end):
            return
        if self._stdout_drain_task is None and 'stdout' in self._parent_fds:
            self._stdout_drain_task = self._task(self._discard_stdout(), 'stdout-drain')
        if self._stderr_task is None and 'stderr' in self._parent_fds:
            self._stderr_task = self._task(self._stderr(), 'stderr')

    async def _wait_process(self) -> None:
        try:
            await self._process.wait()
            if self.state == 'READY':
                self._fail('process_exit')
        except Exception:
            self._fail('process_wait')

    def _spawn_done(self, task) -> None:
        if task.cancelled() or task.exception() is not None:
            # Failed spawn cannot inherit these descriptors.
            for fd in tuple(self._child_fds):
                self._close_fd(fd)
            # _task_done ran first and could not release while FDs remained.
            self._try_release()
            return
        self._adopt_process()
        if self._cleanup_end is not None and self._loop.time() >= self._cleanup_end:
            # Late startup stays on this live loop. No new grace/retry. Retained
            # reap task confirms eventual completion; no unowned child window.
            self._signal(signal.SIGKILL)
            for fd in tuple(self._parent_fds.values()):
                self._close_fd(fd)
            self._try_release()

    async def _ready(self, fd: int, *, write: bool = False) -> None:
        future = self._loop.create_future()
        def ready():
            if not future.done():
                future.set_result(None)
        add = self._loop.add_writer if write else self._loop.add_reader
        remove = self._loop.remove_writer if write else self._loop.remove_reader
        add(fd, ready)
        try:
            await future
        finally:
            remove(fd)

    async def _receive(self, fd: int, limit: int) -> bytes:
        while True:
            # A permanently readable flood must not starve timers or teardown.
            await asyncio.sleep(0)
            try:
                return _read(fd, limit)
            except BlockingIOError:
                await self._ready(fd)

    async def _stdout(self) -> None:
        decoder = JsonRpcLineDecoder(limits=self.wire_limits)
        try:
            while True:
                chunk = await self._receive(self._parent_fds['stdout'], self.wire_limits.max_chunk_bytes)
                if not chunk:
                    decoder.finish()
                    self._fail('stdout_eof')
                    return
                iterator = decoder.iter_feed(chunk)
                try:
                    for message in iterator:
                        if not self._deadline_ok():
                            return
                        self._delivery_task = self._task(self._deliver(message), 'delivery')
                        await self._delivery_task
                finally:
                    iterator.close()
        except WireError as error:
            self._fail(error.code)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            if self.state != 'CLOSING':
                self._fail('sdk_pipe')
        except Exception:
            self._fail('stdout_pipe')

    async def _deliver(self, message: SessionMessage) -> None:
        # Scheduling the child can yield; recheck here, not just in the reader.
        if self._deadline_ok():
            await self._read_send.send(message)

    async def _stdin(self) -> None:
        try:
            async for message in self._write_receive:
                if not self._deadline_ok():
                    return
                frame = encode_session_message(message, limits=self.wire_limits)
                view = memoryview(frame)
                while view:
                    if not self._deadline_ok():
                        return
                    try:
                        size = os.write(self._parent_fds['stdin'], view[:self.wire_limits.max_chunk_bytes])
                        if size <= 0:
                            self._fail('stdin_pipe')
                            return
                        view = view[size:]
                    except BlockingIOError:
                        await self._ready(self._parent_fds['stdin'], write=True)
                del view, frame, message
            if self.state != 'CLOSING':
                self._fail('sdk_pipe')
        except WireError as error:
            self._fail(error.code)
        except (anyio.BrokenResourceError, anyio.ClosedResourceError):
            if self.state != 'CLOSING':
                self._fail('sdk_pipe')
        except Exception:
            self._fail('stdin_pipe')

    async def _stderr(self) -> None:
        try:
            while True:
                chunk = await self._receive(self._parent_fds['stderr'], 8192)
                if not chunk:
                    return
                self._stderr_bytes = min(_STDERR_LIMIT + 1, self._stderr_bytes + len(chunk))
                del chunk  # Count only: no previous raw read retained across awaits.
                if self._stderr_bytes > _STDERR_LIMIT:
                    self._fail('stderr_limit')
        except Exception:
            self._fail('stderr_pipe')

    async def _discard_stdout(self) -> None:
        try:
            while await self._receive(self._parent_fds['stdout'], self.wire_limits.max_chunk_bytes):
                pass
        except Exception:
            self._fail('stdout_pipe')

    async def _watch_deadline(self) -> None:
        await asyncio.sleep(max(0, self.deadline - self._loop.time()))
        self._fail('deadline')

    async def _join(self, tasks, end: float) -> bool:
        remaining = [task for task in tasks if task is not None and not task.done()]
        if not remaining:
            return True
        _, pending = await asyncio.wait(remaining, timeout=max(0, end - self._loop.time()))
        return not pending

    def _ensure_quiesce(self):
        if self._quiesce_task is None:
            self._quiesce_task = self._control_task(self._quiesce(), 'quiesce')
        return self._quiesce_task

    async def _quiesce(self) -> None:
        self._begin_close()
        self._write_receive.close()
        forwarding = [*self._forward_tasks]
        if self._delivery_task is not None:
            forwarding.append(self._delivery_task)
        for task in forwarding:
            task.cancel()
        end = self._closing_started + self.config.shutdown_timeout_seconds * .2
        joined = await self._join(forwarding, end)
        self._quiescent = joined
        if not joined:
            self._fail('cleanup_unconfirmed')
            return
        for stream in (self._read_send, self._read_receive, self._write_send):
            stream.close()
        if 'stdin' in self._parent_fds:
            self._close_fd(self._parent_fds['stdin'])
        self._start_drains()

    def _check_owner(self) -> None:
        if asyncio.current_task() is not self.owner_task:
            raise StdioTransportError('owner_task')

    async def _protected(self, task, end: float) -> BaseException | None:
        """Bounded wait without cancelling the retained child on owner cancellation.

        AnyIO shielding alone does not shield direct asyncio.Task.cancel(). Save
        that control flow too, keep waiting only to the ORIGINAL cleanup end.
        """
        cancelled = None
        with anyio.CancelScope(shield=True):
            while not task.done() and self._loop.time() < end:
                try:
                    await self._join((task,), end)
                except asyncio.CancelledError as error:
                    cancelled = error
        return cancelled

    async def quiesce(self) -> None:
        self._check_owner()
        if self.state == 'CLOSED':
            return
        self._begin_close()
        cancelled = await self._protected(self._ensure_quiesce(), self._cleanup_end)
        if cancelled is not None:
            raise cancelled
        if not self._quiescent:
            self._fail('cleanup_unconfirmed')
            raise StdioTransportError('cleanup_unconfirmed')

    def _signal(self, sig: int) -> None:
        if self._process is None or self._process.returncode is not None:
            return
        try:
            os.killpg(self._process.pid, sig)
        except ProcessLookupError:
            # Absence is not reap confirmation; the retained waiter must finish.
            pass
        except OSError:
            self._fail('process_signal')

    def _phase_end(self, fraction: float) -> float:
        return min(self._cleanup_end, self._loop.time() + self.config.shutdown_timeout_seconds * fraction)

    async def _cleanup(self) -> None:
        self._begin_close()
        budget = self.config.shutdown_timeout_seconds
        await self._join((self._ensure_quiesce(),), self._closing_started + budget * .2)
        # Never cancel spawn: its result/child may be between exec and handle.
        spawn_end = self._cleanup_end if self._process is None else self._closing_started + budget * .4
        await self._join((self._spawn_task,), spawn_end)
        if self._spawn_task is not None and self._spawn_task.done() and not self._spawn_task.cancelled():
            if self._spawn_task.exception() is None:
                self._adopt_process()
        self._start_drains()
        if self._process is not None:
            if not await self._join((self._wait_task,), self._phase_end(.2)):
                self._signal(signal.SIGTERM)
            if not await self._join((self._wait_task,), self._phase_end(.2)):
                self._signal(signal.SIGKILL)
            await self._join((self._wait_task,), self._phase_end(.3))
        # Keep bounded discard readers through EOF/TERM/KILL and reap phases.
        io_tasks = [task for task in self._tasks
                    if task not in (self._spawn_task, self._wait_task)]
        for task in io_tasks:
            task.cancel()
        joined = await self._join(io_tasks, self._phase_end(.1))
        if joined:
            # Child ends MUST remain until the startup task hands back ownership.
            spawn_resolved = self._spawn_task is None or self._spawn_task.done()
            for fd in tuple(self._fds):
                if spawn_resolved or fd not in self._child_fds:
                    self._close_fd(fd)
        self._try_release()

    def _try_release(self) -> None:
        if not self._claimed or self._cleanup_end is None or self._fds:
            return
        if self._spawn_task is not None and not self._spawn_task.done():
            return
        if self._process is not None and (self._wait_task is None or not self._wait_task.done()
                                          or self._process.returncode is None):
            return
        if any(not task.done() for task in self._tasks | self._control_tasks):
            return
        if not self._quiescent:
            return
        self._cleanup_confirmed = True
        self._closed_at = self._loop.time()
        self.state = 'CLOSED'
        self.pending._owners.discard(self)
        self._claimed = False

    async def _finish_cleanup(self) -> BaseException | None:
        if self._cleanup_task is None:
            self._cleanup_task = self._control_task(self._cleanup(), 'cleanup')
        cancelled = await self._protected(self._cleanup_task, self._cleanup_end)
        if self._cleanup_task.done():
            try:
                self._cleanup_task.result()
            except Exception:
                self._fail('cleanup_error')
        else:
            self._fail('cleanup_unconfirmed')
        self._try_release()
        if not self._cleanup_confirmed:
            self._fail('cleanup_unconfirmed')
        return cancelled

    async def __aexit__(self, exc_type, exc, tb):
        self._check_owner()
        if self.state == 'CLOSED':
            return False
        # Expiry cannot become success just because the watcher has not run yet.
        if self._loop.time() >= self.deadline:
            self._fail('deadline')
        self._begin_close()
        cancelled = await self._finish_cleanup()
        if self._loop.time() >= self.deadline:
            self._fail('deadline')
        if exc is not None:
            return False
        if cancelled is not None:
            raise cancelled
        if self.failure_code is not None:
            raise StdioTransportError(self.failure_code)
        if not self._cleanup_confirmed:
            raise StdioTransportError('cleanup_unconfirmed')
        return False
