"""Parent-owned fixed-source bootstrap staging; no child or user-code launch.

Caller must close any child before leaving this context. Cleanup is best-effort,
not proof of descendant quiescence; trusted host cooperation remains required.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import shutil
import stat
import sys
import tempfile
from typing import Iterator

from .bootstrap_protocol import validate_confined, validate_setup
from .python_policy import PythonPolicy, admit_python_policy
from .workspace_policy import SYSTEM_RUNTIME, _overlaps

_SOURCE_DIR = Path(__file__).resolve().parent
_SOURCES = ('protocol.py', 'bootstrap_protocol.py', 'python_bootstrap.py', 'memory_probe.py',
            'python_worker.py', 'final_answer.py', 'test_worker.py', 'test_protocol.py')
MAX_SOURCE_BYTES = 65536
CANARY_BYTES = b'agenthoe-outside-canary-v1'


def _read_source(path: Path) -> bytes:
    metadata = path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or getattr(metadata, 'st_flags', 0) & getattr(stat, 'SF_DATALESS', 0x40000000)):
        raise ValueError('bootstrap source is not available regular trusted source')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('bootstrap source is not regular')
        data = stream.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError('bootstrap source exceeds limit')
    return data


def _read_fixture(path: Path) -> bytes:
    # Only fixed parent-selected fixture paths. Pin the final parent without
    # following a replacement symlink, then refuse linked/nonregular/large data.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                     dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 64:
                raise ValueError('invalid confinement fixture')
            return stream.read(65)
    finally:
        os.close(directory)


@dataclass(frozen=True)
class StagedBootstrap:
    runtime: Path
    bootstrap: Path
    policy: PythonPolicy
    outside: Path
    control: Path
    nonce: str

    def setup_message(self) -> dict:
        return validate_setup({'version': 1, 'type': 'setup', 'nonce': self.nonce,
            'profile': self.policy.profile.text,
            'parameters': [list(pair) for pair in self.policy.profile.parameters],
            'outside': str(self.outside), 'control': str(self.control)})

    def verify_confined(self, message: dict) -> None:
        """Startup probe evidence only; never READY or a memory-enforcement claim."""
        validate_confined(message, self.nonce)
        if (_read_fixture(self.outside) != CANARY_BYTES
                or _read_fixture(self.control) != self.nonce.encode('ascii')):
            raise ValueError('confinement fixture mismatch')


def _cleanup(owned: list[Path], runtime: Path | None) -> None:
    failure = None
    if runtime is not None:
        for directory in (runtime, runtime / 'agent_smith', runtime / 'agent_smith/sandbox'):
            try:
                if stat.S_ISDIR(directory.lstat().st_mode):
                    os.chmod(directory, 0o700, follow_symlinks=False)
            except FileNotFoundError:
                pass
            except BaseException as exc:
                if failure is None:
                    failure = exc
    for directory in reversed(owned):
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except BaseException as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure


@contextmanager
def stage_bootstrap(*, allowed_directories: tuple[Path, ...], scratch: Path) -> Iterator[StagedBootstrap]:
    """Freeze only whitelisted stdlib source outside writable authority.

    This does not spawn, accept generated Python or establish qualified readiness.
    Directory permissions complement (not replace) the dedicated Seatbelt policy.
    Same-user malicious host mutation and filesystem stalls remain out of scope.
    """
    requested = tuple(Path(path) for path in allowed_directories)
    installation = Path(sys.base_prefix).resolve(strict=True)
    interpreter = Path(sys.executable).resolve(strict=True)
    if not interpreter.is_relative_to(installation):
        raise ValueError('interpreter outside its installation')
    initial = admit_python_policy(allowed_directories=requested, scratch=scratch,
                                 runtime_roots=(installation,))
    owned: list[Path] = []
    runtime = None
    try:
        raw = Path(tempfile.mkdtemp(prefix='python-runtime-'))
        owned.append(raw)
        runtime = raw.resolve(strict=True)
        # Check separation BEFORE copying source; preserve original scratch
        # spelling so later admission detects a retargeted configured alias.
        policy = admit_python_policy(allowed_directories=requested, scratch=scratch,
                                     runtime_roots=(installation, runtime))
        package = runtime / 'agent_smith'
        sandbox = package / 'sandbox'
        package.mkdir(mode=0o700)
        sandbox.mkdir(mode=0o700)
        for directory in (package, sandbox):
            (directory / '__init__.py').write_bytes(b'')
        for name in _SOURCES:
            (sandbox / name).write_bytes(_read_source(_SOURCE_DIR / name))
        for directory in (package, sandbox):
            for file in directory.iterdir():
                if file.is_file():
                    file.chmod(0o400)
        for directory in (sandbox, package, runtime):
            directory.chmod(0o500)
        raw = Path(tempfile.mkdtemp(prefix='python-canary-', dir=runtime.parent))
        owned.append(raw)
        outside_dir = raw.resolve(strict=True)
        if any(_overlaps(outside_dir, root) for root in
               (*policy.writable_roots, *policy.runtime_roots, *SYSTEM_RUNTIME)):
            raise ValueError('outside canary overlaps admitted authority')
        outside = outside_dir / 'canary'
        outside.write_bytes(CANARY_BYTES)
        outside.chmod(0o600)
        raw = Path(tempfile.mkdtemp(prefix='python-control-', dir=initial.scratch))
        owned.append(raw)
        control = raw.resolve(strict=True) / 'control'
        policy = admit_python_policy(allowed_directories=requested, scratch=scratch,
                                     runtime_roots=(installation, runtime))
        staged = StagedBootstrap(runtime, sandbox / 'python_bootstrap.py', policy,
                                 outside, control, secrets.token_hex(16))
        staged.setup_message()  # Refuse oversized policies before launch/yield.
        yield staged
    except BaseException as primary:
        try:
            _cleanup(owned, runtime)
        except BaseException as cleanup:
            raise primary from cleanup
        raise
    else:
        _cleanup(owned, runtime)
