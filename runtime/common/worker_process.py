"""Synchronous process, IPC, scratch and grant retirement for a lane job."""

from contextlib import contextmanager
import os
from pathlib import Path
from shutil import rmtree
from signal import SIGKILL
import socket
from tempfile import mkdtemp
from time import monotonic, sleep

from portico.contracts import Deadline, ErrorCode, ProviderFailure


class LeaseRevocationFailed(Exception):
    """The worker and scratch were reclaimed, but the lease may still exist."""


class WorkerProcess:
    """Run one child using a trusted spawn function and retire its process group when configured.

    The spawn function enforces the sandbox before running worker code. It
    receives the fixed assignment, request socket and scratch path. It owns
    partial-start cleanup until it returns the child process handle.
    """

    def __init__(self, scratch_root, spawn, revoke, *, process_group=False, observe=None):
        self._observe = observe if observe is not None else lambda *_args, **_details: None
        self._scratch_root = scratch_root
        self._spawn = spawn
        self._revoke = revoke
        self._process_group = process_group

    def _await_group_exit(self, pgid, lane):
        """Wait until the SIGKILLed group is gone.

        Some kernels answer killpg(pgid, 0) with EPERM while the group holds only zombies
        (a descendant killed with the worker and not yet reaped by its new parent). Every live
        member shares the worker's UID and could be signalled, so EPERM means nothing in
        the group still runs. A member that answers 0 at the deadline is a live leak.
        """
        expires = monotonic() + 2
        while True:
            try:
                os.killpg(pgid, 0)
                zombies_only = False
            except ProcessLookupError:
                return
            except PermissionError:
                zombies_only = True
            if monotonic() >= expires:
                if zombies_only:
                    self._observe("worker_group_zombies_only", lane=lane)
                    return
                raise OSError("worker process group still exists")
            sleep(0.01)

    @staticmethod
    def _kill_group(group):
        try:
            os.killpg(group, SIGKILL)
        except ProcessLookupError:
            pass

    @contextmanager
    def launch(self, assignment, uid):
        deadline = Deadline(assignment.expires_at)
        try:
            scratch = Path(mkdtemp(dir=self._scratch_root, prefix="job-"))
        except OSError:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        process = None
        reaped = False
        try:
            try:
                parent, child = socket.socketpair()
            except OSError:
                raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
            with parent, child:
                deadline.remaining()
                process = self._spawn(assignment, uid, child, scratch)
                try:
                    child.close()
                    yield parent
                finally:
                    try:
                        if self._process_group:
                            self._kill_group(process.pid)
                        else:
                            process.kill()
                    finally:
                        status = process.wait(timeout=2)
                        if status < 0:
                            self._observe("worker_exited", lane=assignment.lane_id, signal=-status)
                        else:
                            self._observe("worker_exited", lane=assignment.lane_id, exit_code=status)
                    if self._process_group:
                        self._await_group_exit(process.pid, assignment.lane_id)
                    reaped = True
        finally:
            revoke_error = None
            try:
                self._revoke(assignment)
            except Exception as error:
                revoke_error = error
            finally:
                # Keep evidence and avoid racing a still-running child.
                if process is None or reaped:
                    rmtree(scratch)
            if process is None or reaped:
                self._observe("worker_reclaimed", lane=assignment.lane_id)
            # Preserve a startup or cleanup failure if we never reaped a child.
            if reaped and revoke_error is not None:
                raise LeaseRevocationFailed() from revoke_error
