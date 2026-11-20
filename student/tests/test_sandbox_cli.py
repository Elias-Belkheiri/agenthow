"""CLI end-to-end over fixed native configuration; no dependency sync/install."""
import io
import json
from pathlib import Path
import subprocess
import sys
import pytest
from agent_smith.sandbox import cli
from tests.sandbox.test_native_spawn import native
PROJECT = Path(__file__).resolve().parents[1]

@pytest.fixture
def config(tmp_path):
    work = tmp_path/'work'; work.mkdir()
    path = tmp_path/'sandbox.json'
    path.write_text(json.dumps({'allowed_directories':[str(work)], 'max_memory_mb':64,
        'max_execution_time_seconds':5, 'max_stdout_bytes':2048, 'max_stderr_bytes':2048}))
    return path, work

def run(config, source='', *args):
    return subprocess.run([sys.executable, str(PROJECT/'sandbox.py'), str(config), *args],
        cwd=PROJECT, input=source, capture_output=True, text=True, timeout=15)

@native
def test_check_is_qualified_and_has_no_task_execution(config):
    result=run(config[0], '', '--check')
    assert result.returncode==0, result.stderr
    assert 'ready' in result.stdout.lower() and '64' in result.stdout
    assert list(config[1].iterdir())==[]

@native
def test_interactive_persistence_multiline_final_answer_and_exit(config):
    result=run(config[0], 'x=3\nx+2\nfor i in range(2):\n    print(i)\n\nfinal_answer("done")\nexit\n')
    assert result.returncode==0, (result.stdout,result.stderr)
    assert '5\n' in result.stdout and '0\n1\n' in result.stdout and 'done' in result.stdout

@native
def test_remote_system_exit_and_interrupt_statuses(config):
    result=run(config[0], 'print("before-exit"); raise SystemExit(7)\n')
    assert result.returncode==7, (result.stdout,result.stderr)
    assert result.stdout.count('before-exit') == 1
    result=run(config[0], 'print("before-interrupt"); raise KeyboardInterrupt()\n')
    assert result.returncode==130
    assert result.stdout.count('before-interrupt') == 1

@native
def test_output_failure_is_not_replayed_and_new_submission_gets_fresh_namespace(config):
    result=run(config[0], 'open("counter","a").write("+"); print("x"*10000)\nprint("fresh")\nexit\n')
    assert result.returncode==0, result.stderr
    assert 'output_limit' in result.stderr and 'namespace' in result.stderr.lower()
    assert 'fresh' in result.stdout and (config[1]/'counter').read_text()=='+'

@native
def test_missing_roots_refuse_without_creation(tmp_path):
    path=tmp_path/'config.json'; missing=tmp_path/'missing'
    path.write_text(json.dumps({'allowed_directories':[str(missing)],'max_memory_mb':64}))
    result=run(path,'','--check')
    assert result.returncode!=0 and not missing.exists()
    assert 'refused' in result.stderr.lower()

def test_invalid_config_is_bounded_diagnostic_not_config_dump(tmp_path):
    path=tmp_path/'invalid.json'; path.write_text('{"private-secret-field":"must-not-print"}')
    result=run(path)
    assert result.returncode==2 and 'must-not-print' not in result.stderr

@pytest.mark.parametrize('code', [None, 0, 7])
def test_cleanup_interrupt_does_not_mask_remote_exit(config, monkeypatch, code):
    from agent_smith.sandbox.protocol import SandboxExecution
    class Session:
        cleanup_failed=True
        def check_complete(self, source): return SandboxExecution('complete')
        def execute(self, source): raise SystemExit(code)
        def close(self): raise KeyboardInterrupt()
    monkeypatch.setattr(cli, 'create_native_session', lambda cfg: Session())
    output, errors = io.StringIO(), io.StringIO()
    try:
        status = cli.main([str(config[0])], stdin=io.StringIO('raise SystemExit(7)\n'),
                          stdout=output, stderr=errors)
    except KeyboardInterrupt:
        pytest.fail('cleanup masked remote exit')
    assert status == (0 if code is None else code) and 'cleanup' in errors.getvalue().lower()

def test_input_interrupt_does_not_redisplay_stale_output(config, monkeypatch):
    from agent_smith.sandbox.protocol import SandboxExecution
    class Session:
        cleanup_failed = False
        last_result = None
        def check_complete(self, source):
            self.last_result = SandboxExecution('complete')
            return self.last_result
        def execute(self, source):
            self.last_result = SandboxExecution('completed', stdout='old-output\n')
            return self.last_result
        def close(self): pass
    class Input:
        first = True
        def readline(self, count):
            if self.first:
                self.first = False
                return 'source as data\n'
            raise KeyboardInterrupt()
    monkeypatch.setattr(cli, 'create_native_session', lambda cfg: Session())
    output = io.StringIO()
    assert cli.main([str(config[0])], stdin=Input(), stdout=output, stderr=io.StringIO()) == 130
    assert output.getvalue().count('old-output') == 1

def test_package_entrypoint_is_declared():
    assert 'sandbox = "agent_smith.sandbox.cli:main"' in (PROJECT/'pyproject.toml').read_text()
