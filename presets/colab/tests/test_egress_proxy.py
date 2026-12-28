"""Offline tests for the Colab proxy, DNS and Linux deployment boundary."""

import asyncio
import errno
import grp
from ipaddress import ip_address
import json
import os
from pathlib import Path
import pwd
import socket
import ssl
import struct
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from setup.linux.tests import require_linux

require_linux()

from runtime.linux import activation, egress_dns as dns, egress_proxy as proxy
from setup.linux import admin
from setup.linux import install, postinstall_check, uninstall, verify_review
from presets.colab.deploy import egress_unit_names
from presets.colab import colab_policy as policy
from setup.linux.tests.install_support import FakeSystem, session_settings

NAME = "test.a.prod.r.colab.dev"
OTHER = "other.a.prod.r.colab.dev"
SESSION = str(UUID(int=1))
PUBLIC = ip_address("93.184.216.34")
PUBLIC6 = ip_address("2606:4700::1111")


def stream(family, address):
    channel = socket.socket(family, socket.SOCK_STREAM)
    try:
        channel.bind(address)
        channel.listen()
        channel.setblocking(False)
        return channel
    except BaseException:
        channel.close()
        raise


def hello(name=NAME, *, split=False, extra=b""):
    def vector(value, length):
        return len(value).to_bytes(length, "big") + value

    names = b"\0" + vector(name.encode("ascii"), 2)
    extensions = b"\0\0" + vector(vector(names, 2), 2) + extra
    body = b"\x03\x03" + b"r" * 32 + b"\0\0\x02\x13\x01\x01\0" + vector(extensions, 2)
    handshake = b"\x01" + vector(body, 3)
    pieces = (handshake[:2], handshake[2:45], handshake[45:]) if split else (handshake,)
    return b"".join(b"\x16\x03\x01" + vector(piece, 2) for piece in pieces)


def request(token, name=NAME):
    return (f"CONNECT {name}:443 HTTP/1.1\r\n".encode() + proxy.CONNECT_HEADER
            + b": " + token.encode() + b"\r\n\r\n")


class ProxyTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "control.sock")
        self.control = stream(socket.AF_UNIX, self.path)
        self.tcp = stream(socket.AF_INET, ("127.0.0.1", 0))
        self.upstream = stream(socket.AF_INET, ("127.0.0.1", 0))
        for channel in (self.control, self.tcp, self.upstream):
            self.addCleanup(channel.close)
        self.loop = asyncio.get_running_loop()
        self.logs = self.enterContext(patch.object(proxy, "record"))
        self.now = time.monotonic()
        self.resolve = AsyncMock(return_value=(PUBLIC, PUBLIC6))
        self.dial = AsyncMock(side_effect=self.fake_dial)
        self.server = self.create_proxy()
        self.task = asyncio.create_task(self.server.serve(self.tcp, self.control))
        self.addAsyncCleanup(self.shutdown)

    def create_proxy(self):
        return proxy.Proxy(os.getuid(), (), ["8.8.4.4", "2001:4860::8844"], policy=policy.colab_policy(),
                           event_prefix="colab_egress_", resolver=self.resolve, connector=self.dial, clock=lambda: self.now)

    async def shutdown(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def open(self, listener):
        channel = socket.socket(listener.family, socket.SOCK_STREAM)
        self.addCleanup(channel.close)
        channel.setblocking(False)
        await self.loop.sock_connect(channel, listener.getsockname())
        return channel

    async def fake_dial(self, addresses):
        return await self.open(self.upstream)

    async def accepted(self):
        channel, _ = await asyncio.wait_for(self.loop.sock_accept(self.upstream), 2)
        self.addCleanup(channel.close)
        return channel

    async def write(self, channel, data):
        await self.loop.sock_sendall(channel, data)

    async def read(self, channel, size):
        return await asyncio.wait_for(dns.read_exact(channel, size), 2)

    async def eof(self, channel):
        try:
            return await asyncio.wait_for(self.loop.sock_recv(channel, 4096), 2)
        except ConnectionResetError:
            # Closing a socket with unread rejected input also terminates it.
            return b""

    async def command(self, channel, op, **fields):
        await self.write(channel, json.dumps({"op": op, **fields}).encode("ascii") + b"\n")
        reader = proxy.FrameReader(channel)
        reply = await asyncio.wait_for(reader.read(b"\n", proxy.CONTROL_LIMIT), 2)
        return json.loads(reply)

    async def authorize(self, control=None):
        if control is None:
            control = await self.open(self.control)
        approve = await self.command(control, "approve", session_id=SESSION, name=NAME, expires=self.now + 60)
        self.assertEqual(approve, {"ok": True})
        issued = await self.command(control, "issue_token", session_id=SESSION, expires=self.now + 30)
        self.assertTrue(issued["ok"])
        self.assertRegex(issued["token"], r"^[0-9a-f]{64}$")
        return control, issued["token"]

    async def connect(self, token, *, name=NAME, payload=None, result=proxy.HTTP_OK):
        channel = await self.open(self.tcp)
        await self.write(channel, request(token, name) if payload is None else payload)
        self.assertEqual(await self.read(channel, len(result)), result)
        return channel

    async def test_rejected_connect_has_no_dns_or_dial(self):
        _, token = await self.authorize()
        denial = proxy.HTTP_DENIED
        for name in (OTHER, NAME.upper(), NAME + ".", "127.0.0.1", "a.prod.r.colab.dev",
                     "a.b.c.prod.r.colab.dev"):
            with self.subTest(name=name):
                await self.connect(token, name=name, result=denial)
        for invalid in (b"GET / HTTP/1.1\r\n\r\n",
                        request(token).replace(b":443", b":444"),
                        request(token).replace(b"HTTP/1.1", b"HTTP/1.0"),
                        request(token).replace(b"\r\n\r\n", b"\r\nHost: unexpected\r\n\r\n"),
                        request(token) + b"body", request(token)[:32] + b"x" * 600):
            await self.connect(token, payload=invalid, result=denial)
        await self.connect("0" * 64, result=denial)
        self.now += 31
        await self.connect(token, result=denial)
        self.resolve.assert_not_awaited()
        self.dial.assert_not_awaited()

    async def test_wrong_control_uid_and_strict_control_frame(self):
        with patch.object(proxy, "peer_uid", return_value=os.getuid() + 1):
            control = await self.open(self.control)
            self.assertEqual(await self.eof(control), b"")
        control = await self.open(self.control)
        await self.write(control, b'{"op":"revoke_session","op":"approve"}\n')
        self.assertEqual(await self.read(control, len(b'{"ok":false}\n')), b'{"ok":false}\n')
        self.assertFalse((await self.command(control, "issue_token", session_id=SESSION,
                                              expires=self.now + 1))["ok"])
        await self.write(control, b" " * proxy.CONTROL_LIMIT)
        self.assertEqual(await self.eof(control), b"")
        self.resolve.assert_not_awaited()

    async def test_fragmented_hello_and_same_token_multiple_connections(self):
        _, token = await self.authorize()
        for data in (hello(split=True), self.openssl_hello()):
            client = await self.connect(token)
            upstream = await self.accepted()
            for offset in range(0, len(data), 7):
                await self.write(client, data[offset:offset + 7])
            self.assertEqual(await self.read(upstream, len(data)), data)
            await self.write(upstream, b"reply")
            self.assertEqual(await self.read(client, 5), b"reply")
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(await self.eof(upstream), b"")
            upstream.shutdown(socket.SHUT_WR)
            self.assertEqual(await self.eof(client), b"")
        self.assertEqual(self.resolve.await_count, 2)
        self.dial.assert_awaited_with((PUBLIC, PUBLIC6))
        for args, values in self.logs.call_args_list:
            self.assertRegex(args[0], r"^colab_egress_[a-z_]+$")
            self.assertEqual(values, {"count": 1})
            self.assertNotIn(token, str(args))
            self.assertNotIn(NAME, str(args))

    @staticmethod
    def openssl_hello():
        outgoing = ssl.MemoryBIO()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client = context.wrap_bio(ssl.MemoryBIO(), outgoing, server_hostname=NAME)
        try:
            client.do_handshake()
        except ssl.SSLWantReadError:
            return outgoing.read()
        raise AssertionError("fixture unexpectedly completed TLS handshake")

    async def test_sni_mismatch_duplicates_encryption_and_input_limit_never_relay(self):
        _, token = await self.authorize()
        cases = (hello(OTHER), hello(extra=b"\0\0\0\0"), hello(extra=b"\xfe\x0d\0\0"),
                 b"\x16\x03\x01\xff\xff", b"\x16\x03\x01\0\x08\x01")
        for data in cases:
            with self.subTest(data=data[:8]):
                client = await self.connect(token)
                upstream = await self.accepted()
                await self.write(client, data)
                client.shutdown(socket.SHUT_WR)
                self.assertEqual(await self.eof(client), b"")
                self.assertEqual(await self.eof(upstream), b"")

    async def test_mixed_and_fixed_dns_results_rejected_as_a_whole(self):
        _, token = await self.authorize()
        for address in ("10.0.0.3", "127.0.0.1", "169.254.1.2", "100.64.0.1", "224.0.0.1",
                        "::1", "fe80::1", "::ffff:93.184.216.34", "64:ff9b::5db8:d822",
                        "2002:5db8:d822::1", "8.8.4.4", "2001:4860::8844"):
            self.resolve.return_value = PUBLIC, ip_address(address)
            await self.connect(token, result=proxy.HTTP_DENIED)
        self.resolve.return_value = ()
        await self.connect(token, result=proxy.HTTP_DENIED)
        self.resolve.side_effect = OSError("synthetic DNS failure")
        await self.connect(token, result=proxy.HTTP_DENIED)
        self.dial.assert_not_awaited()

    async def test_revocation_eof_session_expiry_and_restart_close_tunnels(self):
        control, token = await self.authorize()
        outsider = await self.open(self.control)
        self.assertFalse((await self.command(outsider, "revoke_token", token=token))["ok"])
        client = await self.connect(token)
        upstream = await self.accepted()
        self.assertTrue((await self.command(control, "revoke_token", token=token))["ok"])
        self.assertEqual(await self.eof(client), b"")
        self.assertEqual(await self.eof(upstream), b"")
        await self.connect(token, result=proxy.HTTP_DENIED)

        _, token = await self.authorize(control)
        client = await self.connect(token)
        upstream = await self.accepted()
        control.close()
        self.assertEqual(await self.eof(client), b"")
        self.assertEqual(await self.eof(upstream), b"")
        issued = await self.command(outsider, "issue_token", session_id=SESSION, expires=self.now + 30)
        token = issued["token"]
        client = await self.connect(token)
        upstream = await self.accepted()
        self.assertTrue((await self.command(outsider, "revoke_session", session_id=SESSION))["ok"])
        self.assertEqual(await self.eof(client), b"")
        self.assertEqual(await self.eof(upstream), b"")
        self.assertFalse((await self.command(outsider, "issue_token", session_id=SESSION,
                                             expires=self.now + 60))["ok"])

        _, token = await self.authorize(outsider)
        client = await self.connect(token)
        upstream = await self.accepted()
        await self.shutdown()
        self.assertEqual(await self.eof(client), b"")
        self.assertEqual(await self.eof(upstream), b"")
        self.server = self.create_proxy()
        self.task = asyncio.create_task(self.server.serve(self.tcp, self.control))
        await self.connect(token, result=proxy.HTTP_DENIED)
        control = await self.open(self.control)
        self.assertFalse((await self.command(control, "issue_token", session_id=SESSION,
                                              expires=self.now + 60))["ok"])

    async def test_expiry_during_dns_and_tunnel_lifetime(self):
        control, token = await self.authorize()

        async def late(name):
            self.now += 31
            return (PUBLIC,)

        self.resolve.side_effect = late
        await self.connect(token, result=proxy.HTTP_DENIED)
        self.dial.assert_not_awaited()
        self.resolve.side_effect = None
        self.server.permissions.clock = time.monotonic
        self.now = time.monotonic()
        issued = await self.command(control, "issue_token", session_id=SESSION, expires=self.now + 0.25)
        client = await self.connect(issued["token"])
        upstream = await self.accepted()
        await self.write(client, hello())
        await self.read(upstream, len(hello()))
        self.assertEqual(await self.eof(client), b"")
        self.assertEqual(await self.eof(upstream), b"")

    async def test_tls_idle_and_aggregate_byte_limits(self):
        _, token = await self.authorize()
        with patch.object(proxy, "TLS_SECONDS", 0.1):
            client = await self.connect(token)
            upstream = await self.accepted()
            self.assertEqual(await self.eof(client), b"")
            self.assertEqual(await self.eof(upstream), b"")
        with patch.object(proxy, "IDLE_SECONDS", 0.1):
            client = await self.connect(token)
            upstream = await self.accepted()
            await self.write(client, hello())
            await self.read(upstream, len(hello()))
            self.assertEqual(await self.eof(client), b"")
            self.assertEqual(await self.eof(upstream), b"")
        with patch.object(proxy, "RELAY_LIMIT", len(hello()) + 5):
            client = await self.connect(token)
            upstream = await self.accepted()
            await self.write(client, hello() + b"abc")
            self.assertEqual(await self.read(upstream, len(hello()) + 3), hello() + b"abc")
            await self.write(upstream, b"12345")
            self.assertEqual(await self.read(client, 2), b"12")
            self.assertEqual(await self.eof(client), b"")
            self.assertEqual(await self.eof(upstream), b"")

    async def test_dns_deadline_and_concurrent_connect_limit(self):
        _, token = await self.authorize()
        pending = asyncio.Event()

        async def stalled(name):
            pending.set()
            await asyncio.Event().wait()

        self.resolve.side_effect = stalled
        with patch.object(proxy, "DNS_SECONDS", 0.1):
            await self.connect(token, result=proxy.HTTP_DENIED)
        self.dial.assert_not_awaited()

        await self.shutdown()
        self.server = self.create_proxy()
        pending.clear()
        with patch.object(proxy, "CONNECTS", 1):
            self.task = asyncio.create_task(self.server.serve(self.tcp, self.control))
            control, token = await self.authorize()
            first = await self.open(self.tcp)
            await self.write(first, request(token))
            await asyncio.wait_for(pending.wait(), 2)
            rejected = await self.open(self.tcp)
            self.assertEqual(await self.eof(rejected), b"")
            await self.command(control, "revoke_token", token=token)
            self.assertEqual(await self.eof(first), b"")
        self.assertEqual(self.resolve.await_count, 2)
        self.dial.assert_not_awaited()

    async def test_numeric_dial_falls_back_without_name_resolution(self):
        original = self.loop.sock_connect
        destinations = []

        async def route_fixture(channel, address):
            destinations.append((channel.family, address))
            if channel.family == socket.AF_INET6:
                raise OSError(errno.ENETUNREACH, "no IPv6 route")
            await original(channel, self.upstream.getsockname())

        with patch.object(self.loop, "sock_connect", side_effect=route_fixture), \
             patch.object(self.loop, "getaddrinfo", side_effect=AssertionError("no name resolution")):
            async with asyncio.timeout(2):
                with await proxy.dial((PUBLIC6, PUBLIC)) as channel:
                    self.assertEqual(channel.getpeername(), self.upstream.getsockname())
        self.assertEqual(destinations, [(socket.AF_INET6, (str(PUBLIC6), 443, 0, 0)),
                                        (socket.AF_INET, (str(PUBLIC), 443))])


class ResolverTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tcp = stream(socket.AF_INET, ("127.0.0.1", 0))
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(self.tcp.getsockname())
        self.udp.setblocking(False)
        for channel in (self.tcp, self.udp):
            self.addCleanup(channel.close)
        self.loop = asyncio.get_running_loop()
        self.seen = []
        self.lookup = dns.Resolver((ip_address("127.0.0.1"),), port=self.tcp.getsockname()[1],
                                   attempt_seconds=0.25)
        self.answer = lambda name, kind, transport: (0x8180, [])
        tasks = [asyncio.create_task(self.udp_answers()), asyncio.create_task(self.tcp_answers())]
        self.addAsyncCleanup(self.stop, tasks)

    @staticmethod
    async def stop(tasks):
        for task in tasks:
            task.cancel()
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if not isinstance(result, asyncio.CancelledError):
                raise AssertionError(result)

    async def udp_answers(self):
        while True:
            query, endpoint = await self.loop.sock_recvfrom(self.udp, 2048)
            await self.loop.sock_sendto(self.udp, self.respond(query, "udp"), endpoint)

    async def tcp_answers(self):
        while True:
            channel, _ = await self.loop.sock_accept(self.tcp)
            with channel:
                length = int.from_bytes(await dns.read_exact(channel, 2), "big")
                result = self.respond(await dns.read_exact(channel, length), "tcp")
                await self.loop.sock_sendall(channel, struct.pack("!H", len(result)) + result)

    def respond(self, query, transport):
        name, offset = dns._name(query, 12)
        kind, klass = struct.unpack_from("!HH", query, offset)
        self.assertEqual(len(query), offset + 4)
        self.assertEqual(klass, 1)
        self.seen.append((name, kind, transport))
        flags, records = self.answer(name, kind, transport)
        return query[:2] + struct.pack("!5H", flags, 1, len(records), 0, 0) + query[12:] + b"".join(records)

    @staticmethod
    def record(kind, data):
        return b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 30, len(data)) + data

    async def test_truncated_udp_retries_tcp_and_queries_exact_name_for_both_families(self):
        def response(name, kind, transport):
            if kind == dns.AAAA:
                return 0x8180, []  # successful NODATA
            if transport == "udp":
                return 0x8380, []
            return 0x8180, [self.record(dns.A, PUBLIC.packed)]

        self.answer = response
        self.assertEqual(await self.lookup.resolve(NAME), (PUBLIC,))
        self.assertCountEqual(self.seen, [(NAME, dns.A, "udp"), (NAME, dns.A, "tcp"), (NAME, dns.AAAA, "udp")])

    async def test_both_families_and_bounded_cname_followup(self):
        alias = "point.synthetic.test"
        wire = b"\x05point\x09synthetic\x04test\0"

        def response(name, kind, transport):
            if kind == dns.A and name == NAME:
                return 0x8180, [self.record(dns.CNAME, wire)]
            ip = PUBLIC if kind == dns.A else PUBLIC6
            return 0x8180, [self.record(kind, ip.packed)]

        self.answer = response
        self.assertEqual(await self.lookup.resolve(NAME), (PUBLIC6, PUBLIC))
        self.assertCountEqual(self.seen, [(NAME, dns.A, "udp"), (alias, dns.A, "udp"), (NAME, dns.AAAA, "udp")])
        self.answer = lambda name, kind, transport: (0x8180, [self.record(dns.CNAME, b"\xc0\x0c")])
        with self.assertRaises(ExceptionGroup):
            await self.lookup.resolve(NAME)

    async def test_one_query_failure_and_both_empty_fail_closed(self):
        with self.assertRaises(ValueError):
            await self.lookup.resolve(NAME)
        for flags, record in ((0x8182, []), (0x8183, []), (0x8180, [self.record(dns.AAAA, b"wrong")])):
            self.answer = lambda name, kind, transport: (
                (0x8180, [self.record(dns.A, PUBLIC.packed)]) if kind == dns.A else (flags, record))
            with self.assertRaises(ExceptionGroup):
                await self.lookup.resolve(NAME)


class ActivationTests(TestCase):
    def test_tcp_descriptors_require_ipv4_tcp_listening_and_exact_address(self):
        for family, address, accepted, protocol, valid in (
                (socket.AF_INET, policy.LISTEN, 1, socket.IPPROTO_TCP, True),
                (socket.AF_INET, ("0.0.0.0", 443), 1, socket.IPPROTO_TCP, False),
                (socket.AF_INET6, ("::1", 443, 0, 0), 1, socket.IPPROTO_TCP, False),
                (socket.AF_INET, policy.LISTEN, 0, socket.IPPROTO_TCP, False),
                (socket.AF_INET, policy.LISTEN, 1, 132, False)):
            with self.subTest(address=address, accepted=accepted, protocol=protocol):
                channel = Mock(family=family, type=socket.SOCK_STREAM)
                channel.getsockname.return_value = address
                channel.getsockopt.side_effect = lambda _, option: {
                    socket.SO_ACCEPTCONN: accepted, socket.SO_PROTOCOL: protocol,
                }[option]
                env = dict(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1", LISTEN_FDNAMES=policy.CONNECT_FD)
                with patch.dict(os.environ, env), patch.object(os, "set_inheritable"), \
                     patch.object(activation.socket, "socket", return_value=channel):
                    if valid:
                        self.assertEqual(activation.listeners({policy.CONNECT_FD: policy.LISTEN}),
                                         {policy.CONNECT_FD: channel})
                    else:
                        with self.assertRaises(OSError):
                            activation.listeners({policy.CONNECT_FD: policy.LISTEN})
                        channel.close.assert_called_once()


def egress_settings(directory):
    value = session_settings(directory)
    value["colab_egress"] = {"user": "portico_egress", "uid": 62981,
                             "resolvers": ["192.0.2.53", "2001:db8::53"]}
    value["lane_addresses"]["colaboratory.googleapis.com:443"] += ["2001:db8::100"]
    value["lane_addresses"]["oauth2.googleapis.com:443"] += ["2001:db8::101"]
    return value


class DeploymentTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.value = egress_settings(self.base)
        self.root = Path(self.value["root"])
        self.label = self.value["label"]
        self.tcp, self.control, self.service = egress_unit_names(self.label)

    def test_nft_boundary_and_old_other_lane_rules(self):
        legacy = dict(self.value)
        del legacy["colab_egress"]
        before = verify_review.approved_files(legacy)
        after = verify_review.approved_files(self.value)
        self.assertFalse(set(before) & {policy.CONFIG, *("systemd/" + name for name in
                                                      (self.tcp, self.control, self.service))})
        old, new = [files["portico.nft"][1].decode().splitlines() for files in (before, after)]
        lane = [line.strip() for line in new if "meta skuid 63003" in line]
        self.assertIn('meta skuid 63003 oifname "lo" ip daddr 127.0.0.1 tcp dport 443 accept', lane)
        self.assertTrue(any("ip daddr { 192.0.2.100 } tcp dport 443 accept" in line for line in lane))
        self.assertTrue(any("ip6 daddr { 2001:db8::100 } tcp dport 443 accept" in line for line in lane))
        self.assertTrue(any("ip daddr { 192.0.2.101 } tcp dport 443 accept" in line for line in lane))
        self.assertTrue(any("ip6 daddr { 2001:db8::101 } tcp dport 443 accept" in line for line in lane))
        self.assertEqual(lane[-1], "meta skuid 63003 drop")
        self.assertEqual(len(lane), 6)
        unchanged = lambda rules: [line for line in rules if "meta skuid" in line
                                   and not any(f"meta skuid {uid} " in line for uid in (63003, 62981))]
        self.assertEqual(unchanged(old), unchanged(new))
        output = [line.strip() for line in new if "meta skuid 62981 " in line]
        for family, address in (("ip", "192.0.2.53"), ("ip6", "2001:db8::53")):
            for protocol in ("udp", "tcp"):
                self.assertIn(f"meta skuid 62981 {family} daddr {{ {address} }} {protocol} dport 53 accept", output)
        self.assertIn('meta skuid 62981 oifname "lo" ip saddr 127.0.0.1 ip daddr 127.0.0.1 '
                      "tcp sport 443 ct direction reply ct state established accept", output[:7])
        self.assertIn("meta skuid 62981 fib daddr type local drop", output[:8])
        self.assertIn("meta skuid 62981 ip6 daddr != 2000::/3 drop", output[:8])
        for network in ("127.0.0.0/8", "10.0.0.0/8", "192.0.2.0/24", "2001:db8::/32", "2002::/16"):
            self.assertTrue(any(network in line and line.endswith(" drop") for line in output[:-2]))
        self.assertEqual(output[-2:], ["meta skuid 62981 tcp dport 443 accept", "meta skuid 62981 drop"])
        self.assertIn('    iifname != "lo" ip daddr 127.0.0.1 tcp dport 443 drop', new)
        rendered = "\n".join(new)
        numeric = rendered.replace("fib daddr type local", "fib daddr type 2").replace(
            "ct direction reply ct state established", "ct direction 1 ct state 0x2")
        self.assertEqual(verify_review.canonical_nft(rendered), verify_review.canonical_nft(numeric))

    def test_review_units_uses_private_account_and_refuses_bad_configuration(self):
        files = verify_review.approved_files(self.value)
        config = json.loads(files[policy.CONFIG][1])
        self.assertCountEqual(config["fixed_addresses"], ["192.0.2.100", "192.0.2.101",
                                                         "2001:db8::100", "2001:db8::101"])
        self.assertNotIn("colab-gpu", json.loads(files["enabled-lanes.json"][1]))
        tcp, control, service = (files["systemd/" + unit][1].decode() for unit in
                                 (self.tcp, self.control, self.service))
        self.assertIn("ListenStream=127.0.0.1:443\nAccept=no\n", tcp)
        self.assertIn(f"ListenStream={policy.control_path(self.root)}\nSocketUser=root\nSocketGroup=63003\n"
                      "SocketMode=0660\n", control)
        self.assertIn("Accept=no\n", control)
        for content in (tcp, control, service):
            for dependency in ("Requires", "After", "BindsTo"):
                self.assertIn(f"{dependency}={self.label}-nftables.service\n", content)
        for required in ("User=portico_egress\nGroup=portico_egress\n", "Type=notify\n",
                         " -I -B ", "ProtectSystem=strict", "ProtectProc=invisible",
                         "CapabilityBoundingSet=\nAmbientCapabilities=\n", "InaccessiblePaths="):
            self.assertIn(required, service)
        for forbidden in ("LoadCredential=", "SupplementaryGroups="):
            self.assertNotIn(forbidden, service)
        for invalid in (None, {**self.value["colab_egress"], "uid": self.value["callers"]["default"]["gid"]},
                        {**self.value["colab_egress"], "uid": self.value["bridge_gid"]},
                        {**self.value["colab_egress"], "user": self.value["bridge_group"]},
                        {**self.value["colab_egress"], "resolvers": ["resolver.example"]},
                        {**self.value["colab_egress"], "resolvers": ["fe80::1%eth0"]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                verify_review.approved_files({**self.value, "colab_egress": invalid})

    def test_accounts_verification_disallows_proxy_bridge_group_membership(self):
        accounts = dict(admin.accounts(self.value))
        bridge_group, bridge_gid = self.value["bridge_group"], self.value["bridge_gid"]
        members = admin.bridge_members(self.value)
        group = lambda name: grp.struct_group((name, "x", bridge_gid, sorted(members))) if name == bridge_group \
            else grp.struct_group((name, "x", accounts[name], []))
        account = lambda name: pwd.struct_passwd((name, "x", accounts[name], accounts[name],
                                                  "", "/nonexistent", admin.NOLOGIN))
        caller = SimpleNamespace(pw_name="caller", pw_gid=1000)
        by_uid = {uid: account(name) for name, uid in accounts.items()}
        by_gid = {uid: group(name) for name, uid in accounts.items()}
        with patch.object(admin.grp, "getgrnam", side_effect=group), \
             patch.object(admin.grp, "getgrgid", side_effect=by_gid.__getitem__), \
             patch.object(admin.pwd, "getpwnam", side_effect=account), \
             patch.object(admin.pwd, "getpwall", return_value=[*by_uid.values(), caller]), \
             patch.object(admin.pwd, "getpwuid", side_effect={**by_uid, 1000: caller}.__getitem__), \
             patch.object(os, "getgrouplist", side_effect=lambda name, gid: [gid, bridge_gid]
                          if name in members else [gid]):
            admin.verify_accounts(self.value)
            members.add(self.value["colab_egress"]["user"])
            with self.assertRaises(ValueError):
                admin.verify_accounts(self.value)

    def test_build_install_rollback_and_uninstall_proxy(self):
        stage = self.base / "stage"
        approved = verify_review.build(self.value, None, None, stage)
        system = FakeSystem(self.base)
        system.fail = lambda args: args == (admin.SYSTEMCTL, "start", self.service)
        with system.context(), patch.object(install, "bootstrap_files",
                                            side_effect=lambda *_: {lane: b"synthetic" for lane in self.value["accounts"]}):
            with self.assertRaises(subprocess.CalledProcessError):
                install.install(stage, approved, self.base / "bootstrap")
            self.assertFalse(system.users or system.groups or system.active or system.enabled)
            self.assertEqual(list(system.units.iterdir()), [])
            system.fail = lambda args: False
            system.commands.clear()
            install.install(stage, approved, self.base / "bootstrap")
            created = next(args for args in system.commands if
                           args[0].endswith("/useradd") and args[-1] == "portico_egress")
            self.assertNotIn("--groups", created)
            self.assertIn(admin.NOLOGIN, created)
            relevant = [args[-1] for args in system.commands
                        if args[0] == admin.SYSTEMCTL and args[1] in {"start", "enable"}]
            self.assertLess(relevant.index(self.label + "-nftables.service"), relevant.index(self.control))
            self.assertLess(relevant.index(self.label + "-bridge.service"), relevant.index(self.control))
            self.assertLess(relevant.index(self.tcp), relevant.index(self.service))
            self.assertLess(relevant.index(self.service), relevant.index(self.label + "-sweep-colab-gpu.socket"))
            manifest = verify_review.installed(self.root, approved, live=False)
            targets, remove = uninstall.plan(self.root, manifest)
            self.assertIn("user portico_egress", targets)
            self.assertIn("group portico_egress", targets)
            remove()
            self.assertFalse(system.users or system.groups or system.active or system.enabled)
            self.assertEqual([path.name for path in self.root.iterdir()], ["state"])

    def test_postinstall_detects_invalid_listener_or_missing_config(self):
        files = verify_review.approved_files(self.value)
        self.root.mkdir()
        runtime = json.loads(files["lane-runtime.json"][1])
        config = self.root / policy.CONFIG
        system = FakeSystem(self.base)
        system.write_file(config, files[policy.CONFIG][1], 0o444)
        report, registered = Mock(), Mock(return_value=True)
        identity = self.value["colab_egress"]
        properties = {(self.tcp, "Listen"): "127.0.0.1:443 (Stream)",
                      (self.control, "Listen"): f"{policy.control_path(self.root)} (Stream)",
                      (self.service, "User"): identity["user"], (self.service, "Group"): identity["user"]}
        with system.context(), patch.object(admin, "socket_metadata") as metadata, \
             patch.object(admin.pwd, "getpwnam", return_value=SimpleNamespace(pw_uid=identity["uid"],
                                                                            pw_gid=identity["uid"])), \
             patch.object(postinstall_check, "unit_active", return_value=True), \
             patch.object(postinstall_check, "unit_property", side_effect=lambda *args: properties[args]):
            result = postinstall_check.check_sections(self.root, runtime, report, access=lambda *_: False,
                                                     registered=registered)
            self.assertEqual(result, 0)
            metadata.assert_called_once_with(policy.control_path(self.root), 63003)
            report.assert_called_once_with("colab-egress PASS")
            properties[self.tcp, "Listen"] = "0.0.0.0:443 (Stream)"
            result = postinstall_check.check_sections(self.root, runtime, report, access=lambda *_: False,
                                                     registered=registered)
            self.assertEqual(result, 1)
            report.assert_called_with("colab-egress FAIL")
            config.unlink()
            (self.root / "systemd").mkdir()
            (self.root / "systemd" / self.tcp).touch()
            self.assertEqual(postinstall_check.check_sections(self.root, runtime, report, access=lambda *_: False,
                                                            registered=registered), 1)
