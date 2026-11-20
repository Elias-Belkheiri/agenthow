"""Confined persistent execution. Python guards are interface defense in depth."""
import ast
import builtins
import codeop
import importlib
import os
from pathlib import Path
import struct
import sys
from .bootstrap_protocol import _read_exact, write_message
from .final_answer import FinalAnswerCapture
from .protocol import (FrameDecoder, MAX_FRAME_BYTES, ProtocolError, validate_request,
                       encode_exit_code)

class _Overflow(BaseException):
    pass

def _diagnostic(exc):
    name = type(exc).__name__
    if type(name) is not str: name = 'ExecutionError'
    args = BaseException.args.__get__(exc)
    text = args[0] if args and type(args[0]) is str else ''
    return (name[:128]+(': '+text[:4096] if text else '')).encode('utf-8', errors='replace')[:4096].decode('utf-8', errors='ignore')

class _Writer:
    encoding = 'utf-8'
    errors = 'strict'
    def __init__(self, emit, name, cap):
        self.emit, self.name, self.cap = emit, name, cap
        self.count = 0
    def write(self, text):
        if type(text) is not str: raise TypeError('text stream requires str')
        for offset in range(0, len(text), 1024):
            chunk = text[offset:offset+1024]
            self.count += len(chunk.encode('utf-8'))
            self.emit(self.name, text=chunk)
            if self.count > self.cap: raise _Overflow()
        return len(text)
    def flush(self): pass
    def isatty(self): return False

class Worker:
    def __init__(self, config, output):
        self.config, self.output = config, output
        self.patterns = tuple(config['authorized_imports'])
        self.directories = tuple(Path(path) for path in config['allowed_directories'])
        # Trusted dependencies load only after confinement; workspace is never sys.path.
        for name in sorted({p.removesuffix('.*') for p in self.patterns}):
            importlib.import_module(name)
        if self.directories: os.chdir(self.directories[0])
        self.namespace = {'__name__': '__sandbox__'}
        self.safe = {name: value for name, value in vars(builtins).items() if
                     not name.startswith('_') and name not in {
                         'eval', 'exec', 'compile', 'input', 'help', 'breakpoint',
                         'exit', 'quit', 'license', 'credits', 'copyright'}}
        self.safe['__build_class__'] = builtins.__build_class__
        self.safe['__import__'] = self._import
        self.safe['open'] = self._open
        self._old_stdout, self._old_stderr, self._old_display = sys.stdout, sys.stderr, sys.displayhook

    def _allowed(self, name):
        return any(name == p or (p.endswith('.*') and name.startswith(p[:-1])) for p in self.patterns)

    def _import(self, name, globals=None, locals=None, fromlist=(), level=0):
        if type(name) is not str or level != 0:
            raise ImportError('relative or invalid imports are not allowed')
        allowed = self._allowed(name)
        if not allowed and fromlist:
            allowed = all(type(item) is str and item != '*' and self._allowed(name+'.'+item)
                          for item in fromlist)
        if not allowed: raise ImportError('import is not authorized: '+name[:256])
        result = builtins.__import__(name, globals, locals, fromlist, level)
        # A direct from-import must not widen an exact module into arbitrary submodules.
        if fromlist and '*' not in fromlist:
            for item in fromlist:
                value = getattr(result, item, None)
                if isinstance(value, type(sys)) and not self._allowed(value.__name__):
                    raise ImportError('imported submodule is not authorized')
        return result

    def _open(self, file, mode='r', *args, **kwargs):
        if isinstance(file, int) or kwargs.get('opener') is not None:
            raise PermissionError('file descriptors/custom openers are not allowed')
        target = Path(os.fsdecode(os.fspath(file))).resolve(strict=False)
        if not any(target == root or root in target.parents for root in self.directories):
            raise PermissionError('file outside configured directories')
        return builtins.open(target, mode, *args, **kwargs)

    def handle(self, request):
        request = validate_request(request, max_code_bytes=self.config['max_code_bytes'])
        def emit(event_type, **fields):
            write_message(self.output, {'version': 1, 'id': request['id'], 'type': event_type, **fields},
                          max_frame_bytes=MAX_FRAME_BYTES)
        answer = FinalAnswerCapture()
        self.namespace.update(__builtins__=self.safe, __name__='__sandbox__', final_answer=answer)
        sys.stdout = _Writer(emit, 'stdout', self.config['max_stdout_bytes'])
        sys.stderr = _Writer(emit, 'stderr', self.config['max_stderr_bytes'])
        def display(value):
            if value is not None:
                self.namespace['_'] = value
                print(repr(value))
        sys.displayhook = display
        succeeded = False
        terminal = None
        try:
            source = request['code']
            if request['op'] == 'check_complete':
                compiled = codeop.compile_command(source, '<sandbox>', 'exec')
                incomplete = compiled is None
                if compiled is not None and not source.endswith('\n'):
                    try:
                        incomplete = codeop.compile_command(source, '<sandbox>', 'single') is None
                    except SyntaxError:
                        pass  # Multiple complete top-level statements are valid exec input.
                terminal = ('completeness', {'status': 'incomplete' if incomplete else 'complete', 'error': None})
            else:
                tree = ast.parse(source, '<sandbox>', 'exec')
                if tree.body:
                    code = compile(ast.Interactive(body=tree.body), '<sandbox>', 'single')
                    exec(code, self.namespace, self.namespace)
                succeeded = True
                terminal = ('result', {'status': 'completed', 'error': None})
        except (KeyboardInterrupt, SystemExit) as exc:
            terminal = ('control_flow', {'kind': 'keyboard_interrupt' if isinstance(exc, KeyboardInterrupt)
                         else 'system_exit', 'code': None if isinstance(exc, KeyboardInterrupt)
                         else encode_exit_code(exc.code)})
        except _Overflow:
            raise  # Parent sees overflow bytes and kills; no worker-owned failure reason.
        except BaseException as exc:
            terminal = ('completeness' if request['op'] == 'check_complete' else 'result',
                        {'status': 'syntax_error' if request['op'] == 'check_complete' else 'error',
                         'error': _diagnostic(exc)})
        finally:
            captured = answer.finish(succeeded=succeeded)
            sys.stdout, sys.stderr, sys.displayhook = self._old_stdout, self._old_stderr, self._old_display
        kind, fields = terminal
        if kind == 'result': fields['final_answer'] = captured
        emit(kind, **fields)
        return kind != 'control_flow'

    def run(self, stdin):
        last_id = 0
        while True:
            header = stdin.read(4)
            if not header: return
            if len(header) != 4: header += _read_exact(stdin, 4-len(header))
            size = struct.unpack('!I', header)[0]
            if not 0 < size <= MAX_FRAME_BYTES: raise ProtocolError('invalid execution frame size')
            decoder = FrameDecoder()
            request, = decoder.feed(header+_read_exact(stdin, size))
            decoder.finish()
            request = validate_request(request, max_code_bytes=self.config['max_code_bytes'])
            if request['id'] <= last_id: raise ProtocolError('non-increasing request ID')
            last_id = request['id']
            try:
                if not self.handle(request): return
            except _Overflow:
                return
