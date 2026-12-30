"""Exercise the Linux bridge event loop with local streams on either OS."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import asdict, replace
import json
import socket
from struct import pack
from time import sleep
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.presets import using
from portico.credential_shapes import API_KEY_SHAPE
from runtime.linux import bridge
from setup.linux.tests.support import KEY, job


class BridgePollTests(TestCase):
    def setUp(self):
        self.enterContext(patch.object(bridge, "record"))
        registry = self.enterContext(using({}))
        self.enterContext(patch.dict(registry.capacities, fixture=4))
        rows = [dict(uid=uid, lane=lane, shape="chat", prefix="sk-test-", cgroup="/" + lane,
                     binding=dict(kind="file", name=lane), credential_shape=API_KEY_SHAPE)
                for uid, lane in ((420, "fixture"), (421, "other"))]
        self.resolve = Mock(return_value=(KEY, None))
        self.service = bridge.Bridge(rows, Mock(), self.resolve)
        self.control, self.stop = self.pair()
        self.key, self.notify = self.pair()
        self.queued = []

    def pair(self):
        return tuple(self.enterContext(s) for s in socket.socketpair())

    def connect(self):
        client, channel = self.pair()
        client.settimeout(0.6)
        self.queued.append(channel)
        self.notify.sendall(b"1")
        return client

    def start(self, *uids):
        self.service.peer.authenticate.side_effect = iter(uids)
        control = Mock(wraps=self.control)
        control.accept.side_effect = InterruptedError("stop")
        key = Mock(wraps=self.key)

        def accept():
            self.key.recv(1)
            return self.queued.pop(0), None

        key.accept.side_effect = accept
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        server = pool.submit(copy_context().run, self.service.serve, control, key)

        def stop():
            self.stop.sendall(b"1")
            with self.assertRaisesRegex(InterruptedError, "stop"):
                server.result(timeout=2)

        self.addCleanup(stop)

    def wire(self, assignment, **changes):
        raw = json.dumps(dict(asdict(assignment), **changes)).encode()
        return pack("!IcQ", 9 + len(raw), b"K", int(assignment.expires_at * 1_000_000_000)) + raw

    def expect_key(self, client):
        with client.makefile("rb") as stream:
            self.assertEqual(stream.read(), pack("!I", len(KEY)) + KEY.encode())

    def test_idle_partial_and_missing_eof_do_not_hold_another_uid(self):
        first = job()
        other = replace(job(), lane_id="other")
        for uid, assignment in ((420, first), (421, other)):
            self.service.transition(uid, "control", b"G", assignment)
        clients = [self.connect() for _ in range(18)]
        frame = self.wire(first)
        clients[0].sendall(frame[:2])
        clients[1].sendall(frame)
        clients[2].sendall(frame[:-1])
        bridge.send_request(clients[-1], b"K", other, 0.6)
        self.start(*([420] * 17), 421)
        self.expect_key(clients[-1])
        self.assertEqual(clients[16].recv(1), b"")
        self.assertEqual(self.resolve.call_count, 1)
        clients[0].sendall(frame[2:])
        clients[0].shutdown(socket.SHUT_WR)
        self.expect_key(clients[0])
        clients[1].settimeout(1.5)
        self.assertEqual(clients[1].recv(1), b"")
        self.assertEqual(self.resolve.call_count, 2)

    def test_large_expiries_and_extra_bytes_refuse_only_that_request(self):
        assignment = job()
        self.service.transition(420, "control", b"G", assignment)
        invalid = [self.wire(assignment, expires_at=n) for n in (10**400, 1e308, -1e308)]
        invalid.append(self.wire(assignment) + b"x")
        clients = [self.connect() for _ in range(len(invalid) + 1)]
        for client, frame in zip(clients, [*invalid, self.wire(assignment)]):
            client.sendall(frame)
            client.shutdown(socket.SHUT_WR)
        self.start(*([420] * len(clients)))
        for client in clients[:-1]:
            self.assertEqual(client.recv(1), b"")
        self.expect_key(clients[-1])
        self.resolve.assert_called_once()

    def test_only_complete_claims_share_a_read(self):
        clients = []
        for i in range(3):
            assignment = job(str(i))
            self.service.transition(420, "control", b"G", assignment)
            client = self.connect()
            client.sendall(self.wire(assignment))
            if i < 2:
                client.shutdown(socket.SHUT_WR)
            clients.append(client)

        def resolve(row, expires):
            if self.resolve.call_count == 1:
                clients[-1].shutdown(socket.SHUT_WR)
            return KEY, None

        self.resolve.side_effect = resolve
        self.start(420, 420, 420)
        for client in clients:
            self.expect_key(client)
        self.assertEqual(self.resolve.call_count, 2)

    def test_request_sent_during_a_slow_read_is_served(self):
        first = job()
        other = replace(job(), lane_id="other")
        for uid, assignment in ((420, first), (421, other)):
            self.service.transition(uid, "control", b"G", assignment)
        late = self.connect()
        reader = self.connect()
        for client in (late, reader):
            client.settimeout(3)
        reader.sendall(self.wire(first))
        reader.shutdown(socket.SHUT_WR)

        def resolve(row, expires):
            if self.resolve.call_count == 1:
                late.sendall(self.wire(other))
                late.shutdown(socket.SHUT_WR)
                sleep(1.1)
            return KEY, None

        self.resolve.side_effect = resolve
        self.start(421, 420)
        self.expect_key(reader)
        self.expect_key(late)
        self.assertEqual(self.resolve.call_count, 2)
