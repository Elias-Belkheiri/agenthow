"""Finite trusted stdio fixture. Never receives or executes Python source."""

import json
import os
import signal
import sys
import time

signal.alarm(12)
MODE = sys.argv[1]


def lines():
    for _ in range(32):
        line = sys.stdin.buffer.readline(2 * 1024 * 1024 + 2)
        if not line:
            return
        if len(line) > 2 * 1024 * 1024 + 1:
            raise SystemExit(2)
        yield line


def emit(data, *, fragmented=False):
    frame = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
    if fragmented:
        for byte in frame:
            os.write(1, bytes((byte,)))
    else:
        os.write(1, frame)


if MODE == 'stubborn':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    os.write(1, b'{"jsonrpc":"2.0","id":0,"result":{"ready":true}}\n')
    time.sleep(10)
elif MODE == 'blocked':
    time.sleep(10)
elif MODE == 'stderr':
    remaining = int(sys.argv[2])
    if not 0 <= remaining <= 262144:
        raise SystemExit(2)
    while remaining:
        block = b'S' * min(4096, remaining)
        os.write(2, block)
        remaining -= len(block)
    for line in lines():
        pass
elif MODE in ('malformed', 'utf8', 'truncated', 'oversized'):
    frame = {'malformed': b'not-json\n', 'utf8': b'\xff\n',
             'truncated': b'{"jsonrpc":', 'oversized': b'x' * 8192}[MODE]
    os.write(1, frame)
    if MODE == 'oversized':
        for _ in range(257):
            os.write(1, frame)
    # Force protocol EOF before process exit so truncated-frame attribution is
    # deterministic, independently of the asyncio child-watcher ordering.
    os.close(1)
    for line in lines():
        pass
else:
    # Minimal fixed JSON-RPC peer; official ClientSession supplies MCP methods.
    # No generic dispatcher, source execution, candidate code or imports.
    for line in lines():
        request = json.loads(line)
        method = request['method']
        if 'id' not in request:
            continue
        if method == 'initialize':
            capabilities = {'logging': {}} if MODE == 'no-tools' else {'tools': {}, 'logging': {}}
            result = {'protocolVersion': '2025-11-25', 'capabilities': capabilities,
                      'serverInfo': {'name': 'bounded-trusted-fixture', 'version': '1'}}
        elif method == 'tools/list':
            if MODE == 'changed':
                emit({'jsonrpc': '2.0', 'method': 'notifications/tools/list_changed'})
            if MODE == 'late':
                emit({'jsonrpc': '2.0', 'method': 'notifications/message',
                      'params': {'level': 'info', 'data': 'late-ready'}})
                # Explicit quiesce closes parent stdin. Reply only AFTER that
                # barrier, never based on a sleep / server-side work marker.
                for ignored in lines():
                    pass
            if MODE == 'paginate' and request.get('params', {}).get('cursor') == 'page2':
                result = {'tools': [{'name': 'second', 'inputSchema': {'type': 'object'}}]}
            elif MODE == 'paginate':
                result = {'tools': [{'name': 'describe', 'inputSchema': {'type': 'object'}}],
                          'nextCursor': 'page2'}
            elif MODE == 'schema-large':
                result = {'tools': [{'name': 'describe', 'inputSchema': {
                    'type': 'object', 'description': 'x' * 300000}}]}
            else:
                result = {'tools': [{'name': 'describe', 'inputSchema': {'type': 'object'}}]}
        elif method == 'tools/call':
            if MODE == 'tool-error':
                result = {'content': [{'type': 'text', 'text': 'tool failed'}], 'isError': True}
            elif MODE == 'large-result':
                result = {'content': [{'type': 'text', 'text': 'x' * 65536}]}
            else:
                result = {'content': [], 'structuredContent': {
                    'argv': sys.argv, 'cwd': os.getcwd(), 'env': dict(os.environ),
                    'pid': os.getpid(), 'sid': os.getsid(0)}}
        else:
            result = {'text': 'é雪', 'ready': True}
        emit({'jsonrpc': '2.0', 'id': request['id'], 'result': result},
             fragmented=MODE == 'fragmented')
