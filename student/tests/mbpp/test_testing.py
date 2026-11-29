"""Public adapter with fake owners: source strings are NEVER executed here."""
from dataclasses import replace
import importlib
import json
import threading

import pytest
from pydantic import ValidationError

from agent_smith.mbpp.server_config import MBPPServerConfig
from agent_smith.sandbox.config import SandboxConfig
from agent_smith.sandbox.native_tests import NativeTestCleanupError, NativeTestSetupError
from agent_smith.sandbox.protocol import ControlFlow
from agent_smith.sandbox.test_protocol import (
    TestEventCollector as Collector, TestExecution as Execution, encode_test_frame,
)


def config(**changes):
    return MBPPServerConfig(**(dict(task_id=7, test_imports=['import math'],
        test_list=['canonical'] * 3, sandbox=SandboxConfig(allowed_directories=[],
        max_memory_mb=64), task_deadline=12345.25) | changes))


def observed(status='passed', code=None, *, prefix=1, active=None, total=3):
    """Only feed typed synthetic events, without interpreting any source."""
    job = dict(version=1, id=1, op='run_tests', candidate_code='', test_imports=[],
               test_list=[''] * total)
    collector = Collector(job)
    def send(kind, **fields):
        collector.feed(encode_test_frame(dict(version=1, id=1, type=kind, **fields)))
    if status in ('passed', 'unverified'):
        prefix = total
    elif code in ('candidate_load_error', 'import_load_error', 'test_load_error'):
        prefix = 0
    for i in range(1, prefix + 1):
        send('test_started', index=i)
        send('test_passed', index=i)
    if status in ('timeout', 'cancelled', 'memory_limit', 'output_limit', 'protocol_error', 'worker_crash'):
        if active is not None:
            send('test_started', index=active)
        return collector.failure(status, 'parent supervision stopped')
    failed = int(status == 'failed')
    errored = int(status == 'error' and code == 'test_error')
    index = prefix + 1 if failed or errored else None
    if index is not None:
        send('test_started', index=index)
    send('test_report', status=status, total=total, passed=prefix, failed=failed,
         errored=errored, not_run=total-prefix-failed-errored, test_index=index,
         error_code=code, error='observed diagnostic' if code else None)
    return collector.finish()


@pytest.fixture
def api():
    return importlib.import_module('agent_smith.mbpp.testing')


@pytest.fixture
def fake(api, monkeypatch):
    class Owner:
        instances = []
        result = observed()
        exception = None
        fail_cleanup = False
        hook = None
        def __init__(self, settings, *, task_deadline, cancelled):
            self.settings, self.deadline, self.cancelled = settings, task_deadline, cancelled
            self.last_result = None
            self.cleanup_failed = False
            self.jobs = []
            self.instances.append(self)
        def run(self, job):
            self.jobs.append(job)
            if type(self).hook is not None:
                type(self).hook()
            self.last_result = type(self).result
            self.cleanup_failed = type(self).fail_cleanup
            if type(self).exception is not None:
                raise type(self).exception
            return self.last_result
        def close(self):
            pytest.fail('adapter must not double-close the one-shot native owner')
    monkeypatch.setattr(api, '_NativeTestRun', Owner)
    return Owner


@pytest.mark.parametrize('status,code', [
    ('passed', None), ('unverified', None), ('failed', 'assertion_failed'),
    ('error', 'test_error'), ('error', 'candidate_load_error'),
    ('error', 'import_load_error'), ('error', 'test_load_error'),
])
def test_maps_each_normal_terminal_without_changing_bookkeeping(api, fake, status, code):
    total = 0 if status == 'unverified' else 3
    fake.result = observed(status, code, total=total)
    runner = api.PublicTestRunner(config(test_list=['canonical'] * total))
    result = runner.run('candidate data')
    assert result.task_id == 7 and result.status == status and result.terminal_received
    report = result.report
    assert (report.total, report.passed, report.failed, report.errored, report.not_run) == (
        total, fake.result.passed, fake.result.failed, fake.result.errored, fake.result.not_run)
    assert report.status == status and report.error_code == code
    assert report.test_index == fake.result.report.test_index
    assert report.failure_details == (('observed diagnostic',) if code else ())
    assert result.verified == (status == 'passed')
    assert result.supervision_error_code is result.supervision_error is None
    assert runner.last_execution is fake.result and runner.last_outcome is result
    assert not runner.cleanup_failed


@pytest.mark.parametrize('status', ['timeout', 'cancelled', 'memory_limit', 'output_limit',
                                    'protocol_error', 'worker_crash'])
@pytest.mark.parametrize('prefix,active', [(0, None), (0, 1), (1, None), (1, 2), (3, None)])
def test_partial_parent_failure_never_fabricates_completed_tests(api, fake, status, prefix, active):
    fake.result = observed(status, prefix=prefix, active=active)
    result = api.PublicTestRunner(config()).run('')
    assert result.status == status and not result.verified and not result.terminal_received
    assert result.supervision_error_code == status
    assert result.supervision_error == 'parent supervision stopped'
    report = result.report
    assert report.status == ('timeout' if status == 'timeout' else 'infrastructure_error')
    assert report.error_code == status and report.test_index == active
    assert (report.passed, report.failed, report.errored, report.not_run) == (prefix, 0, 0, 3-prefix)


@pytest.mark.parametrize('terminal,code', [('passed', None), ('failed', 'assertion_failed'),
                                          ('error', 'test_error')])
@pytest.mark.parametrize('stop', ['timeout', 'cancelled'])
def test_parent_stop_keeps_terminal_evidence_separate(api, fake, terminal, code, stop):
    prior = observed(terminal, code)
    fake.result = replace(prior, status=stop, error='finalization stopped', truncated=True)
    result = api.PublicTestRunner(config()).run('')
    assert result.status == stop and not result.verified and result.terminal_received
    assert result.report.status == terminal and result.report.passed == prior.passed
    assert result.report.failed == prior.failed and result.report.errored == prior.errored
    assert result.report.not_run == prior.not_run and result.report.test_index == prior.report.test_index
    assert result.report.failure_details == (('observed diagnostic',) if code else ())
    assert result.supervision_error_code == stop and result.supervision_error == 'finalization stopped'


def test_config_snapshot_fresh_owner_fixed_deadline_job_ids_and_sources(api, fake):
    original = config()
    runner = api.PublicTestRunner(original)
    object.__setattr__(original, 'task_id', 99)
    object.__setattr__(original, 'test_list', ('mutated',))
    object.__setattr__(original, 'task_deadline', 99999)
    def mutate_first_owner_only():
        if len(fake.instances) == 1:
            fake.instances[-1].settings.authorized_imports.clear()
    fake.hook = mutate_first_owner_only
    for candidate in ('first', 'second'):
        assert runner.run(candidate).task_id == 7
    first, second = fake.instances
    assert first is not second and len(first.jobs) == len(second.jobs) == 1
    assert [o.jobs[0].id for o in fake.instances] == [1, 2]
    assert [o.jobs[0].candidate_code for o in fake.instances] == ['first', 'second']
    assert all(o.jobs[0].test_list == ('canonical',)*3 for o in fake.instances)
    assert all(o.jobs[0].test_imports == ('import math',) for o in fake.instances)
    assert first.deadline == second.deadline == 12345.25
    assert first.settings.allowed_directories == second.settings.allowed_directories == []
    assert first.settings.authorized_imports == [] and second.settings.authorized_imports
    assert first.cancelled() is False


@pytest.mark.parametrize('candidate', [None, True, b'pass', object(), '\ud800', 'x'*65537, 'é'*32769])
def test_invalid_source_never_creates_owner(api, fake, candidate):
    runner = api.PublicTestRunner(config())
    with pytest.raises(ValueError):
        runner.run(candidate)
    assert fake.instances == [] and runner.last_execution is runner.last_outcome is None


def test_source_subclass_hooks_are_not_called(api, fake):
    class Source(str):
        def encode(self, *a, **kw):
            pytest.fail('source hooks must not run')
    with pytest.raises(ValueError):
        api.PublicTestRunner(config()).run(Source('x'))
    assert not fake.instances


def test_remaining_config_and_codec_combined_budgets_precede_owner(api, fake):
    runner = api.PublicTestRunner(config(test_imports=[], test_list=['123'],
        sandbox=SandboxConfig(allowed_directories=[], max_code_bytes=4)))
    with pytest.raises(ValueError): runner.run('xx')
    fake.result = observed('passed', total=1)
    runner.run('é'[:0] + 'x')
    huge = api.PublicTestRunner(config(test_imports=['x'*65536], test_list=['x'*65536]*3,
        sandbox=SandboxConfig(allowed_directories=[], max_code_bytes=1048576)))
    with pytest.raises(ValueError): huge.run('x')
    assert len(fake.instances) == 1


def test_cancel_callback_is_trusted_plumbing_and_not_extra_source_authority(api, fake):
    runner = api.PublicTestRunner(config())
    callback = lambda: True
    runner.run('', cancelled=callback)
    assert fake.instances[-1].cancelled is callback
    with pytest.raises(ValueError): runner.run('', cancelled=True)
    for kwargs in ({'test_list': []}, {'task_id': 8}, {'sandbox': {}}, {'task_deadline': 999}):
        with pytest.raises(TypeError): runner.run('', **kwargs)
    assert len(fake.instances) == 1


@pytest.mark.parametrize('exception', [NativeTestSetupError('refused'),
    NativeTestCleanupError('uncertain'), KeyboardInterrupt(), SystemExit(9), RuntimeError('programming')])
def test_primary_errors_and_control_flow_propagate_with_last_execution(api, fake, exception):
    runner = api.PublicTestRunner(config())
    fake.result = observed('failed', 'assertion_failed')
    fake.exception = exception
    fake.fail_cleanup = isinstance(exception, NativeTestCleanupError)
    with pytest.raises(type(exception)) as caught: runner.run('')
    assert caught.value is exception
    assert runner.last_execution is fake.result and runner.last_outcome is None
    assert runner.cleanup_failed == fake.fail_cleanup
    assert runner._owner is fake.instances[0]
    fake.exception = None
    if fake.fail_cleanup:
        with pytest.raises(NativeTestCleanupError): runner.run('')
        assert len(fake.instances) == 1
    else:
        assert runner.run('').status == 'failed'  # lock released even for BaseException


def test_stale_observations_cleared_only_after_admission(api, fake):
    runner = api.PublicTestRunner(config())
    runner.run('')
    fake.result, fake.exception = None, NativeTestSetupError('refused')
    with pytest.raises(NativeTestSetupError): runner.run('')
    assert runner.last_execution is runner.last_outcome is None
    fake.exception = None
    with pytest.raises(ValueError): runner.run(None)
    assert runner.last_execution is runner.last_outcome is None


def test_threaded_busy_rejects_without_wait_or_second_owner(api, fake):
    runner = api.PublicTestRunner(config())
    entered, release = threading.Event(), threading.Event()
    def held():
        entered.set()
        assert release.wait(3)
    fake.hook = held
    outcomes, failures = [], []
    def run():
        try: outcomes.append(runner.run('first'))
        except BaseException as exc: failures.append(exc)
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(3)
        with pytest.raises(api.PublicTestBusyError): runner.run('second')
        assert len(fake.instances) == 1 and runner.last_outcome is None
    finally:
        release.set(); thread.join(3)
    assert not thread.is_alive() and not failures and len(outcomes) == 1
    fake.hook = None
    assert runner.run('third').verified and len(fake.instances) == 2


def test_constructor_pure_revalidates_config_and_job_id_exhaustion(api, fake, monkeypatch):
    import os
    import time
    original = config()
    def forbidden(*a, **kw): pytest.fail('constructor must be pure')
    monkeypatch.setattr(os, 'open', forbidden)
    monkeypatch.setattr(time, 'monotonic', forbidden)
    runner = api.PublicTestRunner(original)
    assert not fake.instances
    with pytest.raises(ValueError): api.PublicTestRunner({})
    object.__setattr__(original, 'test_list', ('\ud800',))
    with pytest.raises(ValueError): api.PublicTestRunner(original)
    runner._next_job_id = 2**63
    with pytest.raises(RuntimeError): runner.run('')
    assert not fake.instances


def test_control_flow_observation_is_not_a_model_result_even_if_returned(api, fake):
    fake.result = Execution('control_flow', 3, 1, 2, control_flow=ControlFlow('system_exit', 17))
    runner = api.PublicTestRunner(config())
    with pytest.raises(SystemExit) as caught: runner.run('')
    assert caught.value.code == 17 and runner.last_execution is fake.result
    assert runner.last_outcome is None


@pytest.mark.parametrize('text', ['é😀', '\x00\n\t"\\', 'a'])
def test_entire_json_budget_utf8_escaping_and_metadata_not_just_streams(api, fake, text):
    prior = observed('failed', 'assertion_failed')
    fake.result = replace(prior, stdout=text * 70000, stderr=text * 70000)
    result = api.PublicTestRunner(config(task_id=2**63-1)).run('')
    payload = result.to_json_bytes()
    assert len(payload) <= 65536 and result.report.truncated
    assert result.report.failure_details == ('observed diagnostic',)
    assert result.report.failed == 1 and result.report.passed == 1 and result.report.test_index == 2
    assert result.task_id == 2**63-1 and result.status == 'failed'
    assert fake.result.stdout.startswith(result.report.stdout)
    assert fake.result.stderr.startswith(result.report.stderr)
    assert json.loads(payload) == result.model_dump(mode='json')
    assert payload == json.dumps(result.model_dump(mode='json'), ensure_ascii=False,
        allow_nan=False, separators=(',', ':')).encode('utf-8')


def test_whole_payload_exact_limit_is_accepted_then_explicitly_truncated(api, fake):
    runner = api.PublicTestRunner(config())
    baseline = runner.run('')
    room = 65536-len(baseline.to_json_bytes())
    fake.result = replace(observed(), stdout='a'*room)
    exact = runner.run('')
    assert len(exact.to_json_bytes()) == 65536 and not exact.report.truncated
    fake.result = replace(fake.result, stdout=fake.result.stdout+'a')
    over = runner.run('')
    assert len(over.to_json_bytes()) <= 65536 and over.report.truncated
    assert len(over.report.stdout) < len(fake.result.stdout)


def test_diagnostic_priority_and_no_oversized_string_reaches_encoder(api, fake, monkeypatch):
    diagnostic = '\x00'*4096
    fake.result = replace(observed('failed', 'assertion_failed'),
        report=replace(observed('failed', 'assertion_failed').report, error=diagnostic),
        stdout='a'*2000000, stderr='b'*2000000)
    real_iterencode = json.JSONEncoder.iterencode
    def checked(self, data, *a, **kw):
        def walk(value):
            if type(value) is str: assert len(value) <= 65536
            elif type(value) is dict:
                for item in value.values(): walk(item)
            elif type(value) in (list, tuple):
                for item in value: walk(item)
        walk(data)
        return real_iterencode(self, data, *a, **kw)
    monkeypatch.setattr(json.JSONEncoder, 'iterencode', checked)
    result = api.PublicTestRunner(config()).run('')
    assert result.report.failure_details == (diagnostic,)
    assert result.report.stdout and result.report.stderr == '' and result.report.truncated
    assert len(result.to_json_bytes()) <= 65536


def test_outcome_schema_immutable_derived_verified_and_cross_field_validation(api, fake):
    import jsonschema
    result = api.PublicTestRunner(config()).run('')
    data = json.loads(result.to_json_bytes())
    assert set(data) == {'task_id', 'status', 'verified', 'terminal_received', 'report',
                         'supervision_error_code', 'supervision_error'}
    schema = api.MBPPTestOutcome.model_json_schema(mode='serialization')
    jsonschema.validate(data, schema)
    assert schema['properties']['verified']['readOnly']
    with pytest.raises(ValidationError): result.status = 'failed'
    with pytest.raises(ValidationError): result.report.passed = 0
    fields = result.model_dump(exclude={'verified'})
    for changes in ({'verified': False}, {'task_id': True}, {'terminal_received': False},
                    {'status': 'failed'}, {'supervision_error_code': 'timeout'},
                    {'supervision_error': 'unexpected'}):
        with pytest.raises(ValidationError): api.MBPPTestOutcome(**(fields | changes))
    # The nested report's raw 64 KiB allowance is NOT the whole outcome budget.
    with pytest.raises(ValidationError):
        api.MBPPTestOutcome(**(fields | {'report': result.report.model_dump() | {'stdout': 'a'*65536}}))


@pytest.mark.parametrize('terminal', [False, True])
def test_supervision_metadata_and_escaped_terminal_diagnostics_share_whole_budget(api, fake, terminal):
    prior = observed('failed', 'assertion_failed') if terminal else observed('timeout', prefix=3)
    fake.result = replace(prior, status='timeout', error='\x00'*4096,
                          stdout='😀"\x00'*40000, stderr='é'*40000)
    result = api.PublicTestRunner(config(task_id=2**63-1)).run('')
    assert result.supervision_error == '\x00'*4096
    assert result.report.truncated and len(result.to_json_bytes()) <= 65536
    assert result.report.passed == prior.passed and result.report.failed == prior.failed
    assert result.report.not_run == prior.not_run and result.terminal_received == terminal
    assert result.report.failure_details == (('observed diagnostic',) if terminal else ())
    # A UTF-8/escape boundary can leave <6 bytes available for the next stream.
    assert result.report.stdout and len(result.report.stderr.encode('utf-8')) < 6


def test_small_combined_streams_and_diagnostic_are_preserved_without_truncation(api, fake):
    fake.result = replace(observed('error', 'test_error'), stdout='héllo 😀\n', stderr='"\\\x00')
    result = api.PublicTestRunner(config()).run('')
    assert result.report.stdout == fake.result.stdout and result.report.stderr == fake.result.stderr
    assert result.report.failure_details == (fake.result.report.error,)
    assert not result.report.truncated


@pytest.mark.parametrize('status', ['timeout', 'cancelled'])
def test_empty_tests_without_terminal_are_parent_failures_not_unverified(api, fake, status):
    fake.result = observed(status, total=0, prefix=0)
    result = api.PublicTestRunner(config(test_list=[])).run('')
    assert result.status == status and not result.terminal_received and not result.verified
    assert result.report.total == result.report.not_run == 0 and result.report.test_index is None


@pytest.mark.parametrize('exception', [KeyboardInterrupt(), SystemExit(13)])
def test_primary_control_flow_with_uncertain_cleanup_retains_owner_and_blocks_replacement(api, fake, exception):
    fake.result = Execution('control_flow', 3, 1, 2,
        control_flow=ControlFlow('keyboard_interrupt' if isinstance(exception, KeyboardInterrupt)
                                 else 'system_exit', None if isinstance(exception, KeyboardInterrupt) else 13))
    fake.fail_cleanup, fake.exception = True, exception
    runner = api.PublicTestRunner(config())
    with pytest.raises(type(exception)) as caught: runner.run('')
    assert caught.value is exception and runner.cleanup_failed
    assert runner.last_execution is fake.result and runner.last_outcome is None
    owner = runner._owner
    with pytest.raises(NativeTestCleanupError): runner.run('')
    assert runner._owner is owner and len(fake.instances) == 1
    assert runner.last_execution is fake.result


def test_returned_observation_with_failed_cleanup_is_never_a_service_outcome(api, fake):
    fake.fail_cleanup = True
    runner = api.PublicTestRunner(config())
    with pytest.raises(NativeTestCleanupError): runner.run('')
    assert runner.last_execution.verified and runner.last_outcome is None and runner.cleanup_failed


def test_owner_construction_failure_clears_stale_observations_and_releases_lock(api, fake, monkeypatch):
    runner = api.PublicTestRunner(config())
    runner.run('')
    error = KeyboardInterrupt()
    def fail(*a, **kw): raise error
    monkeypatch.setattr(api, '_NativeTestRun', fail)
    with pytest.raises(KeyboardInterrupt) as caught: runner.run('')
    assert caught.value is error and runner.last_execution is runner.last_outcome is None
    monkeypatch.setattr(api, '_NativeTestRun', fake)
    assert runner.run('').verified
    assert [owner.jobs[0].id for owner in fake.instances] == [1, 3]  # no reuse on constructor failure


def test_invalid_admitted_call_clears_prior_success_and_does_not_consume_id(api, fake):
    runner = api.PublicTestRunner(config())
    runner.run('')
    with pytest.raises(ValueError): runner.run(None)
    assert runner.last_outcome is runner.last_execution is None
    runner.run('')
    assert [owner.jobs[0].id for owner in fake.instances] == [1, 2]


def test_exact_utf8_candidate_limit_includes_canonical_sources(api, fake):
    fake.result = observed('unverified', total=0)
    runner = api.PublicTestRunner(config(test_imports=[], test_list=[]))
    runner.run('é'*32768)
    assert fake.instances[0].jobs[0].candidate_code == 'é'*32768
    with pytest.raises(ValueError): runner.run('é'*32768+'x')
    assert len(fake.instances) == 1


def test_reentrant_busy_does_not_clear_last_execution_or_outcome(api, fake):
    runner = api.PublicTestRunner(config())
    original = runner.run('')
    runner._lock.acquire()
    try:
        with pytest.raises(api.PublicTestBusyError): runner.run('')
        assert runner.last_outcome is original and runner.last_execution is fake.result
    finally:
        runner._lock.release()


@pytest.mark.parametrize('changes', [
    {'terminal_received': True}, {'status': 'passed'},
    {'report': {'status': 'failed', 'total': 3, 'passed': 1, 'failed': 1,
                'errored': 0, 'not_run': 1, 'test_index': 2}},
    {'supervision_error_code': 'worker_crash'}, {'supervision_error_code': None},
    {'supervision_error': None}, {'supervision_error': ''},
    {'supervision_error': 'é'*2049}, {'supervision_error': '\ud800'},
])
def test_partial_outcome_cross_field_metadata_is_strict(api, fake, changes):
    fake.result = observed('timeout', prefix=1, active=2)
    result = api.PublicTestRunner(config()).run('')
    with pytest.raises(ValidationError):
        api.MBPPTestOutcome(**(result.model_dump(exclude={'verified'}) | changes))


def test_report_is_detached_and_revalidated_not_trusted_by_instance_history(api, fake):
    result = api.PublicTestRunner(config()).run('')
    fields = result.model_dump(exclude={'verified', 'report'})
    copied = api.MBPPTestOutcome(**fields, report=result.report)
    assert copied.report is not result.report and copied.report == result.report
    invalid = result.report.model_copy(update={'passed': 1})
    with pytest.raises(ValidationError): api.MBPPTestOutcome(**fields, report=invalid)
