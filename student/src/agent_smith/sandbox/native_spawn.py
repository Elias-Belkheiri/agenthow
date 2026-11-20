"""Owned Darwin direct spawn for fixed trusted bootstrap source, NOT public startup.

Only parent-selected admitted runtime source may run before self-confinement.
This module never receives/compiles generated Python, qualifies confinement or
accepts a READY claim. The future native backend must supply that machinery.
One exclusive owner must retain its child unreaped until diagnosis/cleanup.
"""

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import errno
import fcntl
import math
import os
from pathlib import Path
import select
import signal
import sys
import time
from typing import Iterator

from . import native_memory as _memory
from .python_policy import PythonPolicy, revalidate_python_policy

# Darwin SDK sys/spawn.h; opaque handles/signatures in spawn.h.
_SETSID = 0x0400
_CLOEXEC_DEFAULT = 0x4000


class NativeSpawnError(OSError):
    """Required native spawn capability/setup failed; no fallback."""


class NativeCleanupError(TimeoutError):
    """Exit not confirmed: child reference retains ownership for cleanup retry."""

    def __init__(self, child: '_OwnedChild') -> None:
        super().__init__('native child cleanup did not confirm exit')
        self.child = child


class _ExitReasonInfo(ctypes.Structure):
    # XNU proc_info_private.h PROC_PIDEXITREASONBASICINFO, packed 24-byte ABI.
    _pack_ = 1
    _fields_ = [('namespace', ctypes.c_uint32), ('code', ctypes.c_uint64),
                ('flags', ctypes.c_uint64), ('reason_size', ctypes.c_uint32)]


@dataclass(frozen=True)
class NativeExit:
    returncode: int
    reason_namespace: int | None = None
    reason_code: int | None = None

    @property
    def memory_limit(self) -> bool:
        """Kernel-confirmed per-process limit death, never inferred from SIGKILL."""
        return (self.returncode == -signal.SIGKILL
                and type(self.reason_namespace) is int and self.reason_namespace == 1
                and type(self.reason_code) is int and self.reason_code == 7)


def _check(result: int, operation: str) -> None:
    if result != 0:
        raise NativeSpawnError(result, operation + ' failed')


def _load_api():
    library = _memory._load_api()  # Explicit Darwin arm64/width gate.
    pointer = ctypes.POINTER(ctypes.c_void_p)
    strings = ctypes.POINTER(ctypes.c_char_p)
    signatures = {
        'posix_spawn': [ctypes.POINTER(ctypes.c_int), ctypes.c_char_p,
                        pointer, pointer, strings, strings],
        'posix_spawnattr_setflags': [pointer, ctypes.c_short],
        'posix_spawn_file_actions_init': [pointer],
        'posix_spawn_file_actions_destroy': [pointer],
        'posix_spawn_file_actions_adddup2': [pointer, ctypes.c_int, ctypes.c_int],
        'posix_spawn_file_actions_addchdir_np': [pointer, ctypes.c_char_p],
    }
    try:
        functions = [(getattr(library, name), args) for name, args in signatures.items()]
        proc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True).proc_pidinfo
    except (AttributeError, OSError) as exc:
        raise NativeSpawnError(errno.ENOTSUP, 'native spawn/exit API unavailable') from exc
    for function, args in functions:
        function.argtypes, function.restype = args, ctypes.c_int
    proc.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                     ctypes.c_void_p, ctypes.c_int]
    proc.restype = ctypes.c_int
    return library, proc


def _read_reason(query, pid: int) -> tuple[int, int] | None:
    info = _ExitReasonInfo()
    try:
        size = query(pid, 25, 0, ctypes.byref(info), ctypes.sizeof(info))
    except OSError:
        return None
    if size != ctypes.sizeof(info):
        return None
    return info.namespace, info.code


@contextmanager
def _file_actions(library):
    actions = ctypes.c_void_p()
    pointer = ctypes.byref(actions)
    _check(library.posix_spawn_file_actions_init(pointer), 'file_actions_init')
    try:
        yield actions
    except BaseException as primary:
        try:
            _check(library.posix_spawn_file_actions_destroy(pointer), 'file_actions_destroy')
        except BaseException as cleanup:
            raise primary from cleanup
        raise
    else:
        _check(library.posix_spawn_file_actions_destroy(pointer), 'file_actions_destroy')
    finally:
        actions.value = None


def _close_fds(fds: list[int]) -> None:
    failure = None
    while fds:
        fd = fds.pop()  # Never retry close on a potentially recycled descriptor.
        try:
            os.close(fd)
        except OSError as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure


def _pipe() -> tuple[int, int]:
    fds = list(os.pipe())  # Python creates non-inheritable descriptors.
    try:
        for index, fd in enumerate(fds):
            if fd < 3:
                fds[index] = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
                os.close(fd)
        return tuple(fds)
    except BaseException as primary:
        try:
            _close_fds(fds)
        except BaseException as cleanup:
            raise primary from cleanup
        raise


class _OwnedChild:
    """Exclusive PID/stream owner. No poll/wait by another process reaper allowed."""

    def __init__(self, pid, streams, queue, query) -> None:
        self.pid = pid
        self.stdin, self.stdout, self.stderr = streams
        self._queue, self._query = queue, query
        self._observed = self._watching = self._reaped = self._closed = False
        self._signalled = False
        self._result = None

    def _watch(self) -> None:
        try:
            self._queue.control([select.kevent(self.pid, filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT)], 0, 0)
        except ProcessLookupError:
            # Owned exited child still reserves its PID until this owner reaps.
            self._observed = True
        self._watching = True

    def observe_exit(self, timeout: float = 0) -> bool:
        if (type(timeout) not in (int, float) or not math.isfinite(timeout)
                or not 0 <= timeout <= 2):
            raise ValueError('exit observation timeout must be within 0..2 seconds')
        if self._reaped or self._observed:
            return True
        if not self._watching:
            raise RuntimeError('child exit watch was not established')
        self._observed = bool(self._queue.control(None, 1, timeout))
        return self._observed

    def terminate(self) -> None:
        if self._reaped or self._signalled:
            return
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin can refuse a group consisting only of an owned zombie.
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self._signalled = True

    def finish(self) -> NativeExit:
        if self._reaped:
            if self._result is None:
                raise RuntimeError('child was reaped outside its owner')
            return self._result
        if not self.observe_exit():
            raise RuntimeError('child has not exited')
        reason = _read_reason(self._query, self.pid)
        self.terminate()  # Best-effort group cleanup BEFORE releasing the PID.
        try:
            _, status = os.waitpid(self.pid, 0)  # Exit was already observed.
        except ChildProcessError:
            self._reaped = True
            raise
        self._reaped = True
        self._result = NativeExit(os.waitstatus_to_exitcode(status), *(reason or (None, None)))
        return self._result

    def close(self) -> None:
        if self._closed:
            return
        if not self._reaped:
            self.terminate()
            deadline = time.monotonic() + 2
            while True:
                if self._watching:
                    if self.observe_exit(min(.05, max(0, deadline - time.monotonic()))):
                        self.finish()
                        break
                else:
                    # Registration failed: cleanup-only fallback may reap without
                    # diagnosis, but must never classify that exit as memory death.
                    try:
                        pid, status = os.waitpid(self.pid, os.WNOHANG)
                    except ChildProcessError:
                        self._reaped = True
                        raise
                    if pid:
                        self._reaped = True
                        self._result = NativeExit(os.waitstatus_to_exitcode(status))
                        break
                    time.sleep(.01)
                if time.monotonic() >= deadline:
                    raise NativeCleanupError(self)
        failure = None
        for resource in (self.stdin, self.stdout, self.stderr, self._queue):
            try:
                resource.close()
            except BaseException as exc:
                if failure is None:
                    failure = exc
        self._closed = True
        if failure is not None:
            raise failure


def _vector(values):
    return (ctypes.c_char_p * (len(values) + 1))(*(os.fsencode(value) for value in values), None)


@contextmanager
def spawn_bootstrap(*, policy: PythonPolicy, bootstrap: Path,
                    max_memory_mb: int, on_owned=None) -> Iterator[_OwnedChild]:
    """Spawn ONLY trusted admitted bootstrap source; not a confined-user-code API.

    Caller must send bounded setup data, verify actual confinement/enforcement,
    drain bounded output, and implement request deadlines/cancellation. No shell,
    arbitrary argv/env, generated compilation, READY, replay or default backend.
    Unconfirmed cleanup raises NativeCleanupError retaining the child for retry.
    """
    if type(max_memory_mb) is not int or not 1 <= max_memory_mb <= _memory._MAX_MEMORY_MIB:
        raise ValueError('memory limit must be positive supported integer MiB')
    library, query = _load_api()  # Bind all capabilities before allocations.
    revalidate_python_policy(policy)
    interpreter = Path(sys.executable).resolve(strict=True)
    bootstrap = Path(bootstrap).resolve(strict=True)
    for path in (interpreter, bootstrap):
        if not path.is_file() or not any(path.is_relative_to(root) for root in policy.runtime_roots):
            raise ValueError('interpreter/bootstrap must be in admitted readonly runtime')
    argv = _vector((str(interpreter), '-I', '-S', '-B', str(bootstrap)))
    environment = _vector(('PATH=/usr/bin:/bin', 'LC_ALL=C',
                            f'HOME={policy.scratch}', f'TMPDIR={policy.scratch}'))
    queue = None
    child = None
    fds: list[int] = []
    streams = []
    pid = ctypes.c_int()  # Zero until Darwin publishes a successful spawn PID.

    def cleanup():
        nonlocal child
        # ctypes can dispatch a pending Python signal after native spawn has
        # written pid but BEFORE the call/owner assignment returns to Python.
        # Retain the output slot across that handoff and recover exclusive cleanup
        # ownership. No watch means cleanup-only WNOHANG reap, never OOM diagnosis.
        # XNU kern_exec.c publishes a PID only on its error==0 path.
        if child is None and pid.value > 0:
            child = _OwnedChild(pid.value, streams, queue, query)
        failure = None
        resources = (child,) if child is not None else (
            *streams, *((queue,) if queue is not None else ())
        )
        for resource in resources:
            try:
                resource.close()
            except BaseException as exc:
                if failure is None:
                    if resource is child and not child._reaped and not isinstance(exc, NativeCleanupError):
                        # Every unconfirmed cleanup failure must carry ownership,
                        # not only the timeout path. The higher owner may not yet
                        # have received its pre-yield callback.
                        retained = NativeCleanupError(child)
                        retained.__cause__ = exc
                        failure = retained
                    else:
                        failure = exc
        try:
            _close_fds(fds)
        except BaseException as exc:
            if failure is None:
                failure = exc
        if failure is not None:
            raise failure

    try:
        queue = select.kqueue()
        for _ in range(3):
            fds.extend(_pipe())
        in_read, in_write, out_read, out_write, err_read, err_write = fds
        for fd, mode in ((in_write, 'wb'), (out_read, 'rb'), (err_read, 'rb')):
            os.set_blocking(fd, False)
            streams.append(os.fdopen(fd, mode, buffering=0))
            fds.remove(fd)
        with _memory.memory_spawn_attributes(max_memory_mb) as attributes:
            with _file_actions(library) as actions:
                pointer = ctypes.byref(actions)
                for source, destination in ((in_read, 0), (out_write, 1), (err_write, 2)):
                    _check(library.posix_spawn_file_actions_adddup2(pointer, source, destination),
                           'file_actions_adddup2')
                _check(library.posix_spawn_file_actions_addchdir_np(pointer, os.fsencode(policy.scratch)),
                       'file_actions_addchdir')
                _check(library.posix_spawnattr_setflags(ctypes.byref(attributes),
                                                        _SETSID | _CLOEXEC_DEFAULT), 'spawnattr_setflags')
                _check(library.posix_spawn(ctypes.byref(pid), os.fsencode(interpreter),
                    pointer, ctypes.byref(attributes), argv, environment), 'posix_spawn')
                if pid.value <= 0:
                    raise NativeSpawnError(errno.EPROTO, 'spawn returned invalid child PID')
                child = _OwnedChild(pid.value, streams, queue, query)
                child._watch()
        _close_fds(fds)  # Parent never retains the child-side pipe ends.
        # Register with a higher-level owner BEFORE context entry returns. If an
        # interrupt prevents registration, this context still owns cleanup and
        # retains unconfirmed ownership through NativeCleanupError.
        if on_owned is not None:
            on_owned(child)
        yield child
    except BaseException as primary:
        try:
            cleanup()
        except BaseException as failure:
            raise primary from failure
        raise
    else:
        cleanup()
