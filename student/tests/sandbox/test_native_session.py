"""Actual qualified native worker integration; no legacy executor fallback."""
import threading
from pathlib import Path
import pytest
from agent_smith.sandbox.config import SandboxConfig
from agent_smith.sandbox.native_session import create_native_session
from agent_smith.sandbox.session import SessionState
from tests.sandbox.test_native_spawn import native
pytestmark = native

@pytest.fixture
def configured(tmp_path):
    work = tmp_path / 'work'; work.mkdir()
    config = SandboxConfig(allowed_directories=[str(work)], max_memory_mb=64,
        max_execution_time_seconds=5, max_stdout_bytes=2048, max_stderr_bytes=2048)
    return work, config

@pytest.fixture
def session(configured):
    _, config = configured
    s = create_native_session(config)
    try:
        assert s.check_complete('').status == 'complete'
        yield s
    finally: s.close()

def test_namespace_expressions_errors_and_final_answer(session, configured):
    assert session.execute('value = 20').status == 'completed'
    assert session.execute('value + 2').stdout == '22\n'
    assert session.execute('value = 23\nraise ValueError("stop")').status == 'error'
    assert session.execute('print(value)').stdout == '23\n'
    result = session.execute('final_answer("done")')
    assert result.final_answer == 'done' and session.state is SessionState.READY
    assert session.execute('final_answer("discard")\nraise ValueError("later")').final_answer is None
    assert session.execute('import math\nprint(math.sqrt(9))').stdout == '3.0\n'
    assert session.execute('import subprocess').status == 'error'
    assert session.execute('open("allowed", "w").write("ok")').status == 'completed'
    assert (configured[0]/'allowed').read_text() == 'ok'

def test_completeness_runs_inside_worker(session):
    assert session.check_complete('for i in range(2):').status == 'incomplete'
    assert session.check_complete('for i in range(2):\n    print(i)').status == 'incomplete'
    assert session.check_complete('for i in range(2):\n    print(i)\n').status == 'complete'
    assert session.check_complete('if :').status == 'syntax_error'
    assert session.execute('for i in range(2):\n    print(i)').stdout == '0\n1\n'

def test_output_limit_destroys_state_without_replaying_mutations(session, configured):
    result = session.execute('open("counter", "a").write("+")\nprint("x"*1000000)')
    assert result.status == 'output_limit' and result.state_lost and len(result.stdout.encode()) <= 2048
    fresh = session.execute('print("fresh")')
    assert fresh.namespace_reset and fresh.stdout == 'fresh\n'
    assert (configured[0]/'counter').read_text() == '+'

def test_timeout_preserves_partial_output_and_resets(session):
    result = session.execute('print("partial", flush=True)\nwhile True: pass', timeout_seconds=.15)
    assert result.status == 'timeout' and result.stdout == 'partial\n' and result.state_lost
    assert session.execute('print("reset")').namespace_reset

def test_real_worker_memory_limit_is_parent_confirmed(session):
    result = session.execute('print("partial", flush=True)\nblocks=[]\nwhile True: blocks.append(bytearray(1024*1024))')
    assert result.status == 'memory_limit' and result.stdout == 'partial\n' and result.state_lost
    assert session.execute('print("reset")').namespace_reset

@pytest.mark.parametrize('source,kind', [('raise KeyboardInterrupt()', KeyboardInterrupt),
                                         ('raise SystemExit(7)', SystemExit)])
def test_remote_control_flow_propagates_after_cleanup(session, source, kind):
    with pytest.raises(kind) as caught: session.execute(source)
    if kind is SystemExit: assert caught.value.code == 7
    assert session.state is SessionState.DEAD

def test_repeated_answer_caught_keeps_first(session):
    result = session.execute('final_answer("first")\ntry:\n    final_answer("second")\nexcept RuntimeError:\n    pass')
    assert result.status == 'completed' and result.final_answer == 'first'

def test_changed_authority_refuses_before_submission(session, configured):
    work, _ = configured
    work.rename(work.with_name('previous'))
    work.mkdir()
    result = session.execute('open("must-not-exist", "w").write("bad")')
    assert result.status == 'setup_error' and result.state_lost
    assert not (work/'must-not-exist').exists()
    assert session.execute('print("new authority")').namespace_reset

def test_kernel_denials_and_raw_stdout_corruption(configured):
    work, cfg = configured
    (work/'.env').write_text('fixture-secret')
    outside = work.parent/'outside'; outside.write_text('fixture')
    cfg.authorized_imports += ['os', 'socket']
    s = create_native_session(cfg)
    try:
        for code in [f'import os\nos.open({str(outside)!r}, os.O_RDONLY)',
                     'import os\nos.fork()',
                     'import socket\nsocket.create_connection(("127.0.0.1",9), timeout=1)',
                     'open(".env").read()']:
            result = s.execute(code)
            assert result.status == 'error' and 'PermissionError' in result.error
        result = s.execute('print("prior", flush=True)\nimport os\nos.write(1,b"broken")')
        assert result.status == 'protocol_error' and result.stdout == 'prior\n' and result.state_lost
    finally: s.close()

def test_pending_cleanup_retains_ownership_and_blocks_replacement(configured, monkeypatch):
    from agent_smith.sandbox import native_session as native
    from agent_smith.sandbox.native_spawn import NativeCleanupError
    monkeypatch.setattr(native, '_PENDING', [])
    calls = []
    class Child:
        failing = True
        def close(self):
            if self.failing: raise NativeCleanupError(self)
            calls.append('child')
    class Context:
        def __exit__(self, *args): calls.append('context')
    backend = native.NativeBackend(configured[1])
    child = Child()
    backend._children = [(child, Context())]
    backend._stage_context = Context()
    backend._scratch_context = Context()
    with pytest.raises(NativeCleanupError): backend.close()
    assert backend in native._PENDING and calls == []
    with pytest.raises(NativeCleanupError): native._pending_cleanup()
    child.failing = False
    native._pending_cleanup()
    assert backend not in native._PENDING and calls == ['child', 'context', 'context', 'context']

def test_parent_never_compiles_source_and_original_config_is_frozen(configured, monkeypatch):
    import codeop
    s = create_native_session(configured[1])
    configured[1].allowed_directories = ['/not-present']
    configured[1].max_stdout_bytes = 1
    monkeypatch.setattr(codeop, 'compile_command', lambda *args, **kwargs: pytest.fail('parent compiled source'))
    try:
        assert s.check_complete('value=21').status == 'complete'
        assert s.execute('value=21\nvalue*2').stdout == '42\n'
    finally: s.close()

def test_unknown_sigkill_is_not_memory_limit(session):
    child = session._backend._child
    child.terminate()
    assert child.observe_exit(1)
    result = session.execute('pass')
    assert result.status == 'worker_crash' and result.state_lost

def test_cancellation_and_setup_deadline(configured):
    _, cfg = configured
    event = threading.Event()
    s = create_native_session(cfg, cancelled=event.is_set)
    try:
        assert s.check_complete('', timeout_seconds=.001).status == 'timeout'
        assert s.check_complete('').status == 'complete'
        timer = threading.Timer(.1, event.set); timer.start()
        try: result = s.execute('while True: pass')
        finally: timer.join()
        assert result.status == 'cancelled' and result.state_lost
    finally: s.close()
