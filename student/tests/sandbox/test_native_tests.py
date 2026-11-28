"""Private one-shot ownership tests. Fake backends never execute source."""
import time
from pathlib import Path

import pytest

from agent_smith.sandbox import native_session, native_tests
from agent_smith.sandbox.config import SandboxConfig
from agent_smith.sandbox.protocol import ProtocolError
from agent_smith.sandbox.test_protocol import TestEventCollector as Collector, encode_test_frame
from tests.sandbox.test_test_worker import request


def passing(job):
    collector = Collector(job)
    collector.feed(encode_test_frame(dict(version=1, id=1, type='test_report', status='unverified',
        total=0, passed=0, failed=0, errored=0, not_run=0, test_index=None, error_code=None, error=None)))
    return collector.finish()


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(native_session, '_PENDING', [])
    class Backend:
        instances = []
        fail_close = False
        setup_failure = None
        def __init__(self, config, cancelled):
            self.config = config
            self.closed = False
            self.instances.append(self)
        def start(self, **kwargs):
            if self.setup_failure: raise self.setup_failure
        def admit(self): pass
        def exchange(self, job, **kwargs):
            self.job = job
            return passing(job)
        def close(self):
            if self.fail_close: raise OSError('private cleanup text')
            self.closed = True
    monkeypatch.setattr(native_tests, '_NativeTestBackend', Backend)
    return Backend


def owner(**kwargs):
    return native_tests._NativeTestRun(SandboxConfig(allowed_directories=[], max_memory_mb=64),
                                      task_deadline=time.monotonic()+10, **kwargs)


def test_explicit_private_roots_and_deadline_validation():
    with pytest.raises(ValueError):
        native_tests._NativeTestRun(SandboxConfig(), task_deadline=time.monotonic()+10)
    for value in (True, float('inf'), float('nan')):
        with pytest.raises(ValueError):
            native_tests._NativeTestRun(SandboxConfig(allowed_directories=[]), task_deadline=value)


def test_one_job_frozen_config_roots_removed(fake):
    cfg = SandboxConfig(allowed_directories=[], max_memory_mb=64, max_code_bytes=32)
    run = native_tests._NativeTestRun(cfg, task_deadline=time.monotonic()+10)
    cfg.max_code_bytes = 1
    result = run.run(request())
    backend = fake.instances[0]
    assert result.status == 'unverified' and backend.closed
    assert backend.config.max_code_bytes == 32
    assert len(backend.config.allowed_directories) == 1
    assert not Path(backend.config.allowed_directories[0]).exists()
    with pytest.raises(RuntimeError): run.run(request())


def test_invalid_job_and_source_budget_never_launch(fake):
    run = owner()
    with pytest.raises(ProtocolError): run.run({'op':'execute'})
    assert fake.instances == []
    cfg = SandboxConfig(allowed_directories=[], max_code_bytes=1)
    run = native_tests._NativeTestRun(cfg, task_deadline=time.monotonic()+10)
    with pytest.raises(ProtocolError): run.run(request('xx'))
    assert fake.instances == []


def test_expired_and_cancelled_always_finalize_without_launch(fake):
    run = native_tests._NativeTestRun(SandboxConfig(allowed_directories=[]),
                                      task_deadline=time.monotonic()-1)
    assert run.run(request()).status == 'timeout'
    assert owner(cancelled=lambda: True).run(request()).status == 'cancelled'
    assert fake.instances == []


def test_setup_refusal_is_not_worker_crash(fake):
    fake.setup_failure = RuntimeError('private setup detail')
    run = owner()
    with pytest.raises(native_tests.NativeTestSetupError) as caught: run.run(request())
    assert 'private setup detail' not in str(caught.value)
    assert run.last_result is None and fake.instances[0].closed


def test_cleanup_failure_retains_owner_temporary_directory_and_blocks_replacement(fake):
    fake.fail_close = True
    run = owner()
    with pytest.raises(native_tests.NativeTestCleanupError): run.run(request())
    root = Path(fake.instances[0].config.allowed_directories[0])
    assert run.cleanup_failed and run.last_result.status == 'unverified'
    assert run in native_session._PENDING and root.exists() and run._root_context is not None
    with pytest.raises(native_tests.NativeTestSetupError): owner().run(request())
    assert len(fake.instances) == 1 and root.exists()
    fake.fail_close = False
    native_session._pending_cleanup()
    assert not root.exists() and run not in native_session._PENDING


def test_cleanup_does_not_replace_primary_or_control_flow(fake):
    fake.fail_close = True
    primary = KeyboardInterrupt()
    fake.setup_failure = primary
    run = owner()
    with pytest.raises(KeyboardInterrupt) as caught: run.run(request())
    assert caught.value is primary and run.cleanup_failed
    assert run.last_result.status == 'control_flow'
    fake.fail_close = False
    native_session._pending_cleanup()


def test_task_deadline_is_checked_after_finalization(fake, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(native_tests.time, 'monotonic', lambda: clock[0])
    original = fake.close
    def close(self):
        original(self)
        clock[0] = 11.0
    monkeypatch.setattr(fake, 'close', close)
    run = native_tests._NativeTestRun(SandboxConfig(allowed_directories=[]), task_deadline=10)
    assert run.run(request()).status == 'timeout'
    assert run.last_result.status == 'timeout'


def test_failed_qualification_protocol_error_is_setup_refusal(fake):
    error = ProtocolError('actual configured-budget enforcement was not established')
    fake.setup_failure = error
    run = owner()
    with pytest.raises(native_tests.NativeTestSetupError) as caught:
        run.run(request())
    assert caught.value.__cause__ is error
    assert run.last_result is None and fake.instances[0].closed


def test_exchange_protocol_error_is_parent_failure_not_setup(fake, monkeypatch):
    def malformed(self, job, **kwargs):
        raise ProtocolError('malformed test traffic')
    monkeypatch.setattr(fake, 'exchange', malformed)
    run = owner()
    assert run.run(request()).status == 'protocol_error'
    assert fake.instances[0].closed


def test_cleanup_preserves_setup_primary(fake):
    fake.fail_close = True
    fake.setup_failure = RuntimeError('private setup')
    run = owner()
    with pytest.raises(native_tests.NativeTestSetupError): run.run(request())
    assert run.cleanup_failed and run.last_result is None
    fake.fail_close = False
    native_session._pending_cleanup()


@pytest.mark.parametrize('kind,code', [('keyboard_interrupt', None), ('system_exit', 9)])
def test_remote_control_flow_is_primary_over_cleanup_failure(fake, monkeypatch, kind, code):
    from agent_smith.sandbox.protocol import ControlFlow
    from agent_smith.sandbox.test_protocol import TestExecution as Execution
    def exchange(self, job, **kwargs):
        return Execution('control_flow', 0, 0, None, control_flow=ControlFlow(kind, code))
    monkeypatch.setattr(fake, 'exchange', exchange)
    fake.fail_close = True
    run = owner()
    with pytest.raises(KeyboardInterrupt if kind == 'keyboard_interrupt' else SystemExit):
        run.run(request())
    assert run.cleanup_failed and run.last_result.control_flow.kind == kind
    fake.fail_close = False
    native_session._pending_cleanup()


def test_pass_observation_is_not_returned_when_cleanup_fails(fake, monkeypatch):
    def exchange(self, job, **kwargs):
        c = Collector(job)
        for event in [dict(type='test_started', index=1), dict(type='test_passed', index=1),
            dict(type='test_report', status='passed', total=1, passed=1, failed=0, errored=0,
                 not_run=0, test_index=None, error_code=None, error=None)]:
            c.feed(encode_test_frame(dict(version=1, id=1, **event)))
        return c.finish()
    monkeypatch.setattr(fake, 'exchange', exchange)
    fake.fail_close = True
    run = owner()
    with pytest.raises(native_tests.NativeTestCleanupError): run.run(request(tests=['assert True']))
    assert run.last_result.verified and run.cleanup_failed
    fake.fail_close = False
    native_session._pending_cleanup()


def test_test_backend_uses_fixed_activation_and_collector_with_trusted_job():
    from types import SimpleNamespace
    cfg = SandboxConfig(allowed_directories=[])
    backend = native_tests._NativeTestBackend(cfg)
    backend._stage = SimpleNamespace(nonce='a'*32, policy=SimpleNamespace(writable_roots=()))
    activation = backend._activation_message()
    assert activation['type'] == 'activate_tests'
    assert set(activation) == {'version','type','nonce','authorized_imports','allowed_directories',
                               'max_code_bytes','max_stdout_bytes','max_stderr_bytes'}
    ready = dict(version=1, type='ready_tests', nonce='a'*32, capability='run_tests')
    backend._validate_ready([ready])
    for events in ([{**ready,'type':'ready'}], [{**ready,'nonce':'b'*32}],
                   [{**ready,'capability':'execute'}], [{**ready,'extra':True}], []):
        with pytest.raises(ProtocolError): backend._validate_ready(events)
    job = request(tests=['assert True'])
    payload, collector = backend._prepare_exchange(job)
    job['test_list'].clear()
    assert collector.failure('timeout','stopped').total == 1
    with pytest.raises(ProtocolError):
        backend._prepare_exchange(dict(version=1,id=1,op='execute',code='pass'))


def test_failed_qualification_never_launches_job(monkeypatch):
    def refuse(*args, **kwargs):
        raise ProtocolError('not qualified')
    monkeypatch.setattr(native_session, 'qualify_budget', refuse)
    monkeypatch.setattr(native_tests._NativeTestBackend, '_launch',
                        lambda *args: pytest.fail('qualification refused before launch'))
    run = owner()
    with pytest.raises(native_tests.NativeTestSetupError): run.run(request())
    assert run.last_result is None and not run.cleanup_failed


def test_missing_native_api_refuses_without_fallback(monkeypatch):
    from agent_smith.sandbox import native_memory
    def refuse():
        raise OSError('required native API unavailable')
    monkeypatch.setattr(native_memory, '_load_api', refuse)
    run = owner()
    with pytest.raises(native_tests.NativeTestSetupError): run.run(request())
    assert run.last_result is None and not run.cleanup_failed


def test_private_pending_ownership_blocks_action_backend_too(fake):
    fake.fail_close = True
    run = owner()
    with pytest.raises(native_tests.NativeTestCleanupError): run.run(request())
    action = native_session.NativeBackend(SandboxConfig(allowed_directories=[], max_memory_mb=64))
    try:
        with pytest.raises(OSError): action.start(timeout_seconds=1)
        assert action._children == [] and action._stage_context is None
    finally:
        action.close()
        fake.fail_close = False
        native_session._pending_cleanup()


def test_startup_stop_has_truthful_parent_status_and_always_closes(fake):
    from agent_smith.sandbox.session import _Stopped
    fake.setup_failure = _Stopped('cancelled')
    run = owner()
    result = run.run(request(tests=['assert True']))
    assert result.status == 'cancelled' and result.not_run == 1
    assert fake.instances[0].closed and not run.cleanup_failed


def test_failed_report_is_not_returned_when_cleanup_is_unconfirmed(fake, monkeypatch):
    def exchange(self, job, **kwargs):
        c = Collector(job)
        c.feed(encode_test_frame(dict(version=1, id=1, type='test_started', index=1)))
        c.feed(encode_test_frame(dict(version=1, id=1, type='test_report', status='failed',
            total=1, passed=0, failed=1, errored=0, not_run=0, test_index=1,
            error_code='assertion_failed', error='AssertionError')))
        return c.finish()
    monkeypatch.setattr(fake, 'exchange', exchange)
    fake.fail_close = True
    run = owner()
    with pytest.raises(native_tests.NativeTestCleanupError): run.run(request(tests=['assert False']))
    assert run.last_result.status == 'failed' and run.last_result.failed == 1
    assert run.cleanup_failed
    fake.fail_close = False
    native_session._pending_cleanup()


def test_legacy_backend_encoding_failure_remains_a_protocol_failure():
    from types import SimpleNamespace
    backend = native_session.NativeBackend(SandboxConfig(allowed_directories=[]))
    backend._ready = True
    backend._transport = SimpleNamespace(check_idle=lambda: None,
        pump=lambda *args, **kwargs: pytest.fail('invalid frame reached transport'))
    result = backend.exchange(dict(version=1, id=1, op='execute', code=object()), timeout_seconds=1)
    assert result.status == 'protocol_error' and not backend._busy


def test_job_snapshot_precedes_startup_mutation(fake, monkeypatch):
    from agent_smith.sandbox.test_protocol import validate_test_request
    job = request('original = 1')
    frozen = validate_test_request(job)
    original = fake.start
    def start(self, **kwargs):
        job['candidate_code'] = 'mutated source'
        job['test_list'].append('mutated test')
        original(self, **kwargs)
    monkeypatch.setattr(fake, 'start', start)
    assert owner().run(frozen).status == 'unverified'
    assert fake.instances[0].job['candidate_code'] == 'original = 1'
    assert fake.instances[0].job['test_list'] == []


def test_hand_constructed_job_cannot_materialize_unbounded_source_iterables(fake):
    from agent_smith.sandbox.test_protocol import TestJob as Job
    class Sources:
        def __iter__(self):
            pytest.fail('noncanonical source iterable was consumed')
    with pytest.raises(ProtocolError):
        owner().run(Job(1, '', Sources(), ()))
    assert fake.instances == []


def terminal_snapshot(status):
    """Validate synthetic events only; no source is executed by fake backends."""
    job = request(tests=['', '', ''])
    collector = Collector(job)
    passed = 3 if status == 'passed' else 1
    for index in range(1, passed + 1):
        for kind in ('test_started', 'test_passed'):
            collector.feed(encode_test_frame(dict(version=1, id=1, type=kind, index=index)))
    if status != 'passed':
        collector.feed(encode_test_frame(dict(version=1, id=1, type='test_started', index=2)))
    collector.feed(encode_test_frame(dict(version=1, id=1, type='test_report', status=status,
        total=3, passed=passed, failed=int(status == 'failed'), errored=int(status == 'error'),
        not_run=0 if status == 'passed' else 1, test_index=None if status == 'passed' else 2,
        error_code={'passed': None, 'failed': 'assertion_failed', 'error': 'test_error'}[status],
        error=None if status == 'passed' else 'observed diagnostic')))
    return job, collector.finish()


@pytest.mark.parametrize('status', ['failed', 'error', 'passed'])
@pytest.mark.parametrize('stop', ['timeout', 'cancelled'])
def test_finalization_stop_retains_validated_terminal(fake, monkeypatch, status, stop):
    import threading
    clock = [0.0]
    cancelled = threading.Event()
    monkeypatch.setattr(native_tests.time, 'monotonic', lambda: clock[0])
    job, observed = terminal_snapshot(status)
    monkeypatch.setattr(fake, 'exchange', lambda self, job, **kwargs: observed)
    run = native_tests._NativeTestRun(SandboxConfig(allowed_directories=[]), task_deadline=10,
                                      cancelled=cancelled.is_set)
    original = run.close
    def close():
        original()
        if stop == 'timeout':
            clock[0] = 11.0
        else:
            cancelled.set()
    monkeypatch.setattr(run, 'close', close)
    result = run.run(job)
    assert result.status == stop and run.last_result is result
    assert result.report is observed.report
    assert (result.passed, result.failed, result.errored, result.not_run) == (
        observed.passed, observed.failed, observed.errored, observed.not_run)
    assert result.passed_prefix == observed.passed_prefix and result.active_index is None
    assert result.error == 'Native test execution stopped.' and result.truncated
    assert not result.verified and not run.cleanup_failed and fake.instances[0].closed


@pytest.mark.parametrize('status', ['passed', 'timeout', 'cancelled', 'protocol_error',
                                    'worker_crash', 'memory_limit', 'output_limit'])
def test_verified_requires_overall_pass_and_passing_terminal(status):
    from dataclasses import replace
    _, observed = terminal_snapshot('passed')
    assert replace(observed, status=status).verified == (status == 'passed')


@pytest.mark.parametrize('kind,code', [('keyboard_interrupt', None), ('system_exit', 9)])
@pytest.mark.parametrize('stop', ['timeout', 'cancelled'])
def test_remote_control_flow_is_primary_over_finalization_stop(fake, monkeypatch, kind, code, stop):
    from agent_smith.sandbox.protocol import ControlFlow
    from agent_smith.sandbox.test_protocol import TestExecution as Execution
    import threading
    clock = [0.0]
    cancelled = threading.Event()
    monkeypatch.setattr(native_tests.time, 'monotonic', lambda: clock[0])
    observed = Execution('control_flow', 0, 0, None, control_flow=ControlFlow(kind, code))
    monkeypatch.setattr(fake, 'exchange', lambda self, job, **kwargs: observed)
    run = native_tests._NativeTestRun(SandboxConfig(allowed_directories=[]), task_deadline=10,
                                      cancelled=cancelled.is_set)
    original = run.close
    def close():
        original()
        if stop == 'timeout':
            clock[0] = 11.0
        else:
            cancelled.set()
    monkeypatch.setattr(run, 'close', close)
    with pytest.raises(KeyboardInterrupt if kind == 'keyboard_interrupt' else SystemExit) as caught:
        run.run(request())
    if kind == 'system_exit':
        assert caught.value.code == code
    assert run.last_result is observed and not observed.verified and not run.cleanup_failed
