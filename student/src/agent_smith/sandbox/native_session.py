"""Qualified native backend. Authority, admission, deadlines and exit causes stay parent-side."""
import tempfile
import time
from .config import SandboxConfig
from .native_spawn import spawn_bootstrap, NativeCleanupError
from .native_transport import NativeTransport, ChildExited, TransportStopped
from .qualification import qualify_budget, StartupMessages
from .staging import stage_bootstrap
from .python_policy import revalidate_python_policy
from .protocol import EventCollector, ProtocolError, OutputLimitExceeded, encode_frame
from .session import SandboxSession, _Stopped

# Retain ownership on failed cleanup. A later startup must retry/refuse, never
# forget the live child or remove its staging and proceed with new authority.
_PENDING = []

def _pending_cleanup():
    for backend in tuple(_PENDING):
        backend.close()
    if _PENDING: raise RuntimeError('prior native cleanup is still unconfirmed')

class NativeBackend:
    def __init__(self, config, cancelled=lambda: False):
        self.config = SandboxConfig.model_validate(config.model_dump())
        self.cancelled = cancelled
        self._children = []
        self._stage_context = self._scratch_context = None
        self._stage = self._child = self._transport = None
        self._ready = self._busy = False
        self._deadline = float('inf')

    def _checkpoint(self):
        if self.cancelled(): raise TransportStopped('cancelled')
        if time.monotonic() >= self._deadline: raise TransportStopped('timeout')

    def _launch(self, stage, limit):
        self._checkpoint()
        # Pre-register a slot before native creation. The lower owner fills it
        # before yielding, closing the context-entry-to-registration signal gap.
        slot = [None, None]
        self._children.append(slot)
        def register(child):
            slot[0] = child
        context = spawn_bootstrap(policy=stage.policy, bootstrap=stage.bootstrap,
                                  max_memory_mb=limit, on_owned=register)
        slot[1] = context
        try:
            child = context.__enter__()
        except BaseException as exc:
            cause = exc
            while cause is not None:
                if isinstance(cause, NativeCleanupError):
                    slot[0] = cause.child
                    break
                cause = cause.__cause__
            raise
        return child

    def _retire(self, child):
        child.close()
        for item in tuple(self._children):
            if item[0] is child:
                if item[1] is not None: item[1].__exit__(None, None, None)
                self._children.remove(item)

    def start(self, *, timeout_seconds):
        if self._ready: raise RuntimeError('native backend already started')
        deadline = self._deadline = time.monotonic()+timeout_seconds
        budget = self.config.max_memory_mb
        if not 32 <= budget <= 512:
            raise ValueError('runtime memory support is 32..512 physical-footprint MiB')
        try:
            _pending_cleanup()
            self._checkpoint()
            self._scratch_context = tempfile.TemporaryDirectory(prefix='python-session-')
            scratch = self._scratch_context.__enter__()
            self._stage_context = stage_bootstrap(
                allowed_directories=tuple(self.config.allowed_directories), scratch=scratch)
            self._stage = self._stage_context.__enter__()
            qualify_budget(self._stage, budget, deadline=deadline, cancelled=self.cancelled,
                           launch=self._launch, retire=self._retire)
            self._child = self._launch(self._stage, budget)
            self._transport = NativeTransport(self._child)
            events = StartupMessages()
            self._transport.pump(encode_frame(self._stage.setup_message()), events.feed, events.stderr,
                lambda: bool(events.messages), deadline=deadline, cancelled=self.cancelled, wire_cap=65536)
            events.finish()
            if len(events.messages) != 1: raise ProtocolError('unexpected confinement events')
            self._stage.verify_confined(events.messages.pop())
            message = self._activation_message()
            self._transport.pump(encode_frame(message), events.feed, events.stderr,
                lambda: bool(events.messages), deadline=deadline, cancelled=self.cancelled, wire_cap=65536)
            events.finish()
            self._validate_ready(events.messages)
            self._transport.check_idle()
            self._ready = True
        except TransportStopped as exc:
            raise _Stopped(exc.status) from exc

    def _activation_message(self):
        return {'version': 1, 'type': 'activate', 'nonce': self._stage.nonce,
            'authorized_imports': list(self.config.authorized_imports),
            'allowed_directories': [str(p) for p in self._stage.policy.writable_roots[:-1]],
            'max_code_bytes': self.config.max_code_bytes,
            'max_stdout_bytes': self.config.max_stdout_bytes,
            'max_stderr_bytes': self.config.max_stderr_bytes}

    def _validate_ready(self, messages):
        if messages != [{'version': 1, 'type': 'ready', 'nonce': self._stage.nonce}]:
            raise ProtocolError('invalid qualified readiness')

    def _prepare_exchange(self, request):
        collector = EventCollector(request['id'], operation=request['op'],
            stdout_bytes=self.config.max_stdout_bytes, stderr_bytes=self.config.max_stderr_bytes,
            max_wire_bytes=64*1024*1024, max_events=65536)
        return request, collector

    def _encode_request(self, request):
        return encode_frame(request)

    def admit(self):
        if not self._ready: raise RuntimeError('native session not ready')
        revalidate_python_policy(self._stage.policy)

    def exchange(self, request, *, timeout_seconds):
        if not self._ready or self._busy: raise RuntimeError('native backend unavailable/reentrant')
        request, collector = self._prepare_exchange(request)
        self._busy = True
        try:
            self._transport.check_idle()
            self._transport.pump(self._encode_request(request), collector.feed, collector.feed_stderr,
                lambda: collector.terminal_received, deadline=time.monotonic()+timeout_seconds,
                cancelled=self.cancelled)
            return collector.finish()
        except ChildExited as exc:
            # A control-flow terminal intentionally ends the fixed worker. Honor
            # it only with clean OS exit; ordinary terminals never hide state loss.
            if exc.result.returncode == 0 and collector.terminal_received:
                try:
                    outcome = collector.finish()
                except ProtocolError:
                    return collector.failure('protocol_error', 'Malformed worker exit frame.')
                if outcome.control_flow is not None:
                    return outcome
            return collector.failure('memory_limit' if exc.result.memory_limit else 'worker_crash',
                                     'Native worker terminated; namespace lost.')
        except TransportStopped as exc:
            return collector.failure(exc.status, 'Native execution stopped; namespace lost.')
        except OutputLimitExceeded:
            return collector.failure('output_limit', 'Output/transport budget exceeded.')
        except (ProtocolError, OSError):
            return collector.failure('protocol_error', 'Invalid worker transport.')
        finally:
            self._busy = False

    def close(self):
        self._ready = False
        failure = None
        for item in tuple(self._children):
            child, _ = item
            if child is None:
                # Context never yielded ownership: do not enter it during cleanup.
                self._children.remove(item)
                continue
            try: self._retire(child)
            except BaseException as exc:
                if failure is None: failure = exc
        if not self._children:
            for name in ('_stage_context', '_scratch_context'):
                context = getattr(self, name)
                if context is not None:
                    try:
                        context.__exit__(None, None, None)
                        setattr(self, name, None)
                    except BaseException as exc:
                        if failure is None: failure = exc
        if failure is not None:
            if self not in _PENDING: _PENDING.append(self)
            raise failure
        if self in _PENDING: _PENDING.remove(self)

def create_native_session(config: SandboxConfig, *, cancelled=lambda: False) -> SandboxSession:
    frozen = SandboxConfig.model_validate(config.model_dump())
    if not 32 <= frozen.max_memory_mb <= 512:
        raise ValueError('runtime memory support is 32..512 physical-footprint MiB')
    return SandboxSession(lambda: NativeBackend(frozen, cancelled),
        max_code_bytes=frozen.max_code_bytes, max_stdout_bytes=frozen.max_stdout_bytes,
        max_stderr_bytes=frozen.max_stderr_bytes,
        default_timeout_seconds=frozen.max_execution_time_seconds,
        max_timeout_seconds=frozen.max_execution_time_seconds, cancelled=cancelled)
