"""One-job Unix socket endpoint with injected peer identity and diagnostics."""

from dataclasses import asdict, replace
from functools import partial
from select import select
from socket import AF_UNIX, SHUT_WR, SOCK_STREAM, socket, timeout as SocketTimeout
from threading import BoundedSemaphore, Event, Thread
from time import monotonic

from lanes.hooks import runtime_hooks
from portico.callers import valid_callers
from portico.chat import chat_request_frame_limit
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.managed_worker import LIMIT, send
from portico.operation import PUBLIC
from portico.passthrough import (
    MODELS_SECONDS, STREAM_LIMIT, TOTAL_SECONDS, request_frame_limit,
    WRITE_SECONDS, FrameSink, Request, stream_exchange,
)
from portico.wire import remaining
from lanes.passthrough import OPERATIONS, ROUTES
from portico.worker_exchange import (
    exchange_failure, exchange_with_worker, mutation_signal, receive_worker_request, serve_worker_exchange,
)

from . import subscription_concurrency
from .limits import DEFAULT_SUBSCRIPTION_CONCURRENCY, chat_body_limit
from .worker_supervisor import WorkerSupervisor, _disconnect

ADMISSION_SECONDS = 2
SWEEP = "session-internal.sweep"


def _close_request(channel):
    try:
        channel.shutdown(SHUT_WR)
    except OSError:
        pass


def _await_retirement(channel):
    _close_request(channel)
    expires = monotonic() + WRITE_SECONDS
    try:
        while True:
            channel.settimeout(remaining(expires))
            if not channel.recv(32768):
                return
    except OSError:
        return


def exchange_with_lane(path, uid, assignment, payload, deadline, *, peer_uid, snapshot=None, observe=None,
                       stream=None, request_limit=LIMIT):
    allowed = frozenset({uid}) if type(uid) is int else frozenset(uid)
    observe = observe if observe is not None else lambda *_args, **_details: None
    lane = assignment.lane_id
    start = monotonic()
    stage = "gateway_connect_failed"
    received = False
    timeout_or_unknown = False

    def gateway_timeout():
        preset = snapshot.operation_preset(assignment.operation, assignment.seat) if snapshot is not None else None
        contract = preset.operations[assignment.operation] if preset is not None else None
        return exchange_failure(contract, ErrorCode.REQUEST_TIMEOUT)

    def response(code):
        nonlocal received
        received = True
        observe("gateway_response_received", lane=lane, code=code,
                elapsed_ms=int((monotonic() - start) * 1000))

    if assignment.expires_at != deadline.expires_at:
        observe("gateway_deadline_mismatch", lane=lane)
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    with socket(AF_UNIX, SOCK_STREAM) as channel:
        try:
            channel.settimeout(deadline.remaining())
            channel.connect(path)
            observe("gateway_connected", lane=lane)
            stage = "gateway_peer_uid_failed"
            if peer_uid(channel) not in allowed:
                observe("gateway_peer_uid_mismatch", lane=lane)
                raise ProviderFailure(ErrorCode.UNAUTHORIZED)
            observe("gateway_peer_uid_verified", lane=lane)
            stage = "gateway_exchange_failed"
            if stream is not None:
                try:
                    with deadline.interrupt_with(lambda: _close_request(channel)):
                        stream_exchange(channel, assignment, payload, deadline, stream, ROUTES[lane])
                finally:
                    _await_retirement(channel)
                return
            with deadline.interrupt_with(lambda: _disconnect(channel)):
                return exchange_with_worker(channel, assignment, payload, keep_request_open=True,
                                            snapshot=snapshot, on_response=response, request_limit=request_limit)
        except ProviderFailure as error:
            timeout_or_unknown = error.code in (ErrorCode.REQUEST_TIMEOUT, ErrorCode.OUTCOME_UNKNOWN)
            if stage == "gateway_exchange_failed" and not received:
                observe(stage, lane=lane, code=error.code)
            observe("gateway_failure", lane=lane, code=error.code)
            if error.code == ErrorCode.REQUEST_TIMEOUT and error.details is None:
                raise gateway_timeout() from None
            raise
        except (TimeoutError, SocketTimeout) as error:
            timeout_or_unknown = True
            observe(stage, lane=lane, error=error)
            raise gateway_timeout() from None
        except OSError as error:
            observe(stage, lane=lane, error=error)
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        finally:
            if stream is None and not timeout_or_unknown:
                try:
                    deadline.remaining()
                except ProviderFailure:
                    raise gateway_timeout() from None


class LaneDaemon:
    def __init__(self, lane, uid, callers, *, launch, validate, maximum_seconds, peer_uid,
                 snapshot=None, observe=None, base=None, runtime=None, session_factory=None,
                 on_subscription_expiring=None, on_subscription_credential=None, sweep_launch=None):
        self._peer_uid = peer_uid
        self._observe = observe if observe is not None else lambda *_args, **_details: None
        self._lane = lane
        self._uid = uid
        if not valid_callers(callers):
            raise ValueError("invalid lane callers")
        for key, grant in callers.items():
            for name, parameters in grant.get("parameters", {}).items():
                if snapshot is None or snapshot.caller_parameters.get(int(key), {}).get(name) != parameters:
                    raise ValueError("caller scope missing from lane snapshot")
        self._callers = {int(key): frozenset(row["seats"]) for key, row in callers.items()}
        self._sessions = None
        self._hooks = runtime_hooks(lane)
        factory = self._hooks.completion
        self._completion = factory(base, runtime, observe=self._observe) if factory else None
        if base is not None and runtime is not None and "sessions" in runtime:
            from .sessions.service import SessionService

            if uid in self._callers:
                raise ValueError("session administration requires a distinct lane UID")
            self._sessions = (session_factory or SessionService)(base, lane, snapshot, runtime, observe=observe)

        self._validate = validate
        self._on_subscription_expiring = on_subscription_expiring
        self._on_subscription_credential = on_subscription_credential
        self._snapshot = snapshot
        shapes = {seat.shape for seat in snapshot.enabled.values() if seat.preset.id == lane} if snapshot else set()
        self._passthrough = "passthrough" in shapes
        self._contract = ROUTES[lane] if self._passthrough else None
        self._request_limit = LIMIT
        self._concurrency = 1
        if self._passthrough:
            value = DEFAULT_SUBSCRIPTION_CONCURRENCY if runtime is None else runtime.get("concurrency")
            self._concurrency = subscription_concurrency(value)
            self._request_limit = request_frame_limit(self._contract)
        elif "chat" in shapes:
            self._request_limit = chat_request_frame_limit(chat_body_limit(runtime or {}))
        self._supervisor = WorkerSupervisor({lane: uid}, launch, snapshot=snapshot, observe=observe,
                                            concurrency=self._concurrency, request_limit=self._request_limit)
        self._sweep_supervisor = self._supervisor
        self._sweep_slot = None
        if self._hooks.separate_sweep and self._sessions is not None:
            self._sweep_supervisor = WorkerSupervisor({lane: uid}, sweep_launch or launch,
                                                      snapshot=snapshot, observe=observe)
            # Allow one additional admin peer during response retirement.
            # The store admits only one sweep.
            self._sweep_slot = BoundedSemaphore(2)
        self._maximum_seconds = min(maximum_seconds, TOTAL_SECONDS if self._passthrough else 600)

    def serve(self, listener):
        """Serve the lane with bounded concurrent admissions."""
        concurrency = self._concurrency
        if concurrency == 1:
            while True:
                peer, _ = listener.accept()
                if self._sweep_slot is not None:
                    try:
                        admin = self._peer_uid(peer) == self._uid
                    except OSError as error:
                        self._observe("daemon_peer_uid_failed", lane=self._lane, error=error)
                        peer.close()
                        continue
                    if admin:
                        self.serve_sweep_peer(peer)
                        continue
                self.serve_peer(peer)
        slots = BoundedSemaphore(concurrency)

        def serve(peer):
            try:
                self.serve_peer(peer)
            finally:
                slots.release()

        while True:
            slots.acquire()
            try:
                peer, _ = listener.accept()
                Thread(target=serve, args=(peer,), daemon=True).start()
            except BaseException:
                slots.release()
                raise

    def serve_sweep_peer(self, peer, *, after_request=None):
        if self._sweep_slot is None:
            self.serve_peer(peer)
            if after_request is not None:
                after_request()
            return
        if not self._sweep_slot.acquire(blocking=False):
            peer.close()
            return

        def serve():
            try:
                self.serve_peer(peer)
                if after_request is not None:
                    after_request()
            finally:
                self._sweep_slot.release()

        try:
            Thread(target=serve, daemon=True).start()
        except BaseException:
            self._sweep_slot.release()
            peer.close()
            raise

    def serve_peer(self, peer):
        lane = self._lane
        stage = "daemon_peer_uid_failed"
        with peer:
            try:
                uid = self._peer_uid(peer)
                admin = self._sessions is not None and uid == self._uid
                if uid not in self._callers and not admin:
                    self._observe("daemon_peer_uid_mismatch", lane=lane)
                    return
                self._observe("daemon_peer_uid_verified", lane=lane)
                stage = "daemon_request_failed"
                start = monotonic()
                request = receive_worker_request(peer, start + ADMISSION_SECONDS, limit=self._request_limit)
                assignment, payload = request
                streaming = assignment.operation in OPERATIONS
                if streaming != self._passthrough:
                    return
                sweep = assignment.operation == SWEEP
                if sweep != admin:
                    self._observe("daemon_peer_uid_mismatch", lane=lane)
                    return
                if sweep and (payload or assignment.generation != self._snapshot.generation):
                    return
                if assignment.lane_id != lane:
                    self._observe("daemon_lane_mismatch", lane=lane)
                    return
                if (not start < assignment.expires_at <= start + self._maximum_seconds
                        or assignment.issued_at is not None and (
                            assignment.issued_at > start
                            or assignment.expires_at > assignment.issued_at + self._maximum_seconds)):
                    self._observe("daemon_deadline_rejected", lane=lane)
                    return
                if not sweep and assignment.seat not in self._callers[uid]:
                    self._observe("daemon_seat_denied", lane=lane, code=ErrorCode.UNAUTHORIZED)
                    if streaming:
                        # The stream protocol only admits transport errors.
                        FrameSink(peer, assignment.expires_at, self._contract).finish(ErrorCode.UPSTREAM_FAILURE)
                    else:
                        send(peer, {"assignment": asdict(assignment), "error": ErrorCode.UNAUTHORIZED.value},
                             assignment.expires_at)
                    return
                stage = "daemon_assignment_rejected"
                # Keep the original only for the peer's reply and mutation frames.
                # Never accept a caller-selected identity for a private job.
                snapshot = self._snapshot
                peer_uid = uid if snapshot is not None and not sweep and not streaming else None
                job = replace(assignment, caller_uid=peer_uid)
                if peer_uid is not None:
                    snapshot = snapshot.for_caller(peer_uid)
                if not sweep:
                    self._validate(job)
                if streaming:
                    seat = self._snapshot.enabled.get(assignment.seat)
                    if (seat is None or seat.shape != "passthrough" or assignment.generation != self._snapshot.generation
                            or (seat.preset.id, seat.preset.driver, seat.preset.operation)
                            != (lane, assignment.driver, assignment.operation)):
                        return
                    parsed = Request.from_wire(payload, self._contract)
                    if (assignment.response_limit_bytes > STREAM_LIMIT or assignment.output_limit_bytes > self._contract.body_limit
                            or parsed.method == "GET" and assignment.expires_at > start + MODELS_SECONDS):
                        return
                deadline = Deadline(assignment.expires_at)
                stage = "daemon_peer_check_failed"
                if select([peer], [], [], 0)[0]:
                    self._observe("daemon_peer_ready_before_admission", lane=lane)
                    return
                self._observe("daemon_admitted", lane=lane)
                stage = "daemon_exchange_failed"

                done = Event()

                def watch_peer():
                    try:
                        while not done.is_set():
                            if select([peer], [], [], 0.05)[0]:
                                self._observe("daemon_peer_cancelled", lane=lane)
                                deadline.cancel()
                                return
                    except (OSError, ValueError) as error:
                        self._observe("daemon_peer_watch_failed", lane=lane, error=error)
                        deadline.cancel()

                def exchange(job, inputs, job_deadline):
                    supervisor = self._sweep_supervisor if sweep else self._supervisor
                    preset = (self._snapshot.operation_preset(job.operation, job.seat)
                              if self._snapshot is not None else None)
                    if preset is not None and preset.operations[job.operation].staged_mutation:
                        return supervisor.exchange(
                            job, inputs, job_deadline, on_mutation=partial(mutation_signal, peer, assignment))
                    return supervisor.exchange(job, inputs, job_deadline)

                def complete(_peer_assignment, inputs):
                    if self._hooks.started:
                        self._hooks.started(job, start, monotonic(), self._observe)
                    if self._completion is not None:
                        return self._completion.complete(snapshot, job, inputs, deadline, exchange)
                    preset = snapshot.operation_preset(job.operation, job.seat) if snapshot is not None else None
                    if job.operation in PUBLIC or preset is not None and preset.sessions is not None:
                        if self._sessions is None:
                            raise ProviderFailure(ErrorCode.SESSION_LEDGER_UNAVAILABLE)
                        return self._sessions.public(uid, job, inputs, deadline, exchange)
                    return exchange(job, inputs, deadline)

                watcher = Thread(target=watch_peer)
                watcher.start()
                try:
                    if sweep:
                        response = {"error": None}
                        try:
                            self._sessions.sweep(job, deadline, exchange)
                        except ProviderFailure as failure:
                            response["error"] = failure.code.value
                        send(peer, response, assignment.expires_at)
                    elif streaming:
                        sink = FrameSink(peer, assignment.expires_at, self._contract)
                        error = None
                        try:
                            self._supervisor.exchange(job, payload, deadline, stream=sink,
                                                      on_expiring=self._on_subscription_expiring,
                                                      on_credential=self._on_subscription_credential)
                        except ProviderFailure as failure:
                            error = (failure.code if failure.code in (ErrorCode.REQUEST_TIMEOUT, ErrorCode.BUSY)
                                     else ErrorCode.UPSTREAM_FAILURE)
                        sink.finish(error)
                    else:
                        serve_worker_exchange(peer, assignment, complete, request=request, snapshot=snapshot)
                finally:
                    done.set()
                    watcher.join()
            except (EOFError, OSError, ValueError, TypeError, OverflowError, RecursionError, ProviderFailure) as error:
                self._observe(stage, lane=lane, error=error,
                              code=error.code if isinstance(error, ProviderFailure) else None)
                return
