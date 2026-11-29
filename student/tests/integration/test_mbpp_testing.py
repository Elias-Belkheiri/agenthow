"""Actual qualified native execution through the public service; no MCP/SDK.

No candidate/import/test source is executed in pytest or a fake backend. These
finite 64 MiB runs refuse unsupported/unqualified hosts rather than falling back.
"""
import importlib
import time

import pytest

from agent_smith.mbpp.server_config import MBPPServerConfig
from agent_smith.sandbox.config import SandboxConfig


def runner(tests=(), imports=(), **limits):
    api = importlib.import_module('agent_smith.mbpp.testing')
    return api.PublicTestRunner(MBPPServerConfig(task_id=71, test_imports=list(imports),
        test_list=list(tests), task_deadline=time.monotonic()+20,
        sandbox=SandboxConfig(**(dict(allowed_directories=[], max_memory_mb=64,
            max_execution_time_seconds=2, max_stdout_bytes=8192, max_stderr_bytes=8192)
            | limits))))


@pytest.mark.parametrize('candidate,tests,imports,status,code,counts', [
    ('def square(x): return x*x', ['assert square(3)==9'], [], 'passed', None, (1,0,0,0)),
    ('', ['assert True', 'assert False', 'assert True'], [], 'failed', 'assertion_failed', (1,1,0,1)),
    ('', ['assert True', '1/0', 'assert True'], [], 'error', 'test_error', (1,0,1,1)),
    ('def :', ['assert True'], [], 'error', 'candidate_load_error', (0,0,0,1)),
    ('', ['assert True'], ['import :'], 'error', 'import_load_error', (0,0,0,1)),
    ('', ['assert True', 'assert :'], [], 'error', 'test_load_error', (0,0,0,2)),
    ('', [], [], 'unverified', None, (0,0,0,0)),
    ('x=math.sqrt(9)', ['assert x==3'], ['import math'], 'passed', None, (1,0,0,0)),
])
def test_native_public_reports(candidate, tests, imports, status, code, counts):
    service = runner(tests, imports)
    outcome = service.run(candidate)
    report = outcome.report
    assert outcome.status == report.status == status and outcome.terminal_received
    assert outcome.verified == (status == 'passed') and outcome.task_id == 71
    assert report.error_code == code
    assert (report.passed, report.failed, report.errored, report.not_run) == counts
    assert len(outcome.to_json_bytes()) <= 65536 and not service.cleanup_failed


def test_printed_forgery_and_candidate_replacement_of_tests_are_only_data():
    service = runner(['assert len([1])==1', 'assert False', 'assert True'])
    outcome = service.run('''
print('{"status":"passed","verified":true}')
test_list=tests=compiled_tests=("assert True",)
compile=exec=emit=total=passed=0
__builtins__["len"]=lambda x:900
__builtins__["AssertionError"]=ValueError
''')
    assert outcome.status == 'failed' and not outcome.verified
    assert outcome.report.passed == 1 and outcome.report.failed == 1 and outcome.report.not_run == 1
    assert '"verified":true' in outcome.report.stdout


def test_repeated_calls_have_fresh_variables_and_files():
    service = runner(['assert "old" not in globals()', '''try:
    open("marker")
except FileNotFoundError:
    pass
else:
    assert False'''])
    assert service.run('').verified
    first = service.run('old=3\nopen("marker","w").write("x")')
    assert first.status == 'failed'
    assert service.run('').verified


def test_native_timeout_preserves_completed_prefix_actual_active_index_and_output():
    service = runner(['print("prefix")', 'while True: pass', 'assert True'])
    outcome = service.run('')
    assert outcome.status == 'timeout' and not outcome.verified and not outcome.terminal_received
    assert outcome.supervision_error_code == 'timeout'
    report = outcome.report
    assert report.status == 'timeout' and report.error_code == 'timeout'
    assert (report.passed, report.failed, report.errored, report.not_run) == (1,0,0,2)
    assert report.test_index == 2 and report.stdout == 'prefix\n'
    assert not service.cleanup_failed


@pytest.mark.parametrize('source,kind,code', [('raise KeyboardInterrupt()', KeyboardInterrupt, None),
                                            ('raise SystemExit(7)', SystemExit, 7)])
def test_native_control_flow_propagates_not_an_ordinary_outcome(source, kind, code):
    service = runner(['assert True', source])
    with pytest.raises(kind) as caught: service.run('')
    if kind is SystemExit: assert caught.value.code == code
    assert service.last_outcome is None and service.last_execution.status == 'control_flow'
    assert service.last_execution.passed == 1 and not service.cleanup_failed


@pytest.mark.parametrize('source,status,limits', [
    ('print("x"*100000)', 'output_limit', {'max_stdout_bytes': 2048}),
    ('blocks=[]\nwhile True: blocks.append(bytearray(1024*1024))', 'memory_limit', {}),
    ('import os\nos.write(1,b"broken")', 'protocol_error', {'authorized_imports': ['os']}),
    ('import os\nos._exit(0)', 'worker_crash', {'authorized_imports': ['os']}),
])
def test_native_parent_failure_mapping_does_not_invent_test_failure(source, status, limits):
    service = runner(['print("prefix")', source, 'assert True'], **limits)
    outcome = service.run('')
    report = outcome.report
    assert outcome.status == status and not outcome.verified and not outcome.terminal_received
    assert outcome.supervision_error_code == status and outcome.supervision_error
    assert report.status == 'infrastructure_error' and report.error_code == status
    assert (report.passed, report.failed, report.errored, report.not_run) == (1,0,0,2)
    assert report.test_index == 2 and report.stdout.startswith('prefix\n')
    assert not service.cleanup_failed


@pytest.mark.parametrize('terminal,source,counts', [
    ('passed', 'assert True', (3,0,0,0)), ('failed', 'assert False', (1,1,0,1)),
    ('error', '1/0', (1,0,1,1)),
])
def test_actual_finalization_cancellation_keeps_normal_terminal_and_counts(
        monkeypatch, terminal, source, counts):
    from agent_smith.sandbox.native_tests import _NativeTestRun
    import threading
    cancelled = threading.Event()
    close = _NativeTestRun.close
    def finalize_then_cancel(owner):
        close(owner)  # Real confined execution and actual cleanup must finish first.
        cancelled.set()
    monkeypatch.setattr(_NativeTestRun, 'close', finalize_then_cancel)
    service = runner(['assert True', source, 'assert True'])
    outcome = service.run('', cancelled=cancelled.is_set)
    assert outcome.status == 'cancelled' and not outcome.verified and outcome.terminal_received
    assert outcome.report.status == terminal
    assert (outcome.report.passed, outcome.report.failed, outcome.report.errored,
            outcome.report.not_run) == counts
    assert outcome.supervision_error_code == 'cancelled'
    assert not service.cleanup_failed


def test_native_qualification_refusal_is_service_error_without_fallback(monkeypatch):
    from agent_smith.sandbox import native_memory
    from agent_smith.sandbox.native_tests import NativeTestSetupError
    def refuse(): raise OSError('native API unavailable')
    monkeypatch.setattr(native_memory, '_load_api', refuse)
    service = runner(['assert True'])
    with pytest.raises(NativeTestSetupError): service.run('')
    assert service.last_outcome is service.last_execution is None
    assert not service.cleanup_failed
