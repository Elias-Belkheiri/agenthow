"""Bounded startup DATA, not execution readiness or parent authority."""

from pathlib import PurePosixPath
import re
import struct

from .protocol import FrameDecoder, ProtocolError, _keys, _text_bytes, encode_frame

MAX_SETUP_BYTES = 256 * 1024
MAX_PROFILE_BYTES = 65536
_KEY = re.compile(r'[A-Z][A-Z_0-9]{0,63}')
_NONCE = re.compile(r'[0-9a-f]{32}')


def _header(message, kind, keys):
    _keys(message, keys)
    if (type(message['version']) is not int or message['version'] != 1
            or type(message['type']) is not str or message['type'] != kind):
        raise ProtocolError('invalid bootstrap message version/type')


def _text(value, maximum):
    _text_bytes(value, maximum)
    if not value or '\0' in value:
        raise ProtocolError('invalid bootstrap text')


def _path(value):
    _text(value, 4096)
    path = PurePosixPath(value)
    if not path.is_absolute() or str(path) != value or value.startswith('//') or value == '/' or '..' in path.parts:
        raise ProtocolError('invalid bootstrap fixture path')


def validate_setup(message: dict) -> dict:
    _header(message, 'setup', {'version', 'type', 'nonce', 'profile', 'parameters', 'outside', 'control'})
    nonce = message['nonce']
    if type(nonce) is not str or _NONCE.fullmatch(nonce) is None:
        raise ProtocolError('invalid bootstrap nonce')
    _text(message['profile'], MAX_PROFILE_BYTES)
    pairs = message['parameters']
    if type(pairs) is not list or len(pairs) > 1024:
        raise ProtocolError('invalid bootstrap parameters')
    seen = set()
    for pair in pairs:
        if type(pair) is not list or len(pair) != 2:
            raise ProtocolError('invalid bootstrap parameter pair')
        key, value = pair
        if type(key) is not str or _KEY.fullmatch(key) is None or key in seen:
            raise ProtocolError('invalid/duplicate bootstrap parameter')
        _text(value, 4096)
        seen.add(key)
    _path(message['outside'])
    _path(message['control'])
    encode_frame(message, max_frame_bytes=MAX_SETUP_BYTES)  # Aggregate bound too.
    return {**message, 'parameters': [list(pair) for pair in pairs]}


def validate_confined(message: dict, nonce: str) -> None:
    _header(message, 'confined', {'version', 'type', 'nonce'})
    if type(message['nonce']) is not str or message['nonce'] != nonce:
        raise ProtocolError('bootstrap nonce mismatch')


def validate_activation(message: dict, nonce: str) -> dict:
    return _validate_activation(message, nonce, 'activate')


def validate_test_activation(message: dict, nonce: str) -> dict:
    """Distinct fixed-test activation; no worker/module/callback selectors."""
    return _validate_activation(message, nonce, 'activate_tests')


def validate_tests_ready(message: dict, nonce: str) -> None:
    _header(message, 'ready_tests', {'version', 'type', 'nonce', 'capability'})
    if (type(message['nonce']) is not str or message['nonce'] != nonce
            or type(message['capability']) is not str or message['capability'] != 'run_tests'):
        raise ProtocolError('invalid fixed-test readiness')


def _validate_activation(message: dict, nonce: str, kind: str) -> dict:
    _header(message, kind, {'version', 'type', 'nonce', 'authorized_imports',
        'allowed_directories', 'max_code_bytes', 'max_stdout_bytes', 'max_stderr_bytes'})
    if type(message['nonce']) is not str or message['nonce'] != nonce:
        raise ProtocolError('activation nonce mismatch')
    patterns = message['authorized_imports']
    if type(patterns) is not list or len(patterns) > 512:
        raise ProtocolError('invalid authorized imports')
    pattern = re.compile(r'[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*(?:\.\*)?')
    for item in patterns:
        _text(item, 256)
        if pattern.fullmatch(item) is None: raise ProtocolError('invalid import pattern')
    if len(set(patterns)) != len(patterns): raise ProtocolError('duplicate imports')
    directories = message['allowed_directories']
    if type(directories) is not list or len(directories) > 32:
        raise ProtocolError('invalid activation directories')
    for path in directories: _path(path)
    if len(set(directories)) != len(directories): raise ProtocolError('duplicate directories')
    for field, ceiling in (('max_code_bytes', 1048576),
                           ('max_stdout_bytes', 16777216), ('max_stderr_bytes', 16777216)):
        if type(message[field]) is not int or not 1 <= message[field] <= ceiling:
            raise ProtocolError('invalid activation limit')
    encode_frame(message, max_frame_bytes=MAX_SETUP_BYTES)
    return dict(message)


def validate_qualification(message: dict, nonce: str) -> dict:
    _header(message, 'qualify_memory', {'version', 'type', 'nonce', 'allocation_mb'})
    if type(message['nonce']) is not str or message['nonce'] != nonce:
        raise ProtocolError('qualification nonce mismatch')
    amount = message['allocation_mb']
    if type(amount) is not int or not 1 <= amount <= 544:
        raise ProtocolError('qualification allocation outside bounded support')
    return dict(message)


def validate_close(message: dict) -> None:
    _header(message, 'bootstrap_close', {'version', 'type'})


def _read_exact(stream, count):
    data = bytearray()
    while len(data) < count:
        part = stream.read(count - len(data))
        if type(part) is not bytes or not part or len(part) > count - len(data):
            raise ProtocolError('incomplete/invalid bootstrap frame')
        data.extend(part)
    return bytes(data)


def read_message(stream) -> dict:
    header = _read_exact(stream, 4)
    size = struct.unpack('!I', header)[0]
    if not 0 < size <= MAX_SETUP_BYTES:
        raise ProtocolError('bootstrap frame exceeds limit')
    data = _read_exact(stream, size)
    decoder = FrameDecoder(max_frame_bytes=MAX_SETUP_BYTES)
    messages = decoder.feed(header + data)
    decoder.finish()
    return messages[0]


def write_message(stream, message: dict, *, max_frame_bytes=MAX_SETUP_BYTES) -> None:
    data = encode_frame(message, max_frame_bytes=max_frame_bytes)
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        count = stream.write(view[offset:])
        if type(count) is not int or not 0 < count <= len(view) - offset:
            raise OSError('bootstrap write made no progress')
        offset += count
    stream.flush()
