"""Inactive bounded MCP stdio data codec; no process or session activation."""

import json

import pytest
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

from agent_smith.mcp import wire


def request(**params):
    return {'jsonrpc': '2.0', 'id': 0, 'method': 'unknown/tool', 'params': params}


def response(value):
    return {'jsonrpc': '2.0', 'id': 'id', 'result': {'value': value}}


def raw(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'


def fragmented(decoder, data):
    result = []
    for start in range(0, len(data), 8192):
        result.extend(decoder.feed(data[start:start + 8192]))
    return result


@pytest.mark.parametrize('data,model', [
    (request(name='any-tool', arguments={'n': 1.25}), JSONRPCRequest),
    ({'jsonrpc': '2.0', 'method': 'notifications/unknown'}, JSONRPCNotification),
    (response([0, -2, 1.25, True, None]), JSONRPCResponse),
    ({'jsonrpc': '2.0', 'id': 0, 'error': {'code': -32601, 'message': 'unknown'}}, JSONRPCError),
])
def test_official_sdk_envelopes_roundtrip(data, model):
    encoded = wire.encode_jsonrpc(data)
    assert encoded == raw(data)
    message, = wire.JsonRpcLineDecoder().feed(encoded)
    assert isinstance(message, SessionMessage)
    assert type(message.message.root) is model
    assert message.message.root.model_dump(exclude_unset=True) == data
    assert message.metadata is None


def test_fragmented_utf8_multiple_frames_and_crlf():
    decoder = wire.JsonRpcLineDecoder()
    data = raw(response('é雪'))
    split = data.index('雪'.encode()) + 1
    assert decoder.feed(data[:split]) == []
    messages = decoder.feed(data[split:-1] + b'\r\n' + raw(request()))
    assert messages[0].message.root.result['value'] == 'é雪'
    assert messages[1].message.root.id == 0
    decoder.finish()
    decoder.finish()
    with pytest.raises(wire.WireError, match='wire_closed'):
        decoder.feed(b'')


@pytest.mark.parametrize('line', [b'\n', b' \t\r\n', b'{}\n', b'\xff\n', b'{\n',
    b'{"jsonrpc":"2.0","id":0,"result":{"a":1,"a":2}}\n',
    raw(response(float('nan'))), raw(response(float('inf'))),
    b'{"jsonrpc":"2.0","id":0,"result":{"n":1e999}}\n',
    b'{"jsonrpc":"2.0","id":0,"result":{"s":"\\ud800"}}\n',
    b'{"jsonrpc":"2.0","id":0,"result":{"s":"\\udfff"}}\n'])
def test_corrupt_lines_fail_sticky_sanitized(line):
    decoder = wire.JsonRpcLineDecoder()
    with pytest.raises(wire.WireError) as error:
        decoder.feed(line)
    assert str(error.value) in wire.ERROR_MESSAGES.values()
    assert error.value.__cause__ is None
    for action in (lambda: decoder.feed(b''), decoder.finish):
        with pytest.raises(wire.WireError, match='wire_failed'):
            action()


def test_valid_surrogate_pair_and_finite_float():
    message, = wire.JsonRpcLineDecoder().feed(
        b'{"jsonrpc":"2.0","id":0,"result":{"s":"\\ud83d\\ude00","f":1.25}}\n')
    assert message.message.root.result == {'s': '😀', 'f': 1.25}


@pytest.mark.parametrize('tail', [b' ', b'{}', raw(request())[:-1]])
def test_unterminated_eof_is_corruption(tail):
    decoder = wire.JsonRpcLineDecoder()
    decoder.feed(tail)
    with pytest.raises(wire.WireError, match='wire_truncated'):
        decoder.finish()
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.finish()


def test_empty_eof_is_clean_and_seals():
    decoder = wire.JsonRpcLineDecoder()
    decoder.finish()
    decoder.finish()
    with pytest.raises(wire.WireError, match='wire_closed'):
        decoder.feed(raw(request()))


def test_exact_and_over_two_mib_line_and_cr_counts():
    base = raw(response(''))[:-1]
    exact = raw(response('x' * (wire.MAX_LINE_BYTES - len(base))))
    assert len(exact) == 2 * 1024 * 1024 + 1
    assert len(fragmented(wire.JsonRpcLineDecoder(), exact)) == 1
    for too_long in (exact[:-1] + b'x\n', exact[:-1] + b'\r\n'):
        decoder = wire.JsonRpcLineDecoder()
        with pytest.raises(wire.WireError, match='wire_line_limit'):
            fragmented(decoder, too_long)
    assert wire.encode_jsonrpc(response('x' * (wire.MAX_LINE_BYTES - len(base)))) == exact
    with pytest.raises(wire.WireError, match='wire_line_limit'):
        wire.encode_jsonrpc(response('x' * (wire.MAX_LINE_BYTES - len(base) + 1)))


def test_chunk_limit_is_before_copy_and_sticky():
    decoder = wire.JsonRpcLineDecoder()
    assert decoder.feed(b' ' * 8192) == []
    with pytest.raises(wire.WireError, match='wire_chunk_limit'):
        decoder.feed(b'x' * 8193)
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.feed(b'\n')


@pytest.mark.parametrize('field,ceiling', [
    ('max_chunk_bytes', 8192), ('max_line_bytes', 2097152),
    ('max_depth', 40), ('max_nodes', 262144), ('max_numeric_digits', 1024),
    ('max_receive_bytes', 67108864), ('max_messages', 1024),
])
def test_limits_tighten_only_without_coercion(field, ceiling):
    assert getattr(wire.WireLimits(), field) == ceiling
    for bad in (ceiling + 1, 0, -1, True, 1.0, '1'):
        with pytest.raises(wire.WireError, match='wire_config'):
            wire.WireLimits(**{field: bad})
    assert getattr(wire.WireLimits(**{field: 1}), field) == 1


def test_lifetime_receive_bytes_include_lf_and_cr():
    data = raw(request())
    decoder = wire.JsonRpcLineDecoder(limits=wire.WireLimits(max_receive_bytes=len(data)))
    assert len(decoder.feed(data)) == 1
    with pytest.raises(wire.WireError, match='wire_receive_limit'):
        decoder.feed(b' ')
    decoder = wire.JsonRpcLineDecoder(limits=wire.WireLimits(max_receive_bytes=len(data)))
    with pytest.raises(wire.WireError, match='wire_receive_limit'):
        decoder.feed(data[:-1] + b'\r\n')


def test_message_limit_precedes_sdk_validation(monkeypatch):
    decoder = wire.JsonRpcLineDecoder(limits=wire.WireLimits(max_messages=1))
    assert len(decoder.feed(raw(request()))) == 1
    monkeypatch.setattr(wire, '_validate_envelope', forbidden)
    with pytest.raises(wire.WireError, match='wire_message_limit'):
        decoder.feed(raw(request()))


def forbidden(*args, **kwargs):
    raise AssertionError('materialization must not be reached')


@pytest.mark.parametrize('limits,value,code', [
    ({'max_depth': 2}, [[]], 'wire_structure_limit'),
    ({'max_nodes': 7}, {'extra': 1}, 'wire_structure_limit'),
    ({'max_numeric_digits': 3}, 1234, 'wire_numeric_limit'),
])
def test_lexical_preflight_before_json_or_sdk(monkeypatch, limits, value, code):
    data = raw(response(value))
    monkeypatch.setattr(wire.json, 'loads', forbidden)
    monkeypatch.setattr(wire, '_validate_envelope', forbidden)
    with pytest.raises(wire.WireError, match=code):
        wire.JsonRpcLineDecoder(limits=wire.WireLimits(**limits)).feed(data)


def test_default_depth_and_nodes_exact_boundaries():
    # Envelope root=0, result=1, value=2; keys count at their container's child depth.
    value = None
    for _ in range(38):
        value = [value]
    assert fragmented(wire.JsonRpcLineDecoder(), raw(response(value)))
    with pytest.raises(wire.WireError, match='wire_structure_limit'):
        fragmented(wire.JsonRpcLineDecoder(), raw(response([value])))
    # response envelope is nine nodes before array elements.
    value = [None] * (wire.MAX_NODES - 9)
    assert fragmented(wire.JsonRpcLineDecoder(), raw(response(value)))
    with pytest.raises(wire.WireError, match='wire_structure_limit'):
        fragmented(wire.JsonRpcLineDecoder(), raw(response(value + [None])))


def test_numeric_token_digits_checked_before_conversion(monkeypatch):
    line = b'{"jsonrpc":"2.0","id":0,"result":{"n":' + b'1' * 1025 + b'}}\n'
    monkeypatch.setattr(wire.json, 'loads', forbidden)
    with pytest.raises(wire.WireError, match='wire_numeric_limit'):
        wire.JsonRpcLineDecoder().feed(line)


def test_integer_1024_digits_supported_and_1025_rejected():
    value = 10 ** 1023
    assert wire.JsonRpcLineDecoder().feed(wire.encode_jsonrpc(response(value)))
    with pytest.raises(wire.WireError, match='wire_numeric_limit'):
        wire.encode_jsonrpc(response(10 ** 1024))


@pytest.mark.parametrize('patch', [
    {'id': True}, {'id': 1.0}, {'id': None}, {'jsonrpc': 2.0},
    {'params': []}, {'method': 3}, {'result': {}}, {'error': {}},
])
def test_invalid_request_cannot_fall_back_to_notification(patch):
    data = request() | patch
    for action in (lambda: wire.encode_jsonrpc(data),
                   lambda: wire.JsonRpcLineDecoder().feed(raw(data))):
        with pytest.raises(wire.WireError, match='wire_envelope'):
            action()


@pytest.mark.parametrize('data', [
    {'jsonrpc': '2.0', 'result': {}},
    {'jsonrpc': '2.0', 'id': 0, 'result': {}, 'error': {}},
    {'jsonrpc': '2.0', 'id': None, 'error': {'code': -1, 'message': 'no'}},
    {'jsonrpc': '2.0', 'id': 0, 'error': {'code': True, 'message': 'no'}},
    {'jsonrpc': '2.0', 'id': 0, 'result': []},
])
def test_unsupported_official_envelopes_rejected(data):
    for action in (lambda: wire.encode_jsonrpc(data),
                   lambda: wire.JsonRpcLineDecoder().feed(raw(data))):
        with pytest.raises(wire.WireError, match='wire_envelope'):
            action()


def test_sdk_extension_fields_preserved():
    data = request() | {'extension': {'nested': [1.25]}}
    message, = wire.JsonRpcLineDecoder().feed(wire.encode_jsonrpc(data))
    assert message.message.root.model_extra['extension'] == data['extension']


def test_prior_valid_message_survives_later_corruption():
    decoder = wire.JsonRpcLineDecoder()
    iterator = decoder.iter_feed(raw(request()) + b'not-json\n')
    assert next(iterator).message.root.id == 0
    with pytest.raises(wire.WireError):
        next(iterator)
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.finish()


@pytest.mark.parametrize('interruption', ['bad-feed', 'overlap', 'finish'])
def test_paused_iterator_cannot_survive_poison_or_finish(interruption):
    decoder = wire.JsonRpcLineDecoder()
    iterator = decoder.iter_feed(raw(request()) * 2)
    assert next(iterator).message.root.id == 0
    with pytest.raises(wire.WireError):
        if interruption == 'bad-feed':
            decoder.feed(b'x' * 8193)
        elif interruption == 'overlap':
            decoder.feed(raw(request()))
        else:
            decoder.finish()
    with pytest.raises(wire.WireError, match='wire_failed'):
        next(iterator)


def test_abandoned_iterator_poisons_decoder():
    decoder = wire.JsonRpcLineDecoder()
    iterator = decoder.iter_feed(raw(request()) * 2)
    next(iterator)
    iterator.close()
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.finish()


def test_finish_rejects_unstarted_iterator():
    decoder = wire.JsonRpcLineDecoder()
    iterator = decoder.iter_feed(raw(request()))
    with pytest.raises(wire.WireError, match='wire_busy'):
        decoder.finish()
    with pytest.raises(wire.WireError, match='wire_failed'):
        next(iterator)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), '\ud800', (1,), {1}, object()])
def test_plain_encoder_rejects_non_json_and_unicode(value):
    with pytest.raises(wire.WireError):
        wire.encode_jsonrpc(response(value))


def test_encoder_rejects_cycles_but_allows_bounded_shared_values():
    cycle = []
    cycle.append(cycle)
    with pytest.raises(wire.WireError, match='wire_structure_limit'):
        wire.encode_jsonrpc(response(cycle))
    shared = ['ok']
    assert wire.encode_jsonrpc(response([shared, shared]))


def test_custom_keys_and_subclasses_never_invoke_hooks():
    class Key(str):
        def __eq__(self, other):
            forbidden()
        __hash__ = str.__hash__
    class Number(int):
        pass
    class Text(str):
        pass
    class Mapping(dict):
        def items(self):
            forbidden()
    for data in ({Key('jsonrpc'): '2.0'}, response({Key('x'): 1}),
                 response(Number(1)), response(Text('x')), Mapping(response(1))):
        with pytest.raises(wire.WireError, match='wire_plain_data'):
            wire.encode_jsonrpc(data)


def test_shared_strings_do_not_amplify_to_unbounded_join(monkeypatch):
    value = ['\x00' * 65536] * 100
    monkeypatch.setattr(wire, '_validate_envelope', forbidden)
    with pytest.raises(wire.WireError, match='wire_line_limit'):
        wire.encode_jsonrpc(response(value))


def test_structure_checked_before_sdk_or_encoder(monkeypatch):
    monkeypatch.setattr(wire, '_validate_envelope', forbidden)
    monkeypatch.setattr(wire.json.JSONEncoder, 'iterencode', forbidden)
    with pytest.raises(wire.WireError, match='wire_structure_limit'):
        wire.encode_jsonrpc(response([None] * 20), limits=wire.WireLimits(max_nodes=10))


def test_encoder_never_uses_unbounded_sdk_dump(monkeypatch):
    monkeypatch.setattr(JSONRPCRequest, 'model_dump_json', forbidden)
    assert wire.encode_jsonrpc(request())


def test_wire_budget_does_not_replace_semantic_caps():
    from agent_smith.mcp.contracts import MAX_PAYLOAD_BYTES, MAX_SCHEMA_MANUAL_BYTES, ToolOutcome
    assert MAX_PAYLOAD_BYTES == 65536
    assert MAX_SCHEMA_MANUAL_BYTES == 262144
    for data in (response('x' * 262144), request(arguments={'source': '\x00' * 65536}),
                 response({'text': '\x00' * 65536, 'structuredContent': {'text': '\x00' * 65536}})):
        assert fragmented(wire.JsonRpcLineDecoder(), wire.encode_jsonrpc(data))
    with pytest.raises(ValueError):
        ToolOutcome.from_result(status='success', result={'text': 'x' * 65536})


def test_error_does_not_expose_server_data_or_validation_dump():
    marker = 'SECRET-server-path-credential'
    with pytest.raises(wire.WireError) as error:
        wire.JsonRpcLineDecoder().feed(raw(request() | {'method': {'secret': marker}}))
    assert marker not in str(error.value)
    assert marker not in repr(error.value)


def test_encoder_stops_incrementally_before_retaining_excess_escaped_output(monkeypatch):
    original = wire.json.JSONEncoder.iterencode
    strings_encoded = []

    def observe(self, value):
        for chunk in original(self, value):
            if len(chunk) > 65536:
                strings_encoded.append(len(chunk))
            yield chunk

    monkeypatch.setattr(wire.json.JSONEncoder, 'iterencode', observe)
    with pytest.raises(wire.WireError, match='wire_line_limit'):
        wire.encode_jsonrpc(response(['\x00' * 65536] * 8))
    # Sixth bounded string crosses 2 MiB; the remaining shared values aren't encoded.
    assert len(strings_encoded) == 6
    assert max(strings_encoded) <= 6 * 65536 + 3


@pytest.mark.parametrize('value', [1234, 1.234])
def test_encoder_numeric_digits_precede_sdk_materialization(monkeypatch, value):
    monkeypatch.setattr(wire, '_validate_envelope', forbidden)
    with pytest.raises(wire.WireError, match='wire_numeric_limit'):
        wire.encode_jsonrpc(response(value), limits=wire.WireLimits(max_numeric_digits=3))


@pytest.mark.parametrize('tail', [b'\n', b'x'])
def test_line_limit_precedes_json_or_sdk_materialization(monkeypatch, tail):
    decoder = wire.JsonRpcLineDecoder(limits=wire.WireLimits(max_line_bytes=10))
    assert decoder.feed(b' ' * 10) == []
    monkeypatch.setattr(wire.json, 'loads', forbidden)
    monkeypatch.setattr(wire, '_validate_envelope', forbidden)
    # LF itself is excluded from line length; ten spaces are a bounded bad frame.
    expected = 'wire_json' if tail == b'\n' else 'wire_line_limit'
    with pytest.raises(wire.WireError, match=expected):
        decoder.feed(tail)


def test_unknown_parser_failure_is_fatal_and_sanitized(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError('SECRET-input-or-path')

    monkeypatch.setattr(wire.json, 'loads', broken)
    decoder = wire.JsonRpcLineDecoder()
    with pytest.raises(wire.WireError, match='^wire_json$') as error:
        decoder.feed(raw(request()))
    assert error.value.__suppress_context__
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.finish()


def test_default_lifetime_message_limit_exact_then_sticky():
    decoder = wire.JsonRpcLineDecoder()
    data = raw(request())
    for _ in range(1024):
        assert len(decoder.feed(data)) == 1
    with pytest.raises(wire.WireError, match='wire_message_limit'):
        decoder.feed(data)
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.feed(b'')


def test_later_message_quota_failure_preserves_earlier_yield():
    decoder = wire.JsonRpcLineDecoder(limits=wire.WireLimits(max_messages=1))
    iterator = decoder.iter_feed(raw(request()) * 2)
    assert next(iterator).message.root.id == 0
    with pytest.raises(wire.WireError, match='wire_message_limit'):
        next(iterator)
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.finish()


@pytest.mark.parametrize('chunk', [bytearray(b'{}\n'), memoryview(b'{}\n'), '{}\n'])
def test_decoder_rejects_coercions_and_stays_failed(chunk):
    decoder = wire.JsonRpcLineDecoder()
    with pytest.raises(wire.WireError, match='wire_plain_data'):
        decoder.feed(chunk)
    with pytest.raises(wire.WireError, match='wire_failed'):
        decoder.finish()


def test_limits_must_be_the_exact_trusted_configuration_type():
    class Limits(wire.WireLimits):
        pass

    for limits in ({}, Limits()):
        with pytest.raises(wire.WireError, match='wire_config'):
            wire.JsonRpcLineDecoder(limits=limits)
        with pytest.raises(wire.WireError, match='wire_config'):
            wire.encode_jsonrpc(request(), limits=limits)
