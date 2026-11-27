"""Pure parent contracts; no SDK, transport, execution or filesystem admission."""

import json
from pathlib import Path
import socket
import subprocess

import pytest
from pydantic import ValidationError


def contracts():
    # Keep missing implementation a test failure in the initial red run.
    from agent_smith.mcp import contracts as module
    return module


def command(**overrides):
    fields = dict(generation=1, action_id=2, call_id=3, operation='call_tool',
                  payload_json='{"name":"raw/name","arguments":{"x":1.25}}')
    return contracts().ClientCommand(**(fields | overrides))


def test_explicit_stdio_copies_config_and_never_executes(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('contract construction must have no I/O')
    c = contracts()
    args, env = ['/srv/server.py', '$(not a shell)'], {'MODE': 'test'}
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, 'Popen', forbidden)
        patch.setattr(socket, 'create_connection', forbidden)
        patch.setattr(Path, 'stat', forbidden)
        patch.setattr(Path, 'resolve', forbidden)
        config = c.StdioConnectionConfig(
            command='/opt/python/bin/python', args=args, cwd='/missing', env=env)
        http = c.HttpConnectionConfig(url='https://example.invalid/mcp')
    args.append('changed')
    env['MODE'] = 'changed'
    assert config.args == ('/srv/server.py', '$(not a shell)')
    assert config.env['MODE'] == 'test'
    with pytest.raises(TypeError):
        config.env['MODE'] = 'mutated'
    with pytest.raises((AttributeError, TypeError)):
        config.cwd = '/changed'
    assert http.verify_tls is True and http.follow_redirects is False
    assert http.calls_per_action == 4 and http.calls_per_task == 16


@pytest.mark.parametrize('changes', [
    {'command': 'python'}, {'command': '/bin/../bin/python'}, {'command': '/'},
    {'command': '/bin/python\n'}, {'cwd': 'relative'}, {'cwd': '//srv'},
    {'cwd': '/srv/./work'}, {'args': 'server.py'}, {'args': [1]},
    {'args': ['\x00']}, {'args': ['a'] * 129}, {'args': ['é' * 32769]},
    {'env': {'BAD=KEY': 'value'}}, {'env': {'KEY': '\x00'}},
    {'env': {'KEY': 1}}, {'env': {str(i): 'x' for i in range(65)}},
    {'shell': True},
])
def test_stdio_rejects_invalid_explicit_configuration(changes):
    fields = dict(command='/bin/python', args=[], cwd='/srv', env={}) | changes
    with pytest.raises((ValueError, TypeError)):
        contracts().StdioConnectionConfig(**fields)


@pytest.mark.parametrize('url', [
    'ftp://example.invalid/mcp', 'example.invalid', 'https:///mcp',
    'https://user:fake-secret@example.invalid/mcp', 'https://example.invalid/#x',
    'https://example.invalid:bad', 'https://example.invalid:0',
    'https://example.invalid:65536', 'https://[broken', 'https://a b/mcp',
    'https://example.invalid\\evil/mcp', ' https://example.invalid',
    'https://.invalid', 'https://example..invalid', 'http://127.0.0.999',
    'https://example.invalid/%ZZ', 'https://example.invalid/\n',
    'http://[::1]evil', 'http://[::1%25en0]:80',
])
def test_http_rejects_malformed_or_credential_bearing_urls(url):
    with pytest.raises(ValueError):
        contracts().HttpConnectionConfig(url=url)


@pytest.mark.parametrize('url', ['http://127.0.0.1:8000/mcp',
                                  'http://[::1]:8000/mcp',
                                  'https://example.invalid/mcp?version=1'])
def test_http_accepts_operator_selected_http_origins(url):
    assert contracts().HttpConnectionConfig(url=url).url == url


@pytest.mark.parametrize('field,value', [
    ('startup_timeout_seconds', float('nan')), ('call_timeout_seconds', float('inf')),
    ('shutdown_timeout_seconds', 0), ('call_timeout_seconds', True),
    ('call_timeout_seconds', '30'), ('startup_timeout_seconds', 301),
    ('call_timeout_seconds', 10**1000),
    ('calls_per_action', True), ('calls_per_action', 1.5), ('calls_per_action', 5),
    ('calls_per_task', 17), ('calls_per_task', 0), ('max_tools', 65),
    ('max_payload_bytes', 65537), ('max_schema_manual_bytes', 262145),
    ('max_json_depth', 33), ('max_json_nodes', 8193),
    ('verify_tls', False), ('verify_tls', 1), ('follow_redirects', True),
])
def test_trusted_limits_cannot_widen_engineering_ceilings(field, value):
    with pytest.raises((ValueError, TypeError)):
        contracts().HttpConnectionConfig(url='https://example.invalid', **{field: value})


def test_secrets_never_appear_in_repr_or_validation_errors():
    secret = 'fake-secret-not-a-real-key'
    config = contracts().HttpConnectionConfig(url='https://example.invalid', bearer_token=secret)
    assert secret not in repr(config)
    assert config.bearer_token == secret
    config = contracts().StdioConnectionConfig(
        command='/bin/python', args=[], cwd='/srv', env={'TOKEN': secret})
    assert secret not in repr(config)
    for make in [
        lambda: contracts().HttpConnectionConfig(url='https://' + secret + '@host'),
        lambda: contracts().HttpConnectionConfig(url='https://host', bearer_token=secret + '\n'),
        lambda: contracts().StdioConnectionConfig(command='/bin/python', args=[], cwd='/srv',
                                                 env={'TOKEN': secret + '\x00'}),
    ]:
        with pytest.raises(ValueError) as error:
            make()
        assert secret not in str(error.value)
        assert secret not in repr(error.value)


def test_json_builders_copy_deeply_and_support_finite_numbers():
    c = contracts()
    source = {'name': 'raw/name', 'arguments': {'x': [1.25, 2**80]}}
    item = c.ClientCommand.from_payload(
        generation=1, action_id=2, call_id=3, operation='call_tool', payload=source)
    original = item.payload_json
    source['arguments']['x'].append(42)
    assert item.payload_json == original
    assert json.loads(original)['arguments']['x'] == [1.25, 2**80]
    with pytest.raises(ValidationError):
        item.generation = 9
    result = {'content': [{'type': 'text', 'text': 'ok'}]}
    completion = c.ClientCompletion.from_result(
        generation=1, action_id=2, call_id=3, operation='call_tool', status='success', result=result)
    outcome = c.ToolOutcome.from_result(status='tool_error', result=result)
    result['content'][0]['text'] = 'mutated'
    assert json.loads(completion.result_json)['content'][0]['text'] == 'ok'
    assert json.loads(outcome.result_json)['content'][0]['text'] == 'ok'


@pytest.mark.parametrize('field,value', [
    ('generation', 0), ('generation', True), ('generation', '1'),
    ('action_id', -1), ('action_id', True), ('action_id', None),
    ('call_id', 0), ('call_id', 1.1), ('call_id', None),
    ('operation', 'shell'), ('extra', 1),
])
def test_command_requires_strict_generation_action_call_identity(field, value):
    with pytest.raises(ValidationError):
        command(**{field: value})


def test_lifecycle_identity_is_absent_not_fake_action_and_call_ids():
    c = contracts()
    assert c.ClientCommand(generation=1, operation='discover', payload_json='{}').action_id is None
    with pytest.raises(ValidationError):
        c.ClientCommand(generation=1, operation='discover', action_id=1, payload_json='{}')


@pytest.mark.parametrize('text', [
    '{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}', '{"x":1e999}',
    '[]', '{', '{"x":"' + 'é' * 32768 + '"}',
    '{"x":' + '[' * 33 + '0' + ']' * 33 + '}',
    '{"x":[' + ','.join('0' for _ in range(8192)) + ']}',
])
def test_command_rejects_ambiguous_nonfinite_and_unbounded_json(text):
    with pytest.raises(ValidationError):
        command(payload_json=text)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), {1: 'nonstring key'},
                                   {'x': object()}, {'x': (1, 2)}])
def test_json_builder_does_not_coerce_non_json_values(value):
    with pytest.raises(ValueError):
        contracts().ToolOutcome.from_result(status='success', result=value)


@pytest.mark.parametrize('shared_string', [
    'x' * 65536, '\x00' * 65536, '😀' * 16384, 'x' * 1024,
], ids=['full-string', 'escaped-string', 'multibyte-string', 'aggregate'])
def test_json_builder_stops_encoding_shared_strings_at_byte_cap(monkeypatch, shared_string):
    c = contracts()
    result = [shared_string] * 8191  # Shared input, not an expanded output allocation.
    iterencode = c.json.JSONEncoder.iterencode
    produced_bytes = 0
    produced_chunks = 0

    def guarded_iterencode(encoder, value, *args, **kwargs):
        nonlocal produced_bytes, produced_chunks
        for chunk in iterencode(encoder, value, *args, **kwargs):
            produced_bytes += len(chunk.encode('utf-8'))
            produced_chunks += 1
            yield chunk
            assert produced_bytes <= c.MAX_PAYLOAD_BYTES, 'consumed output past byte cap'

    def forbidden_dumps(*args, **kwargs):
        # Keep RED safe: the old implementation would allocate up to 512 MiB here.
        raise AssertionError('whole-output encoding reached before aggregate byte check')

    monkeypatch.setattr(c.json.JSONEncoder, 'iterencode', guarded_iterencode)
    monkeypatch.setattr(c.json, 'dumps', forbidden_dumps)
    with pytest.raises(ValueError, match='JSON payload exceeds byte limit'):
        c.ToolOutcome.from_result(status='success', result=result)
    assert produced_bytes > c.MAX_PAYLOAD_BYTES
    assert 0 < produced_chunks < len(result)


@pytest.mark.parametrize('value', [
    '\x00' * 10, '\n\t\r\b\f"\\', '😀' * 10,
    ['shared'] * 10, {'a': ['é', '\x00'], 'b': {}}, [], {},
], ids=['control-escape', 'short-escapes', 'utf8', 'array-framing',
        'object-framing', 'empty-array', 'empty-object'])
def test_serialize_json_exact_encoded_byte_boundary_preserves_compact_output(value):
    expected = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    size = len(expected.encode('utf-8'))
    assert contracts()._serialize_json(value, size) == expected
    with pytest.raises(ValueError, match='JSON payload exceeds byte limit'):
        contracts()._serialize_json(value, size - 1)


def test_json_builder_rejects_cycles():
    value = []
    value.append(value)
    with pytest.raises(ValueError):
        contracts().ToolOutcome.from_result(status='success', result=value)


def test_completion_explicitly_distinguishes_tool_and_transport_errors():
    c = contracts()
    identity = dict(generation=1, action_id=2, call_id=3, operation='call_tool')
    assert c.ClientCompletion(**identity, status='success', result_json='null').status == 'success'
    assert c.ClientCompletion(**identity, status='tool_error', result_json='{"isError":true}').status == 'tool_error'
    assert c.ClientCompletion(**identity, status='transport_error', error_code='disconnected').result_json is None
    for fields in [dict(status='success'), dict(status='transport_error', result_json='{}', error_code='x'),
                   dict(status='transport_error'), dict(status='tool_error'),
                   dict(status='success', result_json='{}', error_code='x')]:
        with pytest.raises(ValidationError):
            c.ClientCompletion(**identity, **fields)
    with pytest.raises(ValidationError):
        c.ClientCompletion(generation=1, operation='discover', status='tool_error', result_json='{}')


def tool(index=0, **overrides):
    fields = dict(raw_name=f'raw/name-{index}', alias=f'tool_{index}',
                  description='Untrusted description', input_schema_json='{"type":"object"}')
    return contracts().ToolDefinition(**(fields | overrides))


def test_snapshot_preserves_names_aliases_standard_schemas_and_copied_tools():
    c = contracts()
    schema = {'type': 'object', '$defs': {'n': {'type': 'number'}},
              'properties': {'x': {'$ref': '#/$defs/n'}}, 'additionalProperties': False}
    definition = c.ToolDefinition.from_schema(raw_name='raw/name', alias='raw_name',
                                              description='text', input_schema=schema)
    schema['properties']['x']['$ref'] = 'changed'
    source = [definition]
    snapshot = c.ToolSnapshot(server_identity='test server', tools=source, manual='manual')
    source.clear()
    assert snapshot.tools == (definition,)
    assert json.loads(definition.input_schema_json)['properties']['x']['$ref'] == '#/$defs/n'
    assert snapshot.tools[0].raw_name == 'raw/name'
    assert c.ToolDefinition.from_schema(raw_name='a', alias='a', input_schema=True).input_schema_json == 'true'


@pytest.mark.parametrize('alias', ['final_answer', 'print', '__import__', 'mcp_read_resource',
                                  '_bridge', 'not-valid', 'class'])
def test_unsafe_or_reserved_python_aliases_are_rejected(alias):
    with pytest.raises(ValidationError):
        tool(alias=alias)


def test_snapshot_bounds_counts_combined_schema_manual_and_mapping_uniqueness():
    c = contracts()
    assert len(c.ToolSnapshot(server_identity='s', tools=[tool(i) for i in range(64)]).tools) == 64
    for tools in [[tool(i) for i in range(65)], [tool(), tool()],
                  [tool(), tool(1, alias='tool_0')]]:
        with pytest.raises(ValidationError):
            c.ToolSnapshot(server_identity='s', tools=tools)
    with pytest.raises(ValidationError):
        c.ToolSnapshot(server_identity='s', tools=[tool(i, description='é' * 40000) for i in range(4)])
    with pytest.raises(ValidationError):
        c.ToolSnapshot(server_identity='s', tools=[tool()], manual='a' * 262144)
    with pytest.raises(ValidationError):
        tool(input_schema_json='"not a schema"')


def test_snapshot_rejects_raw_name_alias_cross_mapping_ambiguity():
    with pytest.raises(ValidationError):
        contracts().ToolSnapshot(server_identity='s', tools=[
            tool(0, raw_name='first', alias='second'),
            tool(1, raw_name='second', alias='third'),
        ])


def test_exact_json_byte_depth_and_node_boundaries():
    c = contracts()
    # JSON strings include two quote bytes; UTF-8, not character count, is bounded.
    assert len(c.ToolOutcome.from_result(status='success', result='é' * 32767).result_json.encode()) == 65536
    with pytest.raises(ValueError):
        c.ToolOutcome.from_result(status='success', result='é' * 32768)
    at_depth = 0
    for _ in range(32):
        at_depth = [at_depth]
    c.ToolOutcome.from_result(status='success', result=at_depth)
    with pytest.raises(ValueError):
        c.ToolOutcome.from_result(status='success', result=[at_depth])
    c.ToolOutcome.from_result(status='success', result=[0] * 8191)
    with pytest.raises(ValueError):
        c.ToolOutcome.from_result(status='success', result=[0] * 8192)


def test_snapshot_exact_combined_budget_and_mutation_isolation_from_dicts():
    c = contracts()
    original = dict(raw_name='raw', alias='safe', description='', input_schema_json='{}')
    snapshot = c.ToolSnapshot(server_identity='s', tools=[original])
    original['alias'] = 'mutated'
    assert snapshot.tools[0].alias == 'safe'
    metadata_size = len('srawsafe{}')
    c.ToolSnapshot(server_identity='s', tools=snapshot.tools, manual='a' * (262144 - metadata_size))
    with pytest.raises(ValidationError):
        c.ToolSnapshot(server_identity='s', tools=snapshot.tools, manual='a' * (262145 - metadata_size))


@pytest.mark.parametrize('field', ['generation', 'action_id', 'call_id'])
def test_completion_revalidates_identity_bounds(field):
    with pytest.raises(ValidationError):
        contracts().ClientCompletion(**(dict(generation=1, action_id=2, call_id=3,
            operation='call_tool', status='success', result_json='{}') | {field: 2**63}))


def test_ipv4_mapped_ipv6_is_a_valid_http_origin():
    assert contracts().HttpConnectionConfig(url='https://[::ffff:192.0.2.128]/mcp')


@pytest.mark.parametrize('field,maximum', [
    ('max_tools', 64), ('max_payload_bytes', 65536),
    ('max_schema_manual_bytes', 262144), ('max_json_depth', 32),
    ('max_json_nodes', 8192), ('calls_per_action', 4), ('calls_per_task', 16),
])
def test_all_count_and_byte_limits_are_strict_and_may_be_tightened(field, maximum):
    c = contracts()
    for invalid in [True, '1', 1.0, 0, -1, maximum + 1]:
        with pytest.raises(ValueError):
            c.HttpConnectionConfig(url='http://localhost', **{field: invalid})
    fields = {field: 1}
    if field == 'calls_per_task':
        fields['calls_per_action'] = 1
    assert getattr(c.HttpConnectionConfig(url='http://localhost', **fields), field) == 1


def test_stdio_bounds_combined_argv_environment_and_requires_explicit_fields():
    c = contracts()
    for missing in ['command', 'args', 'cwd', 'env']:
        fields = dict(command='/bin/python', args=[], cwd='/srv', env={})
        del fields[missing]
        with pytest.raises(TypeError):
            c.StdioConnectionConfig(**fields)
    assert len(c.StdioConnectionConfig(command='/bin/python', args=['a'] * 128,
                                      cwd='/srv', env={f'KEY_{i}': '' for i in range(64)}).env) == 64
    with pytest.raises(ValueError):
        c.StdioConnectionConfig(command='/bin/python', args=['a' * 40000],
                                cwd='/srv', env={'KEY': 'b' * 30000})


@pytest.mark.parametrize('model,fields,field', [
    ('ClientCompletion', dict(generation=1, action_id=1, call_id=1,
                             operation='call_tool', status='success'), 'result_json'),
    ('ToolOutcome', dict(status='tool_error'), 'result_json'),
    ('ToolDefinition', dict(raw_name='n', alias='n'), 'input_schema_json'),
])
def test_every_json_envelope_rejects_duplicates_nonfinite_and_invalid_unicode(model, fields, field):
    for text in ['{"x":0,"x":1}', '{"x":-Infinity}', '{"x":1e999}', '{"x":"\\ud800"}']:
        with pytest.raises(ValidationError):
            getattr(contracts(), model)(**fields, **{field: text})


def test_completion_and_command_model_round_trips():
    c = contracts()
    item = command()
    completion = c.ClientCompletion(generation=item.generation, action_id=item.action_id,
        call_id=item.call_id, operation=item.operation, status='success', result_json='{"x":1.5}')
    assert c.ClientCommand.model_validate_json(item.model_dump_json()) == item
    assert c.ClientCompletion.model_validate_json(completion.model_dump_json()) == completion


def test_url_queries_and_argv_can_contain_trusted_secrets_without_repr_leaks():
    secret = 'fake-secret-not-a-real-key'
    http = contracts().HttpConnectionConfig(url='https://example.invalid/mcp?token=' + secret)
    stdio = contracts().StdioConnectionConfig(command='/bin/python', args=['--token', secret],
                                             cwd='/srv', env={})
    assert secret not in repr(http)
    assert secret not in repr(stdio)
