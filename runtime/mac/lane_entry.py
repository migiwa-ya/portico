"""Protected launchd entry point and one-shot isolated worker."""

from dataclasses import asdict
import json
import os
from pathlib import Path
from runpy import run_path
import socket
from struct import pack
import subprocess
import sys
from time import CLOCK_MONOTONIC, clock_gettime_ns, monotonic


def _load_packages(root):
    # runtime is not importable yet under -I; load the approved helper by path.
    run_path(str(root / "runtime/common/isolated.py"))["load_packages"](root)


def _bridge_request(channel, operation, assignment, remaining):
    record = json.dumps(asdict(assignment), sort_keys=True, separators=(",", ":")).encode("ascii")
    now = clock_gettime_ns(CLOCK_MONOTONIC)
    seconds = remaining()
    expiry = now + int(seconds * 1_000_000_000)
    frame = operation + pack("!Q", expiry) + record
    channel.settimeout(seconds)
    channel.sendall(pack("!I", len(frame)) + frame)
    channel.shutdown(socket.SHUT_WR)


def _control(path, operation, assignment):
    from runtime.common.bridge_control import control_request

    def exchange(remaining):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(remaining())
            channel.connect(str(path))
            _bridge_request(channel, operation, assignment, remaining)
            channel.settimeout(remaining())
            if channel.recv(2) != b"\x01":
                raise OSError("bridge did not acknowledge lease transition")
            channel.settimeout(remaining())
            if channel.recv(1):
                raise OSError("extra bridge control response")

    control_request(exchange, operation, assignment)


def _listener(name=b"Requests"):
    import ctypes

    launch = ctypes.CDLL(None).launch_activate_socket
    launch.argtypes = (ctypes.c_char_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_int)),
                       ctypes.POINTER(ctypes.c_size_t))
    launch.restype = ctypes.c_int
    descriptors = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    error = launch(name, ctypes.byref(descriptors), ctypes.byref(count))
    if error:
        raise OSError(error, "launchd socket activation failed")
    try:
        if count.value != 1:
            for index in range(count.value):
                os.close(descriptors[index])
            raise OSError("expected one launchd request socket")
        return socket.socket(fileno=descriptors[0])
    finally:
        free = ctypes.CDLL(None).free
        free.argtypes = (ctypes.c_void_p,)
        free.restype = None
        free(descriptors)


def _serve(base, lane, config, snapshot):
    from portico.contracts import Deadline, ErrorCode, ProviderFailure
    from lanes.hooks import notifications, request_hooks
    from runtime.mac.diagnostics import Component, record
    from runtime.mac.lane_daemon import LaneDaemon
    from runtime.mac.worker_process import WorkerProcess

    control = base / "run/worker-control.sock"

    def spawn(assignment, uid, request, scratch):
        if os.geteuid() != uid:
            record(Component.DAEMON, "daemon_spawn_uid_mismatch", lane=lane)
            raise OSError("lane identity mismatch")
        try:
            _control(control, b"G", assignment)
        except Exception as error:
            record(Component.DAEMON, "daemon_grant_failed", lane=lane, error=error)
            Deadline(assignment.expires_at).remaining()
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        record(Component.DAEMON, "daemon_grant_registered", lane=lane)
        return subprocess.Popen(
            [config["interpreter"], "-I", "-B", __file__, "worker", lane,
             str(request.fileno()), str(scratch), json.dumps(asdict(assignment))],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(request.fileno(),),
            env={"PATH": "/usr/bin:/bin", "TMPDIR": str(scratch)},
        )

    from runtime.common.limits import operation_limits

    def validate(assignment):
        seat = snapshot.operation_seat(assignment.operation, assignment.seat)
        reason = None
        if seat is None:
            reason = "daemon_seat_rejected"
        elif assignment.generation != snapshot.generation:
            reason = "daemon_generation_rejected"
        elif ((seat.preset.id, seat.preset.driver) != (lane, assignment.driver)
                    or not seat.preset.accepts(assignment.operation)):
            reason = "daemon_preset_rejected"
        else:
            response, output = operation_limits(config, seat.preset, assignment.operation)
            if assignment.response_limit_bytes > response or assignment.output_limit_bytes > output:
                reason = "daemon_limits_rejected"
        if reason is not None:
            record(Component.DAEMON, reason, lane=lane)
            raise ValueError("invalid lane assignment")

    state = base / "state/sessions" / lane if request_hooks(lane).worker_state else None
    process = WorkerProcess(base / "jobs" / lane, spawn,
                            lambda assignment: _control(control, b"R", assignment), worker_state=state)
    daemon = LaneDaemon(lane, config["uid"], config["callers"], launch=process.launch,
                        validate=validate, maximum_seconds=config["maximum_seconds"], snapshot=snapshot,
                        base=base, runtime=config, **notifications(lane, "mac"))
    with _listener() as listener:
        daemon.serve(listener)


def _shutdown(channel):
    try:
        channel.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _work(base, lane, config, snapshot, descriptor, scratch, encoded_assignment):
    from portico.contracts import ErrorCode, ProviderFailure
    from portico.worker_exchange import WorkerAssignment
    from runtime.common.limits import chat_body_limit
    from runtime.mac.diagnostics import Component, record
    from runtime.common.paths import KEY_SOCKET
    from runtime.mac.worker_seatbelt import apply_worker_seatbelt

    assignment = WorkerAssignment(**json.loads(encoded_assignment))
    if assignment.lane_id != lane or assignment.expires_at <= monotonic():
        raise ValueError("invalid worker assignment")
    from lanes.hooks import runtime_hooks
    from lanes.passthrough import ROUTES

    hooks = runtime_hooks(lane)  # Load the lane's implementation before Seatbelt.
    state = base / "state/sessions" / lane if hooks.worker_state else None

    contract = ROUTES.get(lane)
    if contract is not None:
        seat = snapshot.enabled.get(assignment.seat)
        if (seat is None or seat.shape != "passthrough" or seat.preset.id != lane
                or assignment.generation != snapshot.generation or assignment.driver != seat.preset.driver
                or assignment.operation != seat.preset.operation or config["uid"] != os.geteuid()):
            raise ValueError("invalid subscription worker assignment")
        from lanes.api.passthrough_worker import Credentials, run_passthrough_worker
        upstream = snapshot.bindings[seat.preset.binding].url

    credential_path = base / KEY_SOCKET

    def sandbox():
        try:
            apply_worker_seatbelt(scratch, credential_path, base / "state/sessions", worker_state=state)
        except Exception as error:
            record(Component.WORKER, "worker_seatbelt_failed", lane=lane, error=error)
            raise
        record(Component.WORKER, "worker_seatbelt_applied", lane=lane)

    def connect(credentials, remaining):
        try:
            credentials.settimeout(remaining())
            credentials.connect(str(credential_path))
        except Exception as error:
            record(Component.WORKER, "worker_key_connect_failed", lane=lane, error=error)
            raise
        record(Component.WORKER, "worker_key_connected", lane=lane)

    def send_claim(credentials, remaining):
        try:
            _bridge_request(credentials, b"K", assignment, remaining)
        except Exception as error:
            record(Component.WORKER, "worker_key_claim_failed", lane=lane, error=error)
            raise
        record(Component.WORKER, "worker_key_claim_sent", lane=lane)

    with socket.socket(fileno=descriptor) as requests:
        requests.set_inheritable(False)
        from runtime.mac.inference_worker import enable_worker_diagnostics, run_worker
        from runtime.mac.worker_auth import read_credential

        enable_worker_diagnostics()
        sandbox()

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as credentials:
            def claim(remaining):
                try:
                    connect(credentials, remaining)
                    send_claim(credentials, remaining)
                except TimeoutError:
                    raise ProviderFailure(ErrorCode.REQUEST_TIMEOUT) from None
                except OSError:
                    raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
                return read_credential(credentials, remaining, lane=lane,
                                       credential_format=config.get("credential_format"), account_id=config.get("account_id"))

            if contract is not None:
                def authorize(deadline):
                    with deadline.interrupt_with(lambda: _shutdown(credentials)):
                        return Credentials(claim(deadline.remaining), config.get("account_id"))

                run_passthrough_worker(requests, assignment, upstream_url=upstream,
                                       credentials=authorize, check_expiry=contract.credential_format is not None)
            else:
                run_worker(requests, credentials, assignment, snapshot, image_limit=config["image_limit"],
                           body_limit=chat_body_limit(config), claim=claim, worker_state=state)


def main():
    if sys.platform != "darwin" or sys.version_info < (3, 13):
        return 2
    root = Path(__file__).resolve().parents[2]
    _load_packages(root)
    from lanes.registration import configured_snapshot, source_snapshot

    args = sys.argv[1:]
    worker = len(args) == 5 and args[0] == "worker"
    if not worker and len(args) != 1:
        return 2
    lane = args[1] if worker else args[0]
    base = root.parent
    runtime = json.loads((base / "lane-runtime.json").read_bytes())
    config = runtime[lane]
    if config["uid"] != os.geteuid() or config["uid"] <= 0:
        return 2
    snapshot = configured_snapshot(source_snapshot(), runtime)
    seats = snapshot.seats if "sessions" in config else snapshot.enabled
    bindings = {seat.preset.binding for seat in seats.values()
                if seat.preset.id == lane and seat.shape in {"chat", "op", "passthrough"}}
    if len(bindings) != 1 or config.get("egress") != snapshot.bindings[bindings.pop()].egress:
        return 2
    if worker:
        _work(base, lane, config, snapshot, int(args[2]), Path(args[3]), args[4])
    else:
        _serve(base, lane, config, snapshot)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:
        if "runtime" in sys.modules:
            from runtime.mac.diagnostics import Component, record

            if sys.argv[1:2] == ["worker"]:
                record(Component.WORKER, "worker_exception", error=error, trace=True)
            else:
                record(Component.DAEMON, "daemon_stopped", error=error)
        print("portico_lane_stopped", file=sys.stderr)
        raise SystemExit(1) from None
