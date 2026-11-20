"""Fresh authority admission and fixed native probes; no generated execution."""

from dataclasses import FrozenInstanceError
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

import pytest

from agent_smith.sandbox.python_policy import (
    admit_python_policy, revalidate_python_policy,
)
from agent_smith.sandbox.seatbelt import build_seatbelt_profile


@pytest.fixture
def roots(tmp_path, monkeypatch):
    paths = tuple(tmp_path / name for name in ('first', 'second', 'scratch', 'runtime', 'home'))
    for path in paths:
        path.mkdir()
    monkeypatch.setattr(Path, 'home', classmethod(lambda cls: paths[4]))
    return paths


def admit(roots, **changes):
    options = dict(allowed_directories=roots[:2], scratch=roots[2],
                   runtime_roots=(roots[3],))
    options.update(changes)
    return admit_python_policy(**options)


def test_immutable_multiple_roots_and_parameterized_no_process_profile(roots):
    (roots[0] / '.git').mkdir()
    policy = admit(roots)
    assert policy.writable_roots == tuple(path.resolve() for path in roots[:3])
    assert policy.runtime_roots == (roots[3].resolve(),)
    assert '(deny default)' in policy.profile.text
    assert '(allow process-fork)' not in policy.profile.text
    assert '(allow process-exec)' not in policy.profile.text
    assert '(deny file-link)' in policy.profile.text
    assert 'file-write-unlink' in policy.profile.text
    for path in roots[:4]:
        assert str(path) not in policy.profile.text
        assert str(path.resolve()) in dict(policy.profile.parameters).values()
    with pytest.raises(FrozenInstanceError):
        policy.scratch = roots[0]
    assert revalidate_python_policy(policy) is None


def test_zero_configured_directories_only_grants_private_scratch(roots):
    policy = admit(roots, allowed_directories=())
    assert policy.writable_roots == (roots[2].resolve(),)
    assert str(roots[0]) not in dict(policy.profile.parameters).values()
    revalidate_python_policy(policy)


def test_ordinary_writes_new_directories_and_file_replacement_keep_authority(roots):
    path = roots[0] / 'ordinary'
    path.write_text('before')
    policy = admit(roots)
    path.rename(roots[0] / 'previous')
    path.write_text('after')
    (roots[1] / 'new-directory').mkdir()
    (roots[2] / 'scratch-output').write_text('output')
    revalidate_python_policy(policy)
    assert admit(roots).authority == policy.authority


@pytest.mark.parametrize('index', [0, 1, 2, 3])
def test_same_spelling_root_replacement_requires_restart(roots, index):
    policy = admit(roots)
    root = roots[index]
    root.rename(root.with_name(root.name + '-previous'))
    root.mkdir()
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_root_alias_is_resolved_afresh(roots):
    alias = roots[0].parent / 'alias'
    alias.symlink_to(roots[0], target_is_directory=True)
    policy = admit(roots, allowed_directories=(alias,))
    alias.unlink()
    alias.symlink_to(roots[1], target_is_directory=True)
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_same_path_protected_target_replacement_requires_restart(roots):
    target = roots[1] / 'ordinary-secret'
    target.write_text('fixture')
    (roots[0] / '.env').symlink_to(target)
    policy = admit(roots)
    target.rename(roots[1] / 'previous-secret')
    target.write_text('replacement')
    assert admit(roots).profile == policy.profile  # text equality is insufficient
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_protected_alias_across_roots_tracks_target(roots):
    directory = roots[1] / 'private-fixture'
    directory.mkdir()
    (roots[0] / '.ssh').symlink_to(directory, target_is_directory=True)
    policy = admit(roots)
    assert directory in policy.credential_targets
    (directory / 'added').write_text('fixture')
    revalidate_python_policy(policy)  # regular children need no new path grants
    (directory / 'nested').mkdir()
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_external_regular_target_and_ancestor_identities_are_tracked(roots):
    directory = roots[0].parent / 'outside'
    directory.mkdir()
    target = directory / 'fixture'
    target.write_text('fixture')
    (roots[0] / '.env').symlink_to(target)
    policy = admit(roots)
    directory.rename(directory.with_name('outside-previous'))
    directory.mkdir()
    target.write_text('fixture')
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_external_protected_link_chain_replacement_is_detected(roots):
    target = roots[0].parent / 'external-fixture'
    target.write_text('fixture')
    middle = roots[0].parent / 'middle-link'
    middle.symlink_to(target)
    (roots[0] / '.env').symlink_to(middle)
    policy = admit(roots)
    middle.rename(middle.with_name('previous-link'))
    middle.symlink_to(target)
    assert admit(roots).profile == policy.profile
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_new_known_host_credential_identity_is_detected(roots):
    policy = admit(roots)
    (roots[4] / '.ssh').mkdir()
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_admission_drift_stops_session_before_any_second_exchange(roots):
    from agent_smith.sandbox.protocol import SandboxExecution
    from agent_smith.sandbox.session import SandboxSession, SessionState
    launch = admit(roots)
    class Backend:
        exchanges = 0
        closed = False
        def start(self, *, timeout_seconds=30):
            pass  # lifecycle seam only; no native/default backend is enabled
        def admit(self):
            revalidate_python_policy(launch)
        def exchange(self, request, *, timeout_seconds):
            self.exchanges += 1
            return SandboxExecution('completed')
        def close(self):
            self.closed = True
    backend = Backend()
    session = SandboxSession(lambda: backend)
    assert session.execute('source as data').status == 'completed'
    roots[0].rename(roots[0].with_name('previous-root'))
    roots[0].mkdir()
    failed = session.execute('must not be sent')
    assert failed.status == 'setup_error' and failed.state_lost
    assert backend.exchanges == 1 and backend.closed
    assert session.state is SessionState.DEAD


def test_new_protected_directory_requires_new_profile(roots):
    policy = admit(roots)
    (roots[1] / '.ssh').mkdir()
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


def test_missing_protected_suffix_appearance_is_not_silently_admitted(roots):
    config = roots[1] / 'config-target'
    config.mkdir()
    (roots[0] / '.config').symlink_to(config, target_is_directory=True)
    policy = admit(roots)
    revalidate_python_policy(policy)
    (config / 'gcloud').mkdir()
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


@pytest.mark.parametrize('which', ['root', 'protected'])
def test_critical_node_disappearing_during_snapshot_is_not_optional(roots, monkeypatch, which):
    from agent_smith.sandbox import python_policy
    target = roots[1] / 'secret-fixture'
    target.write_text('fixture')
    (roots[0] / '.env').symlink_to(target)
    original = python_policy._identities
    def disappear(*args, **kwargs):
        path = roots[0] if which == 'root' else target
        path.rename(path.with_name(path.name + '-previous'))
        return original(*args, **kwargs)
    monkeypatch.setattr(python_policy, '_identities', disappear)
    with pytest.raises(ValueError, match='admission'):
        admit(roots)


def test_critical_permission_change_requires_restart(roots):
    policy = admit(roots)
    roots[1].chmod(0o700 if roots[1].stat().st_mode & 0o777 != 0o700 else 0o755)
    with pytest.raises(ValueError, match='authority changed'):
        revalidate_python_policy(policy)


@pytest.mark.parametrize('index', [0, 1, 2])
def test_every_writable_root_is_rescanned_for_hardlinks(roots, index):
    policy = admit(roots)
    source = roots[index] / '.hidden'
    source.write_text('fixture')
    os.link(source, roots[3] / 'alias')
    with pytest.raises(ValueError, match='hardlink'):
        revalidate_python_policy(policy)


@pytest.mark.parametrize('failure', ['scan', 'critical-metadata'])
def test_indeterminate_metadata_refuses_revalidation(roots, monkeypatch, failure):
    policy = admit(roots)
    def fail(*args, **kwargs):
        raise PermissionError('fixture')
    if failure == 'scan':
        monkeypatch.setattr(os, 'scandir', fail)
    else:
        original = Path.lstat
        def lstat(path, *args, **kwargs):
            if path == roots[0].parent:
                return fail()
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'lstat', lstat)
    with pytest.raises(ValueError, match='admission'):
        revalidate_python_policy(policy)


@pytest.mark.parametrize('kind', ['missing', 'broad', 'nested', 'runtime',
                                  'credential', 'duplicate', 'scratch-overlap'])
def test_unsafe_roots_are_refused(roots, kind):
    choices = {
        'missing': (roots[0] / 'absent',),
        'broad': (Path('/'),),
        'nested': (roots[0], roots[0] / 'nested'),
        'runtime': (roots[3],),
        'credential': (roots[4] / '.ssh',),
        'duplicate': (roots[0], roots[0]),
        'scratch-overlap': (roots[2],),
    }
    (roots[0] / 'nested').mkdir()
    (roots[4] / '.ssh').mkdir()
    with pytest.raises(ValueError):
        admit(roots, allowed_directories=choices[kind])


def test_external_protected_directory_alias_is_refused(roots):
    outside = roots[0].parent / 'outside'
    outside.mkdir()
    (roots[0] / '.ssh').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='outside scanned'):
        admit(roots)


def test_chat_keeps_process_grants_and_original_rendering(roots):
    from agent_smith.sandbox.seatbelt import _compile_policy
    from agent_smith.sandbox.workspace_policy import admit_workspace
    args = dict(workspace=roots[0], scratch=roots[2], runtime_roots=(roots[3],))
    profile = build_seatbelt_profile(**args)
    assert profile == _compile_policy(admit_workspace(**args))
    # Frozen from the pre-extraction compiler at 34284de (no host paths in text).
    assert hashlib.sha256(profile.text.encode()).hexdigest() == (
        'a429e850ccbcd31f4aebf1f56afee9a735b8cb0377ecf480c9fe179b197391fd'
    )
    assert '(allow process-fork)' in profile.text
    assert '(allow process-exec)' in profile.text


@pytest.mark.skipif(platform.system() != 'Darwin', reason='native Seatbelt probe')
def test_fixed_python_self_confinement_denies_outside_network_and_processes(roots):
    outside = roots[0].parent / 'outside-fixture'
    outside.write_text('outside')
    (roots[0] / '.env').write_text('fixture-secret')
    (roots[1] / '.git').mkdir()
    (roots[1] / '.git/config').write_text('fixture-git')
    runtime_file = roots[3] / 'runtime-fixture'
    runtime_file.write_text('runtime')
    policy = admit(roots, runtime_roots=(roots[3], Path(sys.base_prefix).resolve()))
    # Fixed trusted probe only; importing everything precedes in-process confinement.
    code = r'''
import ctypes, errno, json, os, pathlib, socket, subprocess, sys
profile, parameters, first, second, scratch, outside, runtime = json.loads(sys.argv[1])
lib = ctypes.CDLL('/usr/lib/libsandbox.1.dylib')
apply = lib.sandbox_init_with_parameters
apply.argtypes = [ctypes.c_char_p, ctypes.c_uint64,
                  ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]
apply.restype = ctypes.c_int
flat = [item.encode() for pair in parameters for item in pair]
args = (ctypes.c_char_p * (len(flat) + 1))(*flat, None)
error = ctypes.c_char_p()
assert apply(profile.encode(), 0, args, ctypes.byref(error)) == 0, error.value

def denied(action):
    try:
        action()
    except OSError as exc:
        assert exc.errno in (errno.EPERM, errno.EACCES), exc.errno
    else:
        raise AssertionError('operation unexpectedly permitted')

for directory in (first, second, scratch):
    path = pathlib.Path(directory) / 'allowed-output'
    path.write_text('ok')
    assert path.read_text() == 'ok'
assert pathlib.Path(runtime).read_text() == 'runtime'
denied(lambda: pathlib.Path(runtime).write_text('changed'))
denied(lambda: pathlib.Path(outside).read_text())
denied(lambda: pathlib.Path(outside).write_text('changed'))
denied(lambda: (pathlib.Path(first) / '.env').read_text())
denied(lambda: (pathlib.Path(second) / '.git/config').write_text('changed'))
denied(lambda: socket.create_connection(('127.0.0.1', 9), timeout=1))
try:
    pid = os.fork()
except OSError as exc:
    assert exc.errno in (errno.EPERM, errno.EACCES)
else:
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    raise AssertionError('fork unexpectedly permitted')
denied(lambda: subprocess.run([sys.executable, '-I', '-S', '-B', '-c', 'pass'], timeout=2))
denied(lambda: os.execve(sys.executable, [sys.executable, '-I', '-S', '-B', '-c',
                                        "print('EXEC_UNEXPECTEDLY_ALLOWED')"], {}))
print('SELF_CONFINED_OK')
'''
    payload = json.dumps([policy.profile.text, policy.profile.parameters,
                          *(str(path) for path in roots[:3]), str(outside), str(runtime_file)])
    result = subprocess.run([str(Path(sys.executable).resolve()), '-I', '-S', '-B',
                             '-c', code, payload], cwd=roots[2],
                            env={'PATH': '/usr/bin:/bin', 'HOME': str(roots[2]),
                                 'TMPDIR': str(roots[2]), 'LC_ALL': 'C'},
                            stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, close_fds=True, timeout=10)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert result.stdout == 'SELF_CONFINED_OK\n'
    assert result.stderr == ''
    assert outside.read_text() == 'outside'
    assert runtime_file.read_text() == 'runtime'
