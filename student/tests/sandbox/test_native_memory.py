"""Attribute preparation only; even native success proves no live RAM budget."""

import ctypes
import errno
import platform
import sys

import pytest

from agent_smith.sandbox import native_memory as memory


class ForeignFunction:
    def __init__(self, action):
        self.action = action

    def __call__(self, *args):
        return self.action(*args)


class FakeSystem:
    def __init__(self, init_error=0, set_error=0, destroy_error=0):
        self.calls = []
        self.init_error = init_error
        self.set_error = set_error
        self.destroy_error = destroy_error
        self.posix_spawnattr_init = ForeignFunction(self.init)
        self.posix_spawnattr_setjetsam_ext = ForeignFunction(self.set_limit)
        self.posix_spawnattr_destroy = ForeignFunction(self.destroy)

    def init(self, pointer):
        self.calls.append('init')
        if not self.init_error:
            ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] = 1234
        return self.init_error

    def set_limit(self, pointer, flags, priority, active, inactive):
        assert ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] == 1234
        self.calls.append(('set', flags, priority, active, inactive))
        return self.set_error

    def destroy(self, pointer):
        assert ctypes.cast(pointer, ctypes.POINTER(ctypes.c_void_p))[0] == 1234
        self.calls.append('destroy')
        return self.destroy_error


@pytest.fixture
def foreign(monkeypatch):
    lib = FakeSystem()
    monkeypatch.setattr(memory.sys, 'platform', 'darwin')
    monkeypatch.setattr(memory.platform, 'machine', lambda: 'arm64')
    monkeypatch.setattr(memory.ctypes, 'CDLL', lambda path: lib)
    return lib


@pytest.mark.parametrize('limit', [1, 32, 512, 1048576])
def test_both_fatal_limits_use_mib_and_default_priority(foreign, limit):
    with memory.memory_spawn_attributes(limit) as handle:
        assert isinstance(handle, ctypes.c_void_p)
        assert handle.value == 1234
        assert foreign.calls == ['init', ('set', 0x0c, -1, limit, limit)]
    assert foreign.calls[-1] == 'destroy'
    assert handle.value is None  # no usable stale pointer after context exit


def test_binds_exact_c_signatures_before_initialization(foreign):
    def init(pointer):
        pointer_type = ctypes.POINTER(ctypes.c_void_p)
        for function in (foreign.posix_spawnattr_init,
                         foreign.posix_spawnattr_destroy):
            assert function.argtypes == [pointer_type]
            assert function.restype is ctypes.c_int
        setter = foreign.posix_spawnattr_setjetsam_ext
        assert setter.argtypes == [pointer_type, ctypes.c_short, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int]
        assert setter.restype is ctypes.c_int
        return FakeSystem.init(foreign, pointer)
    foreign.posix_spawnattr_init.action = init
    with memory.memory_spawn_attributes(64):
        pass


@pytest.mark.parametrize('value', [0, -1, True, False, '64', 1.5, None,
                                  1048577, 2**31, 2**64])
def test_invalid_limits_never_load_native_library(monkeypatch, value):
    def forbidden(*args, **kwargs):
        pytest.fail('invalid limit reached native loader')
    monkeypatch.setattr(memory.ctypes, 'CDLL', forbidden)
    with pytest.raises(ValueError, match='MiB'):
        with memory.memory_spawn_attributes(value):
            pytest.fail('invalid limit admitted')


@pytest.mark.parametrize('system,machine', [('linux', 'aarch64'),
                                           ('darwin', 'x86_64'),
                                           ('win32', 'arm64')])
def test_unsupported_platform_fails_before_loading(monkeypatch, system, machine):
    monkeypatch.setattr(memory.sys, 'platform', system)
    monkeypatch.setattr(memory.platform, 'machine', lambda: machine)
    def forbidden(*args, **kwargs):
        pytest.fail('unsupported platform reached native loader')
    monkeypatch.setattr(memory.ctypes, 'CDLL', forbidden)
    with pytest.raises(memory.NativeMemoryError, match='ABI'):
        with memory.memory_spawn_attributes(64):
            pytest.fail('unsupported platform admitted')


@pytest.mark.parametrize('ctype,size', [(ctypes.c_void_p, 4),
                                       (ctypes.c_short, 4), (ctypes.c_int, 8)])
def test_unexpected_abi_width_fails_closed(foreign, monkeypatch, ctype, size):
    original = ctypes.sizeof
    monkeypatch.setattr(memory.ctypes, 'sizeof',
                        lambda value: size if value is ctype else original(value))
    with pytest.raises(memory.NativeMemoryError, match='ABI'):
        with memory.memory_spawn_attributes(64):
            pytest.fail('unknown ABI admitted')
    assert foreign.calls == []


@pytest.mark.parametrize('symbol', ['posix_spawnattr_init',
                                    'posix_spawnattr_setjetsam_ext',
                                    'posix_spawnattr_destroy'])
def test_missing_symbols_fail_before_allocating(foreign, symbol):
    delattr(foreign, symbol)
    with pytest.raises(memory.NativeMemoryError, match='unavailable'):
        with memory.memory_spawn_attributes(64):
            pytest.fail('missing symbol admitted')
    assert foreign.calls == []


def test_load_failure_is_explicit(foreign, monkeypatch):
    def unavailable(path):
        assert path == '/usr/lib/libSystem.B.dylib'
        raise OSError('not available')
    monkeypatch.setattr(memory.ctypes, 'CDLL', unavailable)
    with pytest.raises(memory.NativeMemoryError, match='unavailable'):
        with memory.memory_spawn_attributes(64):
            pytest.fail('load failure admitted')
    assert foreign.calls == []


def test_init_failure_uses_returned_errno_and_does_not_destroy(foreign):
    foreign.init_error = errno.ENOMEM
    ctypes.set_errno(errno.EACCES)
    with pytest.raises(memory.NativeMemoryError) as caught:
        with memory.memory_spawn_attributes(64):
            pytest.fail('failed initialization admitted')
    assert caught.value.errno == errno.ENOMEM
    assert 'init' in str(caught.value)
    assert foreign.calls == ['init']


def test_set_failure_destroys_and_never_yields(foreign):
    foreign.set_error = errno.EINVAL
    with pytest.raises(memory.NativeMemoryError) as caught:
        with memory.memory_spawn_attributes(64):
            pytest.fail('failed limits admitted')
    assert caught.value.errno == errno.EINVAL
    assert 'setjetsam' in str(caught.value)
    assert foreign.calls == ['init', ('set', 12, -1, 64, 64), 'destroy']


def test_destroy_failure_is_reported(foreign):
    foreign.destroy_error = errno.EIO
    with pytest.raises(memory.NativeMemoryError) as caught:
        with memory.memory_spawn_attributes(64) as handle:
            pass
    assert caught.value.errno == errno.EIO
    assert 'destroy' in str(caught.value)
    assert handle.value is None
    assert foreign.calls[-1] == 'destroy'


@pytest.mark.parametrize('failure', [RuntimeError('body failed'),
                                     KeyboardInterrupt(), SystemExit(3)])
@pytest.mark.parametrize('cleanup_error', [0, errno.EIO])
def test_cleanup_preserves_primary_exception(foreign, failure, cleanup_error):
    foreign.destroy_error = cleanup_error
    with pytest.raises(type(failure)) as caught:
        with memory.memory_spawn_attributes(64) as handle:
            raise failure
    assert caught.value is failure
    assert foreign.calls[-1] == 'destroy'
    assert handle.value is None
    if cleanup_error:
        assert isinstance(caught.value.__cause__, memory.NativeMemoryError)
        assert caught.value.__cause__.errno == cleanup_error


def test_set_and_destroy_failure_preserves_setup_error(foreign):
    foreign.set_error = errno.EINVAL
    foreign.destroy_error = errno.EIO
    with pytest.raises(memory.NativeMemoryError) as caught:
        with memory.memory_spawn_attributes(64):
            pytest.fail('failed setup admitted')
    assert caught.value.errno == errno.EINVAL
    assert caught.value.__cause__.errno == errno.EIO
    assert foreign.calls[-1] == 'destroy'


def test_contexts_have_independent_lifetimes(foreign):
    with memory.memory_spawn_attributes(32) as first:
        with memory.memory_spawn_attributes(64) as second:
            assert first is not second
        assert first.value == 1234
        assert second.value is None
    assert first.value is None
    assert foreign.calls.count('destroy') == 2


@pytest.mark.skipif(sys.platform != 'darwin' or platform.machine() != 'arm64',
                    reason='native Darwin arm64 attributes only')
def test_native_attribute_api_smoke_without_spawning():
    # This changes no limit on the parent and launches no child. NOT enforcement.
    with memory.memory_spawn_attributes(64) as handle:
        assert handle.value is not None
    assert handle.value is None
