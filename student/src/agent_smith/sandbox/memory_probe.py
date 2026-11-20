"""Fixed bounded threaded qualification workload; never generated task code."""
import ctypes
import threading
import time
from .bootstrap_protocol import write_message

def run_probe(command, output):
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    task = ctypes.c_uint32.in_dll(lib, 'mach_task_self_').value
    change = lib.task_set_phys_footprint_limit
    change.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    change.restype = ctypes.c_int
    for limit in (-1, 1024):
        old = ctypes.c_int()
        if change(task, limit, ctypes.byref(old)) != 8:
            raise OSError('memory-limit mutation was not refused')
    nonce, amount = command['nonce'], command['allocation_mb']
    write_message(output, {'version': 1, 'type': 'probe_started', 'nonce': nonce})
    retained = []
    failures = []
    def allocate(index):
        try:
            for _ in range(index, amount, 2):
                block = bytearray(1024*1024)
                for page in range(0, len(block), 4096): block[page] = 1
                retained.append(block)
        except BaseException:
            failures.append(True)
    threads = [threading.Thread(target=allocate, args=(index,)) for index in range(2)]
    for thread in threads: thread.start()
    for thread in threads: thread.join()
    if failures or len(retained) != amount: raise OSError('allocation control failed')
    time.sleep(.15)
    write_message(output, {'version': 1, 'type': 'probe_complete', 'nonce': nonce,
                           'allocation_mb': amount})
