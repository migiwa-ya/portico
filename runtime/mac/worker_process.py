"""Wire Mac diagnostics into the shared worker_process implementation."""

from functools import partial

from runtime.common.worker_process import WorkerProcess as _WorkerProcess
from .diagnostics import Component, record


class WorkerProcess(_WorkerProcess):
    def __init__(self, scratch_root, spawn, revoke):
        super().__init__(scratch_root, spawn, revoke,
                         observe=partial(record, Component.DAEMON))
