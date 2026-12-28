"""UID admission and worker exchange for a dedicated-lane supervisor."""

from dataclasses import dataclass, field
import socket
from threading import Lock
from time import monotonic

from portico.contracts import ErrorCode, ProviderFailure
from portico.managed_worker import LIMIT
from portico.passthrough import stream_exchange
from lanes.passthrough import ROUTES
from portico.worker_exchange import exchange_with_worker
from runtime.common.worker_process import LeaseRevocationFailed


@dataclass
class LeaseCooldown:
    until: float = 0.0

    def active(self):
        return self.until > monotonic()

    def check(self, lane, observe):
        if self.active():
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        if self.until:
            self.until = 0.0
            observe("supervisor_slot_recovered", lane=lane)

    def start(self, assignment, observe):
        self.until = assignment.expires_at
        observe("supervisor_slot_cooling", lane=assignment.lane_id, details=f"until={self.until:.6f}")


@dataclass
class _Slot:
    lock: Lock = field(default_factory=Lock)
    failed: bool = False
    lease: LeaseCooldown = field(default_factory=LeaseCooldown)


def _disconnect(channel):
    try:
        channel.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class WorkerSupervisor:
    """One instance in the trusted launcher owns the deployment's UID slots.

    The launch context yields an entry IPC endpoint. Its exit must retire the
    job and all descendants, close FDs, revoke the lease and remove scratch
    space synchronously. A launcher that cannot establish cleanup must raise.
    """

    def __init__(self, lane_uids, launch, *, snapshot=None, observe=None, concurrency=1, request_limit=LIMIT):
        self._observe = observe if observe is not None else lambda *_args, **_details: None
        self._uids = dict(lane_uids)
        if (not self._uids or any(type(uid) is not int or uid <= 0 for uid in self._uids.values())
                or len(set(self._uids.values())) != len(self._uids)):
            raise ValueError("invalid dedicated lane UIDs")
        self._slots = {uid: [_Slot() for _ in range(concurrency if lane in ROUTES else 1)]
                       for lane, uid in self._uids.items()}
        self._launch = launch
        self._snapshot = snapshot
        self._request_limit = request_limit

    def exchange(self, assignment, payload, deadline, *, on_mutation=None, stream=None,
                 on_expiring=None, on_credential=None):
        lane = assignment.lane_id
        preset = (self._snapshot.operation_preset(assignment.operation, assignment.seat)
                  if stream is None and self._snapshot is not None else None)
        staged = preset is not None and preset.operations[assignment.operation].staged_mutation
        unsent = False if staged else None
        try:
            uid = self._uids[lane]
        except KeyError:
            self._observe("supervisor_lane_rejected")
            raise ProviderFailure(ErrorCode.INVALID_REQUEST, request_sent=unsent) from None
        if assignment.expires_at != deadline.expires_at:
            self._observe("supervisor_deadline_mismatch", lane=lane)
            raise ProviderFailure(ErrorCode.INVALID_REQUEST, request_sent=unsent)
        slots = self._slots[uid]
        if stream is not None:
            code = ErrorCode.CREDENTIAL_UNAVAILABLE
            for slot in slots:
                if slot.failed or slot.lease.active():
                    continue
                if not slot.lock.acquire(blocking=False):
                    code = ErrorCode.BUSY
                    continue
                if not slot.failed and not slot.lease.active():
                    break
                slot.lock.release()
            else:
                raise ProviderFailure(code)
        else:
            slot = slots[0]
            try:
                while not slot.lock.acquire(timeout=min(deadline.remaining(), 0.05)):
                    pass
            except ProviderFailure as failure:
                if staged:
                    failure.request_sent = False
                raise
        try:
            try:
                deadline.remaining()
                if slot.failed:
                    self._observe("supervisor_slot_unavailable", lane=lane)
                    raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE, request_sent=False)
                slot.lease.check(lane, self._observe)
            except ProviderFailure as failure:
                if staged:
                    failure.request_sent = False
                raise

            mutation_started = False
            error_received = False

            def mutation():
                nonlocal mutation_started
                mutation_started = True
                if on_mutation is not None:
                    on_mutation()

            def response(code):
                nonlocal error_received
                error_received = code is not None
                self._observe("supervisor_worker_response", lane=lane, code=code)

            result = None
            dispatched = False

            try:
                with self._launch(assignment, uid) as channel:
                    try:
                        self._observe("supervisor_worker_launched", lane=lane)
                        with deadline.interrupt_with(lambda: _disconnect(channel)):
                            if stream is None:
                                dispatched = True
                                snapshot = self._snapshot
                                if snapshot is not None and assignment.caller_uid is not None:
                                    snapshot = snapshot.for_caller(assignment.caller_uid)
                                result = exchange_with_worker(channel, assignment, payload, snapshot=snapshot,
                                                              on_response=response,
                                                              on_mutation=mutation if staged else on_mutation,
                                                              request_limit=self._request_limit)
                            else:
                                stream_exchange(channel, assignment, payload, deadline, stream, ROUTES[lane],
                                                on_expiring=on_expiring, on_credential=on_credential)
                    except ProviderFailure as failure:
                        result = failure
                    except TimeoutError:
                        result = ProviderFailure(ErrorCode.REQUEST_TIMEOUT)
                    except (EOFError, OSError, ValueError, TypeError, RecursionError):
                        result = ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
                    except Exception as error:
                        result = error
            except LeaseRevocationFailed:
                slot.lease.start(assignment, self._observe)
                raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
            except ProviderFailure as failure:
                if not dispatched and stream is None and (staged or failure.code == ErrorCode.CREDENTIAL_UNAVAILABLE):
                    failure.request_sent = False
                raise
            except Exception as error:
                slot.failed = True
                self._observe("supervisor_slot_failed", lane=lane, error=error)
                raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE,
                                      request_sent=False if not dispatched and stream is None else None) from None
            deadline.remaining()
            if isinstance(result, ProviderFailure):
                # Only a terminal error frame proves no earlier send signal was lost.
                if staged and error_received and not mutation_started:
                    result.request_sent = False
                self._observe("supervisor_worker_failure", lane=lane, code=result.code)
                raise result
            if isinstance(result, Exception):
                raise result
            return result
        finally:
            slot.lock.release()
