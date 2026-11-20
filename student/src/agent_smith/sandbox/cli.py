"""Standalone qualified native Python REPL; no provider, shell approval or MCP."""
import argparse
import sys
from .config import SandboxConfig, load_config
from .native_session import create_native_session

def _show(result, output, errors, *, execution=False):
    if result.namespace_reset:
        print('Fresh worker: namespace reset; no failed input was replayed.', file=errors)
    if result.stdout: output.write(result.stdout)
    if result.stderr: errors.write(result.stderr)
    if result.error: print(result.error, file=errors)
    if result.final_answer is not None: print('Final answer: '+result.final_answer, file=output)
    if result.state_lost:
        print('Namespace lost ('+result.status+'); next submission requires fresh qualified setup. No replay.', file=errors)
    elif execution and not (result.stdout or result.stderr or result.error or result.final_answer is not None):
        print('(no output)', file=output)
    output.flush()
    errors.flush()

def _submit(session, operation, source, stdout, stderr):
    previous = getattr(session, 'last_result', None)
    try:
        return getattr(session, operation)(source)
    except (KeyboardInterrupt, SystemExit):
        current = getattr(session, 'last_result', None)
        if current is not None and current is not previous:
            _show(current, stdout, stderr)
        raise

def _run(session, config, check, stdin, stdout, stderr):
    initial = _submit(session, 'check_complete', '', stdout, stderr)
    if initial.status != 'complete':
        print('Startup refused: '+initial.status+
              '. Check existing allowed roots, native macOS support and enforcement qualification.', file=stderr)
        return 1
    if check:
        print(f'Sandbox ready ({config.max_memory_mb} MiB physical-footprint budget).', file=stdout)
        return 0
    print(f'Qualified native sandbox ({config.max_memory_mb} MiB footprint). Use exit or EOF to close.', file=stderr)
    buffer = []
    while True:
        stdout.write('... ' if buffer else 'sandbox> ')
        stdout.flush()
        line = stdin.readline(config.max_code_bytes+2)
        if not line:
            if buffer: print('EOF: incomplete input discarded.', file=stderr)
            return 0
        if len(line) > config.max_code_bytes and not line.endswith('\n'):
            print('Input line exceeds source limit; closing without execution.', file=stderr)
            return 2
        line = line.removesuffix('\n').removesuffix('\r')
        if not buffer and line.strip() in ('exit', 'quit', '/exit', 'exit()', 'quit()'):
            return 0
        if not buffer and not line.strip(): continue
        buffer.append(line)
        source = '\n'.join(buffer)
        if len(source.encode('utf-8')) > config.max_code_bytes:
            print('Input exceeds source limit; buffer discarded.', file=stderr)
            buffer.clear()
            continue
        completeness = _submit(session, 'check_complete', source, stdout, stderr)
        _show(completeness, stdout, stderr)
        if completeness.state_lost or completeness.status == 'syntax_error':
            buffer.clear()
            continue
        if completeness.status == 'incomplete': continue
        if completeness.status != 'complete':
            buffer.clear()
            continue
        buffer.clear()
        _show(_submit(session, 'execute', source, stdout, stderr), stdout, stderr, execution=True)

def main(argv=None, *, stdin=None, stdout=None, stderr=None):
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    parser = argparse.ArgumentParser(description='Strict-qualified native macOS Python sandbox')
    parser.add_argument('config', nargs='?', help='JSON config; defaults require existing /testbed and /tmp/agent')
    parser.add_argument('--check', action='store_true', help='qualify startup/readiness, then exit')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config) if args.config else SandboxConfig()
        session = create_native_session(config)
    except Exception:
        print('Invalid sandbox configuration (runtime memory support: 32..512 MiB).', file=stderr)
        return 2
    status = 1
    control_exit = False
    cleanup_failed = False
    try:
        status = _run(session, config, args.check, stdin, stdout, stderr)
    except KeyboardInterrupt:
        print('\nInterrupted; sandbox closed.', file=stderr)
        status = 130
    except SystemExit as exc:
        control_exit = True
        if exc.code is None: status = 0
        elif type(exc.code) is int: status = exc.code
        else:
            print(exc.code if type(exc.code) is str else 'Unsupported exit code.', file=stderr)
            status = 1
    except Exception:
        print('Sandbox input/session failed; refusing further execution.', file=stderr)
        status = 1
    finally:
        try: session.close()
        except BaseException: cleanup_failed = True
        cleanup_failed = cleanup_failed or session.cleanup_failed
        if cleanup_failed:
            print('Warning: best-effort native cleanup failed; quiescence is not established.', file=stderr)
    return status if control_exit or status != 0 or not cleanup_failed else 1

if __name__ == '__main__':
    raise SystemExit(main())
