"""Bootstrap wiring and actual staged self-confinement, never generated execution."""

import ctypes
import errno
import io
from pathlib import Path
import platform
import sys

import pytest

from agent_smith.sandbox import python_bootstrap as bootstrap
from agent_smith.sandbox.bootstrap_protocol import write_message
from agent_smith.sandbox.native_spawn import spawn_bootstrap
from agent_smith.sandbox.protocol import FrameDecoder, encode_frame, make_request
from agent_smith.sandbox.staging import stage_bootstrap
from tests.sandbox.test_bootstrap_protocol import setup_message
from tests.sandbox.test_native_spawn import collect


class Function:
    def __init__(self, action):
        self.action = action
    def __call__(self, *args):
        return self.action(*args)


@pytest.mark.parametrize('returncode', [0, 1])
def test_exact_self_confinement_abi_and_native_error_is_freed(monkeypatch, returncode):
    calls = []
    error_text = ctypes.create_string_buffer(b'private native error contents')
    def apply(profile, flags, params, error):
        assert profile == b'(version 1)(deny default)' and flags == 0
        assert [params[i] for i in range(3)] == [b'ROOT', b'/tmp/path', None]
        ctypes.cast(error, ctypes.POINTER(ctypes.c_char_p))[0] = ctypes.cast(error_text, ctypes.c_char_p)
        calls.append('apply')
        return returncode
    library = type('Library', (), {})()
    library.sandbox_init_with_parameters = Function(apply)
    library.sandbox_free_error = Function(lambda pointer: calls.append('free'))
    monkeypatch.setattr(bootstrap.ctypes, 'CDLL', lambda path: library)
    if returncode:
        with pytest.raises(OSError, match='confinement'):
            bootstrap._apply_seatbelt('(version 1)(deny default)', [['ROOT', '/tmp/path']])
    else:
        bootstrap._apply_seatbelt('(version 1)(deny default)', [['ROOT', '/tmp/path']])
    assert calls == ['apply', 'free']
    assert library.sandbox_init_with_parameters.argtypes == [
        ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p),
        ctypes.POINTER(ctypes.c_char_p)]
    assert library.sandbox_init_with_parameters.restype is ctypes.c_int
    assert library.sandbox_free_error.argtypes == [ctypes.c_void_p]
    assert library.sandbox_free_error.restype is None


@pytest.mark.parametrize('which', ['library', 'apply-symbol', 'free-symbol'])
def test_missing_native_capability_fails_closed(monkeypatch, which):
    library = type('Library', (), {})()
    library.sandbox_init_with_parameters = Function(lambda *args: pytest.fail('must not apply'))
    library.sandbox_free_error = Function(lambda *args: None)
    if which == 'apply-symbol':
        del library.sandbox_init_with_parameters
    if which == 'free-symbol':
        del library.sandbox_free_error
    def load(path):
        if which == 'library':
            raise OSError('private failure')
        return library
    monkeypatch.setattr(bootstrap.ctypes, 'CDLL', load)
    with pytest.raises(OSError):
        bootstrap._apply_seatbelt('profile', [])


def test_main_orders_apply_probe_marker_close_without_ready(monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap, '_apply_seatbelt', lambda *args: calls.append('apply'))
    monkeypatch.setattr(bootstrap, '_probe', lambda *args: calls.append('probe'))
    incoming = io.BytesIO(encode_frame(setup_message()) +
                         encode_frame({'version': 1, 'type': 'bootstrap_close'}))
    outgoing, errors = io.BytesIO(), io.BytesIO()
    assert bootstrap.main(incoming, outgoing, errors) == 0
    assert calls == ['apply', 'probe']
    assert FrameDecoder().feed(outgoing.getvalue()) == [
        {'version': 1, 'type': 'confined', 'nonce': 'a' * 32}]
    assert errors.getvalue() == b''


def test_noop_confinement_never_emits_marker_or_control(tmp_path, monkeypatch):
    outside, control = tmp_path / 'outside', tmp_path / 'control'
    outside.write_text('fixture')
    monkeypatch.setattr(bootstrap, '_apply_seatbelt', lambda *args: None)
    message = setup_message(outside=str(outside), control=str(control))
    outgoing, errors = io.BytesIO(), io.BytesIO()
    assert bootstrap.main(io.BytesIO(encode_frame(message)), outgoing, errors) == 1
    assert outgoing.getvalue() == b'' and not control.exists()
    assert errors.getvalue() == b'bootstrap setup failed\n'
    assert outside.read_text() == 'fixture'


@pytest.mark.parametrize('error', [FileNotFoundError(errno.ENOENT, 'missing'),
                                   OSError(errno.EIO, 'unrelated failure')])
def test_probe_only_accepts_access_denial_not_arbitrary_errors(monkeypatch, error):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(bootstrap, 'open', fail, raising=False)
    with pytest.raises(type(error)):
        bootstrap._probe(setup_message())


def test_native_exception_contents_are_not_serialized(monkeypatch):
    class PrivateError(Exception):
        def __str__(self):
            pytest.fail('must not stringify bootstrap exception')
    def fail(*args):
        raise PrivateError()
    monkeypatch.setattr(bootstrap, '_apply_seatbelt', fail)
    outgoing, errors = io.BytesIO(), io.BytesIO()
    assert bootstrap.main(io.BytesIO(encode_frame(setup_message())), outgoing, errors) == 1
    assert outgoing.getvalue() == b'' and errors.getvalue() == b'bootstrap setup failed\n'


native = pytest.mark.skipif(sys.platform != 'darwin' or platform.machine() != 'arm64',
                            reason='native staged bootstrap')


@pytest.fixture
def roots(tmp_path):
    workspace, scratch = tmp_path / 'workspace', tmp_path / 'scratch'
    workspace.mkdir()
    scratch.mkdir()
    return workspace, scratch


@native
def test_staged_bootstrap_reaches_only_confined_barrier_with_real_os_denials(roots):
    workspace, scratch = roots
    # These would fail noisily if CWD/workspace startup hooks were imported.
    for name in ('sitecustomize.py', 'json.py', 'ctypes.py'):
        (workspace / name).write_text('raise RuntimeError("workspace import")')
    with stage_bootstrap(allowed_directories=(workspace,), scratch=scratch) as staged:
        packet = encode_frame(staged.setup_message()) + encode_frame({'version': 1, 'type': 'bootstrap_close'})
        with spawn_bootstrap(policy=staged.policy, bootstrap=staged.bootstrap, max_memory_mb=256) as child:
            result, output = collect(child, packet)
        assert result.returncode == 0 and output['stderr'] == b'', output
        events = FrameDecoder().feed(output['stdout'])
        assert len(events) == 1 and events[0]['type'] == 'confined' and 'ready' not in events[0]
        staged.verify_confined(events[0])


@native
def test_ineffective_native_profile_is_refused_despite_successful_api_return(roots):
    with stage_bootstrap(allowed_directories=(roots[0],), scratch=roots[1]) as staged:
        message = staged.setup_message()
        message['profile'] = '(version 1)(allow default)'
        with spawn_bootstrap(policy=staged.policy, bootstrap=staged.bootstrap, max_memory_mb=256) as child:
            result, output = collect(child, encode_frame(message))
        assert result.returncode == 1 and output['stdout'] == b''
        assert output['stderr'] == b'bootstrap setup failed\n'
        assert not staged.control.exists()


@native
@pytest.mark.parametrize('failure', ['existing-control', 'eof-before-close'])
def test_control_failure_or_eof_never_counts_as_successful_startup(roots, failure):
    with stage_bootstrap(allowed_directories=(roots[0],), scratch=roots[1]) as staged:
        if failure == 'existing-control':
            staged.control.write_text('must-not-overwrite')
        with spawn_bootstrap(policy=staged.policy, bootstrap=staged.bootstrap, max_memory_mb=256) as child:
            result, output = collect(child, encode_frame(staged.setup_message()))
        assert result.returncode == 1 and output['stderr'] == b'bootstrap setup failed\n'
        if failure == 'existing-control':
            assert output['stdout'] == b'' and staged.control.read_text() == 'must-not-overwrite'
        else:
            event, = FrameDecoder().feed(output['stdout'])
            staged.verify_confined(event)  # Limited probe evidence, NOT activation.


@native
@pytest.mark.parametrize('when', ['before-setup', 'after-confined'])
def test_execute_request_never_compiles_or_runs_at_bootstrap_barrier(roots, when):
    with stage_bootstrap(allowed_directories=(roots[0],), scratch=roots[1]) as staged:
        marker = roots[1] / 'must-not-exist'
        malicious = encode_frame(make_request(1, 'execute', f'open({str(marker)!r}, "w").write("bad")'))
        packet = (encode_frame(staged.setup_message()) if when == 'after-confined' else b'') + malicious
        with spawn_bootstrap(policy=staged.policy, bootstrap=staged.bootstrap, max_memory_mb=256) as child:
            result, output = collect(child, packet)
        assert result.returncode == 1 and not marker.exists()
        assert output['stderr'] == b'bootstrap setup failed\n'
        if when == 'before-setup':
            assert output['stdout'] == b''
        else:
            events = FrameDecoder().feed(output['stdout'])
            assert len(events) == 1 and events[0]['type'] == 'confined'
            staged.verify_confined(events[0])


@pytest.mark.parametrize('changes', [{'nonce':'b'*32}, {'worker':'python_worker'},
                                    {'capability':'execute'}, {'max_code_bytes':True}])
def test_invalid_test_activation_never_imports_selected_worker(monkeypatch, changes):
    import builtins
    from tests.sandbox.test_activation import command
    original = builtins.__import__
    def importing(name, *args, **kwargs):
        if name in ('agent_smith.sandbox.test_worker', 'agent_smith.sandbox.python_worker'):
            pytest.fail('invalid activation imported an execution worker')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', importing)
    monkeypatch.setattr(bootstrap, '_apply_seatbelt', lambda *args: None)
    monkeypatch.setattr(bootstrap, '_probe', lambda *args: None)
    incoming = io.BytesIO(encode_frame(setup_message()) + encode_frame(
                         command(type='activate_tests', **changes)))
    outgoing, errors = io.BytesIO(), io.BytesIO()
    assert bootstrap.main(incoming, outgoing, errors) == 1
    assert FrameDecoder().feed(outgoing.getvalue()) == [
        dict(version=1, type='confined', nonce='a'*32)]
    assert errors.getvalue() == b'bootstrap setup failed\n'


def test_test_activation_emits_exact_capability_only_after_confinement(monkeypatch):
    import builtins
    from types import SimpleNamespace
    from tests.sandbox.test_activation import command
    calls = []
    class FixedWorker:
        def __init__(self, config, output):
            calls.append('initialize')
        def run(self, stdin):
            calls.append('idle')  # No job or source ever executes in this fake.
    original = builtins.__import__
    def importing(name, *args, **kwargs):
        if name == 'agent_smith.sandbox.test_worker':
            calls.append('import-tests')
            return SimpleNamespace(FixedTestWorker=FixedWorker)
        if name == 'agent_smith.sandbox.python_worker':
            pytest.fail('test mode selected action worker')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', importing)
    monkeypatch.setattr(bootstrap, '_apply_seatbelt', lambda *args: calls.append('confine'))
    monkeypatch.setattr(bootstrap, '_probe', lambda *args: calls.append('probe'))
    incoming = io.BytesIO(encode_frame(setup_message()) + encode_frame(command(type='activate_tests')))
    outgoing, errors = io.BytesIO(), io.BytesIO()
    assert bootstrap.main(incoming, outgoing, errors) == 0
    assert calls == ['confine','probe','import-tests','initialize','idle']
    assert FrameDecoder().feed(outgoing.getvalue()) == [dict(version=1, type='confined', nonce='a'*32),
        dict(version=1, type='ready_tests', nonce='a'*32, capability='run_tests')]
    assert errors.getvalue() == b''
