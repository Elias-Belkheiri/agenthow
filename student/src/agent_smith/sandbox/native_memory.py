"""Prepare fatal macOS spawn attributes; this does NOT verify RAM enforcement.

Trusted-parent seam only, not a launcher. A future caller must directly spawn the
fixed bootstrap while the attributes are alive, qualify actual enforcement, and
self-confine before accepting generated code. Exec transitions lost the budget in
local probes. The private direct-spawn ownership seam uses these attributes;
no public native session backend is enabled.

ABI source: XNU f6217f891ac0bb64f3d375211650a4c1ff8ca1ea,
libsyscall/wrappers/spawn/{spawn_private.h,posix_spawn.c}, and
bsd/sys/spawn_internal.h. The private API stores signed-int MiB limits.
"""

from contextlib import contextmanager
import ctypes
import errno
import platform
import sys
from typing import Iterator

_MAX_MEMORY_MIB = 1048576  # Same supported ceiling as SandboxConfig; fits C int.
_ACTIVE_FATAL = 0x04
_INACTIVE_FATAL = 0x08


class NativeMemoryError(OSError):
    """Native attribute setup/cleanup failed; never permission to fall back."""


def _load_api() -> ctypes.CDLL:
    # This is an ABI gate, NOT qualification of a macOS release or live budget.
    if (sys.platform != 'darwin' or platform.machine() != 'arm64'
            or ctypes.sizeof(ctypes.c_void_p) != 8
            or ctypes.sizeof(ctypes.c_short) != 2
            or ctypes.sizeof(ctypes.c_int) != 4):
        raise NativeMemoryError(errno.ENOTSUP, 'unsupported native memory ABI')
    try:
        library = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        init = library.posix_spawnattr_init
        setter = library.posix_spawnattr_setjetsam_ext
        destroy = library.posix_spawnattr_destroy
    except (OSError, AttributeError) as exc:
        raise NativeMemoryError(errno.ENOTSUP,
                                'native memory API unavailable') from exc
    pointer = ctypes.POINTER(ctypes.c_void_p)
    init.argtypes = destroy.argtypes = [pointer]
    setter.argtypes = [pointer, ctypes.c_short, ctypes.c_int,
                      ctypes.c_int, ctypes.c_int]
    init.restype = setter.restype = destroy.restype = ctypes.c_int
    return library


def _check(result: int, operation: str) -> None:
    # Spawn APIs return errno directly, not -1 plus thread-local errno.
    if result != 0:
        raise NativeMemoryError(result, operation + ' failed')


@contextmanager
def memory_spawn_attributes(max_memory_mb: int) -> Iterator[ctypes.c_void_p]:
    """Yield opaque spawn attributes for a worker physical-footprint MiB budget.

    Active and inactive states are both fatal, with default priority (-1).
    Includes the interpreter and threads; not RSS, aggregate-tree memory, or a
    zero-overshoot allocation ceiling. Success only prepares attributes, not proof
    of enforcement. Does not alter this process's memory policy or spawn anything.

    The trusted caller passes byref(handle) to direct posix_spawn, and must neither
    mutate nor retain the handle beyond the context. Cleanup clears the handle and
    reports failures. A cleanup failure during another exception is chained without
    replacing that original exception, including KeyboardInterrupt/SystemExit.
    """
    if type(max_memory_mb) is not int or not 1 <= max_memory_mb <= _MAX_MEMORY_MIB:
        raise ValueError('memory limit must be an integer MiB value in 1..1048576')
    library = _load_api()
    handle = ctypes.c_void_p()
    pointer = ctypes.byref(handle)
    _check(library.posix_spawnattr_init(pointer), 'posix_spawnattr_init')
    try:
        _check(library.posix_spawnattr_setjetsam_ext(
            pointer, _ACTIVE_FATAL | _INACTIVE_FATAL, -1,
            max_memory_mb, max_memory_mb), 'posix_spawnattr_setjetsam_ext')
        yield handle
    except BaseException as primary:
        try:
            _check(library.posix_spawnattr_destroy(pointer), 'posix_spawnattr_destroy')
        except BaseException as cleanup:
            raise primary from cleanup
        raise
    else:
        _check(library.posix_spawnattr_destroy(pointer), 'posix_spawnattr_destroy')
    finally:
        handle.value = None
