"""Request a private session sweep from the lane UID.

Run with python -m runtime.common.sessions.sweep BASE LANE IDENTITY_MODULE.
"""

from dataclasses import asdict
from importlib import import_module
import os
from pathlib import Path
from socket import AF_UNIX, SOCK_STREAM, socket
import sys
from time import monotonic, sleep
from uuid import uuid4

from lanes.registration import configured_snapshot, source_snapshot
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed_worker import receive, remaining, send
from portico.public import read_json
from portico.worker_exchange import WorkerAssignment

from ..lane_daemon import SWEEP
from ..paths import lane_socket_path


def sweep(path, assignment, *, peer_uid, owners):
    if assignment.operation != SWEEP:
        raise ValueError("invalid sweep assignment")
    expires = assignment.expires_at
    connect_until = min(expires, monotonic() + 10)
    while True:
        with socket(AF_UNIX, SOCK_STREAM) as channel:
            channel.settimeout(remaining(expires))
            try:
                channel.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                wait = connect_until - monotonic()
                if wait <= 0:
                    raise
            else:
                if peer_uid(channel) not in owners:
                    raise ProviderFailure(ErrorCode.UNAUTHORIZED)
                send(channel, {"assignment": asdict(assignment), "payload": {}}, expires)
                response = receive(channel, expires, limit=1024)
                if type(response) is not dict or response.keys() != {"error"}:
                    raise ValueError("invalid sweep response")
                if response["error"] is not None:
                    raise ProviderFailure(ErrorCode(response["error"]))
                return
        sleep(min(0.5, wait))


def main(argv=None, *, socket_path=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 3 or not Path(args[0]).is_absolute():
        return 2
    base, lane = Path(args[0]), args[1]
    try:
        identity = import_module(args[2])
        runtime = read_json((base / "lane-runtime.json").read_bytes())
        config = runtime[lane]
        if config["uid"] != os.geteuid() or "sessions" not in config:
            raise ProviderFailure(ErrorCode.UNAUTHORIZED)
        snapshot = configured_snapshot(source_snapshot(), runtime)
        seat = next(seat for seat in snapshot.seats.values()
                    if seat.preset.id == lane and seat.preset.sessions is not None)
        deadline = monotonic() + config["maximum_seconds"]
        assignment = WorkerAssignment(snapshot.generation, uuid4().hex, lane, seat.preset.driver, SWEEP,
                                      seat.id, deadline, 1024, 1024, uuid4().hex)
        path = lane_socket_path(base, lane) if socket_path is None else str(socket_path)
        sweep(path, assignment, peer_uid=identity.peer_uid, owners=identity.lane_owners(config))
    except ProviderFailure as failure:
        print(failure.code.value, file=sys.stderr)
        return 1
    except (EOFError, OSError, TypeError, ValueError, KeyError, StopIteration, AttributeError, ImportError):
        print(ErrorCode.CREDENTIAL_UNAVAILABLE.value, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
