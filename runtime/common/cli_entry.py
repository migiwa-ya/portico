"""Dispatch a typed operation from the configured gateway UID to a dedicated lane."""

from functools import partial
import os
from pathlib import Path
from time import monotonic
from uuid import uuid4

from lanes import discovery
from lanes.hooks import request_hooks
from lanes.registration import configured_snapshot, source_snapshot
from portico.broker import Config, MAX_TIMEOUT
from portico.cli import run
from portico.callers import caller_seats, is_caller
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.operation import resolve
from portico.public import read_json
from portico.operation import PUBLIC
from portico.worker_exchange import WorkerAssignment

from .lane_gateway import caller_snapshot, chat_config_from_env, deployed_chat_limits
from .limits import operation_limits


def run_deployed(base, stdin, stdout, env, *, invoke_cli):
    def chat_config(environment, *, allow_missing_token):
        try:
            runtime = read_json((base / "lane-runtime.json").read_bytes())
            snapshot = configured_snapshot(source_snapshot(), runtime)
            uid = os.geteuid()
            if (snapshot.seats or runtime) and not is_caller(runtime, uid):
                raise ProviderFailure(ErrorCode.UNAUTHORIZED)
            limits = deployed_chat_limits(caller_snapshot(snapshot, runtime, uid), runtime)
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        return chat_config_from_env(environment, limits, allow_missing_token=allow_missing_token)

    return run([], stdin, stdout, env, invoke_cli=partial(invoke_cli, base),
               config_factory=partial(Config.from_env, maximum_seconds=MAX_TIMEOUT),
               chat_config_factory=chat_config)


def invoke(base, payload, config, *, socket_path, exchange, lane_owners, snapshot=None):
    if snapshot is None:
        snapshot = source_snapshot()
    name = payload.get("operation")
    if type(name) is not str or (name not in discovery.OPERATIONS and name not in PUBLIC
                                 and name not in snapshot.operations):
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    if name in discovery.OPERATIONS:
        discovery.validate_request(payload)
    root = Path(base)
    if not root.is_absolute():
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    try:
        runtime = read_json((root / "lane-runtime.json").read_bytes())
        snapshot = configured_snapshot(snapshot, runtime)
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
    uid = os.geteuid()
    if name in discovery.OPERATIONS:
        if (snapshot.seats or runtime) and not is_caller(runtime, uid):
            raise ProviderFailure(ErrorCode.UNAUTHORIZED)
        try:
            return discovery.invoke(payload, snapshot, runtime, uid)
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
    snapshot = snapshot.for_caller(uid)
    seat, _ = resolve(snapshot, payload)
    lane = seat.preset
    try:
        runtime = runtime[lane.id]
        if seat.id not in caller_seats(runtime, uid):
            raise ProviderFailure(ErrorCode.UNAUTHORIZED)
        timeout = runtime["maximum_seconds"]
        response, output = operation_limits(runtime, lane, payload["operation"])
        contract = lane.operations.get(payload["operation"])
        if contract is None or contract.response_limit_bytes is None:
            response = min(config.upstream_limit, response)
        if contract is None or contract.output_limit_bytes is None:
            output = min(config.output_limit, output)
        if any(type(value) is not int or value < 1 for value in (timeout, response, output)):
            raise ValueError()
        path = socket_path(root, lane.id)
        owners = lane_owners(runtime)
    except (KeyError, TypeError, ValueError, OSError):
        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
    issued_at = monotonic()
    if config.total_timeout_override is not None:
        timeout = min(timeout, config.total_timeout_override)
    deadline = Deadline(issued_at + timeout)
    assignment = WorkerAssignment(
        snapshot.generation, uuid4().hex, lane.id, lane.driver, payload["operation"], seat.id,
        deadline.expires_at, response, output, uuid4().hex,
        issued_at=issued_at if request_hooks(lane.id).issued_at else None,
    )
    return exchange(path, owners, assignment, payload, deadline, snapshot=snapshot)
