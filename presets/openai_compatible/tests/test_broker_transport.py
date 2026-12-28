from contextlib import ExitStack
from io import BytesIO
import json
import os
import socket
from subprocess import run
import sys
from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock, patch


from portico import broker
from tests import http_support as runtime
from tests.public_http import Harness
from portico import cli
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.public import MODELS_PATH, json_bytes
from portico.wire import ADDRESS, AUTHORITY
from tests.registration_support import fixture_snapshot, read_pending_go
from tests.public_http import FIXTURES, LOCAL, PROMPT, SURROGATE, _dial, provider_json, raw_request, read_response

PROXY_ENV = {"HTTPS_PROXY": "http://egress.invalid:8888"}


class BrokerTransportTests(unittest.TestCase):
    def server(self, snapshot=None, resolver=Harness._resolve):
        config = broker.Config(LOCAL)
        service = runtime.build_service(config, snapshot=snapshot, resolver=resolver)
        server = broker.Broker(config, service, bind_and_activate=False)
        self.addCleanup(server.server_close)
        return server

    @staticmethod
    def http(server, request):
        with _dial(server) as client:
            client.sendall(request)
            return read_response(client)

    def cli(self, server, payload):
        output = BytesIO()

        def connect(address, timeout):
            self.assertEqual(address, ADDRESS)
            return _dial(server)

        with patch("portico.cli.socket.create_connection", side_effect=connect):
            rc = cli.run([], BytesIO(json_bytes(payload)), output, {"PORTICO_LOCAL_TOKEN": LOCAL})
        self.assertEqual(output.getvalue().count(b"\n"), 1)
        return rc, json.loads(output.getvalue())

    def test_model_listing_and_entry_errors_match_stage_three(self):
        snapshot = fixture_snapshot(source=read_pending_go)
        resolver = Mock()
        stub, signed = self.server(snapshot, None), self.server(snapshot, resolver)
        model_list = raw_request("GET", MODELS_PATH)
        bad_bearer = raw_request("GET", MODELS_PATH, headers=[("Host", AUTHORITY), ("Authorization", "Bearer invalid")])
        unknown = dict(PROMPT, model="unlisted")
        pending = dict(PROMPT, model="synthetic-pending")
        with patch.object(runtime.WireTransport, "send") as send:
            for request, status, error in (
                (model_list, 200, None), (bad_bearer, 401, "unauthorized"),
                (raw_request(body=b"{"), 400, "invalid_request"),
                (raw_request(body=json_bytes(unknown)), 400, "unknown_model"),
                (raw_request(body=json_bytes(pending)), 400, "unknown_model"),
            ):
                with self.subTest(status=status, error=error):
                    actual = self.http(signed, request)
                    self.assertEqual(actual, self.http(stub, request))
                    self.assertEqual(actual[:2], (status, "application/json"))
                    if error is not None:
                        self.assertEqual(actual[2], json_bytes({"error": {"code": error}}))
            for payload in (unknown, pending, {"messages": []}):
                self.assertEqual(self.cli(signed, payload), self.cli(stub, payload))
            resolver.assert_not_called()
            send.assert_not_called()

    def test_deadline_during_tls_prevents_authenticated_post(self):
        service = runtime.build_service(broker.Config(LOCAL), resolver=Harness._resolve)
        deadline = Deadline(monotonic() + 5)
        raw_socket, tls_socket = Mock(), Mock()
        raw_socket.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")

        def finish_tls(sock, *, server_hostname):
            self.assertIs(sock, raw_socket)
            self.assertEqual(server_hostname, "opencode.ai")
            deadline.cancel()
            return tls_socket

        with patch.dict(os.environ, PROXY_ENV, clear=True), patch(
            "lanes.api.http_transport._connect_tcp", return_value=raw_socket
        ) as dial, patch("ssl.SSLContext.wrap_socket", side_effect=finish_tls) as wrap:
            response, _ = service.evaluate_chat(json_bytes(PROMPT), deadline)
        self.assertEqual(response.status, 504)
        self.assertEqual(response.body, json_bytes({"error": {"code": "request_timeout"}}))
        self.assertEqual(dial.call_args.args[0], ("egress.invalid", 8888))
        wrap.assert_called_once()
        raw_socket.sendall.assert_called_once()
        tunnel = raw_socket.sendall.call_args.args[0]
        self.assertTrue(tunnel.startswith(b"CONNECT opencode.ai:443 "))
        self.assertNotIn(SURROGATE.encode(), tunnel)
        tls_socket.send.assert_not_called()
        tls_socket.sendall.assert_not_called()
        tls_socket.close.assert_called_once()

    def test_deadline_during_settimeout_prevents_authenticated_post(self):
        config = broker.Config(LOCAL, connect_timeout=0.5, total_timeout=0.5)
        server = broker.Broker(config, runtime.build_service(config, resolver=Harness._resolve), bind_and_activate=False)
        self.addCleanup(server.server_close)
        entered, release, finished = Event(), Event(), Event()
        raw_socket, tls_socket = Mock(), Mock()
        raw_socket.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")

        def settimeout(_seconds):
            entered.set()
            release.wait(3)

        finish_worker = server._worker_finished

        def worker_finished(deadline):
            finish_worker(deadline)
            finished.set()

        tls_socket.settimeout.side_effect = settimeout
        with patch.dict(os.environ, PROXY_ENV, clear=True), patch(
            "lanes.api.http_transport._connect_tcp", return_value=raw_socket
        ), patch("ssl.SSLContext.wrap_socket", return_value=tls_socket), patch.object(
            server, "_worker_finished", side_effect=worker_finished
        ):
            try:
                with _dial(server) as client:
                    client.sendall(raw_request(body=json_bytes(PROMPT)))
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(read_response(client), (
                        504, "application/json", json_bytes({"error": {"code": "request_timeout"}}),
                    ))
                    self.assertFalse(finished.is_set())
            finally:
                release.set()
                self.assertTrue(finished.wait(2))
        tls_socket.settimeout.assert_called_once()
        raw_socket.sendall.assert_called_once()
        tls_socket.send.assert_not_called()
        tls_socket.sendall.assert_not_called()
        tls_socket.close.assert_called_once()

    def test_deadline_stops_stalled_tls_body_and_short_write_remainder(self):
        body = json_bytes(dict(PROMPT, messages=[{"role": "user", "content": "x" * (512 * 1024)}]))
        prefix_size = 8 * 1024
        for mode in ("stalled", "short"):
            with self.subTest(mode=mode), ExitStack() as stack:
                config = broker.Config(LOCAL, connect_timeout=0.75, total_timeout=0.75)
                server = stack.enter_context(broker.Broker(config, runtime.build_service(config, resolver=Harness._resolve),
                                                           bind_and_activate=False))
                wire, peer = socket.socketpair()
                stack.enter_context(wire)
                stack.enter_context(peer)
                peer.settimeout(2)
                raw_socket, tls_socket = Mock(), Mock()
                raw_socket.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                interrupted, resume, waiting, finished = Event(), Event(), Event(), Event()
                body_writes = []
                finish_worker = server._worker_finished

                def worker_finished(deadline):
                    finish_worker(deadline)
                    finished.set()

                def shutdown(how):
                    wire.shutdown(how)
                    interrupted.set()

                def send_headers(data):
                    if not data.startswith(b"POST "):
                        return 0
                    end = data.index(b"\r\n\r\n") + 4
                    wire.sendall(data[:end])
                    return end

                def send(data):
                    data = bytes(data)
                    head_size = send_headers(data)
                    data = data[head_size:]
                    if not data:
                        return head_size
                    body_writes.append(len(data))
                    if len(body_writes) == 1:
                        prefix = data[:prefix_size]
                        wire.sendall(prefix)
                        if mode == "short":
                            waiting.set()
                            resume.wait(3)
                        return head_size + len(prefix)
                    waiting.set()
                    if interrupted.wait(3):
                        raise BrokenPipeError()
                    return wire.send(data)

                def sendall(data):
                    # Reproduce a monolithic write that continues once the peer resumes.
                    data = data[send_headers(data):]
                    if data:
                        wire.sendall(data[:prefix_size])
                        waiting.set()
                        resume.wait(3)
                        wire.sendall(data[prefix_size:])

                tls_socket.send.side_effect = send
                tls_socket.sendall.side_effect = sendall
                tls_socket.shutdown.side_effect = shutdown
                tls_socket.settimeout.side_effect = wire.settimeout
                tls_socket.close.side_effect = wire.close
                tls_socket.makefile.side_effect = wire.makefile
                stack.enter_context(patch.dict(os.environ, PROXY_ENV, clear=True))
                stack.enter_context(patch("lanes.api.http_transport._connect_tcp", return_value=raw_socket))
                stack.enter_context(patch("ssl.SSLContext.wrap_socket", return_value=tls_socket))
                stack.enter_context(patch.object(server, "_worker_finished", side_effect=worker_finished))

                try:
                    with _dial(server) as client:
                        client.sendall(raw_request(body=body))
                        with peer.makefile("rb") as upstream:
                            head = []
                            while True:
                                line = upstream.readline()
                                if line == b"\r\n":
                                    break
                                self.assertTrue(line)
                                head.append(line)
                            self.assertIn(f"Authorization: Bearer {SURROGATE}\r\n".encode(), head)
                            length = next(int(line.split(b":")[1]) for line in head
                                          if line.lower().startswith(b"content-length:"))
                            self.assertGreater(length, 512 * 1024)
                            self.assertEqual(len(upstream.read(prefix_size)), prefix_size)
                            self.assertTrue(waiting.wait(2))

                            # Stop reading until the public handler reports expiry.
                            self.assertEqual(read_response(client), (
                                504, "application/json", json_bytes({"error": {"code": "request_timeout"}}),
                            ))
                            resume.set()
                            self.assertEqual(upstream.read(), b"")
                    self.assertTrue(finished.wait(2))
                    self.assertTrue(interrupted.is_set())
                    self.assertEqual(len(body_writes), 2 if mode == "stalled" else 1)
                    self.assertTrue(all(0 < size <= 16 * 1024 for size in body_writes))
                    tls_socket.sendall.assert_not_called()
                finally:
                    resume.set()
                    interrupted.set()
                    finished.wait(2)

    def test_upstream_errors_keep_stage_three_envelopes(self):
        server = self.server()
        for effect, status, code in (
            (ProviderFailure(ErrorCode.UNAUTHORIZED, 401), 401, "unauthorized"),
            (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 502), 502, "upstream_failure"),
            (ProviderFailure(ErrorCode.REQUEST_TIMEOUT), 504, "request_timeout"),
            (json_bytes({"error": {"code": "empty_body_length"}}), 502, "empty_body_length"),
            (provider_json(reply=SURROGATE), 502, "upstream_failure"),
        ):
            with self.subTest(code=code), patch.object(runtime.WireTransport, "send", side_effect=[effect] * 3):
                self.assert_public_error(server, status, code)

    def assert_public_error(self, server, status, code):
        for stream in (False, True):
            request = raw_request(body=json_bytes(dict(PROMPT, stream=stream)))
            self.assertEqual(self.http(server, request), (status, "application/json", json_bytes({"error": {"code": code}})))
        self.assertEqual(self.cli(server, PROMPT), (1, {
            "status": "error", "reply": None, "usage": None, "finish_reason": None, "error_code": code,
        }))

    def test_pi_models_follow_catalog_and_pinned_wire_fixture(self):
        project = FIXTURES.parent.parent
        generated = run([sys.executable, "-B", "-m", "clients.pi.configure_models"],
                        cwd=project, capture_output=True, check=True)
        provider = json.loads(generated.stdout)["providers"]["portico"]
        fixture = json.loads((FIXTURES / "pi-v0.85.1.json").read_text())["models_json"]["providers"]["portico"]
        self.assertEqual({k: v for k, v in provider.items() if k != "models"},
                         {k: v for k, v in fixture.items() if k != "models"})
        models = [model for model in runtime.source_snapshot().catalog.models if model.state == "enabled"]
        self.assertEqual([model["id"] for model in provider["models"]], [model.id for model in models])
        for pi_model, catalog_model in zip(provider["models"], models):
            self.assertEqual(pi_model["input"], ["text", "image"] if catalog_model.public_mime else ["text"])
            self.assertEqual(pi_model["maxTokens"], catalog_model.public_max_tokens_limit
                             or catalog_model.public_max_tokens)
            self.assertEqual(pi_model["reasoning"], bool(catalog_model.efforts))
        wire_model = fixture["models"][0]
        configured = next(model for model in provider["models"] if model["id"] == wire_model["id"])
        self.assertEqual(configured["input"], wire_model["input"])
        self.assertLessEqual(wire_model["maxTokens"], configured["maxTokens"])
