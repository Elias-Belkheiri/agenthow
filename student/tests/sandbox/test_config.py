"""Configuration validation only: no worker launch or filesystem admission."""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_smith.sandbox.config import SandboxConfig, load_config


def test_pdf_defaults():
    config = SandboxConfig()
    assert config.max_execution_time_seconds == 30
    assert config.max_memory_mb == 512
    assert config.allowed_directories == ['/testbed', '/tmp/agent']
    assert 'math' in config.authorized_imports
    assert 'collections.*' in config.authorized_imports
    assert config.max_stdout_bytes == config.max_stderr_bytes == 65536
    assert config.max_code_bytes == 65536


def test_default_lists_are_not_shared():
    first, second = SandboxConfig(), SandboxConfig()
    first.authorized_imports.append('decimal')
    first.allowed_directories.append('/another')
    assert 'decimal' not in second.authorized_imports
    assert '/another' not in second.allowed_directories


@pytest.mark.parametrize('field,maximum', [
    ('max_execution_time_seconds', 300),
    ('max_memory_mb', 1048576),
    ('max_stdout_bytes', 16777216),
    ('max_stderr_bytes', 16777216),
    ('max_code_bytes', 1048576),
])
@pytest.mark.parametrize('value', [0, -1, True, '30', 1.5, float('inf'), None])
def test_limits_reject_invalid_values(field, maximum, value):
    with pytest.raises(ValidationError):
        SandboxConfig(**{field: value})


@pytest.mark.parametrize('field,maximum', [
    ('max_execution_time_seconds', 300),
    ('max_memory_mb', 1048576),
    ('max_stdout_bytes', 16777216),
    ('max_stderr_bytes', 16777216),
    ('max_code_bytes', 1048576),
])
def test_limit_boundaries(field, maximum):
    assert getattr(SandboxConfig(**{field: 1}), field) == 1
    assert getattr(SandboxConfig(**{field: maximum}), field) == maximum
    with pytest.raises(ValidationError):
        SandboxConfig(**{field: maximum + 1})


def test_unknown_configuration_is_rejected():
    with pytest.raises(ValidationError):
        SandboxConfig(allow_network=True)


@pytest.mark.parametrize('entry', ['', '*', 'math*', 'math.**', '.math',
                                  'a..b', 'a/b', 'math\n', 'os\x00', 'x' * 257])
def test_invalid_import_patterns(entry):
    with pytest.raises(ValidationError):
        SandboxConfig(authorized_imports=[entry])


def test_explicit_import_patterns_and_empty_allowlist():
    assert SandboxConfig(authorized_imports=['math', 'a.b', 'a.b.*']).authorized_imports == ['math', 'a.b', 'a.b.*']
    assert SandboxConfig(authorized_imports=[]).authorized_imports == []


@pytest.mark.parametrize('field,value', [
    ('authorized_imports', 'math'),
    ('authorized_imports', ('math',)),
    ('authorized_imports', ['math', 'math']),
    ('authorized_imports', [1]),
    ('authorized_imports', ['x' + str(i) for i in range(513)]),
    ('allowed_directories', '/workspace'),
    ('allowed_directories', [None]),
    ('allowed_directories', ['/workspace', '/workspace']),
    ('allowed_directories', ['/x' + str(i) for i in range(33)]),
])
def test_invalid_allowlists(field, value):
    with pytest.raises(ValidationError):
        SandboxConfig(**{field: value})


@pytest.mark.parametrize('entry', ['', '.', '../outside', 'relative', '~/work',
                                  '/', '/workspace/../other', '/x\x00y',
                                  '/x\ny', '/' + 'x' * 4096])
def test_invalid_directory_spellings(entry):
    with pytest.raises(ValidationError):
        SandboxConfig(allowed_directories=[entry])


def test_no_direct_file_access_is_a_valid_configuration():
    assert SandboxConfig(allowed_directories=[]).allowed_directories == []


def test_missing_directories_are_not_created_or_admitted(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('structural validation must not touch filesystem')
    monkeypatch.setattr(Path, 'resolve', forbidden)
    monkeypatch.setattr(Path, 'stat', forbidden)
    assert SandboxConfig(allowed_directories=['/not-present/task']).allowed_directories == ['/not-present/task']


def test_load_json_configuration(tmp_path):
    path = tmp_path / 'sandbox.json'
    path.write_text(json.dumps({'authorized_imports': ['math'],
                               'allowed_directories': [],
                               'max_execution_time_seconds': 12}))
    config = load_config(path)
    assert config.authorized_imports == ['math']
    assert config.max_execution_time_seconds == 12
    assert config.max_memory_mb == 512


@pytest.mark.parametrize('text', ['{', '[]', 'null', '{"unknown": 1}',
                                  '{"max_memory_mb": 1, "max_memory_mb": 2}',
                                  '{"max_memory_mb": NaN}'])
def test_loader_rejects_invalid_json_configuration(tmp_path, text):
    path = tmp_path / 'sandbox.json'
    path.write_text(text)
    with pytest.raises(ValueError):
        load_config(path)


def test_loader_rejects_invalid_encoding(tmp_path):
    path = tmp_path / 'sandbox.json'
    path.write_bytes(b'\xff')
    with pytest.raises(ValueError):
        load_config(path)


def test_loader_bounds_bytes_before_parsing(tmp_path):
    path = tmp_path / 'sandbox.json'
    path.write_bytes(b' ' * 65537)
    with pytest.raises(ValueError, match='size'):
        load_config(path)


def test_loader_reports_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / 'missing.json')
