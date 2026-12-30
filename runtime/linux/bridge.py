"""Two-socket bridge: G/R control, K one-shot credential frame."""

from dataclasses import asdict, dataclass, field
import json
import re
from selectors import EVENT_READ, PollSelector
import socket
from struct import pack, unpack
from time import monotonic

from portico.credential_shapes import compile_shape
from portico.public import read_json
from lanes.presets import Entries, current
from lanes.hook_index import BridgeRule, bridge_capacity
from lanes.passthrough import route_index
from portico.worker_exchange import WorkerAssignment
from runtime.common.bridge_control import control_request
from runtime.common import CREDENTIAL_PREFIX_PATTERN, simple_credential, subscription_concurrency
from portico.credentials import OAUTH_FORMAT

from .diagnostics import record
from .identity import PeerRejected, validate_cgroup_path

BRIDGE_RULES = Entries(lambda s: s.rules)
SIGNED_FORMATS = ("google-service-account", "asc-jwt")

CONTROL_SOCKET = "run/worker-control.sock"
KEY_SOCKET = "run/keys/worker-key.sock"
MAX_WAITING_PER_UID = 16
MAX_FRAME = 8192


def worker_rules(rules):
    reserved_routes = current().reserved_routes
    workers, denied, reserved = {}, set(), {}
    for rule in rules:
        if (type(rule) is not BridgeRule or type(rule.section) is not str or not rule.section.isidentifier()
                or type(rule.items) is not tuple or not rule.items
                or type(rule.limit) is not int or not 0 < rule.limit <= 4096
                or type(rule.bootstrap) is not str or not re.fullmatch(r"secrets/[A-Za-z0-9_-]+", rule.bootstrap)
                or type(rule.keyless) is not tuple or type(rule.title) is not str or not rule.title):
            raise ValueError("invalid bridge rule")
        for lane in rule.keyless:
            if (type(lane) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane)
                    or lane in denied or lane in workers or lane in reserved_routes):
                raise ValueError("invalid keyless lane")
            denied.add(lane)
        for pair in rule.items:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid bridge worker")
            lane, item = pair
            if (type(lane) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane)
                    or lane in workers or lane in denied or lane in reserved_routes or bridge_capacity(lane) != 1
                    or lane in (OAUTH_FORMAT, *SIGNED_FORMATS, "chat", "op", "passthrough")
                    or type(item) is not str or item in reserved
                    or not re.fullmatch("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", item)):
                raise ValueError("invalid bridge worker")
            workers[lane] = rule
            reserved[item] = rule
    return workers, denied, reserved


def validate_bindings(rows, *, compiled=None, rules=None):
    import adapters

    index = route_index()
    reserved_routes = current().reserved_routes
    workers, denied, reserved = worker_rules(BRIDGE_RULES)
    if rules is not None:
        rules.update(workers)
    result = {}
    lanes = set()
    if not isinstance(rows, list) or (not rows and current().rows):
        raise ValueError("invalid lane bindings")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid lane binding")
        uid, lane, shape = row.get("uid"), row.get("lane"), row.get("shape")
        fields = {"lane", "uid", "binding", "shape", "cgroup", "credential_shape"}
        if "caller_items" in row:
            fields.add("caller_items")
        fmt = row.get("credential_format")
        oauth = fmt == OAUTH_FORMAT
        credential = index.formats.get(fmt) if isinstance(fmt, str) else None
        route = index.routes.get(lane) if isinstance(lane, str) else None
        signed = isinstance(fmt, str) and fmt in SIGNED_FORMATS
        if isinstance(lane, str) and lane in denied:
            raise ValueError("keyless intake")
        dedicated = isinstance(lane, str) and lane in workers
        if dedicated:
            fields.add("generation")
        formatted = oauth or credential is not None or signed or dedicated
        fields.add("credential_format" if formatted else "prefix")
        if shape == "passthrough":
            fields.add("concurrency")
        if credential:
            fields.add("account_id")
        if (row.keys() != fields or type(uid) is not int or uid <= 0 or uid in result
                or not isinstance(lane, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane)
                or lane in lanes or (not dedicated and shape not in {"chat", "op", "passthrough"})
                or (shape == "passthrough") != (route is not None)
                or (not route and lane in reserved_routes)
                or (credential is not None) != bool(route and route.credential_format)
                or (credential and fmt != route.credential_kind)
                or (route and route.prefix and row.get("prefix") != route.prefix)
                or (not formatted and not re.fullmatch(CREDENTIAL_PREFIX_PATTERN, row["prefix"]))):
            raise ValueError("invalid lane binding")
        if shape == "passthrough":
            subscription_concurrency(row["concurrency"])
        if credential:
            credential.account_id(row["account_id"])
        validate_cgroup_path(row["cgroup"])
        binding = row["binding"]
        adapter = adapters.source(binding)
        description = compile_shape(row["credential_shape"])
        if compiled is not None:
            compiled[uid] = description
        if "caller_items" in row:
            items = row["caller_items"]
            if not simple_credential(row) or type(items) is not dict or not items:
                raise ValueError("invalid caller items")
            for caller, item in items.items():
                if (type(caller) is not str or not re.fullmatch(r"[1-9][0-9]{0,9}", caller)
                        or int(caller) >= 2**32 - 1 or adapters.caller_ref(binding, item)[1] != item):
                    raise ValueError("invalid caller item")
        if not dedicated:
            for item in (adapter.identity(binding), *row.get("caller_items", {}).values()):
                if item in reserved:
                    raise ValueError("reserved " + reserved[item].title + " item")
        lanes.add(lane)
        result[uid] = row
    for rule in BRIDGE_RULES:
        items = dict(rule.items)
        if lanes.intersection(items):
            _validate_workers(rows, items, rule)
    return result


def _validate_workers(rows, items, rule):
    import adapters

    pairs = set()
    workers = set()
    for row in rows:
        lane = row["lane"]
        if lane not in items:
            continue
        expected = getattr(adapters.source(row["binding"]), "worker_binding", None)
        match = re.fullmatch(r"/system\.slice/([a-z][a-z0-9-]{0,40})-lane-" + lane + r"\.service", row["cgroup"])
        if (not match or not re.fullmatch("[a-f0-9]{64}", row["generation"])
                or row["shape"] != lane or row["credential_format"] != lane or "caller_items" in row
                or expected is None or row["binding"] != expected(items[lane], rule.bootstrap)):
            raise ValueError(f"invalid {rule.title} worker")
        pairs.add((match[1], row["generation"]))
        workers.add(lane)
    if len(pairs) != 1 or workers != items.keys():
        raise ValueError(f"incomplete {rule.title} bindings")


def assignment_bytes(assignment):
    return json.dumps(asdict(assignment), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


@dataclass
class _Request:
    uid: int
    endpoint: str
    deadline: float
    data: bytearray = field(default_factory=bytearray)

    def read(self, channel, *, blocking):
        while True:
            remaining = self.deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError()
            if blocking:
                channel.settimeout(remaining)
            chunk = channel.recv(4 + MAX_FRAME + 1 - len(self.data))
            if not chunk:
                if len(self.data) < 4 or len(self.data) != 4 + unpack("!I", self.data[:4])[0]:
                    raise EOFError()
                return self.data[4:]
            self.data.extend(chunk)
            if len(self.data) >= 4:
                size, = unpack("!I", self.data[:4])
                if not 10 <= size <= MAX_FRAME or len(self.data) > 4 + size:
                    raise ValueError("invalid bridge frame")


def expiry_ns(expires):
    if type(expires) not in (int, float) or not 0 <= expires < 2**64 / 1_000_000_000:
        raise ValueError("invalid bridge expiry")
    return int(expires * 1_000_000_000)


def _assignment(frame):
    values = read_json(frame[9:])
    if not isinstance(values, dict):
        raise ValueError("invalid bridge assignment")
    if unpack("!Q", frame[1:9])[0] != expiry_ns(values.get("expires_at")):
        raise ValueError("inconsistent bridge expiry")
    return WorkerAssignment(**values)


def send_request(channel, operation, assignment, seconds):
    if operation not in {b"G", b"R", b"K"} or seconds <= 0:
        raise ValueError("invalid bridge request")
    record = assignment_bytes(assignment)
    frame = operation + pack("!Q", expiry_ns(assignment.expires_at)) + record
    channel.settimeout(seconds)
    channel.sendall(pack("!I", len(frame)) + frame)
    channel.shutdown(socket.SHUT_WR)


def control(path, operation, assignment):
    from .identity import peer_uid

    def exchange(remaining):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(remaining())
            channel.connect(str(path))
            # PID 1 created and passed the listening socket.
            if peer_uid(channel) != 0:
                raise PermissionError("unapproved bridge socket")
            send_request(channel, operation, assignment, remaining())
            channel.settimeout(remaining())
            if channel.recv(2) != b"\x01":
                raise OSError("bridge lease transition rejected")
            channel.settimeout(remaining())
            if channel.recv(1):
                raise OSError("extra bridge control response")

    control_request(exchange, operation, assignment)


@dataclass(frozen=True)
class Claim:
    uid: int
    item: str | None
    expires: float


_REQUEST_ERRORS = (OSError, EOFError, ValueError, TypeError, KeyError, RecursionError, OverflowError)


class Bridge:
    def __init__(self, rows, peer, resolve):
        self.shapes = {}
        self.rules = {}
        self.rows = validate_bindings(rows, compiled=self.shapes, rules=self.rules)
        self.index = route_index()
        self.peer = peer
        self.resolve = resolve
        self.grants = {}

    def _admit(self, uid, endpoint, operation, assignment):
        now = monotonic()
        row = self.rows.get(uid)
        if row is None or assignment.lane_id != row["lane"]:
            record("bridge_grant_rejected", lane=None if row is None else row["lane"])
            raise PermissionError("unapproved assignment")
        lane = row["lane"]
        rule = self.rules.get(lane)
        if rule and (
                (assignment.driver, assignment.seat, assignment.operation) != (lane, lane, "credential")
                or assignment.generation != row["generation"] or assignment.caller_uid is not None
                or assignment.issued_at is not None
                or (assignment.response_limit_bytes, assignment.output_limit_bytes) != (rule.limit, rule.limit)
                or not all(re.fullmatch("[0-9a-f]{64}", token)
                           for token in (assignment.request_id, assignment.lease))):
            raise PermissionError(f"unapproved {rule.title} assignment")
        contract = self.index.routes.get(lane)
        if contract and (assignment.seat, assignment.driver, assignment.operation) != (
                lane, lane, contract.operation):
            raise PermissionError("unapproved subscription assignment")
        capacity = row.get("concurrency", bridge_capacity(lane))
        concurrent = capacity > 1
        key = (uid, assignment.lease) if concurrent else uid
        grant = self.grants.get(key)
        if (endpoint, operation) == ("control", b"G"):
            maximum = 1800 if contract else 600
            if concurrent:
                active = 0
                for other_key, (other, _) in list(self.grants.items()):
                    if isinstance(other_key, tuple) and other_key[0] == uid:
                        if now >= other.expires_at:
                            del self.grants[other_key]
                        else:
                            active += 1
                if active >= capacity:
                    raise PermissionError("lease registration rejected")
            if not now < assignment.expires_at <= now + maximum or (grant and now < grant[0].expires_at):
                record("bridge_grant_rejected", lane=lane)
                raise PermissionError("lease registration rejected")
            self.grants[key] = (assignment, False)
            return b"\x01"
        if (endpoint, operation) == ("control", b"R"):
            if grant and grant[0] == assignment:
                del self.grants[key]
            return b"\x01"
        if ((endpoint, operation) != ("key", b"K") or not grant or grant[0] != assignment
                or grant[1] or now >= assignment.expires_at):
            record("bridge_grant_rejected", lane=lane)
            raise PermissionError("lease claim rejected")
        # Consume before resolving: errors/disconnects never restore a lease.
        self.grants[key] = (assignment, True)
        item = row.get("caller_items", {}).get(str(assignment.caller_uid))
        return Claim(uid, item, assignment.expires_at)

    def transition(self, uid, endpoint, operation, assignment):
        result = self._admit(uid, endpoint, operation, assignment)
        if isinstance(result, Claim):
            return self._resolve([result])
        return result

    def _resolve(self, claims):
        first = claims[0]
        row = self.rows[first.uid]
        if first.item is not None:
            from adapters import caller_ref
            row = dict(row, binding=caller_ref(row["binding"], first.item)[0])
        now = monotonic()
        expires = min(now + 5, min(claim.expires for claim in claims))
        if now >= expires:
            raise TimeoutError()
        value, bootstrap = self.resolve(row, expires)
        if monotonic() >= expires:
            raise TimeoutError()
        lane = row["lane"]
        try:
            value = self.shapes[first.uid].validate(value, row, bootstrap)
        except ValueError:
            if row.get("credential_format") in self.index.formats and isinstance(value, str):
                return pack("!I", 0)
            record("bridge_credential_rejected", lane=lane)
            raise PermissionError("credential unavailable")
        value = value.encode("utf-8")
        return pack("!I", len(value)) + value

    def _start(self, channel, endpoint):
        deadline = monotonic() + 1
        try:
            uid = self.peer.authenticate(channel)
            record("bridge_peer_verified", lane=self.rows[uid]["lane"])
            return _Request(uid, endpoint, deadline)
        except PeerRejected as error:
            record("bridge_peer_failed", code=error.code, error=error)
        except _REQUEST_ERRORS as error:
            record("bridge_peer_failed", error=error)
        return None

    def _receive(self, channel, request, *, blocking=False):
        lane = self.rows[request.uid]["lane"]
        try:
            frame = request.read(channel, blocking=blocking)
            assignment = _assignment(frame)
            if monotonic() >= request.deadline:
                raise TimeoutError()
        except BlockingIOError:
            return request
        except _REQUEST_ERRORS as error:
            record("bridge_request_failed", lane=lane, error=error)
            return None
        try:
            result = self._admit(request.uid, request.endpoint, bytes(frame[:1]), assignment)
        except _REQUEST_ERRORS:
            return None
        if isinstance(result, Claim):
            return result
        self._send(channel, result, lane)
        return None

    def _send(self, channel, result, lane, claim=None):
        try:
            seconds = 1 if claim is None else min(1, claim.expires - monotonic())
            if seconds <= 0:
                raise TimeoutError()
            channel.settimeout(seconds)
            channel.sendall(result)
            channel.shutdown(socket.SHUT_WR)
            if claim is not None:
                record("bridge_key_sent", lane=lane)
        except OSError as error:
            stage = "bridge_control_send_failed" if claim is None else "bridge_key_send_failed"
            record(stage, lane=lane, error=error)

    def handle(self, channel, endpoint):
        with channel:
            request = self._start(channel, endpoint)
            if request is None:
                return
            claim = self._receive(channel, request, blocking=True)
            if isinstance(claim, Claim):
                self._reply_to_claims([(channel, claim)])

    def _reply_to_claims(self, group):
        now = monotonic()
        live = [(channel, claim) for channel, claim in group if now < claim.expires]
        if not live:
            return
        try:
            frame = self._resolve([claim for _, claim in live])
        except _REQUEST_ERRORS:
            # EOF is the same refusal for the entire group.
            return
        lane = self.rows[live[0][1].uid]["lane"]
        for channel, claim in live:
            self._send(channel, frame, lane, claim)

    def _read_ready(self, selector, waiting, key):
        if key.data is None:
            channel = key.fileobj
            request = waiting[channel]
        else:
            try:
                channel, _ = key.fileobj.accept()
            except (BlockingIOError, ConnectionAbortedError):
                return None
            channel.setblocking(False)
            request = self._start(channel, key.data)
            if request is None or sum(r.uid == request.uid for r in waiting.values()) >= MAX_WAITING_PER_UID:
                channel.close()
                return None

        result = self._receive(channel, request)
        if isinstance(result, _Request):
            if channel not in waiting:
                waiting[channel] = request
                selector.register(channel, EVENT_READ)
            return None
        if channel in waiting:
            selector.unregister(channel)
            del waiting[channel]
        if isinstance(result, Claim):
            return channel, result
        channel.close()
        return None

    def serve(self, control_listener, key_listener):
        waiting = {}
        pending = {}
        with PollSelector() as selector:
            for listener, endpoint in ((control_listener, "control"), (key_listener, "key")):
                listener.setblocking(False)
                selector.register(listener, EVENT_READ, endpoint)
            try:
                while True:
                    now = monotonic()
                    for channel, request in list(waiting.items()):
                        if now >= request.deadline:
                            selector.unregister(channel)
                            del waiting[channel]
                            channel.close()
                    timeout = min((r.deadline - now for r in waiting.values()), default=None)
                    ready = selector.select(timeout)
                    # Bound collection even if a listener stays continuously readable.
                    until = monotonic() + 0.01
                    for _ in range(64):
                        for key, _ in ready:
                            result = self._read_ready(selector, waiting, key)
                            if result is not None:
                                channel, claim = result
                                pending.setdefault((claim.uid, claim.item), []).append(result)
                                until = min(until, claim.expires)
                            if monotonic() >= until:
                                break
                        if not ready or monotonic() >= until:
                            break
                        ready = selector.select(0)

                    # Claims arriving during a read require a fresh read.
                    paused = monotonic()
                    while pending:
                        group = pending.pop(next(iter(pending)))
                        try:
                            self._reply_to_claims(group)
                        finally:
                            for channel, _ in group:
                                channel.close()
                    # Peers may have sent their requests while this loop could not read them.
                    paused = monotonic() - paused
                    for request in waiting.values():
                        request.deadline += paused
            finally:
                for channel in waiting:
                    channel.close()
                for group in pending.values():
                    for channel, _ in group:
                        channel.close()
