"""Private, inactive MBPP startup DATA; no task lookup or source execution.

JSON v1 has exactly version, task_id, test_imports, test_list, sandbox and
task_deadline. IDs are positive signed64 integers. The deadline is absolute
same-host monotonic time, not checked
against a clock here. Sandbox settings are a detached validated snapshot, not
proof of native qualification. Canonical sources share max_code_bytes with the
future candidate and the native codec's 256 KiB aggregate ceiling.

Paths are trusted operator inputs: absolute, lexically canonical spellings.
Only the containing directory's ANCESTRY is resolved (e.g. Darwin /var aliases);
its final component and the file are always opened nofollow. Existing final
directories must be current-uid 0700; files current-uid regular 0600, single-link,
non-dataless. No ACL verification, race-proof hostile-host isolation, filesystem
stall deadline or full descendant containment is claimed. Ancestors and host
cooperation remain trusted. Errors omit paths and input contents.

Caller creates/owns the directory and retains it until future server cleanup is
confirmed. These helpers neither create directories nor manage server lifetime.
Writing exclusively creates mbpp-tests.json; no replacement or auto deletion of
published configuration. This public-test format is NOT a credential store.
"""

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import stat

from agent_smith.sandbox.config import SandboxConfig
from agent_smith.sandbox.protocol import _check_json, _identifier, _integer, _unique
from agent_smith.sandbox.test_protocol import (
    MAX_IMPORTS, MAX_TESTS, validate_test_request,
)

MAX_SERVER_CONFIG_BYTES = 2 * 1024 * 1024
SERVER_CONFIG_BASENAME = 'mbpp-tests.json'
_FIELDS = {'version', 'task_id', 'test_imports', 'test_list', 'sandbox', 'task_deadline'}
_DATALESS = getattr(stat, 'SF_DATALESS', 0x40000000)


def _encode(data: dict) -> bytes:
    # Call only after source/config structural validation. A chunk is at most
    # one bounded string's escaped representation, never a shared-list expansion.
    encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, separators=(',', ':'))
    chunks = []
    remaining = MAX_SERVER_CONFIG_BYTES
    for chunk in encoder.iterencode(data):
        encoded = chunk.encode('ascii')
        remaining -= len(encoded)
        if remaining < 0:
            raise ValueError('Server configuration exceeds size limit.')
        chunks.append(encoded)
    return b''.join(chunks)


def _sandbox_data(value: SandboxConfig | dict) -> dict:
    if type(value) is SandboxConfig:
        # Include unexpected mutation, rather than trusting a previously validated
        # mutable model or silently dropping an extra __dict__ entry on model_dump.
        value = dict(value.__dict__)
    if type(value) is not dict:
        raise ValueError('Invalid sandbox settings.')
    try:
        _check_json(value)
        checked = SandboxConfig.model_validate(value)
    except ValueError:
        raise ValueError('Invalid sandbox settings.') from None
    if checked.allowed_directories or not 32 <= checked.max_memory_mb <= 512:
        raise ValueError('Native tests require private roots and supported memory settings.')
    return checked.model_dump()


def _deadline(value: object) -> None:
    if type(value) is int:
        _identifier(value)  # Also prevents giant-int float conversion/OverflowError.
    elif type(value) is not float or not math.isfinite(value) or value <= 0:
        raise ValueError('Expected finite positive same-host absolute deadline.')


@dataclass(frozen=True, init=False)
class MBPPServerConfig:
    """Immutable startup snapshot; sandbox/as_dict access always decodes copies.

    Lists or tuples of source strings are accepted and copied; no arbitrary
    iterables or caller objects are retained. Construction has no filesystem,
    clock, launch, provider, network, import-of-source or execution operations.
    """

    version: int
    task_id: int
    test_imports: tuple[str, ...] = field(repr=False)
    test_list: tuple[str, ...] = field(repr=False)
    task_deadline: int | float
    _sandbox_json: bytes = field(repr=False)

    def __init__(self, *, task_id: int, test_imports: list[str] | tuple[str, ...],
                 test_list: list[str] | tuple[str, ...], sandbox: SandboxConfig | dict,
                 task_deadline: int | float, version: int = 1):
        if type(version) is not int or version != 1:
            raise ValueError('Unsupported server configuration version.')
        _identifier(task_id)
        _deadline(task_deadline)
        for values, maximum in ((test_imports, MAX_IMPORTS), (test_list, MAX_TESTS)):
            if type(values) not in (list, tuple) or len(values) > maximum:
                raise ValueError('Invalid canonical source list or count.')
        job = validate_test_request(dict(version=1, id=task_id, op='run_tests',
            candidate_code='', test_imports=list(test_imports), test_list=list(test_list)))
        # Source count/string/aggregate checks precede any serialization, even of
        # settings. Candidates will have to fit the REMAINING combined budget.
        sandbox_data = _sandbox_data(sandbox)
        if sum(len(text.encode('utf-8')) for values in (job.test_imports, job.test_list)
               for text in values) > sandbox_data['max_code_bytes']:
            raise ValueError('Canonical sources exceed configured combined source budget.')
        object.__setattr__(self, 'version', version)
        object.__setattr__(self, 'task_id', task_id)
        object.__setattr__(self, 'test_imports', job.test_imports)
        object.__setattr__(self, 'test_list', job.test_list)
        object.__setattr__(self, 'task_deadline', task_deadline)
        object.__setattr__(self, '_sandbox_json', _encode(sandbox_data))
        _encode(self.as_dict())  # Include escaping and settings overhead in file cap.

    @property
    def sandbox(self) -> SandboxConfig:
        return SandboxConfig.model_validate(json.loads(self._sandbox_json))

    def as_dict(self) -> dict:
        return dict(version=self.version, task_id=self.task_id,
                    test_imports=list(self.test_imports), test_list=list(self.test_list),
                    sandbox=json.loads(self._sandbox_json), task_deadline=self.task_deadline)


def _float_token(text: str) -> float:
    if len(text) > 1029 or sum('0' <= char <= '9' for char in text) > 1024:
        raise ValueError('Configuration number exceeds limit.')
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('Configuration numbers must be finite.')
    return value


def _reject_constant(text: str) -> None:
    raise ValueError('Configuration numbers must be finite.')


def _check_structure(text: str) -> None:
    # Count containers, scalar values AND object keys before json.loads allocates
    # them. This is only resource preflight; the JSON parser still owns syntax.
    depth = nodes = 0
    quoted = escaped = primitive = False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                quoted = False
            continue
        if primitive:
            if char not in ' \t\r\n,]}:':
                continue
            primitive = False
        if char in ' \t\r\n,:':
            continue
        if char in ']}':
            depth -= 1
            continue
        nodes += 1
        if nodes > 8192 or depth > 32:
            raise ValueError('Configuration structure exceeds limits.')
        if char == '"':
            quoted = True
        elif char in '[{':
            depth += 1
        else:
            primitive = True


def _decode(payload: bytes) -> MBPPServerConfig:
    try:
        text = payload.decode('utf-8')
        _check_structure(text)
        data = json.loads(text, object_pairs_hook=_unique, parse_int=_integer,
                          parse_float=_float_token, parse_constant=_reject_constant)
        if type(data) is not dict or set(data) != _FIELDS:
            raise ValueError('Unexpected configuration fields.')
        # The sole native-JSON extension is the finite deadline float. All other
        # values preserve native depth32/nodes8192/int64/UTF-8 constraints.
        _check_json(data | {'task_deadline': None})
        _deadline(data['task_deadline'])
        return MBPPServerConfig(**data)
    except (ValueError, RecursionError):
        raise ValueError('Invalid private server configuration data.') from None


def _absolute_path(value: str | Path) -> Path:
    raw = os.fspath(value)
    if type(raw) is not str:
        raise ValueError('Expected canonical absolute configuration path.')
    path = Path(raw)
    if (not path.is_absolute() or raw != str(path) or '..' in path.parts
            or raw.startswith('//') or '\x00' in raw or path == Path('/')):
        raise ValueError('Expected canonical absolute configuration path.')
    return path


def _metadata(info: os.stat_result, *, directory: bool) -> None:
    correct_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (not correct_type or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
            or (not directory and info.st_nlink != 1) or getattr(info, 'st_flags', 0) & _DATALESS):
        raise PermissionError('Private server configuration metadata refused.')


def _identity(info: os.stat_result) -> tuple:
    # atime is deliberately absent: our own reads can update it.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            getattr(info, 'st_flags', 0))


def _open_directory(path: Path) -> tuple[int, Path]:
    # Preserve final basename so resolving Darwin aliases cannot conceal a final
    # directory symlink. Ancestors are explicitly trusted under this local API.
    try:
        parent = path.parent.resolve(strict=True)
    except RuntimeError:
        # Python 3.10 pathlib reports symlink loops with the operator path.
        raise OSError('Private server configuration I/O failed.') from None
    path = parent / path.name
    before = os.stat(path, follow_symlinks=False)
    _metadata(before, directory=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        after = os.fstat(fd)
        _metadata(after, directory=True)
        if _identity(before) != _identity(after):
            raise PermissionError('Private configuration directory changed.')
    except BaseException:
        _close_descriptors(fd, preserve_primary=True)
        raise
    return fd, path


def _file_info(directory_fd: int, basename: str) -> os.stat_result:
    info = os.stat(basename, dir_fd=directory_fd, follow_symlinks=False)
    _metadata(info, directory=False)
    return info


def _size(info: os.stat_result) -> None:
    if not 0 <= info.st_size <= MAX_SERVER_CONFIG_BYTES:
        raise ValueError('Server configuration exceeds size limit.')


def _redacted_os_error(exc: OSError) -> OSError:
    if isinstance(exc, FileNotFoundError):
        return FileNotFoundError('Private server configuration is missing.')
    if isinstance(exc, FileExistsError):
        return FileExistsError('Private server configuration already exists.')
    if isinstance(exc, PermissionError):
        return PermissionError('Private server configuration access refused.')
    return OSError('Private server configuration I/O failed.')


def _close_descriptors(*descriptors: int | None, preserve_primary: bool = False) -> None:
    failure = None
    for fd in descriptors:
        if fd is not None:
            try:
                os.close(fd)
            except BaseException as exc:
                failure = failure or exc
    if failure is not None and not preserve_primary:
        if isinstance(failure, OSError):
            raise _redacted_os_error(failure) from None
        raise failure


def load_server_config(path: str | Path) -> MBPPServerConfig:
    """Bounded nofollow read and validation as data; never executes test strings.

    Missing files raise redacted FileNotFoundError, unsafe metadata PermissionError,
    other filesystem failures OSError, invalid/oversized data ValueError.
    """
    path = _absolute_path(path)
    directory_fd = fd = None
    completed = False
    try:
        directory_fd, _ = _open_directory(path.parent)
        before = _file_info(directory_fd, path.name)  # Refuse placeholders before open.
        _size(before)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     dir_fd=directory_fd)
        opened = os.fstat(fd)
        _metadata(opened, directory=False)
        _size(opened)
        if _identity(before) != _identity(opened):
            raise PermissionError('Private server configuration changed before reading.')
        payload = bytearray()
        while len(payload) <= MAX_SERVER_CONFIG_BYTES:
            chunk = os.read(fd, min(65536, MAX_SERVER_CONFIG_BYTES + 1 - len(payload)))
            if not chunk:
                break
            payload.extend(chunk)
        if len(payload) > MAX_SERVER_CONFIG_BYTES:
            raise ValueError('Server configuration exceeds size limit.')
        after = os.fstat(fd)
        _metadata(after, directory=False)
        linked = _file_info(directory_fd, path.name)
        if (_identity(opened) != _identity(after) or _identity(after) != _identity(linked)
                or len(payload) != after.st_size):
            raise PermissionError('Private server configuration changed while reading.')
        config = _decode(bytes(payload))
        completed = True
        return config
    except OSError as exc:
        raise _redacted_os_error(exc) from None
    finally:
        _close_descriptors(fd, directory_fd, preserve_primary=not completed)


def _remove_partial(directory_fd: int, fd: int) -> None:
    # Cooperating-host cleanup, not an atomic compare-and-unlink guarantee.
    try:
        owned = os.fstat(fd)
        linked = os.stat(SERVER_CONFIG_BASENAME, dir_fd=directory_fd, follow_symlinks=False)
        if (owned.st_dev, owned.st_ino) == (linked.st_dev, linked.st_ino):
            os.unlink(SERVER_CONFIG_BASENAME, dir_fd=directory_fd)
    except OSError:
        pass  # Best-effort removal only; the original failure remains primary.


def write_server_config(config: MBPPServerConfig, private_directory: str | Path) -> Path:
    """Exclusively publish a fixed basename into an already-owned 0700 directory.

    Serialization and validation finish BEFORE opening/creating a file. No user
    file is overwritten, directory modes changed or directory lifetime assumed.
    Failure removes only an owned partial inode when its name still matches.
    """
    if type(config) is not MBPPServerConfig:
        raise ValueError('Expected validated MBPP server configuration.')
    # Revalidate source shapes/counts before materializing public decoded lists.
    checked = MBPPServerConfig(version=config.version, task_id=config.task_id,
        test_imports=config.test_imports, test_list=config.test_list,
        sandbox=json.loads(config._sandbox_json), task_deadline=config.task_deadline)
    payload = _encode(checked.as_dict())
    path = _absolute_path(private_directory)
    directory_fd = fd = None
    published = False
    try:
        directory_fd, path = _open_directory(path)
        fd = os.open(SERVER_CONFIG_BASENAME,
                     os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=directory_fd)
        os.fchmod(fd, 0o600)  # Correct a restrictive umask before ANY bytes are written.
        _metadata(os.fstat(fd), directory=False)
        view = memoryview(payload)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise OSError('Configuration write made no progress.')
            view = view[count:]
        after = os.fstat(fd)
        _metadata(after, directory=False)
        if (after.st_size != len(payload)
                or _identity(after) != _identity(_file_info(directory_fd, SERVER_CONFIG_BASENAME))):
            raise PermissionError('Private server configuration changed while writing.')
        published = True
        return path / SERVER_CONFIG_BASENAME
    except OSError as exc:
        raise _redacted_os_error(exc) from None
    finally:
        try:
            if fd is not None and not published:
                _remove_partial(directory_fd, fd)
        finally:
            _close_descriptors(fd, directory_fd, preserve_primary=not published)
