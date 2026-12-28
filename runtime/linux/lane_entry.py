"""Socket-activated dedicated lane and one confined W per job."""

from contextlib import ExitStack
import ctypes
from dataclasses import asdict
from functools import partial
import json
import os
from pathlib import Path
from runpy import run_path
from select import select
import socket
import subprocess
import sys
from time import monotonic


def _disable_dumps():
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), "could not disable lane process dumps")


def _spawn_worker(interpreter, lane, assignment, request, scratch, *, lookup=False, token=None):
    descriptor = request.fileno()
    args = [interpreter, "-I", "-B", __file__, "origin-lookup" if lookup else "worker", lane,
            str(descriptor), str(scratch), json.dumps(asdict(assignment))]
    with ExitStack() as stack:
        descriptors = (descriptor,)
        if token is not None:
            reader, writer = os.pipe2(os.O_CLOEXEC)
            stack.callback(os.close, reader)
            with os.fdopen(writer, "wb") as pipe:
                pipe.write(token.encode("ascii"))
            args.append(str(reader))
            descriptors += (reader,)
        return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                start_new_session=True, close_fds=True, pass_fds=descriptors,
                                env={"PATH": "/usr/bin:/bin", "TMPDIR": str(scratch)})


def _serve_sockets(daemon, channels, config, *, after_request=None):
    from runtime.linux.diagnostics import record
    from runtime.linux.identity import peer_uid

    owners = {channels["Requests"]: frozenset(map(int, config["callers"])),
              channels["Sweep"]: {config["uid"]}}
    while True:
        for listener in select(list(owners), [], [])[0]:
            peer, _ = listener.accept()
            try:
                allowed = peer_uid(peer) in owners[listener]
            except OSError:
                allowed = False
            if not allowed:
                peer.close()
                record("daemon_peer_uid_mismatch")
            elif listener is channels.get("Sweep"):
                daemon.serve_sweep_peer(peer, after_request=after_request)
            else:
                daemon.serve_peer(peer)
                if after_request is not None:
                    after_request()


def serve(base, lane, config, snapshot):
    from portico.contracts import Deadline, ErrorCode, ProviderFailure
    from lanes.hooks import notifications, runtime_hooks
    from runtime.common.paths import lane_socket_path
    from runtime.common.limits import operation_limits
    from runtime.linux.activation import listeners
    from runtime.linux.bridge import CONTROL_SOCKET, control
    from runtime.linux.diagnostics import record
    from runtime.linux.identity import peer_uid
    from runtime.linux.lane_daemon import LaneDaemon
    from runtime.linux.sockets import reviewed_request_gid, socket_metadata, sweep_socket_path
    from runtime.linux.worker_process import WorkerProcess

    _disable_dumps()

    def spawn(assignment, uid, request, scratch, **options):
        if os.geteuid() != uid:
            record("daemon_spawn_uid_mismatch", lane=lane)
            raise OSError("lane identity mismatch")
        try:
            control(base / CONTROL_SOCKET, b"G", assignment)
        except Exception as error:
            record("daemon_grant_failed", lane=lane, error=error)
            Deadline(assignment.expires_at).remaining()
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        record("daemon_grant_registered", lane=lane)
        try:
            return _spawn_worker(config["interpreter"], lane, assignment, request, scratch, **options)
        except Exception as error:
            record("daemon_spawn_failed", lane=lane, error=error)
            raise

    def revoke(assignment):
        try:
            control(base / CONTROL_SOCKET, b"R", assignment)
        except Exception as error:
            record("daemon_grant_revoke_failed", lane=lane, error=error)
            raise
        record("daemon_grant_revoked", lane=lane)

    def validate(assignment):
        seat = snapshot.operation_seat(assignment.operation, assignment.seat)
        if (seat is None or assignment.generation != snapshot.generation
                or ((seat.preset.id, seat.preset.driver) != (lane, assignment.driver)
                    or not seat.preset.accepts(assignment.operation))):
            raise ValueError("invalid lane assignment")
        if seat.preset.sessions is not None and assignment.operation in seat.preset.sessions.internal:
            raise ValueError("private lane assignment")
        response, output = operation_limits(config, seat.preset, assignment.operation)
        if assignment.response_limit_bytes > response or assignment.output_limit_bytes > output:
            raise ValueError("invalid lane assignment")

    expected = {"Requests": lane_socket_path(base, lane)}
    socket_metadata(Path(expected["Requests"]), reviewed_request_gid(base, lane))
    if "sessions" in config:
        expected["Sweep"] = sweep_socket_path(base, lane)
        socket_metadata(expected["Sweep"], os.getegid())
    with ExitStack() as stack:
        session_factory = None
        after_request = None
        sweep_launch = None
        if "fixed_addresses" in config:
            factory = runtime_hooks(lane).session_process
            if factory is None:
                raise ValueError("invalid session egress configuration")
            process, session_factory, after_request = factory(base, lane, config, spawn, revoke, stack, record)
            sweep_launch = WorkerProcess(base / "jobs" / lane, spawn, revoke, observe=record).launch
        else:
            process = WorkerProcess(base / "jobs" / lane, spawn, revoke, observe=record)
        daemon = LaneDaemon(lane, config["uid"], config["callers"], launch=process.launch,
                            validate=validate, maximum_seconds=config["maximum_seconds"], snapshot=snapshot,
                            observe=record, base=base, runtime=config, session_factory=session_factory,
                            sweep_launch=sweep_launch, **notifications(lane, "linux"))
        channels = listeners(expected)
        for channel in channels.values():
            stack.enter_context(channel)
        if "Sweep" in channels:
            if peer_uid(channels["Sweep"]) != 0:
                raise PermissionError("unapproved sweep listener")
            _serve_sockets(daemon, channels, config, after_request=after_request)
        else:
            daemon.serve(channels["Requests"])


def _confine_worker(base, lane, config, scratch):
    from lanes.hooks import runtime_hooks, shared_directory
    from runtime.linux.worker_sandbox import apply_worker_sandbox, session_read_paths

    paths = session_read_paths(base, config["interpreter"]) if (
        "sessions" in config or runtime_hooks(lane).restrict_reads) else None
    if path := shared_directory(lane):
        paths = [*session_read_paths(base, config["interpreter"]), path]
    apply_worker_sandbox(scratch, read_paths=paths)


def work(base, lane, config, snapshot, descriptor, scratch, encoded_assignment, *, lookup=False, token_fd=None):
    from portico.contracts import Deadline
    from lanes.hooks import runtime_hooks
    from lanes.passthrough import ROUTES
    from portico.worker_exchange import WorkerAssignment
    from runtime.common.limits import chat_body_limit
    from runtime.common.worker_auth import WorkerAuth, read_credential
    from runtime.linux.bridge import KEY_SOCKET, send_request
    from runtime.linux.diagnostics import record, record_worker_failure
    from runtime.linux.identity import peer_uid

    assignment = WorkerAssignment(**json.loads(encoded_assignment))
    if assignment.lane_id != lane or assignment.expires_at <= monotonic():
        raise ValueError("invalid worker assignment")
    contract = ROUTES.get(lane)
    if contract is not None:
        from lanes.api.passthrough_worker import Credentials, run_passthrough_worker, _disconnect

        seat = snapshot.enabled.get(assignment.seat)
        if (seat is None or seat.shape != "passthrough" or seat.preset.id != lane
                or assignment.generation != snapshot.generation or assignment.driver != seat.preset.driver
                or assignment.operation != seat.preset.operation or config["uid"] != os.geteuid()):
            raise ValueError("invalid subscription worker assignment")
        upstream = snapshot.bindings[seat.preset.binding].url
    hooks = runtime_hooks(lane)
    options = hooks.transport_options(config) if hooks.transport_options else {}
    if lookup or token_fd is not None or config.get("fixed_addresses") is not None:
        if hooks.prepare_worker is None:
            raise ValueError("invalid worker entrypoint")
        run_lookup, extra = hooks.prepare_worker(assignment, config, lookup, token_fd)
        options.update(extra)
    with socket.socket(fileno=descriptor) as requests, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as credentials:
        requests.set_inheritable(False)
        try:
            credentials.settimeout(Deadline(assignment.expires_at).remaining())
            credentials.connect(str(base / KEY_SOCKET))
            if peer_uid(credentials) != 0:
                raise PermissionError("unapproved bridge listener")
        except Exception as error:
            record("worker_key_connect_failed", lane=lane, error=error)
            raise
        record("worker_key_connected", lane=lane)
        # Connect before restriction, claim only after common request validation.
        # Import codecs first; no untrusted payload has been accepted here.
        from runtime.common.inference_worker import run_worker
        try:
            _confine_worker(base, lane, config, scratch)
        except Exception as error:
            record("worker_sandbox_failed", lane=lane, error=error)
            raise
        record("worker_sandbox_applied", lane=lane)

        def claim(remaining):
            try:
                send_request(credentials, b"K", assignment, remaining())
            except Exception as error:
                record("worker_key_claim_failed", lane=lane, error=error)
                raise
            record("worker_key_claim_sent", lane=lane)
            return read_credential(credentials, remaining, lane=lane, observe=record, credential_format=config.get("credential_format"),
                                   account_id=config.get("account_id"))

        on_exception = partial(record_worker_failure, lane)
        if contract is not None:
            def authorize(deadline):
                with deadline.interrupt_with(lambda: _disconnect(credentials)):
                    return Credentials(claim(deadline.remaining), config.get("account_id"))

            run_passthrough_worker(requests, assignment, upstream_url=upstream, credentials=authorize,
                                   check_expiry=contract.credential_format is not None)
        elif lookup:
            snapshot = snapshot.for_caller(assignment.caller_uid)
            auth = WorkerAuth(credentials, assignment, snapshot, claim=claim, observe=record,
                              transport_options=options)
            run_lookup(requests, assignment, snapshot, auth)
        else:
            run_worker(requests, credentials, assignment, snapshot, image_limit=config["image_limit"], claim=claim,
                       body_limit=chat_body_limit(config),
                       auth_factory=partial(WorkerAuth, observe=record, transport_options=options),
                       on_exception=on_exception)


def main():
    if sys.platform != "linux" or sys.version_info < (3, 13):
        return 2
    root = Path(__file__).resolve().parents[2]
    run_path(str(root / "runtime/common/isolated.py"))["load_packages"](root)
    from lanes.registration import configured_snapshot, source_snapshot
    from portico.public import read_json
    from runtime.linux.identity import verify_python

    args = sys.argv[1:]
    lookup = len(args) == 5 and args[0] == "origin-lookup"
    worker = lookup or len(args) in (5, 6) and args[0] == "worker"
    if not worker and len(args) != 1:
        return 2
    lane = args[1] if worker else args[0]
    base = root.parent
    python = read_json((base / "python-release.json").read_bytes())
    interpreter = verify_python(python)
    runtime = read_json((base / "lane-runtime.json").read_bytes())
    config = runtime[lane]
    if config["uid"] != os.geteuid() or config["uid"] <= 0 or config["interpreter"] != interpreter:
        return 2
    snapshot = configured_snapshot(source_snapshot(), runtime)
    seats = snapshot.seats if "sessions" in config else snapshot.enabled
    bindings = {seat.preset.binding for seat in seats.values()
                if seat.preset.id == lane and seat.shape in {"chat", "op", "passthrough"}}
    if len(bindings) != 1 or config.get("egress") != snapshot.bindings[bindings.pop()].egress:
        return 2
    if worker:
        from runtime.linux.diagnostics import record_worker_failure
        try:
            work(base, lane, config, snapshot, int(args[2]), Path(args[3]), args[4],
                 lookup=lookup, token_fd=int(args[5]) if len(args) == 6 else None)
        except Exception as error:
            record_worker_failure(lane, error)
            return 1
    else:
        serve(base, lane, config, snapshot)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("lane_stopped exit_code=1", file=sys.stderr)
        raise SystemExit(1) from None
