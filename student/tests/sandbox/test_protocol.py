"""Pure data transport tests: no processes and no submitted Python execution."""

import json
import struct

import pytest

from agent_smith.sandbox.protocol import (
    ControlFlow, EventCollector, FrameDecoder, OutputLimitExceeded, ProtocolError,
    decode_exit_code, encode_exit_code, encode_frame, make_request, validate_request,
)


def message(event_type, **fields):
    return {'version': 1, 'id': 1, 'type': event_type, **fields}


def terminal(**fields):
    return message('result', status='completed', error=None, final_answer=None, **fields)


@pytest.mark.parametrize('answer', ['', 'answer'])
def test_error_result_cannot_publish_final_answer(answer):
    collector = EventCollector(1)
    collector.feed(encode_frame(message('stdout', text='partial')))
    with pytest.raises(ProtocolError):
        collector.feed(encode_frame(message('result', status='error',
                                           error='later failure', final_answer=answer)))
    with pytest.raises(ProtocolError):
        collector.finish()
    failed = collector.failure('protocol_error', 'invalid worker result')
    assert failed.stdout == 'partial' and failed.final_answer is None
    assert failed.state_lost


@pytest.mark.parametrize('answer', ['', 'answer', '\U0001f642' * 16384])
def test_successful_result_may_publish_bounded_final_answer(answer):
    collector = EventCollector(1)
    collector.feed(encode_frame(message('result', status='completed',
                                       error=None, final_answer=answer)))
    result = collector.finish()
    assert result.status == 'completed' and result.final_answer == answer


def test_parent_memory_failure_preserves_partial_output_but_worker_cannot_claim_it():
    collector = EventCollector(1)
    collector.feed(encode_frame(message('stdout', text='partial')))
    result = collector.failure('memory_limit', 'confirmed kernel reason')
    assert result.status == 'memory_limit' and result.state_lost and result.stdout == 'partial'
    with pytest.raises(ProtocolError):
        EventCollector(1).feed(encode_frame(message('result', status='memory_limit',
                                                   error='claimed', final_answer=None)))


def wire(text):
    data = text.encode('utf-8')
    return struct.pack('!I', len(data)) + data


def test_decoder_accepts_split_and_coalesced_frames():
    items = [message('stdout', text='hello'), terminal()]
    data = b''.join(encode_frame(item) for item in items)
    decoder = FrameDecoder()
    results = []
    for byte in data:
        results.extend(decoder.feed(bytes([byte])))
    assert results == items
    decoder.finish()
    assert FrameDecoder().feed(data) == items


@pytest.mark.parametrize('data', [
    struct.pack('!I', 0), struct.pack('!I', 2147483647),
    b'raw unframed stdout', wire('{'), wire('[]'), wire('null'),
    wire('{"x":1,"x":2}'), wire('{"x": NaN}'),
    struct.pack('!I', 1) + b'\xff', wire('{"x":"\\ud800"}'),
])
def test_bad_frames_fail_closed(data):
    with pytest.raises(ProtocolError):
        FrameDecoder().feed(data)


def test_partial_frame_at_eof_is_an_error():
    decoder = FrameDecoder()
    decoder.feed(encode_frame(terminal())[:-1])
    with pytest.raises(ProtocolError):
        decoder.finish()


def test_encoder_rejects_oversize_before_returning_frame():
    with pytest.raises(ProtocolError):
        encode_frame({'text': 'a' * 100}, max_frame_bytes=20)


@pytest.mark.parametrize('operation', ['execute', 'check_complete'])
def test_request_roundtrip(operation):
    request = make_request(7, operation, 'print(42)')
    assert request == {'version': 1, 'id': 7, 'op': operation, 'code': 'print(42)'}
    assert validate_request(request) == request


@pytest.mark.parametrize('patch', [
    {'version': True}, {'version': 2}, {'id': True}, {'id': 0},
    {'id': 2**63}, {'op': 'shell'}, {'code': 1}, {'code': '\ud800'},
    {'extra': 'authority'},
])
def test_request_schema_rejects_invalid_fields(patch):
    request = make_request(1, 'execute', 'pass')
    request.update(patch)
    with pytest.raises(ProtocolError):
        validate_request(request)


def test_source_byte_limit_applies_without_compilation():
    assert make_request(1, 'execute', 'é', max_code_bytes=2)['code'] == 'é'
    with pytest.raises(ProtocolError):
        make_request(1, 'execute', 'éé', max_code_bytes=3)


def test_streams_and_terminal_result():
    collector = EventCollector(1)
    collector.feed(encode_frame(message('stdout', text='hello\n')))
    collector.feed(encode_frame(message('stderr', text='warning')))
    collector.feed(encode_frame(terminal()))
    result = collector.finish()
    assert result.status == 'completed'
    assert result.stdout == 'hello\n' and result.stderr == 'warning'
    assert not result.truncated and not result.state_lost


@pytest.mark.parametrize('stream', ['stdout', 'stderr'])
def test_output_chunks_have_cumulative_byte_bounds(stream):
    collector = EventCollector(1, stdout_bytes=3, stderr_bytes=3)
    collector.feed(encode_frame(message(stream, text='é')))
    with pytest.raises(OutputLimitExceeded):
        collector.feed(encode_frame(message(stream, text='é')))
    result = collector.failure('output_limit', 'output cap')
    text = getattr(result, stream)
    assert len(text.encode('utf-8')) <= 3
    assert text.startswith('é')
    assert result.truncated and result.state_lost


def test_event_flood_is_bounded_even_with_empty_output():
    collector = EventCollector(1, max_events=2)
    frame = encode_frame(message('stdout', text=''))
    collector.feed(frame * 2)
    with pytest.raises(OutputLimitExceeded):
        collector.feed(frame)


def test_actual_transport_bytes_are_bounded():
    collector = EventCollector(1, max_wire_bytes=20)
    with pytest.raises(OutputLimitExceeded):
        collector.feed(b' ' * 21)
    assert collector.failure('output_limit', 'transport cap').state_lost


def test_raw_stderr_is_not_parsed_as_control_data():
    collector = EventCollector(1, stderr_bytes=5)
    collector.feed_stderr(b'hello')
    with pytest.raises(OutputLimitExceeded):
        collector.feed_stderr(b'!')
    assert collector.failure('output_limit', 'cap').stderr == 'hello'


def test_raw_stderr_counts_toward_transport_limit():
    collector = EventCollector(1, max_wire_bytes=4)
    with pytest.raises(OutputLimitExceeded):
        collector.feed_stderr(b'12345')


def test_valid_partial_output_survives_malformed_transport():
    collector = EventCollector(1)
    with pytest.raises(ProtocolError):
        collector.feed(encode_frame(message('stdout', text='partial')) + b'junk')
    result = collector.failure('protocol_error', 'invalid transport')
    assert result.stdout == 'partial'
    assert result.state_lost and result.truncated


@pytest.mark.parametrize('event', [
    {'version': 1, 'id': 2, 'type': 'stdout', 'text': 'wrong request'},
    message('stdout', text='a', permission='all'),
    message('stdout', text=1), message('shell', command='echo nope'),
    message('result', status='timeout', error=None, final_answer=None),
    message('result', status='completed', error=None, final_answer='x' * 65537),
    message('result', status='error', error='x' * 4097, final_answer=None),
])
def test_invalid_events_are_rejected(event):
    with pytest.raises(ProtocolError):
        EventCollector(1).feed(encode_frame(event))


def test_duplicate_terminal_or_late_output_is_rejected():
    collector = EventCollector(1)
    collector.feed(encode_frame(terminal()))
    for event in (terminal(), message('stdout', text='late')):
        with pytest.raises(ProtocolError):
            collector.feed(encode_frame(event))


@pytest.mark.parametrize('violation', ['late_event', 'raw_output_limit', 'reported_failure'])
def test_fatal_collector_state_cannot_be_finalized_as_success(violation):
    collector = EventCollector(1, stderr_bytes=1)
    collector.feed(encode_frame(terminal()))
    if violation == 'late_event':
        with pytest.raises(ProtocolError):
            collector.feed(encode_frame(message('stdout', text='late')))
    elif violation == 'raw_output_limit':
        with pytest.raises(OutputLimitExceeded):
            collector.feed_stderr(b'12')
    else:
        collector.failure('protocol_error', 'parent rejected transport')
    with pytest.raises(ProtocolError):
        collector.finish()
    assert collector.failure('protocol_error', 'failed').state_lost


def test_output_limit_poisons_later_input():
    collector = EventCollector(1, stdout_bytes=1)
    with pytest.raises(OutputLimitExceeded):
        collector.feed(encode_frame(message('stdout', text='too much')))
    with pytest.raises(ProtocolError):
        collector.feed(encode_frame(terminal()))
    with pytest.raises(ProtocolError):
        collector.finish()


def test_missing_terminal_at_eof_is_protocol_failure():
    with pytest.raises(ProtocolError):
        EventCollector(1).finish()


@pytest.mark.parametrize('status', ['complete', 'incomplete', 'syntax_error'])
def test_completeness_response_is_separate_from_execution(status):
    collector = EventCollector(1, operation='check_complete')
    collector.feed(encode_frame(message('completeness', status=status,
                                       error='syntax' if status == 'syntax_error' else None)))
    assert collector.finish().status == status
    with pytest.raises(ProtocolError):
        EventCollector(1).feed(encode_frame(message('completeness', status=status, error=None)))


@pytest.mark.parametrize('value', [None, 0, 7, '7', '', -2**63, 2**63 - 1])
def test_exit_code_type_roundtrip(value):
    recovered, lossy = decode_exit_code(encode_exit_code(value))
    assert type(recovered) is type(value) and recovered == value
    assert lossy is False


@pytest.mark.parametrize('value', [True, 2**63, 'é' * 2049, '\ud800', object()])
def test_unsupported_exit_codes_are_explicitly_lossy(value):
    payload = encode_exit_code(value)
    assert payload == {'tag': 'unsupported'}
    recovered, lossy = decode_exit_code(payload)
    assert type(recovered) is str and lossy is True


def test_exit_encoding_never_calls_custom_representation():
    class Hostile:
        def __str__(self):
            raise AssertionError('must not stringify exit code')
        __repr__ = __str__
    assert encode_exit_code(Hostile()) == {'tag': 'unsupported'}


@pytest.mark.parametrize('payload', [
    {'tag': 'integer', 'value': True}, {'tag': 'integer', 'value': 2**63},
    {'tag': 'none', 'value': None}, {'tag': 'string', 'value': 'x' * 4097},
    {'tag': 'object'}, [], {'tag': 'unsupported', 'extra': 1},
])
def test_bad_exit_code_tags_are_rejected(payload):
    with pytest.raises(ProtocolError):
        decode_exit_code(payload)


def test_remote_control_flow_remains_typed_data():
    collector = EventCollector(1)
    collector.feed(encode_frame(message('control_flow', kind='system_exit',
                                       code=encode_exit_code('7'))))
    result = collector.finish()
    assert result.control_flow == ControlFlow('system_exit', '7', False)
    assert result.state_lost
