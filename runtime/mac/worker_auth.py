"""Wire Mac diagnostics into shared credential framing and authorization."""

from functools import partial

from runtime.common.worker_auth import WorkerAuth, read_credential as _read
from .diagnostics import Component, record


def read_credential(channel, remaining, maximum=512, *, lane=None, credential_format=None, account_id=None):
    return _read(channel, remaining, maximum, lane=lane,
                 observe=partial(record, Component.WORKER), credential_format=credential_format, account_id=account_id)


class MacWorkerAuth(WorkerAuth):
    def __init__(self, credential_channel, assignment, snapshot, *, transport=None, claim=None, worker_state=None):
        super().__init__(credential_channel, assignment, snapshot, transport=transport, claim=claim,
                         worker_state=worker_state, observe=partial(record, Component.WORKER))
