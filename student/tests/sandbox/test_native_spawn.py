"""Native ownership tests and bounded fixed-source probes, not public startup."""

from contextlib import contextmanager
import ctypes
import errno
import io
import json
import os
from pathlib import Path
import platform
import select
import selectors
import signal
import sys
import time

import pytest

from agent_smith.sandbox import native_spawn as spawn
from agent_smith.sandbox.python_policy import admit_python_policy


class Function:
    def __init__(self, action=lambda *args: 0):
        self.action = action
    def __call__(self, *args):
        return self.action(*args)


class Library:
    def __init__(self):
        for name in ('posix_spawn', 'posix_spawnattr_setflags',
                     'posix_spawn_file_actions_init', 'posix_spawn_file_actions_destroy',
                     'posix_spawn_file_actions_adddup2', 'posix_spawn_file_actions_addchdir_np'):
            setattr(self, name, Function())


@pytest.fixture
def fake_api(monkeypatch):
    library = Library()
    proc = type('Proc', (), {})()
    proc.proc_pidinfo = Function()
    monkeypatch.setattr(spawn._memory, '_load_api', lambda: library)
    monkeypatch.setattr(spawn.ctypes, 'CDLL', lambda *args, **kwargs: proc)
    return library, proc


def test_complete_spawn_and_exit_signatures_are_explicit(fake_api):
    library, proc = fake_api
    assert spawn._load_api() == (library, proc.proc_pidinfo)
    ptr = ctypes.POINTER(ctypes.c_void_p)
    strings = ctypes.POINTER(ctypes.c_char_p)
    assert library.posix_spawn.argtypes == [ctypes.POINTER(ctypes.c_int), ctypes.c_char_p,
                                           ptr, ptr, strings, strings]
    assert library.posix_spawn.restype is ctypes.c_int
    assert library.posix_spawnattr_setflags.argtypes == [ptr, ctypes.c_short]
    assert library.posix_spawn_file_actions_init.argtypes == [ptr]
    assert library.posix_spawn_file_actions_destroy.argtypes == [ptr]
    assert library.posix_spawn_file_actions_adddup2.argtypes == [ptr, ctypes.c_int, ctypes.c_int]
    assert library.posix_spawn_file_actions_addchdir_np.argtypes == [ptr, ctypes.c_char_p]
    assert proc.proc_pidinfo.argtypes == [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                         ctypes.c_void_p, ctypes.c_int]
    assert proc.proc_pidinfo.restype is ctypes.c_int


@pytest.mark.parametrize('symbol', ['posix_spawn', 'posix_spawnattr_setflags',
    'posix_spawn_file_actions_init', 'posix_spawn_file_actions_destroy',
    'posix_spawn_file_actions_adddup2', 'posix_spawn_file_actions_addchdir_np'])
def test_missing_spawn_symbols_refuse_setup(fake_api, symbol):
    delattr(fake_api[0], symbol)
    with pytest.raises(OSError, match='unavailable'):
        spawn._load_api()


def test_missing_reason_symbol_refuses_setup(fake_api):
    del fake_api[1].proc_pidinfo
    with pytest.raises(OSError, match='unavailable'):
        spawn._load_api()


def test_exit_reason_has_exact_packed_layout():
    assert ctypes.sizeof(spawn._ExitReasonInfo) == 24
    assert [getattr(spawn._ExitReasonInfo, field).offset for field in
            ('namespace', 'code', 'flags', 'reason_size')] == [0, 4, 12, 20]


@pytest.mark.parametrize('result', [0, -1, 8, 23, 25])
def test_failed_or_short_reason_query_remains_unknown(result):
    def query(pid, flavor, arg, pointer, size):
        assert (pid, flavor, arg, size) == (123, 25, 0, 24)
        ctypes.set_errno(errno.EACCES)
        return result
    assert spawn._read_reason(query, 123) is None


@pytest.mark.parametrize('namespace,code', [(1, 7), (1, 8), (2, 7)])
def test_reason_query_decodes_only_exact_size(namespace, code):
    def query(pid, flavor, arg, pointer, size):
        info = ctypes.cast(pointer, ctypes.POINTER(spawn._ExitReasonInfo)).contents
        info.namespace, info.code = namespace, code
        return 24
    assert spawn._read_reason(query, 123) == (namespace, code)


@pytest.mark.parametrize('returncode,namespace,code,expected', [
    (-signal.SIGKILL, 1, 7, True), (-signal.SIGKILL, None, None, False),
    (-signal.SIGKILL, 1, 8, False), (-signal.SIGKILL, 2, 7, False),
    (0, 1, 7, False), (-signal.SIGTERM, 1, 7, False),
])
def test_memory_death_requires_kernel_reason_and_sigkill(returncode, namespace, code, expected):
    assert spawn.NativeExit(returncode, namespace, code).memory_limit is expected


class Queue:
    def __init__(self, calls):
        self.calls = calls
        self.exited = False
    def control(self, changes, count, timeout):
        self.calls.append('watch' if changes else 'observe')
        return [object()] if self.exited and not changes else []
    def close(self):
        self.calls.append('queue-close')


def owned(monkeypatch, *, query_result=(1, 7)):
    calls = []
    queue = Queue(calls)
    def query(*args):
        calls.append('reason')
        return query_result
    monkeypatch.setattr(spawn, '_read_reason', query)
    monkeypatch.setattr(spawn.os, 'killpg', lambda pid, sig: calls.append('kill-group'))
    monkeypatch.setattr(spawn.os, 'waitpid', lambda pid, flags: (calls.append('reap') or (pid, signal.SIGKILL)))
    monkeypatch.setattr(spawn.select, 'kevent', lambda *args, **kwargs: object(), raising=False)
    for name in ('KQ_FILTER_PROC', 'KQ_EV_ADD', 'KQ_EV_ONESHOT', 'KQ_NOTE_EXIT'):
        monkeypatch.setattr(spawn.select, name, 1, raising=False)
    child = spawn._OwnedChild(123, (io.BytesIO(), io.BytesIO(), io.BytesIO()), queue, Function())
    child._watch()
    return child, queue, calls


def test_observe_reason_signal_reap_order_and_no_post_reap_operations(monkeypatch):
    child, queue, calls = owned(monkeypatch)
    with pytest.raises(RuntimeError, match='exited'):
        child.finish()
    assert 'reason' not in calls and 'reap' not in calls
    queue.exited = True
    result = child.finish()
    assert result.memory_limit
    assert calls.index('observe') < calls.index('reason') < calls.index('kill-group') < calls.index('reap')
    before = list(calls)
    assert child.finish() is result
    child.terminate()
    assert calls == before
    child.close()
    child.close()
    assert calls.count('reap') == calls.count('kill-group') == 1
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed


def test_cleanup_timeout_retains_child_and_can_retry(monkeypatch):
    child, queue, calls = owned(monkeypatch)
    clock = iter([0, 0, 3])
    monkeypatch.setattr(spawn.time, 'monotonic', lambda: next(clock))
    with pytest.raises(spawn.NativeCleanupError) as caught:
        child.close()
    assert caught.value.child is child
    assert 'reap' not in calls and not child.stdout.closed
    queue.exited = True
    monkeypatch.setattr(spawn.time, 'monotonic', lambda: 0)
    child.close()
    assert calls.count('reap') == 1


def test_low_number_pipe_descriptors_are_moved_above_stdio(monkeypatch):
    closed = []
    monkeypatch.setattr(spawn.os, 'pipe', lambda: (0, 1))
    monkeypatch.setattr(spawn.os, 'close', closed.append)
    monkeypatch.setattr(spawn.fcntl, 'fcntl', lambda fd, command, minimum: fd + 10)
    assert spawn._pipe() == (10, 11)
    assert closed == [0, 1]


@pytest.mark.parametrize('primary', [RuntimeError('body'), KeyboardInterrupt(), SystemExit(3)])
def test_action_cleanup_preserves_primary_failure(fake_api, primary):
    library, _ = fake_api
    library.posix_spawn_file_actions_destroy.action = lambda pointer: errno.EIO
    with pytest.raises(type(primary)) as caught:
        with spawn._file_actions(library):
            raise primary
    assert caught.value is primary and caught.value.__cause__.errno == errno.EIO


def test_action_init_failure_never_destroys(fake_api):
    library, _ = fake_api
    destroyed = []
    library.posix_spawn_file_actions_init.action = lambda pointer: errno.ENOMEM
    library.posix_spawn_file_actions_destroy.action = lambda pointer: destroyed.append(True)
    with pytest.raises(OSError) as caught:
        with spawn._file_actions(library):
            pytest.fail('init failure admitted')
    assert caught.value.errno == errno.ENOMEM and destroyed == []


@pytest.mark.parametrize('value', [0, -1, True, '64', None, 1048577])
def test_invalid_memory_is_rejected_before_native_or_filesystem(monkeypatch, value):
    monkeypatch.setattr(spawn, '_load_api', lambda: pytest.fail('native loader reached'))
    with pytest.raises(ValueError):
        with spawn.spawn_bootstrap(policy=None, bootstrap=Path('/not-present'), max_memory_mb=value):
            pytest.fail('invalid memory admitted')


@pytest.fixture
def staged(tmp_path):
    stage, scratch = tmp_path / 'stage', tmp_path / 'scratch'
    stage.mkdir()
    scratch.mkdir()
    bootstrap = stage / 'bootstrap.py'
    policy = admit_python_policy(allowed_directories=(), scratch=scratch,
                                runtime_roots=(stage, Path(sys.base_prefix).resolve()))
    return bootstrap, scratch, policy


def fake_launch(monkeypatch, fake_api):
    library, proc = fake_api
    calls = []
    queue = Queue(calls)
    monkeypatch.setattr(spawn, '_load_api', lambda: (library, proc.proc_pidinfo))
    monkeypatch.setattr(spawn.select, 'kqueue', lambda: queue, raising=False)
    @contextmanager
    def attributes(limit):
        yield ctypes.c_void_p(1234)
    monkeypatch.setattr(spawn._memory, 'memory_spawn_attributes', attributes)
    opened = []
    fdopen = os.fdopen
    def track(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        opened.append(stream)
        return stream
    monkeypatch.setattr(spawn.os, 'fdopen', track)
    return library, queue, calls, opened


@pytest.mark.parametrize('symbol', ['posix_spawn_file_actions_init',
    'posix_spawn_file_actions_adddup2', 'posix_spawn_file_actions_addchdir_np',
    'posix_spawnattr_setflags', 'posix_spawn'])
def test_setup_failures_close_all_pipes_and_queue(staged, fake_api, monkeypatch, symbol):
    bootstrap, _, policy = staged
    bootstrap.write_text('pass')
    library, queue, calls, opened = fake_launch(monkeypatch, fake_api)
    getattr(library, symbol).action = lambda *args: errno.ENOMEM
    with pytest.raises(OSError) as caught:
        with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=64):
            pytest.fail('failed setup yielded child')
    assert caught.value.errno == errno.ENOMEM
    assert len(opened) == 3 and all(stream.closed for stream in opened)
    assert 'queue-close' in calls


def test_one_pipe_close_error_does_not_skip_remaining_resources(staged, fake_api, monkeypatch):
    bootstrap, _, policy = staged
    bootstrap.write_text('pass')
    library, queue, calls, opened = fake_launch(monkeypatch, fake_api)
    library.posix_spawn.action = lambda *args: errno.ENOENT
    original = spawn.os.fdopen
    wrappers = []
    class Wrapper:
        def __init__(self, stream):
            self.stream = stream
        def close(self):
            self.stream.close()
            if self is wrappers[0]:
                raise OSError(errno.EIO, 'fixture close failure')
    def wrap(*args, **kwargs):
        result = Wrapper(original(*args, **kwargs))
        wrappers.append(result)
        return result
    monkeypatch.setattr(spawn.os, 'fdopen', wrap)
    try:
        with pytest.raises(OSError) as caught:
            with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=64):
                pytest.fail('failed spawn yielded child')
        assert caught.value.errno == errno.ENOENT
        assert caught.value.__cause__.errno == errno.EIO
        assert all(stream.closed for stream in opened)
        assert 'queue-close' in calls
    finally:
        for stream in opened:
            stream.close()


def collect(child, payload=b'', *, timeout=6, cap=8192):
    """Bounded fixed-probe transport; not production request supervision."""
    deadline = time.monotonic() + timeout
    output = {'stdout': bytearray(), 'stderr': bytearray()}
    sent = 0
    with selectors.DefaultSelector() as selector:
        for stream, name in ((child.stdin, 'stdin'), (child.stdout, 'stdout'), (child.stderr, 'stderr')):
            if name == 'stdin' and not payload:
                stream.close()
            else:
                selector.register(stream, selectors.EVENT_WRITE if name == 'stdin'
                                  else selectors.EVENT_READ, name)
        while True:
            assert time.monotonic() < deadline, 'fixed probe timed out'
            exited = child.observe_exit()
            for key, _ in selector.select(0 if exited else .02):
                if key.data == 'stdin':
                    try:
                        sent += os.write(key.fd, payload[sent:])
                    except BrokenPipeError:
                        sent = len(payload)
                    if sent == len(payload):
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                else:
                    try:
                        chunk = os.read(key.fd, 4096)
                    except BlockingIOError:
                        continue
                    output[key.data].extend(chunk)
                    assert len(output[key.data]) <= cap, 'fixed probe output exceeded cap'
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
            if exited:
                # Fixed single-process probes have no surviving output writers.
                for key in list(selector.get_map().values()):
                    if key.data != 'stdin':
                        while True:
                            try:
                                chunk = os.read(key.fd, 4096)
                            except BlockingIOError:
                                break
                            if not chunk:
                                break
                            output[key.data].extend(chunk)
                            assert len(output[key.data]) <= cap
                return child.finish(), {name: bytes(data) for name, data in output.items()}


native = pytest.mark.skipif(sys.platform != 'darwin' or platform.machine() != 'arm64',
                            reason='Darwin arm64 native ownership')


@native
def test_direct_startup_fixed_argv_environment_cwd_and_descriptor_closure(staged, monkeypatch):
    bootstrap, scratch, policy = staged
    marker = os.open(bootstrap.parent / 'parent-fd', os.O_CREAT | os.O_RDWR, 0o600)
    os.set_inheritable(marker, True)
    monkeypatch.setenv('AGENTHOE_SECRET_FIXTURE', 'must-not-inherit')
    monkeypatch.setenv('__CF_USER_TEXT_ENCODING', 'must-not-inherit')
    bootstrap.write_text('''
import json, os, sys
config = json.loads(sys.stdin.readline())
try:
    os.fstat(config['fd'])
except OSError:
    inherited = False
else:
    inherited = True
print(json.dumps({'isolated': sys.flags.isolated, 'no_site': sys.flags.no_site,
 'no_bytecode': sys.flags.dont_write_bytecode, 'cwd': os.getcwd(),
 'env': dict(os.environ), 'inherited': inherited, 'session': os.getsid(0) == os.getpid()}))
''')
    try:
        with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=256) as child:
            assert all(not os.get_blocking(stream.fileno()) for stream in
                       (child.stdin, child.stdout, child.stderr))
            result, output = collect(child, json.dumps({'fd': marker}).encode() + b'\n')
            pid = child.pid
        assert result.returncode == 0 and not result.memory_limit, output
        data = json.loads(output['stdout'])
        assert data['isolated'] and data['no_site'] and data['no_bytecode'] and data['session']
        assert data['cwd'] == str(scratch.resolve())
        # libSystem may synthesize this UID/encoding entry during startup; it is
        # not a forwarded parent setting. All other child entries are fixed.
        synthesized = data['env'].pop('__CF_USER_TEXT_ENCODING', None)
        assert synthesized != 'must-not-inherit'
        assert data['env'] == {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C',
                               'HOME': str(scratch.resolve()), 'TMPDIR': str(scratch.resolve())}
        assert not data['inherited'] and output['stderr'] == b''
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    finally:
        os.close(marker)


@native
def test_bootstrap_must_be_inside_admitted_readonly_runtime(staged):
    bootstrap, scratch, policy = staged
    unsafe = scratch / 'unsafe.py'
    unsafe.write_text('raise AssertionError("must not run")')
    with pytest.raises(ValueError, match='runtime'):
        with spawn.spawn_bootstrap(policy=policy, bootstrap=unsafe, max_memory_mb=64):
            pytest.fail('writable bootstrap launched')


@native
def test_action_destroy_failure_after_spawn_kills_and_reaps_child(staged, monkeypatch):
    bootstrap, _, policy = staged
    bootstrap.write_text('import time\ntime.sleep(30)\n')
    library, query = spawn._load_api()
    pids = []
    class Proxy:
        def __getattr__(self, name):
            return getattr(library, name)
        def posix_spawn(self, pointer, *args):
            result = library.posix_spawn(pointer, *args)
            if result == 0:
                pids.append(ctypes.cast(pointer, ctypes.POINTER(ctypes.c_int))[0])
            return result
        def posix_spawn_file_actions_destroy(self, pointer):
            assert library.posix_spawn_file_actions_destroy(pointer) == 0
            return errno.EIO
    monkeypatch.setattr(spawn, '_load_api', lambda: (Proxy(), query))
    with pytest.raises(OSError) as caught:
        with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=256):
            pytest.fail('destroy failure yielded child')
    assert caught.value.errno == errno.EIO and len(pids) == 1
    with pytest.raises(ChildProcessError):
        os.waitpid(pids[0], os.WNOHANG)


@native
@pytest.mark.parametrize('interrupt', [KeyboardInterrupt(), SystemExit(3), RuntimeError('handoff')])
def test_interrupt_after_native_spawn_before_owner_assignment_is_reaped(staged, monkeypatch, interrupt):
    bootstrap, _, policy = staged
    bootstrap.write_text('import time\ntime.sleep(30)\n')
    library, query = spawn._load_api()
    pids = []
    class Proxy:
        def __getattr__(self, name):
            return getattr(library, name)
        def posix_spawn(self, pointer, *args):
            result = library.posix_spawn(pointer, *args)
            assert result == 0
            pids.append(ctypes.cast(pointer, ctypes.POINTER(ctypes.c_int))[0])
            raise interrupt
    monkeypatch.setattr(spawn, '_load_api', lambda: (Proxy(), query))
    try:
        with pytest.raises(type(interrupt)) as caught:
            with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=256):
                pytest.fail('interrupted handoff yielded child')
        assert caught.value is interrupt and len(pids) == 1
        with pytest.raises(ChildProcessError):
            os.waitpid(pids[0], os.WNOHANG)
    finally:
        # Keep the red regression bounded and never leave its fixture running.
        if pids:
            try:
                found, _ = os.waitpid(pids[0], os.WNOHANG)
            except ChildProcessError:
                pass
            else:
                if not found:
                    os.killpg(pids[0], signal.SIGKILL)
                    os.waitpid(pids[0], 0)


@native
@pytest.mark.parametrize('primary', [RuntimeError('body'), KeyboardInterrupt(), SystemExit(3)])
def test_context_body_failure_preserves_primary_and_reaps(staged, primary):
    bootstrap, _, policy = staged
    bootstrap.write_text('import time\ntime.sleep(30)\n')
    with pytest.raises(type(primary)) as caught:
        with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=256) as child:
            pid = child.pid
            raise primary
    assert caught.value is primary
    assert child.stdin.closed and child.stdout.closed and child.stderr.closed
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)


@native
def test_explicit_termination_is_not_reported_as_memory_death(staged):
    bootstrap, _, policy = staged
    bootstrap.write_text('import time\ntime.sleep(30)\n')
    with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=256) as child:
        child.terminate()
        result, output = collect(child)
        assert result.returncode == -signal.SIGKILL
        assert not result.memory_limit


@native
@pytest.mark.parametrize('limit', [32, 64, 256])
def test_capped_self_confined_bootstrap_has_confirmed_kernel_reason(staged, limit):
    bootstrap, scratch, policy = staged
    outside = scratch.parent / 'outside'
    outside.write_text('fixture')
    bootstrap.write_text(r'''
import ctypes, errno, json, os, sys
profile, parameters, outside, allowed = json.loads(sys.stdin.readline())
lib = ctypes.CDLL('/usr/lib/libsandbox.1.dylib')
apply = lib.sandbox_init_with_parameters
apply.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p),
                  ctypes.POINTER(ctypes.c_char_p)]
apply.restype = ctypes.c_int
flat = [value.encode() for pair in parameters for value in pair]
params = (ctypes.c_char_p * (len(flat) + 1))(*flat, None)
error = ctypes.c_char_p()
assert apply(profile.encode(), 0, params, ctypes.byref(error)) == 0, error.value
try:
    open(outside).read()
except OSError as exc:
    assert exc.errno in (errno.EPERM, errno.EACCES)
else:
    raise AssertionError('outside unexpectedly readable')
with open(allowed, 'w') as stream:
    stream.write('confined')
print('CONFINED', flush=True)
blocks = []
for index in range(96):
    block = bytearray(1024 * 1024)
    for offset in range(0, len(block), 4096):
        block[offset] = 1
    blocks.append(block)
    print(index + 1, flush=True)
print('COMPLETED', flush=True)
''')
    payload = json.dumps([policy.profile.text, policy.profile.parameters,
                          str(outside), str(scratch / 'allowed')]).encode() + b'\n'
    with spawn.spawn_bootstrap(policy=policy, bootstrap=bootstrap, max_memory_mb=limit) as child:
        result, output = collect(child, payload)
    assert output['stdout'].startswith(b'CONFINED\n'), output
    assert (scratch / 'allowed').read_text() == 'confined'
    assert outside.read_text() == 'fixture' and output['stderr'] == b''
    if limit == 256:
        assert result.returncode == 0 and not result.memory_limit
        assert output['stdout'].endswith(b'96\nCOMPLETED\n')
    else:
        assert result.returncode == -signal.SIGKILL and result.memory_limit
        assert (result.reason_namespace, result.reason_code) == (1, 7)
        assert b'COMPLETED' not in output['stdout']
