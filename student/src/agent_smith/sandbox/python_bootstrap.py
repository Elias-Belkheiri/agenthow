"""Fixed stdlib startup: self-confine, then bounded probe or parent activation.

The parent must qualify the configured budget before nonce-bound activation.
No generated source is parsed before confinement and that trusted activation.
"""

import ctypes
import errno
import sys

if __name__ == '__main__':
    # Isolated Python omits the script directory. Only the fixed staged package
    # root is inserted; staged initializers are empty, never workspace hooks.
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_smith.sandbox.bootstrap_protocol import (
    read_message, validate_close, validate_setup, validate_qualification, validate_activation,
    validate_test_activation, write_message,
)


def _apply_seatbelt(profile: str, parameters: list[list[str]]) -> None:
    try:
        library = ctypes.CDLL('/usr/lib/libsandbox.1.dylib')
        apply = library.sandbox_init_with_parameters
        free = library.sandbox_free_error
    except (OSError, AttributeError) as exc:
        raise OSError('self-confinement API unavailable') from exc
    apply.argtypes = [ctypes.c_char_p, ctypes.c_uint64,
                      ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]
    apply.restype = ctypes.c_int
    free.argtypes, free.restype = [ctypes.c_void_p], None
    flat = [item.encode('utf-8') for pair in parameters for item in pair]
    values = (ctypes.c_char_p * (len(flat) + 1))(*flat, None)
    error = ctypes.c_char_p()
    try:
        result = apply(profile.encode('utf-8'), 0, values, ctypes.byref(error))
        if result != 0:
            raise OSError('self-confinement failed')
    finally:
        if error:
            free(error)  # Never serialize arbitrary native error text.


def _probe(setup: dict) -> None:
    for mode in ('rb', 'ab'):
        try:
            with open(setup['outside'], mode) as stream:
                if mode == 'rb':
                    stream.read(1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM):
                raise
        else:
            raise OSError('ineffective self-confinement')
    with open(setup['control'], 'xb') as stream:
        stream.write(setup['nonce'].encode('ascii'))
    with open(setup['control'], 'rb') as stream:
        if stream.read(33) != setup['nonce'].encode('ascii'):
            raise OSError('allowed control failed')


def main(stdin=None, stdout=None, stderr=None) -> int:
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    stderr = sys.stderr.buffer if stderr is None else stderr
    try:
        setup = validate_setup(read_message(stdin))
        _apply_seatbelt(setup['profile'], setup['parameters'])
        _probe(setup)
        write_message(stdout, {'version': 1, 'type': 'confined', 'nonce': setup['nonce']})
        # Only the trusted parent can choose a fixed qualifier or activation.
        # The execution loop cannot dispatch startup/policy-update messages.
        command = read_message(stdin)
        if command.get('type') == 'qualify_memory':
            from agent_smith.sandbox.memory_probe import run_probe
            run_probe(validate_qualification(command, setup['nonce']), stdout)
        elif command.get('type') == 'activate_tests':
            config = validate_test_activation(command, setup['nonce'])
            from agent_smith.sandbox.test_worker import FixedTestWorker
            worker = FixedTestWorker(config, stdout)
            write_message(stdout, {'version': 1, 'type': 'ready_tests',
                                  'nonce': setup['nonce'], 'capability': 'run_tests'})
            worker.run(stdin)
        elif command.get('type') == 'activate':
            config = validate_activation(command, setup['nonce'])
            from agent_smith.sandbox.python_worker import Worker
            worker = Worker(config, stdout)
            write_message(stdout, {'version': 1, 'type': 'ready', 'nonce': setup['nonce']})
            worker.run(stdin)
        else:
            validate_close(command)
        return 0
    except Exception:
        stderr.write(b'bootstrap setup failed\n')
        stderr.flush()
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
