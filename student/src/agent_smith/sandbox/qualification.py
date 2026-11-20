"""Parent-confirmed SAME-budget fatal probe/control; no cached worker claims."""
from contextlib import contextmanager
from dataclasses import replace
import secrets
from .bootstrap_protocol import MAX_SETUP_BYTES
from .native_transport import NativeTransport, ChildExited
from .protocol import FrameDecoder, ProtocolError, encode_frame

class StartupMessages:
    def __init__(self):
        self.decoder = FrameDecoder(max_frame_bytes=MAX_SETUP_BYTES)
        self.messages = []
        self.size = 0
    def feed(self, chunk):
        self.size += len(chunk)
        if self.size > 65536: raise ProtocolError('startup output exceeds bound')
        for message in self.decoder.iter_feed(chunk):
            if type(message.get('version')) is not int or message['version'] != 1:
                raise ProtocolError('invalid startup event version')
            self.messages.append(message)
            if len(self.messages) > 8: raise ProtocolError('too many startup events')
    def stderr(self, chunk):
        if chunk: raise ProtocolError('unexpected startup stderr')
    def finish(self):
        self.decoder.finish()

@contextmanager
def _child(launch, retire, stage, limit):
    child = launch(stage, limit)
    try:
        yield child
    except BaseException as primary:
        try: retire(child)
        except BaseException as cleanup: raise primary from cleanup
        raise
    else: retire(child)

def qualify_budget(stage, budget, *, deadline, launch, retire, cancelled=lambda: False):
    if type(budget) is not int or not 32 <= budget <= 512:
        raise ValueError('runtime memory support is 32..512 physical-footprint MiB')
    amount = budget+32
    for limit, control in ((budget+128, True), (budget, False)):
        nonce = secrets.token_hex(16)
        probe = replace(stage, nonce=nonce, control=stage.control.with_name('probe-'+nonce))
        with _child(launch, retire, probe, limit) as child:
            transport, events = NativeTransport(child), StartupMessages()
            transport.pump(encode_frame(probe.setup_message()), events.feed, events.stderr,
                lambda: len(events.messages) >= 1, deadline=deadline, cancelled=cancelled,
                wire_cap=65536)
            marker = events.messages.pop(0)
            events.finish()
            probe.verify_confined(marker)
            command = {'version': 1, 'type': 'qualify_memory', 'nonce': nonce, 'allocation_mb': amount}
            try:
                transport.pump(encode_frame(command), events.feed, events.stderr, lambda: False,
                    deadline=deadline, cancelled=cancelled, wire_cap=65536)
            except ChildExited as exited:
                result = exited.result
            else: raise ProtocolError('qualification did not terminate')
            events.finish()
            expected = [{'version': 1, 'type': 'probe_started', 'nonce': nonce}]
            if control:
                expected.append({'version': 1, 'type': 'probe_complete', 'nonce': nonce,
                                 'allocation_mb': amount})
            if events.messages != expected or (control and result.returncode != 0) or (
                not control and not result.memory_limit):
                raise ProtocolError('actual configured-budget enforcement was not established')
