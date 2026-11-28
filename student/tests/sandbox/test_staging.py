"""Trusted fixed-source staging, not worker readiness or memory qualification."""

from dataclasses import FrozenInstanceError
import os
from pathlib import Path
import stat

import pytest

from agent_smith.sandbox import staging
from agent_smith.sandbox.protocol import ProtocolError
from agent_smith.sandbox.workspace_policy import _overlaps


@pytest.fixture
def roots(tmp_path):
    workspace, scratch = tmp_path / 'workspace', tmp_path / 'scratch'
    workspace.mkdir()
    scratch.mkdir()
    return workspace, scratch


def prepare(roots):
    return staging.stage_bootstrap(allowed_directories=(roots[0],), scratch=roots[1])


def test_only_fixed_sources_and_empty_initializers_are_frozen_and_disjoint(roots):
    with prepare(roots) as staged:
        root = staged.runtime
        assert set(path.relative_to(root).as_posix() for path in root.rglob('*.py')) == {
            'agent_smith/__init__.py', 'agent_smith/sandbox/__init__.py',
            'agent_smith/sandbox/protocol.py', 'agent_smith/sandbox/bootstrap_protocol.py',
            'agent_smith/sandbox/python_bootstrap.py', 'agent_smith/sandbox/memory_probe.py',
            'agent_smith/sandbox/python_worker.py', 'agent_smith/sandbox/final_answer.py',
            'agent_smith/sandbox/test_worker.py', 'agent_smith/sandbox/test_protocol.py',
        }
        assert (root / 'agent_smith/__init__.py').read_bytes() == b''
        for path in root.rglob('*'):
            assert stat.S_IMODE(path.stat().st_mode) == (0o500 if path.is_dir() else 0o400)
        assert stat.S_IMODE(root.stat().st_mode) == 0o500
        assert all(not _overlaps(root, path) for path in (*roots, Path(os.sys.base_prefix).resolve()))
        assert staged.bootstrap == root / 'agent_smith/sandbox/python_bootstrap.py'
        assert staged.outside.read_bytes() == staging.CANARY_BYTES
        assert not staged.control.exists()
        with pytest.raises(FrozenInstanceError):
            staged.runtime = roots[0]
    assert not root.exists() and not staged.outside.parent.exists()
    assert not staged.control.parent.exists()
    assert roots[0].is_dir() and roots[1].is_dir()


def test_scratch_alias_is_preserved_for_fresh_revalidation(roots):
    from agent_smith.sandbox.python_policy import revalidate_python_policy
    alias = roots[1].parent / 'scratch-alias'
    alias.symlink_to(roots[1], target_is_directory=True)
    replacement = roots[1].parent / 'replacement-scratch'
    replacement.mkdir()
    with staging.stage_bootstrap(allowed_directories=(roots[0],), scratch=alias) as staged:
        alias.unlink()
        alias.symlink_to(replacement, target_is_directory=True)
        with pytest.raises(ValueError, match='authority changed'):
            revalidate_python_policy(staged.policy)


def test_parent_checks_exact_marker_and_bounded_fixture_contents(roots):
    with prepare(roots) as staged:
        message = staged.setup_message()
        assert message['profile'] == staged.policy.profile.text
        assert message['parameters'] == [list(pair) for pair in staged.policy.profile.parameters]
        staged.control.write_bytes(staged.nonce.encode())
        event = {'version': 1, 'type': 'confined', 'nonce': staged.nonce}
        assert staged.verify_confined(event) is None
        with pytest.raises(ProtocolError):
            staged.verify_confined({**event, 'nonce': '0' * 32})
        staged.outside.write_bytes(b'changed')
        with pytest.raises(ValueError, match='fixture'):
            staged.verify_confined(event)


@pytest.mark.parametrize('kind', ['missing', 'wrong', 'oversized', 'symlink', 'hardlink'])
def test_parent_refuses_invalid_control_files(roots, kind):
    with prepare(roots) as staged:
        if kind == 'wrong':
            staged.control.write_bytes(b'wrong')
        elif kind == 'oversized':
            staged.control.write_bytes(b'x' * 4096)
        elif kind == 'symlink':
            staged.control.symlink_to(staged.outside)
        elif kind == 'hardlink':
            os.link(staged.outside, staged.control)
        with pytest.raises((ValueError, OSError)):
            staged.verify_confined({'version': 1, 'type': 'confined', 'nonce': staged.nonce})


def test_copies_are_frozen_even_if_application_sources_change(roots, tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    for name in staging._SOURCES:
        (source / name).write_bytes(b'# original fixed source\n')
    monkeypatch.setattr(staging, '_SOURCE_DIR', source)
    with prepare(roots) as staged:
        copied = staged.runtime / 'agent_smith/sandbox/protocol.py'
        (source / 'protocol.py').write_bytes(b'# changed application source\n')
        assert copied.read_bytes() == b'# original fixed source\n'


@pytest.mark.parametrize('kind', ['symlink', 'oversized', 'directory', 'hardlink'])
def test_unsafe_sources_refuse_staging_and_clean_owned_trees(roots, tmp_path, monkeypatch, kind):
    source = tmp_path / 'source'
    source.mkdir()
    for name in staging._SOURCES:
        (source / name).write_bytes(b'# fixed source\n')
    path = source / 'protocol.py'
    path.unlink()
    if kind == 'symlink':
        path.symlink_to(source / 'python_bootstrap.py')
    elif kind == 'oversized':
        path.write_bytes(b'x' * (staging.MAX_SOURCE_BYTES + 1))
    elif kind == 'hardlink':
        os.link(source / 'python_bootstrap.py', path)
    else:
        path.mkdir()
    monkeypatch.setattr(staging, '_SOURCE_DIR', source)
    before = set(roots[1].iterdir())
    with pytest.raises((ValueError, OSError)):
        with prepare(roots):
            pytest.fail('unsafe source staged')
    assert set(roots[1].iterdir()) == before


@pytest.mark.parametrize('primary', [RuntimeError('body'), KeyboardInterrupt()])
def test_cleanup_error_attempts_other_trees_and_preserves_primary(roots, monkeypatch, primary):
    original = staging.shutil.rmtree
    def remove(path, *args, **kwargs):
        if Path(path).name.startswith('python-control-'):
            raise PermissionError('fixture cleanup failure')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(staging.shutil, 'rmtree', remove)
    try:
        with pytest.raises(type(primary)) as caught:
            with prepare(roots) as staged:
                raise primary
        assert caught.value is primary and isinstance(caught.value.__cause__, PermissionError)
        assert not staged.runtime.exists() and not staged.outside.parent.exists()
    finally:
        if staged.control.parent.exists():
            original(staged.control.parent)


def test_bad_scratch_is_refused_before_creating_probe_directories(roots):
    with pytest.raises(ValueError):
        with staging.stage_bootstrap(allowed_directories=(roots[0],), scratch=roots[0]):
            pytest.fail('overlapping scratch admitted')
    assert list(roots[0].iterdir()) == []


@pytest.mark.parametrize('primary', [RuntimeError('body'), KeyboardInterrupt(), SystemExit(3)])
def test_staging_context_errors_cleanup_and_preserve_primary(roots, primary):
    with pytest.raises(type(primary)) as caught:
        with prepare(roots) as staged:
            root = staged.runtime
            raise primary
    assert caught.value is primary
    assert not root.exists() and not staged.control.parent.exists()
