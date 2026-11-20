"""Bounded nonblocking parent pipe supervision; child output grants no authority."""
import os
import selectors
import time
from .protocol import ProtocolError, OutputLimitExceeded

class TransportStopped(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status

class ChildExited(Exception):
    def __init__(self, result):
        super().__init__('native child exited')
        self.result = result

class NativeTransport:
    def __init__(self, child):
        self.child = child

    def check_idle(self):
        if self.child.observe_exit():
            raise ChildExited(self.child.finish())
        for stream in (self.child.stdout, self.child.stderr):
            if stream.closed:
                raise ProtocolError('idle stream closed')
            try:
                os.read(stream.fileno(), 1)
            except BlockingIOError:
                continue
            if self.child.observe_exit():
                raise ChildExited(self.child.finish())
            raise ProtocolError('unexpected idle output/EOF')

    def pump(self, payload, stdout, stderr, done, *, deadline, cancelled=lambda: False,
             wire_cap=64*1024*1024):
        sent = received = 0
        child = self.child
        def checkpoint():
            if cancelled():
                raise TransportStopped('cancelled')
            if time.monotonic() >= deadline:
                raise TransportStopped('timeout')
        def drain(stream, callback, selector):
            nonlocal received
            while not stream.closed:
                checkpoint()
                try:
                    chunk = os.read(stream.fileno(), min(4096, wire_cap-received+1))
                except BlockingIOError:
                    return
                if not chunk:
                    try: selector.unregister(stream)
                    except KeyError: pass
                    return
                received += len(chunk)
                if received > wire_cap:
                    raise OutputLimitExceeded('transport byte limit exceeded')
                callback(chunk)
        checkpoint()
        with selectors.DefaultSelector() as selector:
            for stream, name in ((child.stdout, 'stdout'), (child.stderr, 'stderr')):
                selector.register(stream, selectors.EVENT_READ, name)
            if payload:
                selector.register(child.stdin, selectors.EVENT_WRITE, 'stdin')
            while True:
                checkpoint()
                if child.observe_exit():
                    drain(child.stdout, stdout, selector)
                    drain(child.stderr, stderr, selector)
                    raise ChildExited(child.finish())
                for key, _ in selector.select(min(.02, max(0, deadline-time.monotonic()))):
                    if key.data == 'stdin':
                        try:
                            count = os.write(key.fd, memoryview(payload)[sent:sent+65536])
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            selector.unregister(child.stdin)
                            continue
                        sent += count
                        if sent == len(payload): selector.unregister(child.stdin)
                    else:
                        drain(key.fileobj, stdout if key.data == 'stdout' else stderr, selector)
                if done():
                    if sent != len(payload):
                        raise ProtocolError('response before full request delivery')
                    drain(child.stdout, stdout, selector)
                    drain(child.stderr, stderr, selector)
                    if child.observe_exit(): raise ChildExited(child.finish())
                    return
