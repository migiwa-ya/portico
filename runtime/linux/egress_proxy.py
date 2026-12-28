"""Socket-activated CONNECT relay with token and dedicated listeners."""

import asyncio
from collections import defaultdict
from dataclasses import dataclass
from ipaddress import ip_address
from itertools import zip_longest
import json
import re
import secrets
import socket
import time
from uuid import UUID

from lanes.api.http_transport import _public_address
from portico.managed import dns_labels
from .diagnostics import record
from .egress_dns import MAX_CANDIDATES, Resolver, endpoint, family, read_exact
from .identity import peer_uid

HTTPS_PORT = 443
CONNECT_HEADER = b"Portico-Connect-Token"
CONNECT_LIMIT, CONTROL_LIMIT = 512, 1024
CONNECTS, CONTROLS = 16, 4
APPROVALS, TOKENS = 256, 128
APPROVAL_SECONDS, TOKEN_SECONDS = 21_600, 600
HEADER_SECONDS, DNS_SECONDS, DIAL_SECONDS, TLS_SECONDS, IDLE_SECONDS = 5, 5, 5, 5, 30
TLS_LIMIT, TLS_RECORDS = 32_768, 32
RELAY_LIMIT = 32 * 1024 * 1024
TOKEN = re.compile(r"[0-9a-f]{64}")
HTTP_OK = b"HTTP/1.1 200 Connection Established\r\n\r\n"
HTTP_DENIED = b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"


def approved_hostname(host, policy):
    if type(host) is not str or not host.isascii() or host != host.lower():
        raise ValueError("invalid CONNECT hostname")
    parts = tuple(dns_labels(host))
    if len(parts) != policy.labels + len(policy.suffix) or parts[policy.labels:] != policy.suffix:
        raise ValueError("invalid CONNECT origin")
    return host


def _json_object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate control field")
    return data


class FrameReader:
    def __init__(self, channel):
        self.channel = channel
        self.pending = b""

    async def read(self, separator, limit):
        loop = asyncio.get_running_loop()
        while True:
            frame, marker, remainder = self.pending.partition(separator)
            if marker:
                self.pending = remainder
                return frame
            if len(self.pending) == limit:
                raise ValueError("input limit")
            data = await loop.sock_recv(self.channel, limit - len(self.pending))
            if not data:
                raise EOFError
            self.pending += data


@dataclass(eq=False)
class Grant:
    session_id: str
    name: str
    expires: float
    owner: object
    mismatched: bool = False


class ApprovalMissing(ValueError):
    pass


class Permissions:
    def __init__(self, policy, clock):
        self.policy = policy
        self.clock = clock
        self.approvals = {}
        self.tokens = {}
        self.tunnels = defaultdict(set)

    def revoke(self, token):
        grant = self.tokens.pop(token, None)
        for task in self.tunnels.pop(grant, ()):
            task.cancel()

    def revoke_session(self, session_id):
        self.approvals.pop(session_id, None)
        for token, grant in list(self.tokens.items()):
            if grant.session_id == session_id:
                self.revoke(token)

    def disconnect(self, owner):
        for token, grant in list(self.tokens.items()):
            if grant.owner is owner:
                self.finish(token, grant)

    def finish(self, token, grant):
        if grant.mismatched:
            self.revoke_session(grant.session_id)
        else:
            self.revoke(token)

    def prune(self, now):
        for token, grant in list(self.tokens.items()):
            if grant.expires <= now:
                self.finish(token, grant)
        for session, (_, expires) in list(self.approvals.items()):
            if expires <= now:
                del self.approvals[session]

    def control(self, owner, message):
        if type(message) is not dict:
            raise ValueError("invalid control request")
        op = message.get("op")
        now = self.clock()
        self.prune(now)
        if op == "revoke_token" and message.keys() == {"op", "token"}:
            token = message["token"]
            if type(token) is not str or not TOKEN.fullmatch(token):
                raise ValueError("invalid token")
            grant = self.tokens.get(token)
            if grant is not None:
                if grant.owner is not owner:
                    raise ValueError("invalid token owner")
                self.finish(token, grant)
                if grant.mismatched:
                    return {"mismatch": True}
            return {}
        session = message.get("session_id")
        if type(session) is not str or len(session) != 36 or str(UUID(session)) != session:
            raise ValueError("invalid session ID")
        if op == "revoke_session" and message.keys() == {"op", "session_id"}:
            self.revoke_session(session)
            return {}
        expires = message.get("expires")
        maximum = APPROVAL_SECONDS if op == "approve" else TOKEN_SECONDS
        if type(expires) not in (float, int) or not now < expires <= now + maximum:
            raise ValueError("invalid expiry")
        if op == "approve" and message.keys() == {"op", "session_id", "name", "expires"}:
            name = approved_hostname(message["name"], self.policy)
            previous = self.approvals.get(session)
            if previous is None and len(self.approvals) >= APPROVALS:
                raise ValueError("approval limit")
            if previous is not None and (name != previous[0] or expires < previous[1]):
                self.revoke_session(session)
            self.approvals[session] = name, expires
            return {}
        if op == "issue_token" and message.keys() == {"op", "session_id", "expires"}:
            if session not in self.approvals:
                raise ApprovalMissing()
            if len(self.tokens) >= TOKENS:
                raise ValueError("no token capacity")
            name, approved_until = self.approvals[session]
            token = secrets.token_hex(32)
            if token in self.tokens:
                raise ValueError("token collision")
            expires = min(expires, approved_until)
            self.tokens[token] = Grant(session, name, expires, owner)
            return {"token": token, "expires": expires}
        raise ValueError("invalid control operation")

    def authorize(self, name, token):
        grant = self.tokens.get(token)
        if grant is None or grant.mismatched or grant.expires <= self.clock():
            raise ValueError("CONNECT denied")
        if grant.name != name:
            grant.mismatched = True
            raise ValueError("CONNECT denied")
        return grant


def connect_request(frame, policy):
    line, header = frame.split(b"\r\n")
    verb, authority, version = line.split(b" ")
    host, port = authority.decode("ascii").split(":")
    name, separator, value = header.partition(b": ")
    if (verb != b"CONNECT" or version != b"HTTP/1.1" or port != str(HTTPS_PORT)
            or name.lower() != CONNECT_HEADER.lower() or not separator):
        raise ValueError("invalid CONNECT")
    token = value.decode("ascii")
    if not TOKEN.fullmatch(token):
        raise ValueError("invalid CONNECT token")
    return approved_hostname(host, policy), token


class TLSFields:
    def __init__(self, data):
        self.data = data
        self.offset = 0

    def take(self, size):
        end = self.offset + size
        if end > len(self.data):
            raise ValueError("short TLS field")
        result = self.data[self.offset:end]
        self.offset = end
        return result

    def number(self, size):
        return int.from_bytes(self.take(size), "big")

    def vector(self, size):
        return self.take(self.number(size))

    def done(self):
        return self.offset == len(self.data)


def check_hello(body, name):
    hello = TLSFields(body)
    version = hello.take(2)
    hello.take(32)
    session, ciphers, compression = hello.vector(1), hello.vector(2), hello.vector(1)
    if (version not in (b"\x03\x01", b"\x03\x02", b"\x03\x03") or len(session) > 32
            or not ciphers or len(ciphers) % 2 or not compression or 0 not in compression):
        raise ValueError("invalid TLS hello")
    extensions = TLSFields(hello.vector(2))
    seen = set()
    while not extensions.done():
        kind = extensions.number(2)
        value = extensions.vector(2)
        if kind in seen or kind in (0xFE0D, 0xFFCE):
            raise ValueError("invalid TLS extension")
        seen.add(kind)
        if kind == 0:
            sni = TLSFields(value)
            names = TLSFields(sni.vector(2))
            if (names.number(1) != 0 or names.vector(2) != name.encode("ascii")
                    or not names.done() or not sni.done()):
                raise ValueError("invalid TLS server name")
    if 0 not in seen or not hello.done():
        raise ValueError("missing TLS server name")


async def client_hello(channel, name):
    wire, handshake = bytearray(), bytearray()
    for _ in range(TLS_RECORDS):
        header = await read_exact(channel, 5)
        size = int.from_bytes(header[3:], "big")
        if (header[:2] != b"\x16\x03" or not 1 <= header[2] <= 3
                or not 1 <= size <= 16_384 or len(wire) + 5 + size > TLS_LIMIT):
            raise ValueError("invalid TLS record")
        data = await read_exact(channel, size)
        wire.extend(header)
        wire.extend(data)
        handshake.extend(data)
        if len(handshake) >= 4:
            length = 4 + int.from_bytes(handshake[1:4], "big")
            if handshake[0] != 1 or length > TLS_LIMIT or len(handshake) > length:
                raise ValueError("invalid TLS handshake")
            if len(handshake) == length:
                check_hello(bytes(handshake[4:]), name)
                return wire
    raise ValueError("TLS record limit")


async def dial(addresses):
    loop = asyncio.get_running_loop()
    ipv6 = (ip for ip in addresses if ip.version == 6)
    ipv4 = (ip for ip in addresses if ip.version == 4)
    for pair in zip_longest(ipv6, ipv4):
        for address in pair:
            if address is None:
                continue
            try:
                channel = socket.socket(family(address), socket.SOCK_STREAM)
            except OSError:
                continue
            try:
                channel.setblocking(False)
                async with asyncio.timeout(0.75):
                    await loop.sock_connect(channel, endpoint(address, HTTPS_PORT))
                return channel
            except OSError:
                channel.close()
            except BaseException:
                channel.close()
                raise
    raise OSError("upstream connection failed")


async def relay(client, upstream, initial):
    loop = asyncio.get_running_loop()
    remaining = RELAY_LIMIT - len(initial)
    write = loop.sock_sendall
    async with asyncio.timeout(IDLE_SECONDS) as idle:
        await write(upstream, initial)
        idle.reschedule(loop.time() + IDLE_SECONDS)

        async def pump(source, destination):
            nonlocal remaining
            while remaining > 0:
                data = await loop.sock_recv(source, min(65_536, remaining))
                if not data:
                    destination.shutdown(socket.SHUT_WR)
                    return
                data = data[:remaining]
                remaining -= len(data)
                await write(destination, data)
                idle.reschedule(loop.time() + IDLE_SECONDS)
                await asyncio.sleep(0)
            # Leave both pumps and close the tunnel when the shared budget runs out.
            raise ValueError("relay byte limit")

        async with asyncio.TaskGroup() as group:
            group.create_task(pump(client, upstream))
            group.create_task(pump(upstream, client))


class Proxy:
    def __init__(self, lane_uid, resolvers, fixed_addresses, *, policy=None, authorize_connect=None, resolver=None, connector=dial,
                 clock=time.monotonic, event_prefix="egress_"):
        self.event_prefix = event_prefix
        self.lane_uid = lane_uid
        if (policy is None) == (authorize_connect is None):
            raise ValueError("expected one CONNECT policy")
        self.permissions = Permissions(policy, clock) if policy is not None else None
        self.authorize_connect = authorize_connect
        self.resolve = resolver or Resolver(resolvers).resolve
        self.connect = connector
        self.fixed = frozenset(ip_address(value) for value in fixed_addresses)
        self.handlers = set()

    def event(self, kind):
        record(self.event_prefix + kind, count=1)

    async def serve(self, tcp, control=None):
        if (control is None) != (self.permissions is None):
            raise ValueError("unexpected control listener configuration")
        tcp.setblocking(False)
        try:
            async with asyncio.TaskGroup() as group:
                if control is None:
                    group.create_task(self._accept(tcp, self._direct_tunnel, CONNECTS))
                else:
                    control.setblocking(False)
                    group.create_task(self._accept(tcp, self._tunnel, CONNECTS))
                    group.create_task(self._accept(control, self._control, CONTROLS))
        finally:
            for task in self.handlers:
                task.cancel()
            await asyncio.gather(*self.handlers, return_exceptions=True)

    async def _accept(self, listener, handler, limit):
        loop = asyncio.get_running_loop()
        active = set()

        def closed(task, channel):
            channel.close()
            active.discard(task)
            self.handlers.discard(task)

        while True:
            channel, _ = await loop.sock_accept(listener)
            if len(active) >= limit:
                channel.close()
                self.event("capacity")
            else:
                task = asyncio.create_task(self._handle(handler, channel))
                active.add(task)
                self.handlers.add(task)
                task.add_done_callback(lambda finished, client=channel: closed(finished, client))
            # A backlog of already-ready accepts must not starve existing tasks.
            await asyncio.sleep(0)

    async def _handle(self, handler, channel):
        with channel:
            try:
                await handler(channel)
            except asyncio.CancelledError:
                self.event("cancelled")
                raise
            except Exception:
                self.event("connection_closed")

    async def _control(self, channel):
        if peer_uid(channel) != self.lane_uid:
            self.event("control_denied")
            return
        peer = object()
        reader = FrameReader(channel)
        send = asyncio.get_running_loop().sock_sendall
        try:
            while True:
                async with asyncio.timeout(APPROVAL_SECONDS):
                    frame = await reader.read(b"\n", CONTROL_LIMIT)
                try:
                    message = json.loads(frame.decode("ascii"), object_pairs_hook=_json_object)
                    reply = {"ok": True, **self.permissions.control(peer, message)}
                except ApprovalMissing:
                    reply = {"ok": False, "missing": True}
                except (ValueError, RecursionError):
                    self.event("control_denied")
                    reply = {"ok": False}
                async with asyncio.timeout(HEADER_SECONDS):
                    await send(channel, json.dumps(reply, separators=(",", ":")).encode("ascii") + b"\n")
        except EOFError:
            pass
        finally:
            self.permissions.disconnect(peer)

    async def _addresses(self, name):
        async with asyncio.timeout(DNS_SECONDS):
            return tuple(await self.resolve(name))

    def _check_addresses(self, addresses):
        if not 1 <= len(addresses) <= MAX_CANDIDATES or any(
                not _public_address(ip) or ip in self.fixed for ip in addresses):
            raise ValueError("invalid upstream address")

    async def _upstream(self, name):
        addresses = await self._addresses(name)
        self._check_addresses(addresses)
        async with asyncio.timeout(DIAL_SECONDS):
            return await self.connect(addresses)

    async def _tunnel(self, client):
        reader = FrameReader(client)
        send = asyncio.get_running_loop().sock_sendall
        phase = "connect_denied"
        granted = False
        try:
            async with asyncio.timeout(HEADER_SECONDS):
                frame = await reader.read(b"\r\n\r\n", CONNECT_LIMIT)
                if reader.pending:
                    raise ValueError("unexpected CONNECT body")
                name, token = connect_request(frame, self.permissions.policy)
                grant = self.permissions.authorize(name, token)
            task = asyncio.current_task()
            self.permissions.tunnels[grant].add(task)
            try:
                async with asyncio.timeout(grant.expires - self.permissions.clock()):
                    phase = "dns_failed"
                    addresses = await self._addresses(name)
                    phase = "address_denied"
                    self._check_addresses(addresses)
                    self.permissions.authorize(name, token)
                    phase = "upstream_failed"
                    async with asyncio.timeout(DIAL_SECONDS):
                        upstream = await self.connect(addresses)
                    with upstream:
                        phase = "tls_denied"
                        async with asyncio.timeout(TLS_SECONDS):
                            self.permissions.authorize(name, token)
                            granted = True
                            await send(client, HTTP_OK)
                            initial = await client_hello(client, name)
                            self.permissions.authorize(name, token)
                        self.event("tunnel_open")
                        phase = "relay_closed"
                        await relay(client, upstream, initial)
            finally:
                tasks = self.permissions.tunnels.get(grant)
                if tasks is not None:
                    tasks.discard(task)
                    if not tasks:
                        del self.permissions.tunnels[grant]
        except Exception:
            self.event(phase)
            if not granted:
                try:
                    async with asyncio.timeout(HEADER_SECONDS):
                        await send(client, HTTP_DENIED)
                except OSError:
                    pass

    async def _direct_tunnel(self, client):
        # The dedicated listener is reachable only from the reviewed client UID.
        reader = FrameReader(client)
        send = asyncio.get_running_loop().sock_sendall
        granted = False
        try:
            async with asyncio.timeout(HEADER_SECONDS):
                name = self.authorize_connect(await reader.read(b"\r\n\r\n", CONNECT_LIMIT))
                if reader.pending:
                    raise ValueError("unexpected CONNECT body")
            async with asyncio.timeout(600):
                upstream = await self._upstream(name)
                with upstream:
                    async with asyncio.timeout(TLS_SECONDS):
                        granted = True
                        await send(client, HTTP_OK)
                        initial = await client_hello(client, name)
                    await relay(client, upstream, initial)
        except (OSError, ValueError, EOFError, TimeoutError):
            self.event("connect_failed")
            if not granted:
                async with asyncio.timeout(HEADER_SECONDS):
                    await send(client, HTTP_DENIED)
