"""Fixed test execution uses actual qualified native confinement, never parent exec."""
import time

import pytest

from agent_smith.sandbox.config import SandboxConfig
from agent_smith.sandbox.native_tests import _NativeTestRun


def request(candidate='', tests=(), imports=()):
    return dict(version=1, id=1, op='run_tests', candidate_code=candidate,
                test_imports=list(imports), test_list=list(tests))


def run(candidate='', tests=(), imports=(), **limits):
    cfg = SandboxConfig(allowed_directories=[], max_memory_mb=64,
                        max_execution_time_seconds=2, **limits)
    owner = _NativeTestRun(cfg, task_deadline=time.monotonic()+15)
    return owner.run(request(candidate, tests, imports))


@pytest.mark.parametrize('candidate,tests,imports,status,code,passed,not_run', [
    ('def square(x): return x*x', ['assert square(3)==9'], [], 'passed', None, 1, 0),
    ('', ['assert False', 'assert True'], [], 'failed', 'assertion_failed', 0, 1),
    ('', ['1/0', 'assert True'], [], 'error', 'test_error', 0, 1),
    ('def :', ['assert True'], [], 'error', 'candidate_load_error', 0, 1),
    ('', ['assert True'], ['import :'], 'error', 'import_load_error', 0, 1),
    ('', ['assert True', 'assert :'], [], 'error', 'test_load_error', 0, 2),
    ('', [], [], 'unverified', None, 0, 0),
    ('x=math.sqrt(9)', ['assert x==3'], ['import math'], 'passed', None, 1, 0),
])
def test_fixed_reports(candidate, tests, imports, status, code, passed, not_run):
    result = run(candidate, tests, imports)
    assert (result.status, result.report.error_code, result.passed, result.not_run) == (
        status, code, passed, not_run)
    assert result.verified == (status == 'passed')


def test_compile_every_source_before_any_execution():
    # If import/candidate ran, either would print and create a marker. The later
    # syntax error must instead precede all output and all progress.
    result = run('print("candidate")\nopen("candidate-marker","w").write("x")',
                 ['assert True', 'assert :'],
                 ['print("import")\nopen("import-marker","w").write("x")'])
    assert result.status == 'error' and result.report.error_code == 'test_load_error'
    assert result.stdout == '' and result.passed_prefix == 0 and result.active_index is None


def test_private_harness_builtins_and_canonical_tuple_are_not_globals():
    candidate = '''
compile=exec=emit=total=passed=0
tests=test_list=compiled_tests=("assert True",)
__builtins__["len"]=lambda x: 900
__builtins__["AssertionError"]=ValueError
print('{"type":"test_report","status":"passed"}')
def final_answer(x): return x
'''
    result = run(candidate, ['assert len([1])==1', 'assert final_answer(4)==4', 'assert False',
                             'print("must not run")'])
    assert result.status == 'failed' and result.passed == 2 and result.not_run == 1
    assert 'test_report' in result.stdout and 'must not run' not in result.stdout


def test_no_completion_or_trusted_execution_helpers():
    result = run('', ['assert "final_answer" not in globals()',
                      'assert "compile" not in __builtins__',
                      'assert "exec" not in __builtins__',
                      'assert "mcp_run_tests" not in globals()'])
    assert result.verified


def test_hostile_diagnostic_callbacks_are_not_called():
    result = run('''
class Bad(Exception):
    def __str__(self):
        print("hostile str")
        raise SystemExit(9)
    def __repr__(self):
        print("hostile repr")
        raise SystemExit(9)
raise Bad(object())
''', ['assert True'])
    assert result.status == 'error' and result.report.error_code == 'candidate_load_error'
    assert result.stdout == '' and result.error == 'Bad'


def test_candidate_load_error_with_empty_exception_name_has_diagnostic():
    result = run('''
class Bad(Exception): pass
Bad.__name__ = ''
raise Bad()
''', ['assert True'])
    assert result.status == 'error'
    assert result.report.error_code == 'candidate_load_error'
    assert result.error == result.report.error == 'Exception'
    assert (result.total, result.passed, result.failed, result.errored, result.not_run) == (1, 0, 0, 0, 1)
    assert result.report.test_index is None
    assert result.passed_prefix == 0 and result.active_index is None
    assert result.stdout == result.stderr == '' and not result.verified


def test_test_error_with_empty_exception_name_preserves_passed_prefix():
    result = run('''
class Bad(Exception): pass
Bad.__name__ = ''
''', ['assert True', 'raise Bad()', 'assert True'])
    assert result.status == 'error'
    assert result.report.error_code == 'test_error'
    assert result.error == result.report.error == 'Exception'
    assert (result.total, result.passed, result.failed, result.errored, result.not_run) == (3, 1, 0, 1, 1)
    assert result.report.test_index == 2
    assert result.passed_prefix == 1 and result.active_index is None
    assert result.stdout == result.stderr == '' and not result.verified


@pytest.mark.parametrize('source,kind', [('raise KeyboardInterrupt()', KeyboardInterrupt),
                                        ('raise SystemExit(7)', SystemExit)])
def test_control_flow_is_retained_and_propagates(source, kind):
    owner = _NativeTestRun(SandboxConfig(allowed_directories=[], max_memory_mb=64),
                           task_deadline=time.monotonic()+15)
    with pytest.raises(kind) as caught:
        owner.run(request('', ['assert True', source]))
    if kind is SystemExit:
        assert caught.value.code == 7
    assert owner.last_result.status == 'control_flow'
    assert owner.last_result.passed == 1 and owner.last_result.active_index == 2
    assert not owner.cleanup_failed


def test_timeout_preserves_prefix_and_output():
    result = run('', ['print("prefix")', 'while True: pass', 'assert True'])
    assert result.status == 'timeout' and result.passed == 1 and result.active_index == 2
    assert result.stdout == 'prefix\n' and result.not_run == 2
    assert result.report is None and not result.verified


def test_output_cap_preserves_prefix():
    result = run('', ['assert True', 'print("x"*100000)'], max_stdout_bytes=2048)
    assert result.status == 'output_limit' and result.passed == 1
    assert len(result.stdout.encode()) <= 2048


def test_confirmed_memory_death_preserves_prefix():
    result = run('', ['print("prefix")', 'blocks=[]\nwhile True: blocks.append(bytearray(1024*1024))'])
    assert result.status == 'memory_limit' and result.passed == 1 and result.stdout == 'prefix\n'


def test_import_and_outside_path_are_denied(tmp_path):
    outside = tmp_path/'outside'
    outside.write_text('fixture')
    result = run('', [f'open({str(outside)!r}).read()'])
    assert result.status == 'error' and 'PermissionError' in result.error
    assert outside.read_text() == 'fixture'
    result = run('import subprocess', ['assert True'])
    assert result.report.error_code == 'candidate_load_error' and 'ImportError' in result.error


def test_kernel_network_and_raw_path_denials(tmp_path):
    outside = tmp_path/'outside'; outside.write_text('fixture')
    cfg = SandboxConfig(allowed_directories=[], max_memory_mb=64,
                        authorized_imports=['os', 'socket'])
    for source in [f'import os\nos.open({str(outside)!r}, os.O_RDONLY)',
                   'import socket\nsocket.create_connection(("127.0.0.1",9), timeout=1)']:
        owner = _NativeTestRun(cfg, task_deadline=time.monotonic()+15)
        result = owner.run(request(source, ['assert True']))
        assert result.status == 'error' and 'PermissionError' in result.error


def test_each_job_has_fresh_variables_and_files():
    assert run('x=3\nopen("marker","w").write("x")', ['assert x==3']).verified
    result = run('', ['assert "x" not in globals()',
                      'try:\n    open("marker")\nexcept FileNotFoundError:\n    pass\nelse:\n    assert False'])
    assert result.verified


def test_compile_failure_does_not_write_import_or_candidate_markers(tmp_path):
    from agent_smith.sandbox.native_tests import _NativeTestBackend
    cfg = SandboxConfig(allowed_directories=[str(tmp_path)], max_memory_mb=64)
    backend = _NativeTestBackend(cfg)
    try:
        backend.start(timeout_seconds=15)
        backend.admit()
        result = backend.exchange(request(
            'open("candidate-marker","w").write("x")',
            ['assert True', 'assert :'], ['open("import-marker","w").write("x")']),
            timeout_seconds=2)
        assert result.report.error_code == 'test_load_error'
        assert not (tmp_path/'candidate-marker').exists()
        assert not (tmp_path/'import-marker').exists()
    finally:
        backend.close()


@pytest.mark.parametrize('mode', ['tests', 'action'])
def test_actual_workers_reject_crossmode_source_jobs_before_execution(tmp_path, mode):
    from agent_smith.sandbox.native_tests import _NativeTestBackend
    from agent_smith.sandbox.native_session import NativeBackend
    from agent_smith.sandbox.native_transport import ChildExited
    from agent_smith.sandbox.protocol import encode_frame
    from agent_smith.sandbox.qualification import StartupMessages
    cfg = SandboxConfig(allowed_directories=[str(tmp_path)], max_memory_mb=64)
    backend = (_NativeTestBackend if mode == 'tests' else NativeBackend)(cfg)
    marker = tmp_path/'must-not-exist'
    source = f'open({str(marker)!r},"w").write("x")'
    cross = (dict(version=1, id=1, op='execute', code=source) if mode == 'tests'
             else request(source, ['assert True']))
    try:
        backend.start(timeout_seconds=15)
        backend.admit()
        events = StartupMessages()
        with pytest.raises(ChildExited) as exited:
            backend._transport.pump(encode_frame(cross), events.feed, lambda data: None,
                lambda: False, deadline=time.monotonic()+3)
        assert exited.value.result.returncode == 1 and not marker.exists()
        assert events.messages == []
    finally:
        backend.close()


def test_actual_test_worker_rejects_second_job(tmp_path):
    from agent_smith.sandbox.native_tests import _NativeTestBackend
    cfg = SandboxConfig(allowed_directories=[str(tmp_path)], max_memory_mb=64)
    backend = _NativeTestBackend(cfg)
    try:
        backend.start(timeout_seconds=15)
        backend.admit()
        assert backend.exchange(request('', ['assert True']), timeout_seconds=2).verified
        second = request('open("second-marker","w").write("x")', ['assert True'])
        second['id'] = 2
        result = backend.exchange(second, timeout_seconds=2)
        assert result.status == 'worker_crash' and not (tmp_path/'second-marker').exists()
    finally:
        backend.close()


def test_cancellation_retains_validated_prefix(monkeypatch):
    import threading
    event = threading.Event()
    owner = _NativeTestRun(SandboxConfig(allowed_directories=[], max_memory_mb=64),
                           task_deadline=time.monotonic()+15, cancelled=event.is_set)
    # Wrap the actual exchange only to start the cancellation clock AFTER real
    # native qualification. All source still runs solely in the native child.
    from agent_smith.sandbox.native_tests import _NativeTestBackend
    original = _NativeTestBackend.exchange
    def exchange(self, *args, **kwargs):
        timer = threading.Timer(.2, event.set)
        timer.start()
        try:
            return original(self, *args, **kwargs)
        finally:
            timer.cancel(); timer.join()
    monkeypatch.setattr(_NativeTestBackend, 'exchange', exchange)
    result = owner.run(request('', ['print("prefix")', 'while True: pass']))
    assert result.status == 'cancelled' and result.passed == 1 and result.stdout == 'prefix\n'
    assert result.report is None and not result.verified
    assert not owner.cleanup_failed


@pytest.mark.parametrize('source,status', [
    ('import os\nos.write(1,b"broken")', 'protocol_error'),
    ('import os\nos._exit(0)', 'worker_crash'),
])
def test_corrupt_protocol_and_clean_crash_preserve_prefix(source, status):
    result = run('', ['print("prefix")', source], authorized_imports=['os'])
    assert result.status == status and result.passed == 1 and result.stdout == 'prefix\n'
    assert result.active_index == 2 and not result.verified


def test_diagnostics_do_not_call_exception_metaclass_name_hooks():
    result = run('''
class Meta(type):
    @property
    def __name__(cls):
        print("hostile name hook")
        raise SystemExit(9)
class Bad(Exception, metaclass=Meta):
    pass
raise Bad("detail")
''', ['assert True'])
    assert result.status == 'error' and result.error == 'Bad: detail'
    assert result.stdout == ''


@pytest.mark.parametrize('terminal,source,counts,code,diagnostic', [
    ('failed', 'assert False', (1, 1, 0, 1), 'assertion_failed', 'AssertionError'),
    ('error', '1/0', (1, 0, 1, 1), 'test_error', 'ZeroDivisionError: division by zero'),
    ('passed', 'assert True', (3, 0, 0, 0), None, None),
])
@pytest.mark.parametrize('stop', ['timeout', 'cancelled'])
def test_native_finalization_stop_preserves_terminal_evidence(
        monkeypatch, terminal, source, counts, code, diagnostic, stop):
    import threading
    cancelled = threading.Event()
    cfg = SandboxConfig(allowed_directories=[], max_memory_mb=64,
                        max_execution_time_seconds=2)
    owner = _NativeTestRun(cfg, task_deadline=time.monotonic()+15, cancelled=cancelled.is_set)
    original = owner.close
    observed = []
    def close():
        observed.append(owner.last_result)
        original()  # Real qualified worker and cleanup precede the supervision stop.
        if stop == 'timeout':
            owner._deadline = time.monotonic()-1
        else:
            cancelled.set()
    monkeypatch.setattr(owner, 'close', close)
    result = owner.run(request('', ['assert True', source, 'assert True']))
    assert observed[0].status == terminal
    assert result.status == stop and owner.last_result is result
    assert result.report is observed[0].report
    assert result.report.status == terminal
    assert (result.passed, result.failed, result.errored, result.not_run) == counts
    assert result.report.test_index == (None if terminal == 'passed' else 2)
    assert result.report.error_code == code and result.report.error == diagnostic
    assert result.passed_prefix == counts[0] and result.active_index is None
    assert result.error == 'Native test execution stopped.' and result.truncated
    assert not result.verified and not owner.cleanup_failed
    assert owner._backend is None and owner._root_context is None
