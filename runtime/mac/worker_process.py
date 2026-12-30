"""Wire Mac diagnostics into the shared worker_process implementation."""

from contextlib import ExitStack, contextmanager
import fcntl
from functools import partial
import os
from time import monotonic, sleep

from runtime.common.worker_process import WorkerProcess as _WorkerProcess
from .diagnostics import Component, record


class WorkerProcess(_WorkerProcess):
    def __init__(self, scratch_root, spawn, revoke, *, worker_state=None):
        super().__init__(scratch_root, spawn, revoke,
                         observe=partial(record, Component.DAEMON))
        self._state = worker_state

    @contextmanager
    def launch(self, assignment, uid):
        with ExitStack() as locks, super().launch(assignment, uid) as channel:
            try:
                yield channel
            finally:
                if self._state is not None:
                    # Keep new rotations out until the child is reaped.
                    fd = os.open(self._state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    locks.callback(os.close, fd)
                    end = min(assignment.expires_at, monotonic() + 12)
                    while monotonic() < end:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            sleep(0.01)
