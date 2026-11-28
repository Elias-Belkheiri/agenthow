"""Inactive fixed-test codec tests: only fake events, never execute source."""

from dataclasses import FrozenInstanceError
import importlib
import json
import struct

import pytest

from agent_smith.sandbox.protocol import (
    ControlFlow, EventCollector, OutputLimitExceeded, ProtocolError, encode_frame,
    validate_request,
)


@pytest.fixture
def codec():
    return importlib.import_module('agent_smith.sandbox.test_protocol')


def job(**changes):
    return dict(version=1, id=7, op='run_tests', candidate_code='def f(): return 1',
                test_imports=['import math'], test_list=['assert f() == 1'] * 3) | changes


def event(event_type, **changes):
    return dict(version=1, id=7, type=event_type) | changes


def report(**changes):
    return event('test_report', status='passed', total=3, passed=3, failed=0,
                 errored=0, not_run=0, test_index=None, error_code=None, error=None) | changes


def progress(n):
    return [event(kind, index=i) for i in range(1, n + 1)
            for kind in ('test_started', 'test_passed')]


def send(current, *items):
    current.feed(b''.join(encode_frame(item) for item in items))


def wire(text):
    data = text.encode('utf-8')
    return struct.pack('!I', len(data)) + data


def test_request_is_immutable_detached_data_and_not_an_action(codec, tmp_path):
    marker = tmp_path / 'not-executed'
    source = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    original = job(candidate_code=source, test_imports=[source], test_list=[source])
    checked = codec.validate_test_request(original)
    original['test_imports'][0] = 'changed'
    original['test_list'].clear()
    assert checked.candidate_code == source
    assert checked.test_imports == (source,) and checked.test_list == (source,)
    with pytest.raises(FrozenInstanceError):
        checked.candidate_code = 'changed'
    copied = checked.as_request()
    copied['test_list'].clear()
    assert checked.test_list == (source,)
    data = codec.encode_test_frame(checked.as_request())
    assert codec.TestFrameDecoder().feed(data) == [checked.as_request()]
    assert not marker.exists()
    with pytest.raises(ProtocolError):
        validate_request(checked.as_request())
    with pytest.raises(ProtocolError):
        EventCollector(7).feed(codec.encode_test_frame(event('test_started', index=1)))


@pytest.mark.parametrize('patch', [
    {'version': True}, {'version': 2}, {'id': True}, {'id': 0}, {'id': -1},
    {'id': 2**63}, {'id': '7'}, {'op': 'execute'}, {'op': 'check_complete'},
    {'candidate_code': b'pass'}, {'candidate_code': '\ud800'},
    {'test_imports': ()}, {'test_list': 'assert True'}, {'test_list': [True]},
    {'test_imports': ['\udfff']}, {'path': '/tmp'}, {'policy': {}}, {'code': '{}'},
    {'test_list': ['a'] * 513}, {'test_imports': ['a'] * 65},
])
def test_request_strict_types_keys_counts(codec, patch):
    with pytest.raises(ProtocolError):
        codec.validate_test_request(job(**patch))
    with pytest.raises(ProtocolError):
        codec.encode_test_frame(job(**patch))


def test_job_source_and_wire_budgets_include_utf8_and_escaping(codec):
    # 256 KiB aggregate decoded source expands to >1.5 MiB of JSON escaping.
    text = '\x00' * 65536
    item = job(candidate_code=text, test_imports=[text], test_list=[text, text])
    data = codec.encode_test_frame(item)
    assert 1500000 < len(data) < 2 * 1024 * 1024
    assert codec.TestFrameDecoder().feed(data) == [item]
    codec.validate_test_request(job(candidate_code='é' * 32768,
                                    test_imports=[''] * 64, test_list=[''] * 512))
    for bad in (job(candidate_code='é' * 32769), job(test_list=['x' * 65537]),
                job(candidate_code=text, test_imports=[text], test_list=[text, text, 'x'])):
        with pytest.raises(ProtocolError):
            codec.encode_test_frame(bad)


def test_bounds_checked_before_serialization_or_custom_hooks(codec, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('must reject oversized job before serialization')
    monkeypatch.setattr(json, 'dumps', forbidden)
    with pytest.raises(ProtocolError):
        codec.encode_test_frame(job(test_list=['x' * 65536] * 512))

    class Hostile:
        def __eq__(self, other):
            pytest.fail('no custom equality')
        def __iter__(self):
            pytest.fail('no custom iteration')
        def __str__(self):
            pytest.fail('no custom representation')
    for patch in ({'op': Hostile()}, {'candidate_code': Hostile()},
                  {'test_list': Hostile()}, {'test_imports': [Hostile()]}):
        with pytest.raises(ProtocolError):
            codec.validate_test_request(job(**patch))


@pytest.mark.parametrize('field', ['op', 'tag'])
@pytest.mark.parametrize('key_base', [object, str], ids=['object-key', 'str-subclass-key'])
def test_encode_rejects_non_builtin_keys_before_lookup_hooks(codec, field, key_base):
    armed = False

    class HostileKey(key_base):
        def __hash__(self):
            if armed:
                raise RuntimeError(f'custom hash executed: {field}')
            return hash(field)

        def __eq__(self, other):
            raise RuntimeError(f'custom equality executed: {field}')

        def __str__(self):
            raise RuntimeError(f'custom conversion executed: {field}')

    key = HostileKey(field) if key_base is str else HostileKey()
    payload = {key: None}
    message = payload if field == 'op' else event('control_flow', kind='system_exit', code=payload)
    armed = True
    with pytest.raises(ProtocolError):
        codec.encode_test_frame(message)


@pytest.mark.parametrize('field,maximum', [('op', 12), ('tag', 2)])
def test_encode_rejects_oversized_mappings_before_serialization(codec, monkeypatch, field, maximum):
    payload = {str(index): None for index in range(maximum + 1)}
    message = payload if field == 'op' else event('control_flow', kind='system_exit', code=payload)

    def forbidden(*args, **kwargs):
        pytest.fail('must reject oversized mapping before serialization')

    monkeypatch.setattr(json, 'dumps', forbidden)
    with pytest.raises(ProtocolError):
        codec.encode_test_frame(message)


@pytest.mark.parametrize('ending,steps', [
    (report(), progress(3)),
    (report(status='unverified', total=0, passed=0), []),
    (report(status='failed', passed=1, failed=1, not_run=1, test_index=2,
            error_code='assertion_failed', error='assertion failed'),
     progress(1) + [event('test_started', index=2)]),
    (report(status='error', passed=1, errored=1, not_run=1, test_index=2,
            error_code='test_error', error='ValueError'),
     progress(1) + [event('test_started', index=2)]),
    *[(report(status='error', passed=0, not_run=3, error_code=code, error='syntax'), [])
      for code in ('candidate_load_error', 'import_load_error', 'test_load_error')],
])
def test_complete_normal_reports_derive_consistent_snapshots(codec, ending, steps):
    current = codec.TestEventCollector(job(test_list=['assert True'] * ending['total']))
    send(current, *steps, ending)
    assert current.terminal_received
    result = current.finish()
    assert result.status == ending['status']
    assert result.total == ending['total'] and result.passed == ending['passed']
    assert result.failed == ending['failed'] and result.errored == ending['errored']
    assert result.not_run == ending['not_run'] and result.active_index is None
    assert result.report.test_index == ending['test_index']
    assert result.verified is (ending['status'] == 'passed')
    with pytest.raises(FrozenInstanceError):
        result.report.passed = 42
    with pytest.raises(ProtocolError):
        current.finish()


@pytest.mark.parametrize('items', [
    [event('test_passed', index=1)], [event('test_started', index=0)],
    [event('test_started', index=True)], [event('test_started', index=2)],
    [event('test_started', index=4)],
    [event('test_started', index=1), event('test_started', index=2)],
    [event('test_started', index=1), event('test_started', index=1)],
    progress(1) + [event('test_passed', index=1)],
    progress(1) + [event('test_started', index=1)],
    [event('test_started', index=1), event('test_passed', index=2)],
    [event('test_started', index=1, id=8)],
    [event('test_started', index=1, extra=None)],
    [event('result', status='completed', error=None, final_answer='passed')],
    [event('final_answer', text='passed')], [job()],
    [report()], [report(status='timeout', error_code='deadline_exceeded')],
    [report(status='memory_limit', error_code='oom')],
    progress(3) + [report(), event('test_started', index=1)],
    progress(3) + [report(), report()],
])
def test_order_authority_and_terminal_violations_are_sticky(codec, items):
    current = codec.TestEventCollector(job())
    with pytest.raises(ProtocolError):
        send(current, *items)
    assert not current.terminal_received
    with pytest.raises(ProtocolError):
        send(current, report())
    with pytest.raises(ProtocolError):
        current.feed_stderr(b'late')
    with pytest.raises(ProtocolError):
        current.finish()
    assert current.failure('protocol_error', 'invalid event').report is None


@pytest.mark.parametrize('patch', [
    {'total': 4, 'not_run': 2}, {'passed': 0, 'not_run': 2},
    {'passed': True}, {'failed': 0, 'not_run': 2}, {'errored': 1, 'not_run': 0},
    {'test_index': 1}, {'test_index': True}, {'test_index': None},
    {'error_code': 'test_error'}, {'error': ''}, {'error': None},
    {'error': 'x' * 4097}, {'extra': True}, {'not_run': -1},
])
def test_failed_report_must_match_trusted_total_and_progress(codec, patch):
    current = codec.TestEventCollector(job())
    send(current, *progress(1), event('test_started', index=2))
    bad = report(status='failed', passed=1, failed=1, not_run=1, test_index=2,
                 error_code='assertion_failed', error='failed') | patch
    with pytest.raises(ProtocolError):
        send(current, bad)
    failure = current.failure('protocol_error', 'bad report')
    assert failure.passed == 1 and failure.active_index == 2 and failure.not_run == 2


@pytest.mark.parametrize('steps', [[], progress(1), [event('test_started', index=1)]])
def test_per_test_failure_requires_outstanding_index(codec, steps):
    current = codec.TestEventCollector(job())
    send(current, *steps)
    terminal = report(status='failed', passed=0, failed=1, not_run=2, test_index=1,
                      error_code='assertion_failed', error='bad')
    if steps == [event('test_started', index=1)]:
        send(current, terminal)
        assert current.finish().failed == 1
    else:
        with pytest.raises(ProtocolError):
            send(current, terminal)


@pytest.mark.parametrize('steps', [progress(1), [event('test_started', index=1)]])
def test_load_errors_cannot_erase_test_progress(codec, steps):
    current = codec.TestEventCollector(job())
    send(current, *steps)
    with pytest.raises(ProtocolError):
        send(current, report(status='error', passed=0, not_run=3,
                             error_code='test_load_error', error='syntax'))


@pytest.mark.parametrize('status', ['timeout', 'memory_limit', 'output_limit',
                                    'protocol_error', 'worker_crash', 'cancelled'])
@pytest.mark.parametrize('passed,active', [(0, None), (1, None), (1, 2), (3, None)])
def test_parent_failure_preserves_prefix_even_all_passes_without_terminal(codec, status, passed, active):
    original = job()
    current = codec.TestEventCollector(original)
    original['test_list'].clear()  # Collector's total is not caller/child authority.
    send(current, event('stdout', text='partial'), *progress(passed))
    if active:
        send(current, event('test_started', index=active))
    result = current.failure(status, 'parent observation')
    assert result.report is None and not result.verified
    assert (result.total, result.passed, result.not_run) == (3, passed, 3 - passed)
    assert result.failed == result.errored == 0
    assert result.active_index == active and result.stdout == 'partial'
    assert result.status == status and result.truncated
    with pytest.raises(ProtocolError):
        current.finish()
    with pytest.raises(ProtocolError):
        send(current, report())


@pytest.mark.parametrize('steps', [[], progress(1), progress(3)])
def test_eof_requires_explicit_terminal_report(codec, steps):
    current = codec.TestEventCollector(job())
    send(current, *steps)
    with pytest.raises(ProtocolError):
        current.finish()
    assert current.failure('protocol_error', 'missing terminal').passed == len(steps) // 2


@pytest.mark.parametrize('bad', [b'junk', wire('{'), encode_frame(event('test_started', index=True))])
def test_corruption_after_valid_progress_preserves_prefix(codec, bad):
    current = codec.TestEventCollector(job())
    with pytest.raises(ProtocolError):
        current.feed(b''.join(map(encode_frame, progress(1))) + bad)
    result = current.failure('protocol_error', 'corrupt')
    assert result.passed == 1 and result.not_run == 2


def test_fragmentation_coalescing_and_trailing_bytes(codec):
    items = [job(), *progress(3), report()]
    data = b''.join(codec.encode_test_frame(item) for item in items)
    decoder = codec.TestFrameDecoder()
    recovered = []
    for byte in data:
        recovered.extend(decoder.feed(bytes([byte])))
    assert recovered == items
    decoder.finish()
    assert codec.TestFrameDecoder().feed(data) == items
    for trailing in (b'x', b'\x00\x00', codec.encode_test_frame(report())[:-1]):
        current = codec.TestEventCollector(job())
        current.feed(data[len(codec.encode_test_frame(job())):] + trailing)
        with pytest.raises(ProtocolError):
            current.finish()
        assert not current.terminal_received


@pytest.mark.parametrize('bad', [
    b'junk', struct.pack('!I', 0), struct.pack('!I', 2 * 1024 * 1024 + 1),
    struct.pack('!I', 1) + b'\xff', wire('{'), wire('[]'),
    wire('{"version":1,"version":1}'), wire('{"x":NaN}'), wire('{"x":1.5}'),
    wire('{"x":"\\ud800"}'), wire('{"x":' + '[' * 1000 + '0' + ']' * 1000 + '}'),
    wire(json.dumps(event('stdout', text='ok', extra=True))),
])
def test_decoder_malformed_frames_are_sticky_including_paused_iterator(codec, bad):
    decoder = codec.TestFrameDecoder()
    frame = codec.encode_test_frame(event('test_started', index=1))
    paused = decoder.iter_feed(frame * 2)
    assert next(paused)['index'] == 1
    with pytest.raises(ProtocolError):
        decoder.feed(bad)
    with pytest.raises(ProtocolError):
        next(paused)
    with pytest.raises(ProtocolError):
        decoder.feed(frame)
    with pytest.raises(ProtocolError):
        decoder.finish()


def test_partial_eof_and_invalid_input_poison_decoder(codec):
    for data in (b'\x00', 'not bytes'):
        decoder = codec.TestFrameDecoder()
        if type(data) is bytes:
            decoder.feed(data)
        else:
            with pytest.raises(ProtocolError):
                decoder.feed(data)
        with pytest.raises(ProtocolError):
            decoder.finish()
        with pytest.raises(ProtocolError):
            decoder.feed(codec.encode_test_frame(job()))


@pytest.mark.parametrize('stream', ['stdout', 'stderr'])
def test_output_limits_preserve_bounded_prefix_without_partial_utf8(codec, stream):
    current = codec.TestEventCollector(job(), stdout_bytes=3, stderr_bytes=3)
    send(current, *progress(1))
    with pytest.raises(OutputLimitExceeded):
        send(current, event(stream, text='éé'))
    result = current.failure('output_limit', 'cap')
    assert getattr(result, stream) == 'é' and result.passed == 1
    with pytest.raises(ProtocolError):
        send(current, report())


def test_raw_stderr_and_wire_event_limits(codec):
    current = codec.TestEventCollector(job(), stderr_bytes=3)
    with pytest.raises(OutputLimitExceeded):
        current.feed_stderr(b'a\xe9\xffz')
    assert current.failure('output_limit', 'cap').stderr == 'a'
    for kwargs, data in [({'max_wire_bytes': 4}, b'12345'),
                         ({'max_events': 1}, encode_frame(event('stdout', text='')) * 2)]:
        current = codec.TestEventCollector(job(), **kwargs)
        with pytest.raises(OutputLimitExceeded):
            current.feed(data)
        with pytest.raises(ProtocolError):
            current.finish()
    current = codec.TestEventCollector(job(), max_wire_bytes=4)
    with pytest.raises(OutputLimitExceeded):
        current.feed_stderr(b'12345')


@pytest.mark.parametrize('name,maximum', [('stdout_bytes', 16 * 1024 * 1024),
    ('stderr_bytes', 16 * 1024 * 1024), ('max_frame_bytes', 2 * 1024 * 1024),
    ('max_wire_bytes', 64 * 1024 * 1024), ('max_events', 65536)])
@pytest.mark.parametrize('value', [True, 0, -1, '1', 1.5, None, 'over'])
def test_trusted_limits_are_strict_bounded(codec, name, maximum, value):
    with pytest.raises(ProtocolError):
        codec.TestEventCollector(job(), **{name: maximum + 1 if value == 'over' else value})


@pytest.mark.parametrize('kind,code,expected', [
    ('keyboard_interrupt', None, ControlFlow('keyboard_interrupt')),
    ('system_exit', {'tag': 'none'}, ControlFlow('system_exit')),
    ('system_exit', {'tag': 'integer', 'value': 7}, ControlFlow('system_exit', 7)),
    ('system_exit', {'tag': 'string', 'value': '7'}, ControlFlow('system_exit', '7')),
])
def test_control_flow_is_typed_terminal_data_with_interrupted_index(codec, kind, code, expected):
    current = codec.TestEventCollector(job())
    send(current, *progress(1), event('test_started', index=2),
         event('control_flow', kind=kind, code=code))
    if type(code) is dict:
        code['tag'] = 'changed'
    result = current.finish()
    assert result.control_flow == expected and result.report is None
    assert not result.verified and result.status == 'control_flow'
    assert (result.passed, result.active_index, result.not_run) == (1, 2, 2)


@pytest.mark.parametrize('kind,code', [
    ('keyboard_interrupt', None),
    ('system_exit', {'tag': 'none'}),
    ('system_exit', {'tag': 'unsupported'}),
    ('system_exit', {'tag': 'integer', 'value': 7}),
    ('system_exit', {'tag': 'string', 'value': '7'}),
])
def test_encode_preserves_valid_control_flow_variants(codec, kind, code):
    message = event('control_flow', kind=kind, code=code)
    assert codec.TestFrameDecoder().feed(codec.encode_test_frame(message)) == [message]


@pytest.mark.parametrize('patch', [{'kind': 'unknown'}, {'kind': True}, {'code': 7},
    {'kind': 'keyboard_interrupt', 'code': {'tag': 'none'}},
    {'code': {'tag': 'integer', 'value': True}}, {'extra': None}])
def test_control_flow_rejects_ambiguous_or_unknown_data(codec, patch):
    with pytest.raises(ProtocolError):
        codec.encode_test_frame(event('control_flow', kind='system_exit', code={'tag': 'none'}) | patch)


@pytest.mark.parametrize('patch', [{'test_index': 1}, {'error': ''},
    {'error_code': 'test_error'}, {'failed': 1, 'passed': 2}])
def test_passed_report_has_no_failure_metadata(codec, patch):
    current = codec.TestEventCollector(job())
    send(current, *progress(3))
    with pytest.raises(ProtocolError):
        send(current, report(**patch))


def test_parent_failure_rejects_worker_status_and_bad_error(codec):
    for status, error in [('passed', 'no'), ('timeout', ''), ('timeout', '\ud800'),
                           ('timeout', 'x' * 4097), (True, 'no')]:
        with pytest.raises(ProtocolError):
            codec.TestEventCollector(job()).failure(status, error)
