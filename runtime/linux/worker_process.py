"""Linux orphan adoption around the common synchronous job retirement."""

import ctypes as C
import os
from time import monotonic, sleep

from runtime.common.worker_process import WorkerProcess as _Process


class _Group:
    def __init__(self, process):
        self.process = process
        self.pid = process.pid

    def kill(self):
        return self.process.kill()

    def wait(self, timeout):
        result = self.process.wait(timeout=timeout)
        expires = monotonic() + timeout
        while True:
            try:
                pid, _ = os.waitpid(-self.pid, os.WNOHANG)
            except ChildProcessError:
                return result
            if not pid:
                if monotonic() >= expires:
                    raise OSError("orphaned worker group was not reaped")
                sleep(0.01)


class WorkerProcess(_Process):
    def __init__(self, scratch_root, spawn, revoke, *, observe=None):
        # Reap orphaned children after retiring the worker process group.
        # Adopt them here; PID 1's reaping policy must not keep the UID retired.
        library = C.CDLL(None, use_errno=True)
        if library.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(C.get_errno(), "cannot establish worker orphan reaping")
        super().__init__(scratch_root, lambda *args: _Group(spawn(*args)), revoke,
                         process_group=True, observe=observe)
