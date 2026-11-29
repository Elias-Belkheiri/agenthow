"""Private startup data only: no native execution, SDK, provider or network calls."""

from dataclasses import FrozenInstanceError
import builtins
import importlib
import json
import os
from pathlib import Path
import stat
import traceback
from types import SimpleNamespace

import pytest

from agent_smith.sandbox.config import SandboxConfig


@pytest.fixture
def api():
    return importlib.import_module('agent_smith.mbpp.server_config')


@pytest.fixture
def private_directory(tmp_path):
    directory = tmp_path / 'private'
    directory.mkdir(mode=0o700)
    return directory


def settings(**changes):
    return SandboxConfig(allowed_directories=[], **changes)


def config(api, **changes):
    return api.MBPPServerConfig(**(dict(task_id=7, test_imports=['import math'],
        test_list=['assert f() == 1'], sandbox=settings(), task_deadline=12345.25) | changes))


def raw_file(directory, payload):
    path = directory / 'mbpp-tests.json'
    path.write_bytes(payload)
    path.chmod(0o600)
    return path


def fake_stat(info, **changes):
    return SimpleNamespace(**({key: getattr(info, key) for key in dir(info)
                              if key.startswith('st_')} | changes))


def test_valid_roundtrip_and_exact_schema(private_directory):
    api = importlib.import_module('agent_smith.mbpp.server_config')
    original = config(api)
    path = api.write_server_config(original, private_directory)
    assert path.name == 'mbpp-tests.json' and path.parent.samefile(private_directory)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.stat().st_nlink == 1
    data = json.loads(path.read_bytes())
    assert set(data) == {'version', 'task_id', 'test_imports', 'test_list', 'sandbox', 'task_deadline'}
    assert data['version'] == 1 and data['sandbox'] == settings().model_dump()
    loaded = api.load_server_config(path)
    assert loaded == original
    assert loaded.task_deadline == 12345.25


def test_snapshot_and_every_public_decode_are_detached(api):
    imports, tests, sandbox = ['import math'], ['assert True'], settings()
    original = config(api, test_imports=imports, test_list=tests, sandbox=sandbox)
    imports.clear()
    tests[0] = 'changed'
    sandbox.authorized_imports.clear()
    sandbox.allowed_directories.append('/not-authorized')
    sandbox.max_memory_mb = 1000
    assert original.test_imports == ('import math',)
    assert original.test_list == ('assert True',)
    assert original.sandbox == settings()
    original.sandbox.authorized_imports.clear()
    copied = original.as_dict()
    copied['test_imports'].clear()
    copied['test_list'].clear()
    copied['sandbox']['authorized_imports'].clear()
    assert original.as_dict()['sandbox'] == settings().model_dump()
    assert original.test_list == ('assert True',)
    with pytest.raises(FrozenInstanceError):
        original.task_id = 8
    assert config(api, sandbox=settings().model_dump()) == config(api)


@pytest.mark.parametrize('changes', [
    {'version': True}, {'version': 2}, {'version': '1'},
    {'task_id': True}, {'task_id': 0}, {'task_id': -1}, {'task_id': '7'}, {'task_id': 2**63},
    {'task_deadline': True}, {'task_deadline': '3'}, {'task_deadline': 0},
    {'task_deadline': -1}, {'task_deadline': float('inf')}, {'task_deadline': float('nan')},
    {'task_deadline': 10**10000}, {'test_imports': 'import math'}, {'test_list': {'x': 'y'}},
    {'test_imports': ['a'] * 65}, {'test_list': ['x'] * 513}, {'test_list': [True]},
    {'test_imports': ['\ud800']}, {'test_list': ['x' * 65537]},
    {'test_list': ['é' * 32769]},
])
def test_strict_fields_and_finite_deadline(api, changes):
    with pytest.raises(ValueError):
        config(api, **changes)


@pytest.mark.parametrize('field', ['candidate_code', 'hidden_tests', 'reference_solution', 'command', 'path'])
def test_constructor_has_no_candidate_or_extra_authority(api, field):
    with pytest.raises(TypeError):
        config(api, **{field: 'not allowed'})


@pytest.mark.parametrize('sandbox', [
    {'allowed_directories': ['/arbitrary']}, {'allowed_directories': [], 'max_memory_mb': 31},
    {'allowed_directories': [], 'max_memory_mb': 513},
    {'allowed_directories': [], 'max_memory_mb': True},
    {'allowed_directories': [], 'max_execution_time_seconds': float('inf')},
    {'allowed_directories': [], 'max_stdout_bytes': 0},
    {'allowed_directories': [], 'max_stderr_bytes': '4'},
    {'allowed_directories': [], 'allow_network': True},
])
def test_native_settings_cannot_broaden_policy(api, sandbox):
    with pytest.raises(ValueError):
        config(api, sandbox=sandbox)


@pytest.mark.parametrize('memory', [32, 512])
def test_supported_memory_bounds_preserve_all_trusted_caps(api, memory):
    sandbox = settings(max_memory_mb=memory, authorized_imports=['math'],
        max_stdout_bytes=11, max_stderr_bytes=12, max_execution_time_seconds=13, max_code_bytes=1024)
    assert config(api, sandbox=sandbox).sandbox.model_dump() == sandbox.model_dump()


def test_mutated_sandbox_is_revalidated(api):
    sandbox = settings()
    sandbox.authorized_imports.append('*')
    with pytest.raises(ValueError):
        config(api, sandbox=sandbox)
    sandbox = settings()
    sandbox.__dict__['extra'] = 'not allowed'
    with pytest.raises(ValueError):
        config(api, sandbox=sandbox)


def test_source_budgets_preflight_shared_strings_before_encoding(api, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('oversized source must fail before JSON encoding')
    monkeypatch.setattr(json.JSONEncoder, 'iterencode', forbidden)
    with pytest.raises(ValueError):
        config(api, test_list=['x' * 65536] * 512, sandbox=settings(max_code_bytes=1048576))
    with pytest.raises(ValueError):
        config(api, test_imports=['xx'], test_list=['xxx'], sandbox=settings(max_code_bytes=4))


def test_source_aggregate_utf8_escaping_and_configured_budget(api, private_directory):
    text = '\x00' * 65536
    original = config(api, test_imports=[text], test_list=[text] * 3,
                      sandbox=settings(max_code_bytes=262144))
    path = api.write_server_config(original, private_directory)
    assert 1500000 < path.stat().st_size < 2 * 1024 * 1024
    assert api.load_server_config(path) == original
    with pytest.raises(ValueError):
        config(api, test_imports=[text], test_list=[text] * 3 + ['x'],
               sandbox=settings(max_code_bytes=1048576))
    assert config(api, test_imports=[], test_list=['é' * 32768]).test_list == ('é' * 32768,)
    assert config(api, test_imports=[''] * 64, test_list=[''] * 512).task_id == 7


def test_serialized_budget_includes_escaping_and_settings_before_file_creation(api, private_directory, monkeypatch):
    original = config(api, test_imports=[], test_list=['\x00' * 100],
                      sandbox=settings(authorized_imports=['a' * 256]))
    # Lower the engineering cap to exercise a boundary whose production ceiling
    # includes the worst-case valid source expansion plus sandbox overhead.
    payload = json.dumps(original.as_dict(), ensure_ascii=True, separators=(',', ':')).encode()
    monkeypatch.setattr(api, 'MAX_SERVER_CONFIG_BYTES', len(payload) - 1)
    with pytest.raises(ValueError, match='size'):
        api.write_server_config(original, private_directory)
    assert list(private_directory.iterdir()) == []
    monkeypatch.setattr(api, 'MAX_SERVER_CONFIG_BYTES', len(payload))
    assert api.write_server_config(original, private_directory).stat().st_size == len(payload)


@pytest.mark.parametrize('payload', [
    b'{', b'[]', b'null', b'\xff',
    b'{"version":1,"version":1}',
    b'{"sandbox":{"max_memory_mb":64,"max_memory_mb":64}}',
    b'{"task_deadline":NaN}', b'{"task_deadline":Infinity}', b'{"task_deadline":1e999}',
    b'{"task_deadline":' + b'1' * 1025 + b'.0}',
    b'{"task_id":' + b'1' * 21 + b'}',
    b'{"x":' + b'[' * 34 + b'0' + b']' * 34 + b'}',
    b'{"x":[' + b'0,' * 8192 + b'0]}',
])
def test_load_rejects_malformed_duplicate_nonfinite_and_unbounded_json(api, private_directory, payload):
    with pytest.raises(ValueError):
        api.load_server_config(raw_file(private_directory, payload))


@pytest.mark.parametrize('mutate', [
    lambda d: d.update(candidate_code='pass'), lambda d: d.update(version=True),
    lambda d: d.pop('task_id'), lambda d: d.update(task_deadline='4'),
    lambda d: d['sandbox'].update(allow_network=True),
    lambda d: d['sandbox'].update(max_memory_mb=512.0),
    lambda d: d.update(test_list=['\ud800']),
])
def test_load_revalidates_exact_schema(api, private_directory, mutate):
    data = config(api).as_dict()
    mutate(data)
    with pytest.raises(ValueError):
        api.load_server_config(raw_file(private_directory, json.dumps(data).encode()))


def test_structure_limits_are_checked_before_json_materialization(api, private_directory, monkeypatch):
    payloads = [b'{"x":[' + b'0,' * 8192 + b'0]}',
                b'{"x":' + b'[' * 34 + b'0' + b']' * 34 + b'}']
    def forbidden(*args, **kwargs):
        pytest.fail('structure limits must precede JSON materialization')
    monkeypatch.setattr(json, 'loads', forbidden)
    for payload in payloads:
        with pytest.raises(ValueError):
            api.load_server_config(raw_file(private_directory, payload))


def test_json_structure_counts_keys_and_ignores_string_syntax(api, private_directory):
    source = '\\"[{}], null false 42 \\\\ ' * 30
    original = config(api, test_imports=[source], test_list=[source])
    path = api.write_server_config(original, private_directory)
    assert api.load_server_config(path) == original


def test_missing_file_redacts_trusted_path(api, private_directory):
    with pytest.raises(FileNotFoundError) as caught:
        api.load_server_config(private_directory / 'private-missing-name.json')
    assert 'private-missing-name' not in str(caught.value)


@pytest.mark.parametrize('mode', [0o644, 0o640, 0o400, 0o700, 0o000, 0o4600])
def test_load_refuses_nonprivate_file_modes(api, private_directory, mode):
    path = raw_file(private_directory, b'{}')
    path.chmod(mode)
    with pytest.raises(PermissionError):
        api.load_server_config(path)


@pytest.mark.parametrize('mode', [0o755, 0o750, 0o500, 0o1700])
def test_publication_and_load_require_existing_private_directory(api, private_directory, mode):
    path = raw_file(private_directory, b'{}')
    private_directory.chmod(mode)
    try:
        for operation in (lambda: api.write_server_config(config(api), private_directory),
                          lambda: api.load_server_config(path)):
            with pytest.raises(PermissionError):
                operation()
        assert stat.S_IMODE(private_directory.stat().st_mode) == mode
    finally:
        private_directory.chmod(0o700)


def test_no_directory_creation_and_no_overwrite(api, private_directory):
    absent = private_directory / 'absent'
    with pytest.raises(FileNotFoundError):
        api.write_server_config(config(api), absent)
    assert not absent.exists()
    existing = raw_file(private_directory, b'user file')
    with pytest.raises(FileExistsError):
        api.write_server_config(config(api), private_directory)
    assert existing.read_bytes() == b'user file'


@pytest.mark.parametrize('kind', ['symlink', 'hardlink', 'directory', 'fifo'])
def test_unsafe_file_types_and_links_are_refused(api, private_directory, kind):
    path = private_directory / 'mbpp-tests.json'
    target = private_directory / 'target'
    target.write_bytes(b'{}')
    target.chmod(0o600)
    if kind == 'symlink':
        path.symlink_to(target)
    elif kind == 'hardlink':
        os.link(target, path)
    elif kind == 'directory':
        path.mkdir(mode=0o700)
    else:
        os.mkfifo(path, 0o600)
    with pytest.raises(PermissionError):
        api.load_server_config(path)
    with pytest.raises(FileExistsError):
        api.write_server_config(config(api), private_directory)
    assert target.read_bytes() == b'{}'


def test_final_directory_symlink_refused_but_ancestry_alias_is_supported(api, private_directory, tmp_path):
    final_alias = tmp_path / 'final-alias'
    final_alias.symlink_to(private_directory, target_is_directory=True)
    with pytest.raises(PermissionError):
        api.write_server_config(config(api), final_alias)
    path = api.write_server_config(config(api), private_directory)
    with pytest.raises(PermissionError):
        api.load_server_config(final_alias / path.name)
    ancestor = tmp_path / 'ancestry-alias'
    ancestor.symlink_to(tmp_path, target_is_directory=True)
    assert api.load_server_config(ancestor / private_directory.name / path.name) == config(api)


@pytest.mark.parametrize('operation', ['write', 'load'])
def test_ancestor_symlink_loop_redacts_path_before_opening_descriptors(api, tmp_path, monkeypatch, operation):
    first, second = tmp_path / 'sensitive-loop-a', tmp_path / 'sensitive-loop-b'
    first.symlink_to(second)
    second.symlink_to(first)
    directory = first / 'private'
    original = config(api)
    real_open, real_close = os.open, os.close
    opened, closed = [], []
    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd
    def tracked_close(fd):
        closed.append(fd)
        return real_close(fd)
    monkeypatch.setattr(os, 'open', tracked_open)
    monkeypatch.setattr(os, 'close', tracked_close)
    with pytest.raises(OSError) as caught:
        if operation == 'write':
            api.write_server_config(original, directory)
        else:
            api.load_server_config(directory / 'mbpp-tests.json')
    error = caught.value
    displayed = (str(error), repr(error), ''.join(traceback.format_exception(
        type(error), error, error.__traceback__)))
    for text in displayed:
        assert str(tmp_path) not in text
        assert 'sensitive-loop-a' not in text
        assert 'sensitive-loop-b' not in text
    assert error.__cause__ is None and error.__suppress_context__
    assert opened == closed == []


@pytest.mark.parametrize('stage', ['constructor', 'parser', 'write'])
def test_nonresolution_runtime_errors_are_not_translated(api, private_directory, monkeypatch, stage):
    original = config(api)
    path = api.write_server_config(original, private_directory) if stage == 'parser' else None
    failure = RuntimeError('programming failure')
    def failed(*args, **kwargs):
        raise failure
    if stage == 'constructor':
        monkeypatch.setattr(api.MBPPServerConfig, '__init__', failed)
    elif stage == 'parser':
        monkeypatch.setattr(json, 'loads', failed)
    else:
        monkeypatch.setattr(os, 'write', failed)
    with pytest.raises(RuntimeError) as caught:
        if path is not None:
            api.load_server_config(path)
        else:
            api.write_server_config(original, private_directory)
    assert caught.value is failure
    if stage != 'parser':
        assert list(private_directory.iterdir()) == []


@pytest.mark.parametrize('spelling', ['relative', '/tmp/../private', '/tmp//private', '/tmp/private/'])
def test_paths_must_be_explicit_absolute_and_lexically_canonical(api, spelling):
    with pytest.raises(ValueError):
        api.write_server_config(config(api), spelling)
    with pytest.raises(ValueError):
        api.load_server_config(spelling)


@pytest.mark.parametrize('target,changes', [
    ('file', {'st_uid': -1}), ('directory', {'st_uid': -1}),
    ('file', {'st_flags': getattr(stat, 'SF_DATALESS', 0x40000000)}),
    ('directory', {'st_flags': getattr(stat, 'SF_DATALESS', 0x40000000)}),
])
def test_fstat_refuses_wrong_owner_and_dataless_without_chown(api, private_directory, monkeypatch, target, changes):
    path = api.write_server_config(config(api), private_directory)
    real_fstat = os.fstat
    def replaced(fd):
        info = real_fstat(fd)
        matches = stat.S_ISREG(info.st_mode) if target == 'file' else stat.S_ISDIR(info.st_mode)
        return fake_stat(info, **changes) if matches else info
    monkeypatch.setattr(os, 'fstat', replaced)
    with pytest.raises(PermissionError):
        api.load_server_config(path)


def test_dataless_path_is_refused_before_opening_it(api, private_directory, monkeypatch):
    path = raw_file(private_directory, b'{}')
    real_stat, real_open = os.stat, os.open
    def replaced(path_arg, *args, **kwargs):
        info = real_stat(path_arg, *args, **kwargs)
        return fake_stat(info, st_flags=getattr(stat, 'SF_DATALESS', 0x40000000)) if stat.S_ISREG(info.st_mode) else info
    def checked(path_arg, *args, **kwargs):
        assert str(path_arg) != path.name, 'dataless file must not be opened'
        return real_open(path_arg, *args, **kwargs)
    monkeypatch.setattr(os, 'stat', replaced)
    monkeypatch.setattr(os, 'open', checked)
    with pytest.raises(PermissionError):
        api.load_server_config(path)


def test_read_is_bounded_even_if_metadata_lies_about_size(api, private_directory, monkeypatch):
    path = raw_file(private_directory, b' ' * (api.MAX_SERVER_CONFIG_BYTES + 2))
    real_stat, real_fstat, real_read = os.stat, os.fstat, os.read
    total = 0
    def smaller(info):
        return fake_stat(info, st_size=1) if stat.S_ISREG(info.st_mode) else info
    monkeypatch.setattr(os, 'stat', lambda *a, **kw: smaller(real_stat(*a, **kw)))
    monkeypatch.setattr(os, 'fstat', lambda fd: smaller(real_fstat(fd)))
    def counted(fd, size):
        nonlocal total
        assert size <= 65536
        chunk = real_read(fd, size)
        total += len(chunk)
        return chunk
    monkeypatch.setattr(os, 'read', counted)
    with pytest.raises(ValueError, match='size'):
        api.load_server_config(path)
    assert total == api.MAX_SERVER_CONFIG_BYTES + 1


def test_oversized_stat_refused_before_read(api, private_directory, monkeypatch):
    path = raw_file(private_directory, b' ' * (api.MAX_SERVER_CONFIG_BYTES + 1))
    monkeypatch.setattr(os, 'read', lambda *a: pytest.fail('oversize must be checked before read'))
    with pytest.raises(ValueError, match='size'):
        api.load_server_config(path)


def test_metadata_change_during_read_refused(api, private_directory, monkeypatch):
    path = api.write_server_config(config(api), private_directory)
    real_read = os.read
    def changed(fd, size):
        chunk = real_read(fd, size)
        path.chmod(0o640)
        return chunk
    monkeypatch.setattr(os, 'read', changed)
    with pytest.raises(PermissionError):
        api.load_server_config(path)


def test_partial_writes_mode_before_bytes_and_fd_closure(api, private_directory, monkeypatch):
    real_write, real_open, real_close = os.write, os.open, os.close
    opened, closed = [], []
    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        assert not os.get_inheritable(fd)
        return fd
    def tracked_close(fd):
        closed.append(fd)
        return real_close(fd)
    def partial(fd, payload):
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        return real_write(fd, payload[:7])
    monkeypatch.setattr(os, 'open', tracked_open)
    monkeypatch.setattr(os, 'close', tracked_close)
    monkeypatch.setattr(os, 'write', partial)
    path = api.write_server_config(config(api), private_directory)
    assert api.load_server_config(path) == config(api)
    assert sorted(opened) == sorted(closed)


@pytest.mark.parametrize('replacement', [False, True])
def test_failed_write_removes_only_own_partial_file_and_closes_fds(api, private_directory, monkeypatch, replacement):
    real_open, real_close = os.open, os.close
    opened, closed = [], []
    target = private_directory / 'mbpp-tests.json'
    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd
    def tracked_close(fd):
        closed.append(fd)
        return real_close(fd)
    def fail(fd, payload):
        if replacement:
            target.unlink()
            target.write_bytes(b'unrelated replacement')
        raise OSError('sensitive host detail')
    monkeypatch.setattr(os, 'open', tracked_open)
    monkeypatch.setattr(os, 'close', tracked_close)
    monkeypatch.setattr(os, 'write', fail)
    with pytest.raises(OSError) as caught:
        api.write_server_config(config(api), private_directory)
    assert 'sensitive host detail' not in str(caught.value)
    assert sorted(opened) == sorted(closed)
    if replacement:
        assert target.read_bytes() == b'unrelated replacement'
    else:
        assert not target.exists()


@pytest.mark.parametrize('failure', ['fchmod', 'write_interrupt', 'load_data', 'file_close'])
def test_all_descriptors_are_closed_on_failure(api, private_directory, monkeypatch, failure):
    original = config(api)
    path = raw_file(private_directory, b'{}') if failure == 'load_data' else None
    real_open, real_close = os.open, os.close
    opened, closed = [], []
    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd
    def tracked_close(fd):
        closed.append(fd)
        real_close(fd)
        if failure == 'file_close' and fd == opened[-1]:
            raise OSError('sensitive close detail')
    def failed_chmod(*args):
        raise OSError('sensitive chmod detail')
    def interrupted(*args):
        raise KeyboardInterrupt
    monkeypatch.setattr(os, 'open', tracked_open)
    monkeypatch.setattr(os, 'close', tracked_close)
    if failure == 'fchmod':
        monkeypatch.setattr(os, 'fchmod', failed_chmod)
    if failure == 'write_interrupt':
        monkeypatch.setattr(os, 'write', interrupted)
    error = {'fchmod': OSError, 'write_interrupt': KeyboardInterrupt,
             'load_data': ValueError, 'file_close': OSError}[failure]
    with pytest.raises(error) as caught:
        if path is not None:
            api.load_server_config(path)
        else:
            api.write_server_config(original, private_directory)
    assert sorted(opened) == sorted(closed)
    assert 'sensitive' not in str(caught.value)
    if failure in ('fchmod', 'write_interrupt'):
        assert list(private_directory.iterdir()) == []


def test_close_failure_is_not_suppressed_by_callers_handled_exception(api, private_directory, monkeypatch):
    real_close = os.close
    def failed_file_close(fd):
        is_file = stat.S_ISREG(os.fstat(fd).st_mode)
        real_close(fd)
        if is_file:
            raise OSError('sensitive close detail')
    monkeypatch.setattr(os, 'close', failed_file_close)
    try:
        raise RuntimeError('already handled by caller')
    except RuntimeError:
        with pytest.raises(OSError) as caught:
            api.write_server_config(config(api), private_directory)
        assert 'sensitive' not in str(caught.value)


def test_constructor_has_no_io_clock_launch_or_untrusted_imports(api, monkeypatch):
    import socket
    import subprocess
    import time
    sandbox = settings()
    real_import = builtins.__import__
    def forbidden(*a, **kw):
        pytest.fail('startup data constructor performed I/O, time or execution')
    def checked_import(name, *a, **kw):
        assert not name.startswith(('mcp', 'litellm', 'openai', 'agent_smith.providers', 'agent_smith.sandbox.native'))
        return real_import(name, *a, **kw)
    monkeypatch.setattr(builtins, '__import__', checked_import)
    for module, names in [(os, ['open', 'stat', 'lstat', 'mkdir']), (Path, ['resolve', 'stat', 'open']),
                          (builtins, ['open', 'eval', 'exec', 'compile']),
                          (subprocess, ['Popen']), (socket, ['socket']), (time, ['monotonic', 'time'])]:
        for name in names:
            monkeypatch.setattr(module, name, forbidden)
    assert config(api, sandbox=sandbox, task_deadline=1).task_deadline == 1


def test_loading_source_strings_never_executes_marker(api, private_directory):
    marker = private_directory / 'NOT-EXECUTED'
    source = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    path = api.write_server_config(config(api, test_imports=[source], test_list=[source]), private_directory)
    assert api.load_server_config(path).test_list == (source,)
    assert not marker.exists()
