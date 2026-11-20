"""Parent qualification must reject a worker claim or unknown termination."""
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path
import time
import pytest
from agent_smith.sandbox import qualification as q
from agent_smith.sandbox.native_spawn import NativeExit
from agent_smith.sandbox.native_transport import ChildExited
from agent_smith.sandbox.protocol import FrameDecoder, ProtocolError, encode_frame

@dataclass
class Stage:
    control: Path
    nonce: str = 'a'*32
    def setup_message(self):
        return {'version': 1, 'type': 'setup', 'nonce': self.nonce}
    def verify_confined(self, marker):
        assert marker == {'version': 1, 'type': 'confined', 'nonce': self.nonce}

@pytest.mark.parametrize('fault', ['unknown-kill', 'wrong-reason', 'completed-instead', 'false-version'])
def test_qualification_requires_exact_events_and_confirmed_kernel_limit(monkeypatch, fault):
    class Transport:
        def __init__(self, child): self.child = child
        def pump(self, payload, stdout, stderr, done, **kwargs):
            command, = FrameDecoder().feed(payload)
            nonce = command['nonce']
            if command['type'] == 'setup':
                stdout(encode_frame({'version': 1, 'type': 'confined', 'nonce': nonce}))
                return
            version = True if fault == 'false-version' else 1
            stdout(encode_frame({'version': version, 'type': 'probe_started', 'nonce': nonce}))
            if self.child.limit == 192:
                stdout(encode_frame({'version': 1, 'type': 'probe_complete', 'nonce': nonce, 'allocation_mb': 96}))
                raise ChildExited(NativeExit(0))
            result = {'unknown-kill': NativeExit(-9), 'wrong-reason': NativeExit(-9, 1, 8),
                      'completed-instead': NativeExit(0), 'false-version': NativeExit(-9, 1, 7)}[fault]
            raise ChildExited(result)
    monkeypatch.setattr(q, 'NativeTransport', Transport)
    with pytest.raises(ProtocolError):
        q.qualify_budget(Stage(Path('/private/tmp/control')), 64, deadline=time.monotonic()+1,
            launch=lambda stage, limit: SimpleNamespace(limit=limit), retire=lambda child: None)
