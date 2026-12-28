"""Session scheduling and pre-confinement authorization."""

from functools import partial
import os

from lanes.hooks import RuntimeHooks


def started(job, start, now, observe):
    queued_since = job.issued_at if job.issued_at is not None else start
    observe("daemon_session_started", lane=job.lane_id, details=f"queued_ms={int((now - queued_since) * 1000)}")


def session_process(base, lane, config, spawn, revoke, stack, observe):
    from .colab_origin import ColabOrigin, ColabSessions
    from presets.colab.colab_policy import colab_policy

    if lane != colab_policy().lane or "sessions" not in config:
        raise ValueError("invalid Colab egress configuration")
    process = ColabOrigin(base, spawn, revoke, observe=observe)
    stack.callback(process.control.close)
    return process, partial(ColabSessions, origin=process), process.flush_revocations


def prepare_worker(assignment, config, lookup, token_fd):
    from .colab_origin import run_lookup
    from presets.colab.colab_policy import colab_policy
    from runtime.linux.egress_proxy import TOKEN

    lane = assignment.lane_id
    fixed_addresses = config.get("fixed_addresses")
    token = None
    policy = colab_policy()
    file_access = assignment.operation in policy.file_operations
    if (lane != policy.lane or fixed_addresses is None or lookup and not file_access
            or (token_fd is not None) != (file_access and not lookup)):
        raise ValueError("invalid Colab worker entrypoint")
    if token_fd is not None:
        try:
            token = os.read(token_fd, 65).decode("ascii")
            if not TOKEN.fullmatch(token):
                raise ValueError("invalid Colab worker token")
        finally:
            os.close(token_fd)
    return run_lookup, dict(fixed_addresses=fixed_addresses, origin_token=token)


HOOKS = RuntimeHooks(separate_sweep=True, started=started, session_process=session_process,
                     prepare_worker=prepare_worker)
