"""Wire Mac authorization and value-free diagnostics into the shared worker."""

from functools import partial
import logging

from portico.chat import DEFAULT_CHAT_BODY_LIMIT
from runtime.common.inference_worker import run_worker as _run
from .diagnostics import Component, record, record_worker_failure
from .worker_auth import MacWorkerAuth


def enable_worker_diagnostics():
    class SystemLog(logging.Handler):
        def emit(self, entry):
            # The adapter logs a fixed refusal category. Never forward log text.
            record(Component.WORKER, "worker_codec_refusal")

    logger = logging.getLogger("portico.worker.diagnostics")
    logger.addHandler(SystemLog())
    logger.propagate = False


def run_worker(request_channel, credential_channel, assignment, snapshot, *, image_limit,
               body_limit=DEFAULT_CHAT_BODY_LIMIT, transport=None, claim=None, worker_state=None):
    return _run(request_channel, credential_channel, assignment, snapshot, image_limit=image_limit,
                body_limit=body_limit, transport=transport, claim=claim,
                auth_factory=partial(MacWorkerAuth, worker_state=worker_state),
                on_exception=partial(record_worker_failure, assignment.lane_id))
