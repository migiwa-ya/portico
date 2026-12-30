from contextlib import contextmanager
from dataclasses import asdict, replace
import os
from socket import socketpair
from threading import Event, Thread
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

from portico.contracts import Deadline, ErrorCode, ProviderFailure, ProviderResult, Usage
from portico.managed_worker import send
from portico.worker_exchange import WorkerAssignment, exchange_with_worker, serve_worker_exchange
from runtime.common.lane_daemon import LaneDaemon, exchange_with_lane as _exchange


def peer_uid(channel):
    return os.geteuid()


def exchange_with_lane(path, uid, assignment, payload, deadline):
    return _exchange(path, uid, assignment, payload, deadline, peer_uid=peer_uid)


class LaneDaemonTests(TestCase):
    def job(self, request_id="one", seconds=5):
        return WorkerAssignment("generation", request_id, "lane", "driver", "chat.generate", "seat",
                                monotonic() + seconds, 1024, 1024, request_id)

    def daemon(self, launch):
        return LaneDaemon("lane", 420, {str(os.geteuid()): {"seats": ["seat"]}}, launch=launch,
                          validate=lambda _: None, maximum_seconds=6, peer_uid=lambda channel: peer_uid(channel))

    def connect(self, daemon):
        entry, peer = socketpair()
        self.addCleanup(entry.close)
        self.addCleanup(peer.close)
        service = Thread(target=daemon.serve_peer, args=(peer,))
        service.start()
        self.addCleanup(service.join, 6)
        return entry

    def test_unrepresentable_assignment_times_are_invalid(self):
        for field in ("expires_at", "issued_at"):
            for value in (10**400, -10**400):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    replace(self.job(), **{field: value})

    def test_serial_admission_logs_bad_numbers_and_accepts_next_peer(self):
        daemon = self.daemon(self.fail)
        daemon._observe = Mock()
        listener = Mock()
        client, peer = socketpair()
        next_client, next_peer = socketpair()
        job = self.job()
        with client, peer, next_client, next_peer:
            send(client, {"assignment": dict(asdict(job), expires_at=10**400), "payload": {}}, job.expires_at)
            send(next_client, {"assignment": dict(asdict(job), lane_id="other"), "payload": {}}, job.expires_at)
            listener.accept.side_effect = [(peer, None), (next_peer, None), StopIteration]
            with self.assertRaises(StopIteration):
                daemon.serve(listener)
        events = [call.args[0] for call in daemon._observe.call_args_list]
        self.assertIn("daemon_request_failed", events)
        self.assertIn("daemon_lane_mismatch", events)
        with patch("runtime.common.lane_daemon.receive_worker_request", side_effect=OverflowError):
            first, second = socketpair()
            with first, second:
                daemon.serve_peer(first)
            self.assertIsInstance(daemon._observe.call_args.kwargs["error"], OverflowError)

    def test_peer_uid_mismatch_rejects_before_launch(self):
        with patch(__name__ + ".peer_uid", return_value=os.geteuid() + 1):
            with patch("runtime.common.lane_daemon.WorkerSupervisor.exchange") as launch:
                entry = self.connect(self.daemon(None))
                entry.settimeout(1)
                self.assertEqual(entry.recv(1), b"")
                launch.assert_not_called()

    def test_grants_follow_peer_identity_even_when_payload_claims_another_uid(self):
        identity, validate, observe = Mock(), Mock(), Mock()
        daemon = LaneDaemon("lane", 420, {"501": {"seats": ["one"]}, "502": {"seats": ["two"]}},
                            launch=None, validate=validate, maximum_seconds=6, peer_uid=identity, observe=observe)
        result = ProviderResult("ok", "stop", 0, Usage())
        with patch.object(daemon._supervisor, "exchange", return_value=result) as exchange:
            for uid, claimed, own, other in ((501, 502, "one", "two"), (502, 501, "two", "one")):
                identity.return_value = uid
                job = replace(self.job(), seat=own)
                self.assertEqual(exchange_with_worker(self.connect(daemon), job, {}, keep_request_open=True), result)
                denied = replace(self.job(), seat=other)
                with self.assertRaises(ProviderFailure) as failure:
                    exchange_with_worker(self.connect(daemon), denied, {"uid": claimed}, keep_request_open=True)
                self.assertEqual(failure.exception.code, ErrorCode.UNAUTHORIZED)
                observe.assert_any_call("daemon_seat_denied", lane="lane", code=ErrorCode.UNAUTHORIZED)
            identity.return_value = 503
            self.assertEqual(self.connect(daemon).recv(1), b"")
            self.assertEqual(validate.call_count, 2)
            self.assertEqual(exchange.call_count, 2)

    def test_request_round_trips_typed_result(self):
        result = ProviderResult("public reply", "stop", 0, Usage())

        @contextmanager
        def launch(assignment, uid):
            self.assertEqual(uid, 420)
            parent, child = socketpair()
            with parent, child:
                worker = Thread(target=serve_worker_exchange,
                                args=(child, assignment, lambda *_: result))
                worker.start()
                try:
                    yield parent
                finally:
                    worker.join(5)

        with patch(__name__ + ".peer_uid", return_value=os.geteuid()):
            entry = self.connect(self.daemon(launch))
            assignment = self.job()
            with patch("runtime.common.lane_daemon.socket") as socket_factory:
                channel = socket_factory.return_value.__enter__.return_value
                channel.sendall.side_effect = entry.sendall
                channel.recv.side_effect = entry.recv
                channel.settimeout.side_effect = entry.settimeout
                self.assertEqual(
                    exchange_with_lane("/synthetic", os.geteuid(), assignment, {},
                                       Deadline(assignment.expires_at)),
                    result,
                )
                channel.connect.assert_called_once_with("/synthetic")

    def check_cancellation(self, disconnect):
        started, cleanup, release, second_started = Event(), Event(), Event(), Event()
        jobs = []

        @contextmanager
        def launch(assignment, uid):
            jobs.append(assignment.request_id)
            if assignment.request_id == "two":
                second_started.set()
            parent, child = socketpair()
            with parent, child:
                if assignment.request_id == "one":
                    started.set()
                try:
                    yield parent
                finally:
                    if assignment.request_id == "one":
                        cleanup.set()
                        if not release.wait(4):
                            raise RuntimeError()

        daemon = self.daemon(launch)
        with patch(__name__ + ".peer_uid", return_value=os.geteuid()):
            first = self.connect(daemon)
            job = self.job(seconds=5 if disconnect else 0.5)
            send(first, {"assignment": asdict(job), "payload": {}}, job.expires_at)
            try:
                self.assertTrue(started.wait(1))
                if disconnect:
                    first.close()
                self.assertTrue(cleanup.wait(2))

                second = self.connect(daemon)
                later = self.job("two")
                send(second, {"assignment": asdict(later), "payload": {}}, later.expires_at)
                self.assertFalse(second_started.wait(0.1))
                self.assertEqual(jobs, ["one"])
                release.set()
                self.assertTrue(second_started.wait(2))
                second.close()
            finally:
                release.set()
        self.assertEqual(jobs, ["one", "two"])

    def test_disconnect_waits_for_cleanup(self):
        self.check_cancellation(disconnect=True)

    def test_deadline_waits_for_cleanup(self):
        self.check_cancellation(disconnect=False)


class LaneOwnerTests(TestCase):
    def test_peer_reported_as_either_owner_is_accepted_and_others_refused(self):
        from unittest.mock import patch
        from portico.contracts import Deadline, ErrorCode, ProviderFailure
        from portico.worker_exchange import WorkerAssignment
        from time import monotonic
        assignment = WorkerAssignment("g", "r", "lane", "driver", "op", "m", monotonic() + 5, 10, 10, "n")
        for reported, accepted in ((0, True), (431, True), (432, False), (502, False)):
            with self.subTest(reported=reported), \
                    patch("runtime.common.lane_daemon.socket"), \
                    patch(__name__ + ".peer_uid", return_value=reported), \
                    patch("runtime.common.lane_daemon.exchange_with_worker", return_value="ok"):
                call = lambda: exchange_with_lane("/synthetic", frozenset({0, 431}), assignment, {},
                                                  Deadline(assignment.expires_at))
                if accepted:
                    self.assertEqual(call(), "ok")
                else:
                    with self.assertRaises(ProviderFailure) as raised:
                        call()
                    self.assertEqual(raised.exception.code, ErrorCode.UNAUTHORIZED)
