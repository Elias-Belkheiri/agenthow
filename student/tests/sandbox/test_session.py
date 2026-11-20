"""Persistent controller lifecycle using fakes only; never exec submitted code."""

import pytest

from agent_smith.sandbox.protocol import ControlFlow, ProtocolError, SandboxExecution
from agent_smith.sandbox.session import SandboxSession, SessionState


class FakeBackend:
    def __init__(self, outcome=None):
        self.outcome = outcome or SandboxExecution('completed')
        self.calls = []
        self.failure = None
        self.on_exchange = None
        self.on_close = None

    def start(self, *, timeout_seconds=30):
        self.calls.append('start')
        if self.failure == 'start':
            raise OSError('fixture setup failure')

    def admit(self):
        self.calls.append('admit')
        if self.failure == 'admit':
            raise OSError('fixture changed authority')

    def exchange(self, request, *, timeout_seconds):
        self.calls.append((request, timeout_seconds))
        if self.on_exchange:
            return self.on_exchange()
        return self.outcome

    def close(self):
        self.calls.append('close')
        if self.on_close:
            self.on_close()


class Factory:
    def __init__(self, *backends):
        self.backends = list(backends)
        self.created = []

    def __call__(self):
        backend = self.backends[len(self.created)]
        self.created.append(backend)
        return backend


def exchanges(backend):
    return [call for call in backend.calls if type(call) is tuple]


def test_persistent_backend_with_fresh_admission_and_unique_ids():
    backend = FakeBackend()
    session = SandboxSession(Factory(backend))
    assert session.state is SessionState.NEW
    assert not session.execute('x = 1').namespace_reset
    assert session.state is SessionState.READY
    assert not session.execute('print(x)').namespace_reset
    assert backend.calls[:2] == ['start', 'admit']
    assert backend.calls.count('start') == 1 and backend.calls.count('admit') == 2
    assert [call[0]['id'] for call in exchanges(backend)] == [1, 2]


@pytest.mark.parametrize('status', ['completed', 'error'])
def test_normal_results_retain_state(status):
    backend = FakeBackend(SandboxExecution(status, error='ordinary' if status == 'error' else None))
    session = SandboxSession(Factory(backend))
    result = session.execute('submitted source')
    assert result.status == status and not result.state_lost
    assert session.state is SessionState.READY and 'close' not in backend.calls


@pytest.mark.parametrize('status', ['complete', 'incomplete', 'syntax_error'])
def test_completeness_never_compiles_in_parent(status, monkeypatch):
    import codeop
    def forbidden(*args, **kwargs):
        raise AssertionError('parent compilation is forbidden')
    monkeypatch.setattr(codeop, 'compile_command', forbidden)
    backend = FakeBackend(SandboxExecution(status, error='syntax' if status == 'syntax_error' else None))
    session = SandboxSession(Factory(backend))
    assert session.check_complete('for x in xs:').status == status
    assert exchanges(backend)[0][0]['op'] == 'check_complete'
    assert session.state is SessionState.READY


@pytest.mark.parametrize('status', ['memory_limit', 'timeout', 'output_limit', 'worker_crash',
                                   'protocol_error', 'cancelled'])
@pytest.mark.parametrize('operation', ['execute', 'check_complete'])
def test_destructive_result_invalidates_and_never_replays(status, operation):
    first = FakeBackend(SandboxExecution(status, stdout='partial'))
    second = FakeBackend(SandboxExecution('completed' if operation == 'execute' else 'complete'))
    factory = Factory(first, second)
    session = SandboxSession(factory)
    submit = getattr(session, operation)
    result = submit('first')
    assert result.state_lost and result.stdout == 'partial'
    assert session.state is SessionState.DEAD and first.calls[-1] == 'close'
    assert len(factory.created) == 1
    result = submit('second')
    assert result.namespace_reset and session.state is SessionState.READY
    assert len(exchanges(first)) == len(exchanges(second)) == 1
    assert exchanges(second)[0][0]['code'] == 'second'
    assert second.calls[:2] == ['start', 'admit']


@pytest.mark.parametrize('stage', ['start', 'admit'])
def test_setup_failure_cannot_submit(stage):
    backend = FakeBackend()
    backend.failure = stage
    session = SandboxSession(Factory(backend))
    result = session.execute('must not execute')
    assert result.status == 'setup_error' and result.state_lost
    assert not exchanges(backend) and backend.calls[-1] == 'close'
    assert session.state is SessionState.DEAD


def test_factory_failure_is_fail_closed():
    def factory():
        raise OSError('fixture factory failure')
    session = SandboxSession(factory)
    assert session.execute('pass').status == 'setup_error'
    assert session.state is SessionState.DEAD


@pytest.mark.parametrize('code', [None, 0, 7, '7'])
def test_remote_exit_cleanup_precedes_propagation(code):
    backend = FakeBackend(SandboxExecution('control_flow', control_flow=ControlFlow('system_exit', code)))
    session = SandboxSession(Factory(backend))
    def cleanup():
        assert session.state is SessionState.DEAD
        raise OSError('cleanup must not mask remote exit')
    backend.on_close = cleanup
    with pytest.raises(SystemExit) as caught:
        session.execute('source')
    assert type(caught.value.code) is type(code) and caught.value.code == code
    assert session.cleanup_failed and backend.calls[-1] == 'close'
    assert session.last_result.control_flow.code == code


@pytest.mark.parametrize('event', [KeyboardInterrupt(), SystemExit(9)])
def test_local_control_flow_preserves_original_and_invalidates(event):
    backend = FakeBackend()
    session = SandboxSession(Factory(backend))
    def interrupted():
        assert session.state is SessionState.RUNNING
        raise event
    def cleanup():
        assert session.state is SessionState.DEAD
        raise SystemExit('cleanup failure')
    backend.on_exchange, backend.on_close = interrupted, cleanup
    with pytest.raises(type(event)) as caught:
        session.execute('source')
    assert caught.value is event
    assert session.cleanup_failed and session.state is SessionState.DEAD


@pytest.mark.parametrize('current', [KeyboardInterrupt(), SystemExit(11)])
def test_replacement_local_control_flow_replaces_previous_observation(current):
    first = FakeBackend(SandboxExecution('control_flow', stdout='old output',
                        control_flow=ControlFlow('system_exit', 7)))
    second = FakeBackend()
    def interrupted():
        raise current
    second.on_exchange = interrupted
    session = SandboxSession(Factory(first, second))
    with pytest.raises(SystemExit):
        session.execute('first')
    with pytest.raises(type(current)) as caught:
        session.execute('replacement')
    assert caught.value is current
    assert session.state is SessionState.DEAD and second.calls[-1] == 'close'
    assert session.last_result.namespace_reset and session.last_result.stdout == ''
    expected = 'keyboard_interrupt' if isinstance(current, KeyboardInterrupt) else 'system_exit'
    assert session.last_result.control_flow.kind == expected
    if isinstance(current, SystemExit):
        assert session.last_result.control_flow.code == 11


@pytest.mark.parametrize('operation,outcome', [
    ('execute', SandboxExecution('completed', error='failure')),
    ('execute', SandboxExecution('error', error='later failure', final_answer='answer')),
    ('execute', SandboxExecution('error', error='later failure', final_answer='')),
    ('check_complete', SandboxExecution('complete', error='failure')),
    ('check_complete', SandboxExecution('incomplete', error='failure')),
    ('check_complete', SandboxExecution('complete', final_answer='answer')),
    ('check_complete', SandboxExecution('syntax_error', error='syntax', final_answer='answer')),
    ('execute', SandboxExecution('control_flow', error='failure',
                                control_flow=ControlFlow('keyboard_interrupt'))),
    ('execute', SandboxExecution('control_flow', final_answer='answer',
                                control_flow=ControlFlow('keyboard_interrupt'))),
])
def test_contradictory_backend_fields_fail_closed(operation, outcome):
    backend = FakeBackend(outcome)
    session = SandboxSession(Factory(backend))
    try:
        result = getattr(session, operation)('source')
    except (KeyboardInterrupt, SystemExit):
        pytest.fail('contradictory event escaped result validation')
    assert result.status == 'protocol_error' and result.state_lost
    assert session.state is SessionState.DEAD and backend.calls[-1] == 'close'


@pytest.mark.parametrize('answer', ['', 'answer'])
def test_successful_final_answer_retains_session_without_replay(answer):
    backend = FakeBackend(SandboxExecution('completed', final_answer=answer))
    session = SandboxSession(Factory(backend))
    result = session.execute('submitted source')
    assert result.status == 'completed' and result.final_answer == answer
    assert session.state is SessionState.READY
    assert len(exchanges(backend)) == 1 and 'close' not in backend.calls


def test_remote_keyboard_interrupt_is_not_an_ordinary_error():
    backend = FakeBackend(SandboxExecution('control_flow', control_flow=ControlFlow('keyboard_interrupt')))
    session = SandboxSession(Factory(backend))
    with pytest.raises(KeyboardInterrupt):
        session.execute('source')
    assert session.state is SessionState.DEAD and backend.calls[-1] == 'close'


def test_close_is_idempotent_and_prevents_restart():
    backend = FakeBackend()
    session = SandboxSession(Factory(backend))
    session.execute('pass')
    session.close()
    session.close()
    assert session.state is SessionState.CLOSED and backend.calls.count('close') == 1
    with pytest.raises(RuntimeError, match='closed'):
        session.execute('pass')


def test_reentrant_execution_is_rejected():
    backend = FakeBackend()
    session = SandboxSession(Factory(backend))
    def reentrant():
        with pytest.raises(RuntimeError, match='running'):
            session.execute('nested')
        return SandboxExecution('completed')
    backend.on_exchange = reentrant
    session.execute('outer')
    assert len(exchanges(backend)) == 1


@pytest.mark.parametrize('value', [0, -1, True, float('nan'), float('inf'), 301, '30'])
def test_invalid_timeout_never_starts_backend(value):
    factory = Factory()
    session = SandboxSession(factory)
    with pytest.raises(ValueError):
        session.execute('pass', timeout_seconds=value)
    assert not factory.created and session.state is SessionState.NEW


def test_oversized_input_rejected_before_setup():
    factory = Factory()
    session = SandboxSession(factory, max_code_bytes=2)
    with pytest.raises(ProtocolError):
        session.check_complete('éé')
    assert not factory.created


def test_setup_consumes_request_deadline():
    backend = FakeBackend()
    now = [0.0]
    def factory():
        now[0] = 2.0
        return backend
    session = SandboxSession(factory, clock=lambda: now[0])
    result = session.execute('pass', timeout_seconds=1)
    assert result.status == 'timeout' and not exchanges(backend)
    assert session.state is SessionState.DEAD


def test_response_after_deadline_cannot_report_success():
    backend = FakeBackend()
    now = [0.0]
    def late():
        now[0] = 2.0
        return SandboxExecution('completed', stdout='partial')
    backend.on_exchange = late
    session = SandboxSession(Factory(backend), clock=lambda: now[0])
    result = session.execute('pass', timeout_seconds=1)
    assert result.status == 'timeout' and result.stdout == 'partial'
    assert result.state_lost


def test_cancellation_does_not_start_backend():
    factory = Factory()
    session = SandboxSession(factory, cancelled=lambda: True)
    assert session.execute('pass').status == 'cancelled'
    assert not factory.created


@pytest.mark.parametrize('outcome', [None, {}, SandboxExecution('invented'),
    SandboxExecution('completed', stdout='x' * 65537),
    SandboxExecution('completed', state_lost=True),
    SandboxExecution('control_flow', control_flow=ControlFlow('system_exit', object())),
    SandboxExecution('complete'),
])
def test_bad_backend_result_fails_closed(outcome):
    backend = FakeBackend()
    backend.on_exchange = lambda: outcome
    session = SandboxSession(Factory(backend))
    result = session.execute('source')
    assert result.status == 'protocol_error' and result.state_lost
    assert session.state is SessionState.DEAD
