"""Wire Mac diagnostics into the shared worker_supervisor implementation."""

from functools import partial

from runtime.common.worker_supervisor import WorkerSupervisor as _WorkerSupervisor, _disconnect
from .diagnostics import Component, record


class WorkerSupervisor(_WorkerSupervisor):
    def __init__(self, lane_uids, launch, *, snapshot=None):
        super().__init__(lane_uids, launch, snapshot=snapshot,
                         observe=partial(record, Component.DAEMON))
