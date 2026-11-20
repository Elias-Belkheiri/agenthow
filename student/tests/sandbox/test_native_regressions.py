"""Review regressions for framing, ownership and setup deadlines."""
import time
import pytest
from agent_smith.sandbox import native_session as native
from agent_smith.sandbox.config import SandboxConfig
from agent_smith.sandbox.native_spawn import NativeExit, spawn_bootstrap
from agent_smith.sandbox.native_transport import ChildExited
from agent_smith.sandbox.protocol import encode_frame, make_request
from agent_smith.sandbox.session import _Stopped
from agent_smith.sandbox.staging import stage_bootstrap
from tests.sandbox.test_native_spawn import native as requires_native
from tests.sandbox.test_native_session import configured, session

def test_malformed_clean_exit_retains_validated_partial_output(configured):
    backend = native.NativeBackend(configured[1]); backend._ready = True
    class Transport:
        def check_idle(self): pass
        def pump(self, payload, stdout, stderr, done, **kwargs):
            stdout(encode_frame({'version':1,'id':1,'type':'stdout','text':'partial'}))
            stdout(encode_frame({'version':1,'id':1,'type':'control_flow','kind':'keyboard_interrupt','code':None})+b'\0\0')
            raise ChildExited(NativeExit(0))
    backend._transport = Transport()
    result = backend.exchange(make_request(1,'execute','pass'),timeout_seconds=1)
    assert result.status=='protocol_error' and result.stdout=='partial' and result.state_lost

def test_pending_cleanup_consumes_original_startup_deadline(configured, monkeypatch):
    backend = native.NativeBackend(configured[1])
    monkeypatch.setattr(native, '_pending_cleanup', lambda: time.sleep(.03))
    monkeypatch.setattr(native, 'stage_bootstrap', lambda **kwargs: pytest.fail('expired setup continued'))
    try:
        with pytest.raises(_Stopped) as caught: backend.start(timeout_seconds=.01)
        assert caught.value.status=='timeout'
    finally: backend.close()

@requires_native
@pytest.mark.parametrize('failure', [OSError(13, 'cleanup refused'), KeyboardInterrupt()])
def test_pre_callback_cleanup_failure_retains_child_and_staging(configured, monkeypatch, tmp_path, failure):
    from agent_smith.sandbox import native_spawn as low
    monkeypatch.setattr(native, '_PENDING', [])
    backend = native.NativeBackend(configured[1])
    scratch = tmp_path/'scratch'; scratch.mkdir()
    backend._stage_context = stage_bootstrap(allowed_directories=(), scratch=scratch)
    stage = backend._stage = backend._stage_context.__enter__()
    library, query = low._load_api()
    real_close = low._OwnedChild.close
    captured = []
    class Proxy:
        def __getattr__(self, name): return getattr(library, name)
        def posix_spawn_file_actions_destroy(self, pointer):
            assert library.posix_spawn_file_actions_destroy(pointer) == 0
            return 5
    def close(child):
        if child not in captured: captured.append(child)
        raise failure
    monkeypatch.setattr(low, '_load_api', lambda: (Proxy(), query))
    monkeypatch.setattr(low._OwnedChild, 'close', close)
    try:
        with pytest.raises(OSError) as caught: backend._launch(stage, 64)
        assert caught.value.errno == 5
        assert captured and any(item[0] is captured[0] for item in backend._children)
        with pytest.raises(type(failure)): backend.close()
        assert stage.runtime.exists() and backend in native._PENDING
        with pytest.raises(type(failure)): native._pending_cleanup()
    finally:
        monkeypatch.setattr(low._OwnedChild, 'close', real_close)
        for child in captured: real_close(child)
        backend.close()

@requires_native
def test_valid_64k_final_answer_uses_execution_frame_ceiling(session):
    result=session.execute('final_answer("\\0"*65536)')
    assert result.status=='completed' and result.final_answer=='\0'*65536

@requires_native
def test_interrupt_between_context_entry_and_caller_registration_keeps_owner(configured, monkeypatch, tmp_path):
    scratch=tmp_path/'scratch'; scratch.mkdir()
    backend=native.NativeBackend(configured[1])
    contexts=[]
    interrupt=KeyboardInterrupt()
    class Interrupted:
        def __init__(self, **kwargs):
            self.context=spawn_bootstrap(**kwargs)
            self.child=None
            contexts.append(self)
        def __enter__(self):
            self.child=self.context.__enter__()
            raise interrupt
        def __exit__(self,*args): return self.context.__exit__(*args)
    monkeypatch.setattr(native,'spawn_bootstrap',lambda **kwargs: Interrupted(**kwargs))
    with stage_bootstrap(allowed_directories=(),scratch=scratch) as staged:
        try:
            with pytest.raises(KeyboardInterrupt) as caught: backend._launch(staged,64)
            assert caught.value is interrupt
            assert any(item[0] is contexts[0].child for item in backend._children)
        finally:
            backend.close()
            for context in contexts:
                if context.child is not None:
                    context.child.close()
                    context.context.__exit__(None,None,None)
