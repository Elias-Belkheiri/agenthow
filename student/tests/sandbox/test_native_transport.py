"""Bounded parent transport and qualification; fixed native sources only."""
import time
from pathlib import Path
import pytest
from agent_smith.sandbox.native_transport import NativeTransport, TransportStopped, ChildExited
from agent_smith.sandbox.qualification import qualify_budget
from agent_smith.sandbox.native_spawn import spawn_bootstrap
from agent_smith.sandbox.staging import stage_bootstrap
from tests.sandbox.test_native_spawn import native, staged

@native
def test_transport_preserves_partial_output_before_timeout(staged):
    script, _, policy = staged
    script.write_text("import time\nprint('partial',flush=True)\ntime.sleep(30)\n")
    output = bytearray()
    with spawn_bootstrap(policy=policy, bootstrap=script, max_memory_mb=256) as child:
        with pytest.raises(TransportStopped) as caught:
            NativeTransport(child).pump(b'', output.extend, lambda data: None,
                lambda: False, deadline=time.monotonic()+.15)
        assert caught.value.status == 'timeout' and output == b'partial\n'

@native
def test_transport_cancellation_precedes_writing(staged):
    script, _, policy = staged
    script.write_text("import time\ntime.sleep(30)\n")
    with spawn_bootstrap(policy=policy, bootstrap=script, max_memory_mb=256) as child:
        with pytest.raises(TransportStopped) as caught:
            NativeTransport(child).pump(b'hello', lambda data: None, lambda data: None,
                lambda: False, deadline=time.monotonic()+2, cancelled=lambda: True)
        assert caught.value.status == 'cancelled'

@native
@pytest.mark.parametrize('budget', [32, 64, 512])
def test_requested_budget_is_qualified_with_real_threaded_kernel_death(tmp_path, budget):
    from contextlib import ExitStack
    scratch = tmp_path / 'scratch'; scratch.mkdir()
    with stage_bootstrap(allowed_directories=(), scratch=scratch) as stage, ExitStack() as stack:
        def launch(probe, limit):
            return stack.enter_context(spawn_bootstrap(policy=probe.policy,
                bootstrap=probe.bootstrap, max_memory_mb=limit))
        qualify_budget(stage, budget, deadline=time.monotonic()+10,
                       launch=launch, retire=lambda child: child.close())

@pytest.mark.parametrize('budget', [1, 31, 513, 1048576, True])
def test_unsupported_runtime_budgets_never_launch(budget):
    with pytest.raises(ValueError, match='32..512'):
        qualify_budget(None, budget, deadline=time.monotonic()+1,
                       launch=lambda *args: pytest.fail('unsupported launch'), retire=lambda child: None)
