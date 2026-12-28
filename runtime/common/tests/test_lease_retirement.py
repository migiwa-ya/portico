from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from queue import Queue
import socket
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import Mock, patch

from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.worker_exchange import WorkerAssignment
from runtime.common import bridge_control
from runtime.common.worker_process import WorkerProcess
from runtime.common.worker_supervisor import WorkerSupervisor
from runtime.linux.bridge import control as linux_control, send_request
from runtime.mac.lane_entry import _control as mac_control


class LeaseRetirementTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.child = Mock()
        self.child.wait.return_value = -9
        self.spawn = Mock(return_value=self.child)
        self.observe = Mock()
        self.result = object()
        exchange = patch("runtime.common.worker_supervisor.exchange_with_worker", return_value=self.result)
        exchange.start()
        self.addCleanup(exchange.stop)
        self.job = WorkerAssignment("generation", "request", "lane", "driver", "chat.generate", "seat",
                                    monotonic() + 20, 1024, 1024, "lease")

    def supervisor(self, revoke):
        process = WorkerProcess(self.directory, self.spawn, revoke)
        return WorkerSupervisor({"lane": 420}, process.launch, observe=self.observe)

    def exchange(self, supervisor, assignment=None):
        job = assignment or self.job
        return supervisor.exchange(job, {}, Deadline(job.expires_at))

    def unavailable(self, supervisor):
        with self.assertRaises(ProviderFailure) as failure:
            self.exchange(supervisor)
        self.assertIs(failure.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)

    def test_revoke_timeout_is_retried_without_cooling_slot(self):
        exchange = Mock(side_effect=[TimeoutError(), None, None])
        supervisor = self.supervisor(lambda job: bridge_control.control_request(exchange, b"R", job))
        with patch.object(bridge_control, "sleep"):
            self.assertIs(self.exchange(supervisor), self.result)
            self.assertEqual(exchange.call_count, 2)
            self.assertIs(self.exchange(supervisor), self.result)
        self.assertEqual(exchange.call_count, 3)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertNotIn("supervisor_slot_cooling", [call.args[0] for call in self.observe.call_args_list])

    def test_revoke_budget_and_slot_recovery_at_lease_expiry(self):
        start = self.job.expires_at + 1
        now = start
        budgets = []

        def advance(seconds):
            nonlocal now
            now += seconds

        def time_out(remaining):
            seconds = remaining()
            budgets.append(seconds)
            advance(seconds)
            raise TimeoutError()

        def revoke(job):
            if job is self.job:
                bridge_control.control_request(time_out, b"R", job)

        supervisor = self.supervisor(revoke)
        with patch.object(bridge_control, "monotonic", side_effect=lambda: now), \
                patch.object(bridge_control, "sleep", side_effect=advance), \
                patch("runtime.common.worker_supervisor.monotonic", return_value=self.job.expires_at - 1):
            self.unavailable(supervisor)
            self.assertAlmostEqual(now, start + 30)
            self.assertEqual([round(seconds, 6) for seconds in budgets], [8, 8, 8, 5.7])
            self.assertEqual(list(Path(self.directory).iterdir()), [])
            self.unavailable(supervisor)
            self.assertEqual(self.spawn.call_count, 1)
            self.observe.assert_any_call("supervisor_slot_cooling", lane="lane",
                                         details=f"until={self.job.expires_at:.6f}")
        next_job = replace(self.job, expires_at=self.job.expires_at + 10, lease="next")
        with patch("runtime.common.worker_supervisor.monotonic", return_value=self.job.expires_at):
            self.assertIs(self.exchange(supervisor, next_job), self.result)
        self.observe.assert_any_call("supervisor_slot_recovered", lane="lane")

    def test_failed_stream_revoke_cools_only_its_slot(self):
        from portico.passthrough import Route

        route = Route("stream", "sample.stream", "https://example.invalid/events", "/events", frozenset(), 64, "bearer")
        with patch("runtime.common.worker_supervisor.ROUTES", {route.lane: route}):
            self.check_revoke(route.lane)

    def check_revoke(self, lane):
        first = replace(self.job, lane_id=lane)
        second = replace(first, lease="other")
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        def time_out(remaining):
            advance(remaining())
            raise TimeoutError()

        control = Mock(side_effect=time_out)
        process = WorkerProcess(self.directory, self.spawn,
                                lambda job: bridge_control.control_request(
                                    control if job == first else Mock(), b"R", job))
        supervisor = WorkerSupervisor({lane: 420}, process.launch, observe=self.observe, concurrency=2)
        with patch.object(bridge_control, "monotonic", side_effect=lambda: now), \
                patch.object(bridge_control, "sleep", side_effect=advance), \
                patch("runtime.common.worker_supervisor.stream_exchange"):
            with self.assertRaises(ProviderFailure) as failure:
                supervisor.exchange(first, {}, Deadline(first.expires_at), stream=Mock())
            self.assertIs(failure.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
            self.assertEqual([slot.lease.active() for slot in supervisor._slots[420]], [True, False])
            supervisor.exchange(second, {}, Deadline(second.expires_at), stream=Mock())
            self.assertEqual([slot.lease.active() for slot in supervisor._slots[420]], [True, False])
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(control.call_count, 4)
        self.assertEqual(list(Path(self.directory).iterdir()), [])

    def test_failed_reap_latches_slot_even_if_revoke_also_fails(self):
        self.child.wait.side_effect = TimeoutError()
        supervisor = self.supervisor(Mock(side_effect=TimeoutError()))
        self.unavailable(supervisor)
        with patch("runtime.common.worker_supervisor.monotonic", return_value=self.job.expires_at + 1):
            self.unavailable(supervisor)
        self.assertEqual(self.spawn.call_count, 1)
        self.assertEqual(len(list(Path(self.directory).iterdir())), 1)
        self.assertIn("supervisor_slot_failed", [call.args[0] for call in self.observe.call_args_list])

    def test_temporary_registration_failure_only_fails_current_request(self):
        self.spawn.side_effect = [ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE), self.child]
        revoke = Mock(side_effect=[TimeoutError(), None])
        supervisor = self.supervisor(revoke)
        self.unavailable(supervisor)
        self.child.wait.assert_not_called()
        revoke.assert_called_once_with(self.job)
        self.assertIs(self.exchange(supervisor), self.result)

    def test_two_lanes_revoke_while_serial_bridge_handles_slow_claim(self):
        connections = Queue()
        claim_started = Event()
        seen = []
        controls = {"lane": mac_control, "other": linux_control}

        def connect():
            client, server = socket.socketpair()
            connections.put(server)
            wrapped = Mock(wraps=client)
            wrapped.connect = Mock()
            wrapped.__enter__ = Mock(return_value=wrapped)
            wrapped.__exit__ = Mock(side_effect=client.__exit__)
            return wrapped

        def serve():
            for _ in range(5):
                channel = connections.get(timeout=6)
                with channel, channel.makefile("rb") as request:
                    channel.settimeout(5)
                    size = int.from_bytes(request.read(4), "big")
                    operation = request.read(size)[:1]
                    self.assertEqual(request.read(1), b"")
                    seen.append(operation)
                    if operation == b"K":
                        claim_started.set()
                        sleep(2)
                    else:
                        channel.sendall(b"\x01")

        def revoke(job):
            controls[job.lane_id]("fixture", b"R", job)

        process = WorkerProcess(self.directory, self.spawn, revoke)
        supervisor = WorkerSupervisor({"lane": 420, "other": 421}, process.launch, observe=self.observe)
        other = replace(self.job, lane_id="other", lease="other")
        with patch("runtime.mac.lane_entry.socket", wraps=socket) as mac_socket, \
                patch("runtime.linux.bridge.socket", wraps=socket) as linux_socket, \
                patch("runtime.linux.identity.peer_uid", return_value=0), \
                ThreadPoolExecutor(max_workers=3) as pool:
            for module in (mac_socket, linux_socket):
                module.socket.side_effect = lambda *_: connect()
            server = pool.submit(serve)
            with connect() as claimant:
                send_request(claimant, b"K", other, 5)
                self.assertTrue(claim_started.wait(3))
                jobs = [pool.submit(self.exchange, supervisor, job) for job in (self.job, other)]
                for job in jobs:
                    self.assertIs(job.result(), self.result)
            for assignment in (self.job, other):
                self.assertIs(self.exchange(supervisor, assignment), self.result)
            server.result()
        self.assertEqual(seen, [b"K", b"R", b"R", b"R", b"R"])
        self.assertEqual(self.spawn.call_count, 4)

    def test_registration_budget_does_not_reset_between_io_operations(self):
        for control in (mac_control, linux_control):
            with self.subTest(control=control):
                now = self.job.expires_at - 0.5
                channel = Mock()
                channel.__enter__ = Mock(return_value=channel)
                channel.__exit__ = Mock(return_value=False)

                def connect(_):
                    nonlocal now
                    now += 0.2

                def sendall(_):
                    nonlocal now
                    now += 0.4

                channel.connect.side_effect = connect
                channel.sendall.side_effect = sendall
                with patch("socket.socket", return_value=channel), \
                        patch("runtime.linux.identity.peer_uid", return_value=0), \
                        patch("portico.contracts.monotonic", side_effect=lambda: now):
                    with self.assertRaises(ProviderFailure) as failure:
                        control("bridge", b"G", self.job)
                self.assertIs(failure.exception.code, ErrorCode.REQUEST_TIMEOUT)
                self.assertAlmostEqual(channel.settimeout.call_args.args[0], 0.3)
                channel.recv.assert_not_called()
