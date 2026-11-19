"""Fresh persistent-worker admission, not race-proof isolation or a launcher.

Only trusted parent code chooses roots and consumes snapshots. Revalidation
rescans all writable entries; a fingerprint never substitutes for admission.
No existing chat launch/approval behavior is changed by this module.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import stat

from .seatbelt import SeatbeltProfile, _compile_protections
from .workspace_policy import (
    SYSTEM_RUNTIME, WorkspacePolicy, _credential_path, _overlaps,
    _protected_path, _protection_closure, _root, _scan,
)

_PYTHON_BASE = r'''
(version 1)
(deny default)
; No process-fork/process-exec grants: self-confine without another exec.
(allow file-read* (literal "/"))
(allow file-read* file-map-executable
    (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib"))
(allow sysctl-read
    (sysctl-name "kern.ostype") (sysctl-name "kern.osrelease")
    (sysctl-name "kern.version") (sysctl-name "kern.hostname")
    (sysctl-name "hw.machine"))
(allow file-read* file-write-data (literal "/dev/null"))
(deny file-link)
'''


@dataclass(frozen=True)
class _Node:
    path: Path
    metadata: tuple[int, ...] | None
    birthtime: float | None = None
    link: str | None = None


@dataclass(frozen=True)
class _Authority:
    roles: tuple[tuple[str, tuple[Path, ...]], ...]
    nodes: tuple[_Node, ...]


@dataclass(frozen=True)
class PythonPolicy:
    """Immutable parent-owned launch evidence; not model-supplied authority."""

    requested_directories: tuple[Path, ...]
    requested_scratch: Path
    requested_runtime: tuple[Path, ...]
    writable_roots: tuple[Path, ...]
    scratch: Path
    runtime_roots: tuple[Path, ...]
    protected_unlinks: tuple[Path, ...]
    credential_targets: tuple[Path, ...]
    git_targets: tuple[Path, ...]
    authority: _Authority
    profile: SeatbeltProfile


def _identities(paths: set[Path], optional_missing: set[Path]) -> tuple[_Node, ...]:
    """Track critical spellings, resolved link targets and all their ancestry.

    Missing suffixes are explicit absence records, never permission to ignore
    indeterminate metadata. Do not include directory mtime/nlink or file contents.
    """
    pending = list(paths)
    seen: dict[Path, _Node] = {}
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path not in optional_missing:
                raise
            seen[path] = _Node(path, None)
        else:
            link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else None
            seen[path] = _Node(path, (info.st_dev, info.st_ino, info.st_mode,
                                     info.st_uid, info.st_gid),
                               getattr(info, 'st_birthtime', None), link)
            if link is not None:
                # Preserve lexical .. components too: directories consumed during
                # resolution must not disappear from the comparison evidence.
                target = path.parent / link
                pending.extend((target, target.resolve(strict=False)))
        pending.extend(path.parents)
    return tuple(seen[path] for path in sorted(seen))


def admit_python_policy(*, allowed_directories: tuple[Path, ...], scratch: Path,
                        runtime_roots: tuple[Path, ...]) -> PythonPolicy:
    """Fresh multi-root scan, identity evidence and parameterized no-exec policy.

    Ordinary writes remain permitted. Trusted runtime trees must stay immutable;
    this does not recursively hash runtime source or close filesystem races.
    """
    requested = tuple(Path(path).absolute() for path in allowed_directories)
    requested_scratch = Path(scratch).absolute()
    requested_runtime = tuple(Path(path).absolute() for path in runtime_roots)
    if len(requested) > 32 or len(requested_runtime) > 32:
        raise ValueError('Too many Python policy roots')
    try:
        writable = tuple(_root(path) for path in (*requested, requested_scratch))
        runtime = tuple(_root(path) for path in requested_runtime)
        home = Path.home().resolve(strict=True)
        known_credentials = tuple(home / relative for relative in (
            '.ssh', '.aws', '.azure', '.kube', '.netrc', '.config/gcloud', '.env',
        ))
        credential_roots = (*known_credentials, *(
            path.resolve(strict=False) for path in known_credentials
        ))
        for root in (*writable, *runtime):
            if _credential_path(root, directory=True) or any(
                _overlaps(root, credential) for credential in credential_roots
            ):
                raise ValueError('Sandbox root intersects a credential root')
        for index, root in enumerate(writable):
            if _protected_path(root, directory=True):
                raise ValueError('Writable root is protected')
            if any(_overlaps(root, other) for other in
                   (*writable[index + 1:], *runtime, *SYSTEM_RUNTIME)):
                raise ValueError('Writable roots overlap another authority root')
        for index, root in enumerate(runtime):
            if any(_overlaps(root, other) for other in runtime[index + 1:]):
                raise ValueError('Runtime roots overlap')
        protected = set(writable)
        credentials: set[Path] = set()
        git: set[Path] = set()
        nodes: dict[Path, os.stat_result] = {}
        children: dict[Path, list[Path]] = {}
        for root in writable:
            _scan(root, nodes, children)
        missing_targets: set[Path] = set()
        _protection_closure(writable, runtime, nodes, children,
                            protected, credentials, git, missing_targets)
        # Known host credentials need not exist. Record exactly the missing
        # spellings now, never turn arbitrary snapshot failures into absence.
        for path in credential_roots:
            for candidate in (path, *path.parents):
                try:
                    candidate.lstat()
                except FileNotFoundError:
                    missing_targets.add(candidate)
                else:
                    break
        protections = tuple(sorted(protected))
        credential_targets = tuple(sorted(credentials))
        git_targets = tuple(sorted(git))
        roles = (('writable', writable), ('runtime', runtime),
                 ('system_runtime', SYSTEM_RUNTIME),
                 ('protected_unlinks', protections),
                 ('credential_targets', credential_targets),
                 ('git_targets', git_targets),
                 ('known_credentials', credential_roots))
        critical = {path for _, paths in roles for path in paths}
        authority = _Authority(roles, _identities(critical, missing_targets))
        parameters: list[tuple[str, str]] = []
        text = _PYTHON_BASE
        for index, root in enumerate(writable):
            key = f'WRITABLE_{index}'
            parameters.append((key, str(root)))
            text += f'\n(allow file-read* file-write* (subpath (param "{key}")))\n'
        for index, root in enumerate(runtime):
            key = f'RUNTIME_{index}'
            parameters.append((key, str(root)))
            text += f'\n(allow file-read* file-map-executable (subpath (param "{key}")))\n'
        # Only denial fields are consumed by the shared renderer; chat retains
        # its own base grants, compiler and one-shot launch contract.
        denial_policy = WorkspacePolicy(writable[0], writable[-1], runtime,
                                        protections, credential_targets, git_targets)
        text += _compile_protections(denial_policy, parameters)
        return PythonPolicy(requested, requested_scratch, requested_runtime,
                            writable, writable[-1], runtime, protections,
                            credential_targets, git_targets, authority,
                            SeatbeltProfile(text, tuple(parameters)))
    except (OSError, RuntimeError) as exc:
        raise ValueError('Filesystem admission could not determine Python authority') from exc


def revalidate_python_policy(launch: PythonPolicy) -> None:
    """Rescan original requested spellings; drift requires fresh worker setup.

    Does not replace launch evidence, run/replay code, or restart a worker.
    The supervising backend must invalidate/clean up on any admission failure.
    """
    fresh = admit_python_policy(allowed_directories=launch.requested_directories,
                               scratch=launch.requested_scratch,
                               runtime_roots=launch.requested_runtime)
    if fresh.authority != launch.authority:
        raise ValueError('Python worker authority changed; fresh worker required')
