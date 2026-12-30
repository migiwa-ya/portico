from contextlib import contextmanager
from dataclasses import asdict, replace
from io import BytesIO
import json
from pathlib import Path
from socket import gaierror, socketpair
from ssl import SSLError
from struct import pack
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from lanes.api.http_transport import UrllibTransport
from lanes.api.worker_http import AuthorizedHttpRequest
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.worker_exchange import WorkerAssignment
from runtime.mac.diagnostics import Component, record
from runtime.mac.inference_worker import run_worker
from runtime.mac.lane_daemon import LaneDaemon, exchange_with_lane
from runtime.mac.lane_entry import _work
from runtime.mac.worker_auth import read_credential
from runtime.mac.worker_process import WorkerProcess
from runtime.mac.worker_supervisor import WorkerSupervisor


KEY = "synthetic-8d2f329c6cc54e54-key"
BOOTSTRAP = "S9p.021ee237c499.ZG4vtsf"


class DiagnosticsTests(TestCase):
    def setUp(self):
        self.logs = []
        sink = patch("runtime.mac.diagnostics._write", side_effect=lambda _, message: self.logs.append(message))
        self.sink = sink
        self.addCleanup(sink.stop)
        sink.start()

    def assert_private(self, output):
        for secret in (KEY, BOOTSTRAP):
            for index in range(len(secret) - 7):
                self.assertNotIn(secret[index:index + 8], output)

    def assert_events(self, *events):
        self.assertTrue(set(events) <= {line.split()[0] for line in self.logs}, self.logs)
        self.assert_private("\n".join(self.logs))

    def job(self):
        deadline = Deadline(monotonic() + 5)
        assignment = WorkerAssignment("generation", "request", "gemini-api", "driver", "chat.generate",
                                      "seat", deadline.expires_at, 4096, 4096, "lease")
        return assignment, deadline

    def test_gateway_distinguishes_local_uid_refusal_from_worker_unauthorized(self):
        def spawn(job, uid, channel, scratch):
            worker_channel = channel.dup()
            key_channel, other = socketpair()
            other.close()
            worker = Thread(target=run_worker, args=(worker_channel, key_channel, job, None),
                            kwargs={"image_limit": 4096})
            worker.start()
            return Mock(wait=lambda **_: (worker.join(3), 0)[1])

        with TemporaryDirectory() as scratch:
            process = WorkerProcess(scratch, spawn, lambda _: None)
            with patch("runtime.mac.lane_daemon.caller_uid", return_value=501):
                daemon = LaneDaemon("gemini-api", 420, {"501": {"seats": ["seat"]}}, launch=process.launch,
                                    validate=lambda _: None, maximum_seconds=6)
            for uid in (502, 501):
                assignment, deadline = self.job()
                # The local refusal never needs a daemon on the other end.
                with patch("runtime.common.lane_daemon.socket") as factory, \
                        patch("runtime.mac.lane_daemon.peer_uid", return_value=501):
                    channel = factory.return_value.__enter__.return_value
                    with self.assertRaises(ProviderFailure) as error:
                        if uid == 502:
                            exchange_with_lane("/fake", uid, assignment, {}, deadline)
                        else:
                            client, peer = socketpair()
                            with client, peer, patch("runtime.common.inference_worker._complete",
                                                     side_effect=ProviderFailure(ErrorCode.UNAUTHORIZED)):
                                channel.sendall.side_effect = client.sendall
                                channel.recv.side_effect = client.recv
                                channel.settimeout.side_effect = client.settimeout
                                thread = Thread(target=daemon.serve_peer, args=(peer,))
                                thread.start()
                                try:
                                    exchange_with_lane("/fake", uid, assignment, {"prompt": BOOTSTRAP}, deadline)
                                finally:
                                    thread.join(3)
                    self.assertIs(error.exception.code, ErrorCode.UNAUTHORIZED)

        self.assert_events("gateway_connected", "gateway_peer_uid_mismatch", "gateway_peer_uid_verified",
                           "gateway_response_received", "daemon_peer_uid_verified", "daemon_admitted",
                           "supervisor_worker_launched", "worker_provider_failure", "supervisor_worker_response",
                           "worker_exited", "worker_reclaimed")
        self.assertTrue(any(line.startswith("gateway_response_received ") and "code=unauthorized" in line
                            for line in self.logs))

    def test_cleanup_failure_and_latched_slot(self):
        @contextmanager
        def launch(*_):
            raise OSError(5, BOOTSTRAP)
            yield

        supervisor = WorkerSupervisor({"gemini-api": 420}, launch)
        for _ in range(2):
            with self.assertRaises(ProviderFailure) as error:
                assignment, deadline = self.job()
                supervisor.exchange(assignment, {}, deadline)
            self.assertIs(error.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
        self.assert_events("supervisor_slot_failed", "supervisor_slot_unavailable")
        self.assertIn("supervisor_slot_failed lane=gemini-api exception=OSError errno=5", self.logs)

    def test_key_frames_and_unexpected_worker_exception(self):
        for frame, event in ((pack("!I", len(KEY)) + KEY.encode(), "worker_key_received"),
                             (pack("!I", 513), "worker_key_length_invalid"),
                             (pack("!I", len(KEY) + 1) + (KEY + "!").encode(), "worker_key_charset_invalid"),
                             (pack("!I", len(KEY)) + KEY[:-1].encode(), "worker_key_eof"),
                             (pack("!I", len(KEY)) + (KEY + "!").encode(), "worker_key_extra_data")):
            with self.subTest(event=event):
                first, second = socketpair()
                with first, second:
                    second.sendall(frame)
                    second.shutdown(1)
                    if event == "worker_key_received":
                        self.assertEqual(read_credential(first, lambda: 1), KEY)
                    else:
                        with self.assertRaises(ProviderFailure):
                            read_credential(first, lambda: 1)
                self.assert_events(event)

        @contextmanager
        def launch(assignment, _):
            first, second = socketpair()
            key, peer = socketpair()
            with first, second, key, peer:
                worker = Thread(target=run_worker, args=(second, key, assignment, None),
                                kwargs={"image_limit": 4096})
                worker.start()
                try:
                    yield first
                finally:
                    worker.join(3)

        assignment, deadline = self.job()
        supervisor = WorkerSupervisor({"gemini-api": 420}, launch)
        with patch("runtime.common.inference_worker._complete", side_effect=RuntimeError(BOOTSTRAP)), \
                self.assertRaises(ProviderFailure) as error:
            supervisor.exchange(assignment, {"prompt": KEY}, deadline)
        self.assertIs(error.exception.code, ErrorCode.UPSTREAM_FAILURE)
        self.assert_events("worker_exception", "worker_exception_frame")
        for line in self.logs:
            if line.startswith("worker_exception_frame"):
                self.assertRegex(line, r"^worker_exception_frame file=[\w.]+ line=\d+$")

    def test_worker_startup_claims_key_only_after_seatbelt(self):
        from socket import socket

        for connect_error in (None, PermissionError(13, KEY)):
            assignment, deadline = self.job()
            request, client = socketpair()
            first, second = socketpair()
            with request, client, first, second, \
                    patch("runtime.mac.worker_seatbelt.apply_worker_seatbelt") as sandbox, \
                    patch("runtime.mac.inference_worker.run_worker") as run, \
                    patch("runtime.mac.lane_entry.socket.socket") as factory:
                credential = Mock(wraps=first)
                credential.connect.return_value = None
                credential.connect.side_effect = connect_error
                manager = factory.return_value
                manager.__enter__.return_value = credential
                factory.side_effect = lambda *args, **kw: socket(**kw) if "fileno" in kw else manager
                second.sendall(pack("!I", len(KEY)) + KEY.encode())
                second.shutdown(1)

                def check_claim(*_, claim, **__):
                    sandbox.assert_called_once()
                    self.assertEqual(claim(deadline.remaining), KEY)

                run.side_effect = check_claim
                args = (Path("/fake"), "gemini-api", {"image_limit": 4096}, None,
                        request.detach(), Path("/scratch"), json.dumps(asdict(assignment)))
                if connect_error is None:
                    _work(*args)
                    self.assert_events("worker_seatbelt_applied", "worker_key_connected",
                                       "worker_key_claim_sent", "worker_key_received")
                else:
                    with self.assertRaises(ProviderFailure) as error:
                        _work(*args)
                    self.assertIs(error.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
                    self.assert_events("worker_key_connect_failed")

    def test_fake_upstream_status_dns_tls_and_connect(self):
        from runtime.mac.worker_auth import MacWorkerAuth

        assignment, deadline = self.job()
        auth = MacWorkerAuth(None, assignment, None)
        request = SealedRequest("gemini-api", "POST", "https://example.invalid/generate",
                                (), BOOTSTRAP.encode(), 4, 4096, deadline)
        authorized = AuthorizedHttpRequest(request, replace(request, headers=(("x-api-key", KEY),)),
                                           "x-api-key", (KEY,))
        transport = UrllibTransport(observe=auth._observe)
        with patch("lanes.api.http_transport._tls_context") as context, \
                patch("lanes.api.http_transport.build_opener") as build:
            opener = build.return_value
            response = BytesIO(BOOTSTRAP.encode())
            response.status = 200
            opener.open.return_value = response
            self.assertEqual(transport.send(authorized), BOOTSTRAP.encode())
            for failure, code in ((HTTPError(request.url, 401, KEY, {}, BytesIO(BOOTSTRAP.encode())),
                                   ErrorCode.UNAUTHORIZED),
                                  (URLError(SSLError(KEY)), ErrorCode.UPSTREAM_FAILURE)):
                opener.open.side_effect = failure
                with self.assertRaises(ProviderFailure) as error:
                    transport.send(authorized)
                self.assertIs(error.exception.code, code)
            tls = Mock()
            tls.wrap_socket.side_effect = TimeoutError(BOOTSTRAP)
            context.return_value = tls
            opener.open.side_effect = lambda *_args, **_kw: tls.wrap_socket(None)
            with self.assertRaises(ProviderFailure) as error:
                transport.send(authorized)
            self.assertIs(error.exception.code, ErrorCode.REQUEST_TIMEOUT)
            self.assertIn("upstream_tls_failed lane=gemini-api host=example.invalid exception=TimeoutError",
                          self.logs)
        # Exercise the real connection callback with simulated resolver and socket failures.
        with patch("lanes.api.http_transport.getaddrinfo", side_effect=gaierror(8, BOOTSTRAP)):
            with self.assertRaises(ProviderFailure):
                transport.send(authorized)
        with patch("lanes.api.http_transport.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]), \
                patch("lanes.api.http_transport.socket") as fake_socket:
            fake_socket.return_value.connect.side_effect = ConnectionRefusedError(61, KEY)
            with self.assertRaises(ProviderFailure):
                transport.send(authorized)
        self.assert_events("upstream_send", "upstream_http_status", "upstream_tls_failed",
                           "upstream_dns_failed", "upstream_connect_failed")
        for status in (200, 401):
            self.assertIn(f"upstream_http_status lane=gemini-api host=example.invalid status={status}", self.logs)

    def test_system_log_identifier_and_sink_failure(self):
        self.sink.stop()
        with patch("runtime.mac.diagnostics.syslog.openlog") as open_log, \
                patch("runtime.mac.diagnostics.syslog.syslog", side_effect=OSError(KEY)) as write:
            record(Component.WORKER, "worker_exception", error=RuntimeError(BOOTSTRAP))
        open_log.assert_called_once_with("portico-inference-worker")
        message = write.call_args.args[1]
        self.assertEqual(message, "portico-inference-worker worker_exception exception=RuntimeError")
        self.assert_private(message)
