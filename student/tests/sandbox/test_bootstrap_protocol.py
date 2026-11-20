"""Bounded bootstrap data only: no worker execution or confinement implied."""

import io
import struct

import pytest

from agent_smith.sandbox.bootstrap_protocol import (
    MAX_SETUP_BYTES, read_message, validate_close, validate_confined,
    validate_setup, write_message,
)
from agent_smith.sandbox.protocol import ProtocolError, encode_frame


def setup_message(**changes):
    message = {'version': 1, 'type': 'setup', 'nonce': 'a' * 32,
               'profile': '(version 1)(deny default)',
               'parameters': [['WRITABLE_0', '/private/tmp/allowed']],
               'outside': '/private/tmp/canary/file', 'control': '/private/tmp/control/file'}
    message.update(changes)
    return message


def test_strict_setup_is_detached_and_round_trips():
    original = setup_message()
    checked = validate_setup(original)
    checked['parameters'][0][1] = '/other'
    assert original['parameters'][0][1] == '/private/tmp/allowed'
    stream = io.BytesIO()
    write_message(stream, original)
    stream.seek(0)
    assert read_message(stream) == original


@pytest.mark.parametrize('changes', [
    {'version': True}, {'version': 2}, {'type': 'execute'}, {'nonce': 'A' * 32},
    {'nonce': 'x'}, {'nonce': None}, {'profile': ''}, {'profile': 'x\0y'},
    {'profile': 'x' * 65537}, {'profile': '\U0001f642' * 16385},
    {'parameters': {}}, {'parameters': [['a', '/tmp/x']]},
    {'parameters': [['A', '/tmp/x'], ['A', '/tmp/y']]},
    {'parameters': [['A', '']]}, {'parameters': [['A', 'x\0y']]},
    {'parameters': [['A', 3]]}, {'parameters': [['A', '/x', 'extra']]},
    {'parameters': [['A' * 65, 'value']]},
    {'parameters': [[f'KEY_{i}', 'value'] for i in range(1025)]},
    {'outside': 'relative'}, {'outside': '/a/../b'}, {'control': '/'},
    {'outside': '/x\0y'}, {'control': None}, {'code': 'must not compile'},
])
def test_invalid_setup_is_rejected(changes):
    with pytest.raises(ProtocolError):
        validate_setup(setup_message(**changes))


def test_aggregate_setup_size_is_bounded():
    with pytest.raises(ProtocolError):
        validate_setup(setup_message(parameters=[[f'KEY_{i}', 'x' * 4096] for i in range(100)]))


@pytest.mark.parametrize('nonce', ['b' * 32, True, None])
def test_confined_marker_requires_exact_matching_nonce(nonce):
    with pytest.raises(ProtocolError):
        validate_confined({'version': 1, 'type': 'confined', 'nonce': nonce}, 'a' * 32)


def test_confined_is_not_ready_or_memory_authority():
    validate_confined({'version': 1, 'type': 'confined', 'nonce': 'a' * 32}, 'a' * 32)
    for field, value in [('ready', True), ('memory_limit', 64), ('code', 'pass')]:
        with pytest.raises(ProtocolError):
            validate_confined({'version': 1, 'type': 'confined', 'nonce': 'a' * 32,
                               field: value}, 'a' * 32)
    with pytest.raises(ProtocolError):
        validate_confined({'version': 1, 'type': 'ready', 'nonce': 'a' * 32}, 'a' * 32)


def test_message_type_is_an_exact_builtin_string():
    class EqualToEverything:
        def __eq__(self, other):
            pytest.fail('custom equality must not run')
        def __ne__(self, other):
            pytest.fail('custom inequality must not run')
    with pytest.raises(ProtocolError):
        validate_close({'version': 1, 'type': EqualToEverything()})


def test_only_close_message_is_admitted_after_confinement():
    validate_close({'version': 1, 'type': 'bootstrap_close'})
    for message in ({'version': True, 'type': 'bootstrap_close'},
                    {'version': 1, 'type': 'execute', 'code': 'pass'},
                    {'version': 1, 'type': 'bootstrap_close', 'extra': True}):
        with pytest.raises(ProtocolError):
            validate_close(message)


@pytest.mark.parametrize('wire', [b'', b'\0', struct.pack('!I', 0),
                                  struct.pack('!I', MAX_SETUP_BYTES + 1),
                                  struct.pack('!I', 3) + b'{}', b'raw unframed text'])
def test_incomplete_or_oversized_frame_is_refused(wire):
    with pytest.raises(ProtocolError):
        read_message(io.BytesIO(wire))


def test_duplicate_json_keys_are_refused():
    data = b'{"version":1,"version":1}'
    with pytest.raises(ProtocolError):
        read_message(io.BytesIO(struct.pack('!I', len(data)) + data))


def test_split_reads_and_coalesced_frames_keep_message_boundaries():
    class SplitReader(io.BytesIO):
        def read(self, count=-1):
            return super().read(min(1, count))
    first = setup_message()
    second = {'version': 1, 'type': 'bootstrap_close'}
    stream = SplitReader(encode_frame(first) + encode_frame(second))
    assert read_message(stream) == first
    assert read_message(stream) == second


def test_short_writes_are_completed():
    class ShortWriter(io.BytesIO):
        def write(self, data):
            return super().write(data[:2])
    stream = ShortWriter()
    message = {'version': 1, 'type': 'bootstrap_close'}
    write_message(stream, message)
    assert stream.getvalue() == encode_frame(message)


@pytest.mark.parametrize('count', [None, 0])
def test_nonprogressing_write_fails(count):
    class BadWriter:
        def write(self, data):
            return count
    with pytest.raises(OSError):
        write_message(BadWriter(), {'version': 1, 'type': 'bootstrap_close'})
