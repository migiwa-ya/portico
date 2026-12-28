"""Authorize Linux Colab file egress from a confined lookup of a ledger reference."""

from contextlib import contextmanager
from dataclasses import replace
from math import isfinite
import os
import socket
from threading import Lock, RLock
from time import monotonic
from uuid import NAMESPACE_OID, uuid4, uuid5

from .mcp import Mcp
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.managed_worker import decode, receive, send
from portico.operation import object_bytes
from runtime.common.sessions.service import SessionService, _expiry, _idle
from runtime.common.worker_process import LeaseRevocationFailed
from runtime.common.worker_supervisor import LeaseCooldown, _disconnect
from runtime.linux.egress_proxy import (APPROVAL_SECONDS, CONTROL_LIMIT, TOKEN, TOKEN_SECONDS, approved_hostname)
from runtime.linux.identity import peer_uid
from runtime.linux.sockets import socket_metadata
from runtime.linux.worker_process import WorkerProcess
from presets.colab.colab_policy import colab_policy, control_path


LOOKUP_LIMIT = 1024
CONTROL_SECONDS = 0.5


def session_key(session_id):
    return str(uuid5(NAMESPACE_OID, "portico-colab:" + session_id))


class ProxyControl:
    def __init__(self, base):
        self.path = control_path(base)
        self.channel = None
        self._lock = RLock()

    def close(self):
        with self._lock:
            if self.channel is not None:
                self.channel.close()
                self.channel = None

    def _exchange(self, message, deadline):
        opening = self.channel is None
        if opening:
            self.channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        channel = self.channel
        expires = monotonic() + CONTROL_SECONDS

        def remaining():
            left = min(expires - monotonic(), deadline.remaining())
            if left <= 0:
                raise TimeoutError()
            return left

        with deadline.interrupt_with(lambda: _disconnect(channel)):
            if opening:
                socket_metadata(self.path, os.getegid())
                channel.settimeout(remaining())
                channel.connect(str(self.path))
                if peer_uid(channel) != 0:
                    raise PermissionError("unapproved proxy listener")
            channel.settimeout(remaining())
            channel.sendall(object_bytes(message) + b"\n")
            response = bytearray()
            while len(response) < CONTROL_LIMIT:
                channel.settimeout(remaining())
                chunk = channel.recv(CONTROL_LIMIT - len(response))
                if not chunk:
                    raise EOFError()
                response.extend(chunk)
                if b"\n" in chunk:
                    reply = decode(response)
                    if type(reply) is dict and type(reply.get("ok")) is bool:
                        return reply
                    break
            raise ValueError("invalid proxy control response")

    def command(self, deadline, op, **fields):
        with self._lock:
            for _ in range(2):
                deadline.remaining()
                try:
                    return self._exchange({"op": op, **fields}, deadline)
                except ProviderFailure:
                    self.close()
                    raise
                except (EOFError, OSError, ValueError, RecursionError) as failure:
                    self.close()
                    code = (ErrorCode.REQUEST_TIMEOUT if isinstance(failure, TimeoutError)
                            else ErrorCode.UPSTREAM_FAILURE)
            deadline.remaining()
            raise ProviderFailure(code)


class ColabOrigin:
    def __init__(self, base, start, revoke, *, observe):
        self.control = ProxyControl(base)
        self.policy = colab_policy()
        self._observe = observe
        self._failed = False
        self._lease = LeaseCooldown()
        self._token = None
        self._options = {}
        self._pending_revocations = {}
        self._pending_lock = Lock()
        self._flush_lock = Lock()

        def spawn(*args):
            return start(*args, **self._options)

        self._process = WorkerProcess(base / "jobs" / self.policy.lane, spawn, revoke, observe=observe)

    @contextmanager
    def _launch(self, assignment, uid, **options):
        # Public requests are serial. Lookup and W share this slot and its
        # retirement state. The sweep uses its own fixed MCP launcher.
        if self._failed:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        self._lease.check(self.policy.lane, self._observe)
        self._options = options
        try:
            with self._process.launch(assignment, uid) as channel:
                yield channel
        except LeaseRevocationFailed:
            self._lease.start(assignment, self._observe)
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        except ProviderFailure:
            raise
        except Exception as error:
            self._failed = True
            self._observe("colab_origin_slot_failed", lane=self.policy.lane, error=error)
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        finally:
            self._options = {}

    def launch(self, assignment, uid):
        return self._launch(assignment, uid, token=self._token)

    def _lookup(self, job, reference, deadline):
        lookup = replace(job, request_id=uuid4().hex, lease=uuid4().hex)
        deadline.remaining()
        with self._launch(lookup, os.geteuid(), lookup=True) as channel:
            try:
                with deadline.interrupt_with(lambda: _disconnect(channel)):
                    expires = deadline.expires_at
                    send(channel, {"reference": reference}, expires, limit=LOOKUP_LIMIT)
                    channel.shutdown(socket.SHUT_WR)
                    reply = receive(channel, expires, limit=LOOKUP_LIMIT)
                    channel.settimeout(deadline.remaining())
                    if channel.recv(1):
                        raise ValueError("extra origin lookup data")
                    if type(reply) is dict and reply.keys() == {"name"}:
                        outcome = approved_hostname(reply["name"], self.policy)
                    elif (type(reply) is dict and reply.keys() == {"error"}
                          and reply["error"] in (ErrorCode.REQUEST_TIMEOUT.value, ErrorCode.RATE_LIMITED.value)):
                        outcome = ProviderFailure(ErrorCode(reply["error"]))
                    else:
                        outcome = ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
            except ProviderFailure as failure:
                outcome = failure
            except (OSError, EOFError, ValueError, RecursionError) as failure:
                outcome = ProviderFailure(ErrorCode.REQUEST_TIMEOUT if isinstance(failure, TimeoutError)
                                          else ErrorCode.UPSTREAM_FAILURE)
        deadline.remaining()
        if isinstance(outcome, ProviderFailure):
            raise outcome
        return outcome

    def _revoke_pending(self, deadline):
        with self._flush_lock:
            with self._pending_lock:
                now = monotonic()
                self._pending_revocations = {session: expires for session, expires
                                             in self._pending_revocations.items() if expires > now}
                pending = self._pending_revocations.copy()
            for session, expires in pending.items():
                reply = self.control.command(deadline, "revoke_session", session_id=session)
                if reply != {"ok": True}:
                    raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
                with self._pending_lock:
                    if self._pending_revocations.get(session) == expires:
                        del self._pending_revocations[session]

    def retire(self, session_id):
        with self._pending_lock:
            self._pending_revocations[session_key(session_id)] = monotonic() + APPROVAL_SECONDS

    def flush_revocations(self):
        # Fixed MCP work sends its response before reaching the proxy.
        try:
            self._revoke_pending(Deadline(monotonic() + CONTROL_SECONDS))
        except ProviderFailure as failure:
            self._observe("colab_origin_revoke_pending", lane=self.policy.lane, code=failure.code)

    @contextmanager
    def authorize(self, row, job, deadline, session_expiry, clock):
        if self._failed:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        self._lease.check(self.policy.lane, self._observe)
        self._revoke_pending(deadline)
        session = session_key(row["session_id"])

        def expiry(maximum):
            now = monotonic()
            left = min(maximum, session_expiry - clock())
            if left <= 0:
                raise ProviderFailure(ErrorCode.REQUEST_TIMEOUT)
            return now + left

        def issue():
            return self.control.command(deadline, "issue_token", session_id=session,
                                        expires=min(deadline.expires_at, expiry(TOKEN_SECONDS)))

        reply = issue()
        if reply == {"ok": False, "missing": True}:
            name = self._lookup(job, row["reference"], deadline)
            approved = self.control.command(deadline, "approve", session_id=session,
                                            name=name, expires=expiry(APPROVAL_SECONDS))
            if approved != {"ok": True}:
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
            reply = issue()
        token, expires = reply.get("token"), reply.get("expires")
        if (reply.keys() != {"ok", "token", "expires"} or reply["ok"] is not True
                or type(token) is not str or not TOKEN.fullmatch(token)
                or type(expires) not in (float, int) or not isfinite(expires)
                or expires > deadline.expires_at):
            self.control.close()
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        self._token = token
        try:
            deadline.remaining()
            if monotonic() >= expires:
                raise ProviderFailure(ErrorCode.REQUEST_TIMEOUT)
            yield
        finally:
            self._token = None
            try:
                reply = self.control.command(Deadline(monotonic() + CONTROL_SECONDS), "revoke_token", token=token)
                if reply == {"ok": True, "mismatch": True}:
                    self.retire(row["session_id"])
                elif reply != {"ok": True}:
                    self.control.close()
            except ProviderFailure as failure:
                self.control.close()
                self._observe("colab_origin_token_revoke_failed", lane=self.policy.lane, code=failure.code)


class ColabSessions(SessionService):
    def __init__(self, *args, origin, **kwargs):
        super().__init__(*args, **kwargs)
        self.origin = origin

    def _update(self, db, row, **values):
        updated = super()._update(db, row, **values)
        if updated["state"] != row["state"] and updated["state"] in ("deleting", "deleted"):
            self.origin.retire(row["session_id"])
        return updated

    def _work(self, db, row, seat, role, assignment, deadline, exchange, now, **options):
        def authorized(job, payload, child):
            if row["reference"] is None:
                raise ProviderFailure(ErrorCode.CLEANUP_UNCONFIRMED)
            idle = _idle(row)
            expires = _expiry(row) if idle is None else min(_expiry(row), idle)
            with self.origin.authorize(row, job, child, expires, lambda: max(now, self.clock())):
                return exchange(job, payload, child)

        return super()._work(db, row, seat, role, assignment, deadline,
                             authorized if role in self.origin.policy.file_operations else exchange, now, **options)


def run_lookup(channel, assignment, snapshot, auth):
    """Private child entrypoint. Its only successful output is a DNS hostname."""
    deadline = Deadline(assignment.expires_at)
    expires = deadline.expires_at
    try:
        policy = colab_policy()
        seat = snapshot.operation_seat(assignment.operation, assignment.seat)
        if (assignment.operation not in policy.file_operations or seat is None or seat.preset.id != policy.lane
                or assignment.generation != snapshot.generation):
            raise ValueError("invalid Colab lookup assignment")
        request = receive(channel, expires, limit=LOOKUP_LIMIT)
        channel.settimeout(deadline.remaining())
        if channel.recv(1) or type(request) is not dict or request.keys() != {"reference"}:
            raise ValueError("invalid Colab lookup request")
        reference = request["reference"]
        if type(reference) is not str or not reference.startswith("runtimes/"):
            raise ValueError("invalid Colab lookup reference")
        seat.preset.sessions.validate_reference(reference.removeprefix("runtimes/"), reference, seat.parameters)
        binding = snapshot.bindings[seat.preset.binding]
        (method, url, body), = seat.preset.codec.requests(assignment.operation, None)
        parent = snapshot.bind_operation(seat, SealedRequest(
            policy.lane, method, url, binding.headers_for(seat.id, method), object_bytes(body),
            deadline.remaining(), assignment.response_limit_bytes, deadline,
            binary_response=seat.preset.operations[assignment.operation].binary_response,
        ), assignment.operation)
        handle = Mcp(auth, parent, deadline).connection(reference)
        reply = {"name": approved_hostname(auth.origin_hostname(handle), policy)}
    except Exception as failure:
        timed_out = isinstance(failure, TimeoutError) or (
            isinstance(failure, ProviderFailure) and failure.code == ErrorCode.REQUEST_TIMEOUT)
        code = ErrorCode.REQUEST_TIMEOUT if timed_out else ErrorCode.UPSTREAM_FAILURE
        if isinstance(failure, ProviderFailure) and failure.code == ErrorCode.RATE_LIMITED:
            code = failure.code
        reply = {"error": code.value}
    send(channel, reply, expires, limit=LOOKUP_LIMIT)
    channel.shutdown(socket.SHUT_WR)
