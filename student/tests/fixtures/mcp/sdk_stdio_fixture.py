"""Trusted, finite Task 0 fixture. Never executes model-supplied code."""

import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any


# Independent backstop for a failed test/transport close; no descendants are spawned.
signal.alarm(20)
mode, root_arg = sys.argv[1:]
root = Path(root_arg)
(root / 'pid').write_text(str(os.getpid()))

if mode == 'wire':
    payload = json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {'text': 'x' * 70000}})
    sys.stderr.write('e' * 70000)
    sys.stderr.flush()
    sys.stdout.write(payload)
    sys.stdout.flush()
    (root / 'ready').touch()
    sys.stdin.buffer.readline()  # Test explicitly releases the missing newline.
    sys.stdout.write('\nnot-json\n')
    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': {}}) + '\n')
    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': 3, 'result': {}}))
    sys.stdout.flush()  # Final unterminated JSON is deliberately dropped by the SDK.
elif mode == 'late-reply':
    (root / 'ready').touch()
    while not (root / 'release').exists():
        time.sleep(0.01)
    sys.stdout.write('{"jsonrpc":"2.0","id":1,"result":{}}\n')
    sys.stdout.flush()
elif mode == 'stubborn':
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (root / 'ready').touch()
    while True:
        signal.pause()  # Forces the SDK's EOF -> TERM -> KILL path.
elif mode == 'fastmcp':
    import anyio
    from mcp.server.fastmcp import FastMCP

    server = FastMCP('task0-trusted-fixture', log_level='ERROR')

    @server.tool()
    def describe() -> dict[str, Any]:
        return {'pid': os.getpid(), 'cwd': os.getcwd(), 'argv': sys.argv,
                'env': {key: os.environ.get(key) for key in
                        ('HOME', 'PATH', 'LOGNAME', 'SHELL', 'TERM', 'USER', 'TASK0_MARKER',
                         'TASK0_NOT_INHERITED', 'OPENAI_API_KEY')}}

    @server.tool()
    async def slow() -> str:
        with (root / 'calls').open('a') as log:
            log.write('slow\n')
        (root / 'started').touch()
        await anyio.sleep(0.3)
        (root / 'completed').touch()
        return 'done'

    server.run(transport='stdio')
else:
    raise ValueError('unknown trusted fixture mode')
