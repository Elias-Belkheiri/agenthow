"""Inactive bridge contracts: data only, no dispatch or confined execution."""

import importlib
import json
import struct

import pytest

from agent_smith.sandbox.protocol import (
    EventCollector, FrameDecoder, ProtocolError, encode_frame, make_request,
)


@pytest.fixture
def bridge():
    # Import inside the fixture so RED reports the missing new contract per test.
    return importlib.import_module('agent_smith.sandbox.tool_protocol')


def request(**changes):
    item = dict(version=2, id=3, generation=2, call_id=1,
                type='tool_request', name='vendor/run', arguments_json='{"x":0.5}')
    item.update(changes)
    return item


def response(**changes):
    item = dict(version=2, id=3, generation=2, call_id=1,
                type='tool_response', ok=True, tool_error=False,
                result_json='{"status":"failed"}')
    item.update(changes)
    return item


def infrastructure_error():
    return dict(version=2, id=3, generation=2, call_id=1,
                type='tool_response', ok=False, error_code='disconnected')


def state(bridge, **changes):
    return bridge.BridgeState(generation=2, action_id=3,
                              tools=changes.pop('tools', {'run': 'vendor/run'}), **changes)


def wire(text):
    data = text.encode('utf-8')
    return struct.pack('!I', len(data)) + data


def test_no_tools_negotiates_v1_without_changing_active_protocol(bridge):
    assert bridge.negotiate_bridge() == 1
    assert bridge.negotiate_bridge((2, 1), tools_configured=False) == 1
    assert bridge.negotiate_bridge((1, 2), tools_configured=True) == 2
    assert make_request(1, 'execute', 'pass')['version'] == 1
    with pytest.raises(ProtocolError):
        EventCollector(3).feed(bridge.encode_tool_frame(request()))


@pytest.mark.parametrize('versions,tools', [
    ((1,), True), ((2,), False), ((), False), ((3,), True),
    ((True, 2), True), ((1, 1), False), ([1, 2], True), ((1, 2), 1),
    ((1, 2.0), True), (('2',), True),
])
def test_negotiation_refuses_mismatch_and_coercion(bridge, versions, tools):
    with pytest.raises(ProtocolError):
        bridge.negotiate_bridge(versions, tools_configured=tools)


@pytest.mark.parametrize('item', [request(), response(), response(tool_error=True),
                                 response(result_json='null'), infrastructure_error()])
def test_exact_envelopes_roundtrip_and_detach(bridge, item):
    decoded, = bridge.ToolFrameDecoder().feed(bridge.encode_tool_frame(item))
    assert decoded == item and decoded is not item
    validator = (bridge.validate_tool_request if item['type'] == 'tool_request'
                 else bridge.validate_tool_response)
    assert validator(item) == item and validator(item) is not item


def test_fragmentation_coalescing_and_partial_eof(bridge):
    items = [request(), response()]
    data = b''.join(bridge.encode_tool_frame(item) for item in items)
    decoder = bridge.ToolFrameDecoder()
    recovered = []
    for byte in data:
        recovered.extend(decoder.feed(bytes([byte])))
    assert recovered == items
    decoder.finish()
    assert bridge.ToolFrameDecoder().feed(data) == items
    partial = bridge.ToolFrameDecoder()
    partial.feed(data[:-1])
    with pytest.raises(ProtocolError):
        partial.finish()


@pytest.mark.parametrize('data', [
    struct.pack('!I', 0), struct.pack('!I', 2 * 1024 * 1024 + 1), b'junk',
    struct.pack('!I', 1) + b'\xff', wire('{'), wire('[]'),
    wire('{"version":2,"version":2}'), wire('{"x":NaN}'),
    wire('{"x":1.5}'), wire('{"x":"\\ud800"}'),
    wire(json.dumps(request(version=3))), wire(json.dumps(request(extra=True))),
])
def test_malformed_frames_poison_decoder(bridge, data):
    decoder = bridge.ToolFrameDecoder()
    with pytest.raises(ProtocolError):
        decoder.feed(data)
    with pytest.raises(ProtocolError):
        decoder.feed(bridge.encode_tool_frame(request()))
    with pytest.raises(ProtocolError):
        decoder.finish()


@pytest.mark.parametrize('data', [
    wire('{'), encode_frame(request(name='final_answer', arguments_json='{}')),
], ids=['malformed-framing', 'malformed-envelope'])
def test_paused_iterator_cannot_yield_after_decoder_failure(bridge, data):
    decoder = bridge.ToolFrameDecoder()
    first = request(arguments_json='{}')
    second = request(call_id=2, arguments_json='{}')
    paused = decoder.iter_feed(bridge.encode_tool_frame(first)
                               + bridge.encode_tool_frame(second))
    assert next(paused) == first
    with pytest.raises(ProtocolError):
        decoder.feed(data)
    with pytest.raises(ProtocolError):
        next(paused)
    with pytest.raises(ProtocolError):
        decoder.feed(bridge.encode_tool_frame(second))
    with pytest.raises(ProtocolError):
        next(decoder.iter_feed(bridge.encode_tool_frame(second)))
    with pytest.raises(ProtocolError):
        decoder.finish()


@pytest.mark.parametrize('field,value', [
    ('version', True), ('version', 1), ('version', 3), ('id', True), ('id', 0),
    ('id', 2**63), ('generation', False), ('generation', '2'),
    ('generation', 0), ('generation', 2**63), ('call_id', 0), ('call_id', True),
    ('call_id', 1.0), ('call_id', 2**63), ('type', 'execute'),
    ('name', ''), ('name', 'final_answer'), ('name', '\ud800'),
    ('name', 'x' * 1025), ('arguments_json', {}), ('arguments_json', '[]'),
    ('arguments_json', 'null'), ('extra', True),
])
def test_request_exact_types_keys_and_object_arguments(bridge, field, value):
    with pytest.raises(ProtocolError):
        bridge.validate_tool_request(request(**{field: value}))


@pytest.mark.parametrize('patch', [
    {'ok': 1}, {'tool_error': 0}, {'result_json': None}, {'error_code': 'oops'},
    {'ok': False}, {'type': 'tool_request'}, {'extra': None}, {'generation': True},
    {'call_id': False}, {'version': 1}, {'result_json': 'NaN'},
])
def test_response_variants_are_unambiguous(bridge, patch):
    with pytest.raises(ProtocolError):
        bridge.validate_tool_response(response(**patch))


@pytest.mark.parametrize('patch', [
    {'result_json': 'null'}, {'tool_error': False}, {'error_code': ''},
    {'error_code': 'UpperCase'}, {'error_code': 'a' * 65}, {'error_code': None},
    {'ok': 0}, {'id': False},
])
def test_infrastructure_response_has_only_error_code(bridge, patch):
    with pytest.raises(ProtocolError):
        bridge.validate_tool_response({**infrastructure_error(), **patch})


@pytest.mark.parametrize('value', [None, True, 2**80, -(2**80), 0.125,
                                 {'é': [1.5, '雪', '\x00', '']}, [False]])
def test_general_payload_roundtrip_without_broadening_native_v1(bridge, value):
    text = bridge.serialize_payload(value)
    assert bridge.parse_payload(text) == value
    with pytest.raises(ProtocolError):
        encode_frame({'native_float': 0.125})
    with pytest.raises(ProtocolError):
        FrameDecoder().feed(wire('{"native_float":0.125}'))


@pytest.mark.parametrize('text', [
    '{"a":1,"a":2}', '{"a":{"b":1,"b":2}}', 'NaN', 'Infinity', '-Infinity',
    '1e999', '"\\ud800"', '{"\\udfff":0}', '{', '', 'null null',
    '1' * 1025, '-' + '1' * 1025, '0.' + '1' * 1024,
])
def test_payload_strict_json_and_numeric_tokens(bridge, text):
    with pytest.raises(ProtocolError):
        bridge.parse_payload(text)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), 10**1024,
                                 -(10**1024), {1: 'not a string key'}, (1,), b'{}'])
def test_serialize_rejects_non_json_or_overlimit_numbers(bridge, value):
    with pytest.raises(ProtocolError):
        bridge.serialize_payload(value)


def test_numeric_digit_boundary(bridge):
    text = '9' * 1024
    value = bridge.parse_payload(text)
    assert value > 2**63 and bridge.serialize_payload(value) == text
    assert bridge.parse_payload('0.' + '1' * 1023) > 0


@pytest.mark.parametrize('value', ['a' * 65534, 'é' * 32767, '\x00' * 10922 + 'aa'],
                         ids=['ascii', 'unicode', 'escapes'])
def test_exact_payload_bytes_and_escaped_wire_are_separate(bridge, value):
    text = bridge.serialize_payload(value)
    assert len(text.encode('utf-8')) == 65536
    assert bridge.parse_payload(text) == value
    item = response(result_json=text)
    framed = bridge.encode_tool_frame(item)
    assert len(framed) > 65536
    assert bridge.ToolFrameDecoder().feed(framed) == [item]
    with pytest.raises(ProtocolError):
        bridge.serialize_payload(value + 'a')
    with pytest.raises(ProtocolError):
        bridge.parse_payload(text + ' ')


def test_payload_string_keys_and_root_policy(bridge):
    assert bridge.parse_payload('{"":"\\u0000"}', arguments=True) == {'': '\x00'}
    assert bridge.serialize_payload({'': ''}, arguments=True) == '{"":""}'
    for value in ([], None, True, 'text', 1):
        with pytest.raises(ProtocolError):
            bridge.serialize_payload(value, arguments=True)
    for text in ('[]', 'null', 'true', '"text"', '1'):
        with pytest.raises(ProtocolError):
            bridge.parse_payload(text, arguments=True)
    for text in (b'{}', '\ud800', '"é"' * 32768):
        with pytest.raises(ProtocolError):
            bridge.parse_payload(text)


def nested(depth):
    value = 0
    for _ in range(depth):
        value = [value]
    return value


def test_depth_boundary_and_safe_excessive_nesting(bridge):
    assert bridge.parse_payload(bridge.serialize_payload(nested(32))) == nested(32)
    for text in ('[' * 33 + '0' + ']' * 33, '[' * 1000 + '0' + ']' * 1000):
        with pytest.raises(ProtocolError):
            bridge.parse_payload(text)
    with pytest.raises(ProtocolError):
        bridge.serialize_payload(nested(33))
    cycle = []
    cycle.append(cycle)
    with pytest.raises(ProtocolError):
        bridge.serialize_payload(cycle)


def test_node_boundary_counts_root_keys_and_values(bridge):
    # Root is one node; each object key is also a node at child depth.
    value = [None] * 8191
    assert bridge.parse_payload(bridge.serialize_payload(value)) == value
    for too_many in ([None] * 8192, {'x': [None] * 8190}):
        with pytest.raises(ProtocolError):
            bridge.serialize_payload(too_many)
        with pytest.raises(ProtocolError):
            bridge.parse_payload(json.dumps(too_many))
    assert bridge.parse_payload(bridge.serialize_payload({'x': [None] * 8189}))


def test_shared_strings_are_rejected_incrementally_without_whole_dump(bridge, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('whole-output serialization must not be used')
    original = json.JSONEncoder.iterencode

    def bounded_chunks(self, *args, **kwargs):
        total = 0
        for chunk in original(self, *args, **kwargs):
            total += len(chunk.encode('utf-8'))
            yield chunk
            if total > 65536:
                pytest.fail('encoder consumed chunks after aggregate overflow')

    monkeypatch.setattr(json, 'dumps', forbidden)
    monkeypatch.setattr(json.JSONEncoder, 'encode', forbidden)
    monkeypatch.setattr(json.JSONEncoder, 'iterencode', bounded_chunks)
    shared = 'x' * 32768
    with pytest.raises(ProtocolError):
        bridge.serialize_payload([shared] * 100)


def test_decoding_and_validation_do_not_execute_data_or_custom_hooks(bridge, tmp_path):
    marker = tmp_path / 'must-not-exist'
    source = f"__import__('pathlib').Path({str(marker)!r}).touch()"
    text = json.dumps({'candidate_code': source, '$ref': 'file:///private/secret'})
    assert bridge.parse_payload(text, arguments=True)['candidate_code'] == source
    assert not marker.exists()

    class Hostile:
        def __str__(self):
            pytest.fail('no custom conversion')
        __repr__ = __str__
        def __eq__(self, other):
            pytest.fail('no custom equality')
        def __iter__(self):
            pytest.fail('no custom iteration')

    for item in ({'x': Hostile()}, Hostile()):
        with pytest.raises(ProtocolError):
            bridge.serialize_payload(item)
    for patch in ({'type': Hostile()}, {'name': Hostile()}):
        with pytest.raises(ProtocolError):
            bridge.validate_tool_request(request(**patch))


def test_state_matches_request_response_and_seals_terminal(bridge):
    current = state(bridge)
    assert current.pending_call_id is None and not current.failed
    assert current.request(request()) == request()
    assert current.pending_call_id == 1
    assert current.response(response()) == response()
    assert current.pending_call_id is None
    current.request(request(call_id=3))  # Monotonic, not necessarily contiguous.
    current.response(response(call_id=3, tool_error=True))
    current.terminal()
    assert current.terminal_received and not current.failed
    for operation in (lambda: current.request(request(call_id=4)),
                      lambda: current.response(response(call_id=3)), current.terminal):
        with pytest.raises(ProtocolError):
            operation()


@pytest.mark.parametrize('patch', [
    {'id': 4}, {'generation': 1}, {'generation': 3}, {'call_id': 2}, {'call_id': True},
])
def test_wrong_or_stale_response_poisons_action(bridge, patch):
    current = state(bridge)
    current.request(request())
    with pytest.raises(ProtocolError):
        current.response(response(**patch))
    assert current.failed
    with pytest.raises(ProtocolError):
        current.response(response())
    with pytest.raises(ProtocolError):
        current.terminal()


@pytest.mark.parametrize('violation', ['concurrent', 'premature_terminal', 'repeated_response',
                                       'unsolicited_response', 'stale_request', 'wrong_action',
                                       'wrong_generation', 'unknown_name', 'alias_name', 'malformed'])
def test_state_order_and_admission_violations_poison(bridge, violation):
    current = state(bridge)
    if violation != 'unsolicited_response':
        current.request(request())
    if violation not in ('concurrent', 'premature_terminal', 'unsolicited_response'):
        current.response(response())
    operations = {
        'concurrent': lambda: current.request(request(call_id=2)),
        'premature_terminal': current.terminal,
        'repeated_response': lambda: current.response(response()),
        'unsolicited_response': lambda: current.response(response()),
        'stale_request': lambda: current.request(request()),
        'wrong_action': lambda: current.request(request(id=4, call_id=2)),
        'wrong_generation': lambda: current.request(request(generation=1, call_id=2)),
        'unknown_name': lambda: current.request(request(name='unknown', call_id=2)),
        'alias_name': lambda: current.request(request(name='run', call_id=2)),
        'malformed': lambda: current.request(request(arguments_json='[]', call_id=2)),
    }
    with pytest.raises(ProtocolError):
        operations[violation]()
    assert current.failed
    with pytest.raises(ProtocolError):
        current.request(request(call_id=3))
    with pytest.raises(ProtocolError):
        current.terminal()


def test_infrastructure_error_seals_but_failed_tests_and_tool_errors_do_not(bridge):
    current = state(bridge)
    current.request(request())
    current.response(infrastructure_error())
    assert current.failed and not current.terminal_received
    with pytest.raises(ProtocolError):
        current.terminal()
    with pytest.raises(ProtocolError):
        current.request(request(call_id=2))
    for reply in (response(), response(tool_error=True)):
        normal = state(bridge)
        normal.request(request())
        normal.response(reply)
        normal.terminal()
        assert normal.terminal_received and not normal.failed


def test_tool_mapping_is_frozen_and_accepts_raw_names_only(bridge):
    tools = {'run': 'vendor/run'}
    current = state(bridge, tools=tools)
    tools['run'] = 'replacement'
    current.request(request())
    current.response(response())
    current.terminal()


@pytest.mark.parametrize('tools', [
    {'final_answer': 'vendor/run'}, {'run': 'final_answer'}, {'open': 'vendor/run'},
    {'_internal': 'vendor/run'}, {'class': 'vendor/run'}, {'é': 'vendor/run'},
    {'mcp_get_prompt': 'vendor/run'}, {'a': 'same', 'b': 'same'},
    {'a': 'b', 'b': 'other'}, {'run': ''}, {'run': '\ud800'},
    {'run': 'x' * 1025}, {'run': 1}, {1: 'vendor/run'}, [],
    {f'tool{i}': f'raw{i}' for i in range(65)},
])
def test_mapping_rejects_reserved_duplicates_ambiguity_and_bad_types(bridge, tools):
    with pytest.raises(ProtocolError):
        state(bridge, tools=tools)


@pytest.mark.parametrize('field,value', [('generation', True), ('generation', 0),
                                         ('generation', 2**63), ('action_id', True),
                                         ('action_id', 0), ('action_id', 2**63)])
def test_trusted_state_identity_is_strict(bridge, field, value):
    with pytest.raises(ProtocolError):
        bridge.BridgeState(**{**dict(generation=2, action_id=3, tools={}), field: value})
