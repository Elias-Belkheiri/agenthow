"""Fixed, one-job test runner, loaded only after native confinement/activation.

Interface guards are trusted-local defense in depth, not a CPython escape proof.
There is no action namespace, completion helper, SDK or tool dispatch here.
"""
import builtins
import importlib
import os
from pathlib import Path
import struct
import sys

from .bootstrap_protocol import _read_exact, write_message
from .protocol import MAX_FRAME_BYTES, ProtocolError, encode_exit_code
from .python_worker import Worker, _Writer, _Overflow
from .test_protocol import TestFrameDecoder, validate_test_request


def _diagnostic(exc):
    # Do not call exception str/repr, custom argument conversions or metaclass
    # attribute hooks. Only an exact string first argument is diagnostic data.
    name = type.__dict__['__name__'].__get__(type(exc)) or 'Exception'
    args = BaseException.args.__get__(exc)
    text = args[0] if args and type(args[0]) is str else ''
    return (name[:128]+(': '+text[:4096] if text else '')).encode(
        'utf-8', errors='replace')[:4096].decode('utf-8', errors='ignore')


class FixedTestWorker:
    # Reuse only the existing narrow import/open guards, never Worker.handle or
    # Worker initialization (which creates an action namespace/completion state).
    _allowed = Worker._allowed
    _import = Worker._import
    _open = Worker._open

    def __init__(self, config, output):
        self.config, self.output = config, output
        self.patterns = tuple(config['authorized_imports'])
        self.directories = tuple(Path(path) for path in config['allowed_directories'])
        for name in sorted({p.removesuffix('.*') for p in self.patterns}):
            importlib.import_module(name)
        if self.directories:
            os.chdir(self.directories[0])
        self._used = False

    def handle(self, request):
        if self._used:
            raise ProtocolError('fixed test worker accepts one job only')
        self._used = True
        job = validate_test_request(request)
        if sum(len(s.encode('utf-8')) for s in
               (job.candidate_code, *job.test_imports, *job.test_list)) > self.config['max_code_bytes']:
            raise ProtocolError('configured test source budget exceeded')
        def emit(event_type, **fields):
            write_message(self.output, dict(version=1, id=job.id, type=event_type, **fields),
                          max_frame_bytes=MAX_FRAME_BYTES)
        # Every harness reference/counter lives in this trusted frame, not the
        # namespace populated by imports/candidate/assertions.
        compile_source, execute = compile, exec
        diagnostic, exit_code = _diagnostic, encode_exit_code
        interrupt, exit_type, assertion, base_error, overflow = (
            KeyboardInterrupt, SystemExit, AssertionError, BaseException, _Overflow)
        is_instance = isinstance
        safe = {name: value for name, value in vars(builtins).items() if
                not name.startswith('_') and name not in {
                    'eval', 'exec', 'compile', 'input', 'help', 'breakpoint',
                    'exit', 'quit', 'license', 'credits', 'copyright'}}
        safe.update(__build_class__=builtins.__build_class__, __import__=self._import, open=self._open)
        namespace = {'__name__': '__sandbox_tests__', '__builtins__': dict(safe)}
        fresh_builtins = dict
        total, passed, index = len(job.test_list), 0, None
        phase = 'import_load_error'
        old_stdout, old_stderr = sys.stdout, sys.stderr
        sys.stdout = _Writer(emit, 'stdout', self.config['max_stdout_bytes'])
        sys.stderr = _Writer(emit, 'stderr', self.config['max_stderr_bytes'])
        terminal = None
        try:
            imports = tuple(compile_source(text, '<test-import>', 'exec', dont_inherit=True, optimize=0)
                            for text in job.test_imports)
            phase = 'candidate_load_error'
            candidate = compile_source(job.candidate_code, '<candidate>', 'exec', dont_inherit=True, optimize=0)
            phase = 'test_load_error'
            tests = tuple(compile_source(text, '<canonical-test>', 'exec', dont_inherit=True, optimize=0)
                          for text in job.test_list)
            phase = 'import_load_error'
            for code in imports:
                execute(code, namespace, namespace)
            phase = 'candidate_load_error'
            execute(candidate, namespace, namespace)
            phase = 'test_error'
            for index, code in enumerate(tests, 1):
                namespace['__builtins__'] = fresh_builtins(safe)
                emit('test_started', index=index)
                execute(code, namespace, namespace)
                emit('test_passed', index=index)
                passed += 1
            index = None
            terminal = ('test_report', dict(status='passed' if total else 'unverified', total=total,
                passed=passed, failed=0, errored=0, not_run=0, test_index=None, error_code=None, error=None))
        except (interrupt, exit_type) as exc:
            terminal = ('control_flow', dict(kind='keyboard_interrupt' if is_instance(exc, interrupt)
                        else 'system_exit', code=None if is_instance(exc, interrupt) else exit_code(exc.code)))
        except overflow:
            raise  # Only the trusted parent can attribute resource failure.
        except base_error as exc:
            failed = phase == 'test_error' and is_instance(exc, assertion)
            completed = 1 if phase == 'test_error' else 0
            terminal = ('test_report', dict(status='failed' if failed else 'error', total=total,
                passed=passed, failed=int(failed), errored=completed-int(failed),
                not_run=total-passed-completed, test_index=index,
                error_code='assertion_failed' if failed else phase, error=diagnostic(exc)))
        finally:
            sys.stdout, sys.stderr = old_stdout, old_stderr
        kind, fields = terminal
        emit(kind, **fields)
        return kind != 'control_flow'

    def run(self, stdin):
        # A normal terminal leaves the child idle until owner close/EOF; an OS
        # exit must not race NativeBackend's ordinary-terminal state-loss rule.
        while True:
            header = stdin.read(4)
            if not header:
                return
            if len(header) != 4:
                header += _read_exact(stdin, 4-len(header))
            size = struct.unpack('!I', header)[0]
            if not 0 < size <= MAX_FRAME_BYTES:
                raise ProtocolError('invalid fixed-test frame size')
            decoder = TestFrameDecoder()
            request, = decoder.feed(header+_read_exact(stdin, size))
            decoder.finish()
            try:
                if not self.handle(request):
                    return
            except _Overflow:
                return
