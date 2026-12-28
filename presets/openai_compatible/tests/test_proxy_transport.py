from base64 import b64encode
from email.message import Message as Headers
from io import BytesIO
import json
import os
from socket import AF_INET, SOCK_STREAM, socketpair, timeout as SocketTimeout
import sys
from threading import Event, Thread, Timer, current_thread
from time import monotonic, sleep
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import URLError
from urllib.response import addinfourl
from lanes.api import http_transport
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico import broker
from tests import http_support as runtime
from presets.openai_compatible.codec import GO_URL
from portico.public import json_bytes
from tests.public_http import Config, Harness, LOCAL, SURROGATE, provider_json
from tests.public_http import _dial, raw_request, read_response
from presets.openai_compatible.tests.test_public_contract import PublicContractFixture, MANAGED_PROXY, PROMPT


PROXY_TOKEN = b64encode(b"guest-runtime:synthetic@token").decode()


class ProxyTransportTests(PublicContractFixture, unittest.TestCase):
    def proxy_cli(self):
        proxy = runtime.Proxy(MANAGED_PROXY, "Basic " + PROXY_TOKEN)
        self.h.server.service = runtime.build_service(self.h.config, resolver=self.h.resolver, proxy=proxy)
        return self.h.cli()

    def test_connected_transport_uses_only_granted_stream_and_preserves_checks(self):
        proxy = runtime.Proxy(MANAGED_PROXY, "Basic fixture")
        transport = http_transport.UrllibTransport(direct_proxy=proxy, ambient_proxy=True)
        for outcome, expected in (("200 OK", None), ("302 Found", ErrorCode.UPSTREAM_FAILURE),
                                  ("name mismatch", ErrorCode.UPSTREAM_FAILURE),
                                  ("expired", ErrorCode.REQUEST_TIMEOUT)):
            with self.subTest(outcome=outcome):
                raw, tls = MagicMock(), Mock()
                raw.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                tls.send.side_effect = len
                response = (f"HTTP/1.1 {outcome}\r\nContent-Length: 2\r\n"
                            "Location: https://unapproved.invalid/\r\n\r\n{}").encode("ascii")
                deadline = Deadline(monotonic() + (-1 if outcome == "expired" else 5))
                request = SealedRequest("go", "POST", GO_URL, (), b"{}", 5, 4096, deadline)
                authorized = Mock(seal=request, request=request)
                reader, peer = socketpair()
                with reader, peer, \
                        patch.object(http_transport, "_connect_tcp", side_effect=AssertionError) as dial, \
                        patch("ssl.SSLContext.wrap_socket", return_value=tls) as wrap:
                    if outcome == "name mismatch":
                        wrap.side_effect = http_transport.ssl.SSLCertVerificationError("fixture")
                    peer.sendall(response)
                    tls.makefile.side_effect = reader.makefile
                    if expected is None:
                        self.assertEqual(transport.send(authorized, connected_socket=raw), b"{}")
                    else:
                        with self.assertRaises(ProviderFailure) as raised:
                            transport.send(authorized, connected_socket=raw)
                        self.assertEqual(raised.exception.code, expected)
                    dial.assert_not_called()
                    if outcome == "expired":
                        raw.sendall.assert_not_called()
                        wrap.assert_not_called()
                    else:
                        self.assertIn(b"CONNECT opencode.ai:443 ", raw.sendall.call_args.args[0])
                        wrap.assert_called_once_with(raw, server_hostname="opencode.ai")
                    raw.__exit__.assert_called_once()

    def test_broker_transport_uses_trusted_connect_route_even_if_ambient_settings_change(self):
        reply = addinfourl(BytesIO(provider_json()), Headers(), GO_URL, code=200)
        reply.reason = "OK"
        connection = Mock(sock=None)
        connection.getresponse.return_value = reply
        set_tunnel = connection.set_tunnel
        audited = []

        def capture_audit(event, *args):
            if event == "urllib.Request":
                url, data, headers, method = args
                audited.append((url, data, dict(headers), method))

        with patch("http.client.HTTPSConnection", return_value=connection) as dial, \
                patch("urllib.request.sys.audit", side_effect=capture_audit), patch.dict(os.environ, {
                    "HTTPS_PROXY": "http://changed.invalid:99", "NO_PROXY": "*",
                }, clear=True):
            status, result = self.proxy_cli()
        self.assertEqual(status, 0)
        dial.assert_called_once()
        self.assertEqual(dial.call_args.args, (MANAGED_PROXY,))
        set_tunnel.assert_called_once_with("opencode.ai", headers={})
        method, path, _, headers = connection.request.call_args.args
        self.assertEqual((method, path), ("POST", "/inference/go/v1/chat/completions"))
        self.assertEqual(headers["Authorization"], "Bearer " + SURROGATE)
        self.assertNotIn("proxy-authorization", {name.lower() for name in headers})
        self.assertEqual(len(audited), 1)
        url, data, audit_headers, audit_method = audited[0]
        self.assertEqual((url, audit_method), (GO_URL, "POST"))
        self.assertNotIn("proxy-authorization", {name.lower() for name in audit_headers})
        self.assertNotIn("synthetic@token", repr((data, audit_headers)))
        self.assertNotIn(PROXY_TOKEN, repr((data, audit_headers)))
        self.assertNotIn(b"synthetic@token", json_bytes(result))

    def test_response_can_outlast_connection_budget(self):
        config = Config(LOCAL, connect_timeout=0.12, total_timeout=2.0)
        server = broker.Broker(config, runtime.build_service(config, resolver=self.h.resolver), bind_and_activate=False)
        self.addCleanup(server.server_close)
        proxy_url = "http://guest-runtime:synthetic-token@" + MANAGED_PROXY
        env = {"HTTPS_PROXY": proxy_url, "PORTICO_CONNECT_TIMEOUT": str(config.connect_timeout),
               "PORTICO_TOTAL_TIMEOUT": str(config.total_timeout)}
        reply = provider_json()
        response = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(reply)).encode("ascii") + b"\r\n\r\n" + reply
        original_send = runtime.WireTransport.send
        reader, peer = socketpair()
        raw, tls = Mock(), Mock()
        raw.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        tls.makefile.side_effect = reader.makefile
        tls.settimeout.side_effect = reader.settimeout
        timer = Timer(0.22, peer.sendall, args=(response,))

        def send(data):
            if bytes(data).startswith(b"POST "):
                timer.start()
            return len(data)

        tls.send.side_effect = send
        with reader, peer, patch.dict(os.environ, env, clear=True), \
                patch("lanes.api.http_transport._connect_tcp", return_value=raw) as dial, \
                patch("ssl.SSLContext.wrap_socket", return_value=tls), \
                patch.object(runtime.WireTransport, "send", autospec=True, side_effect=original_send) as transport:
            try:
                with _dial(server) as client:
                    client.sendall(raw_request(body=json_bytes(PROMPT)))
                    self.assertEqual(read_response(client)[0], 200)
                self.assertEqual(transport.call_args.args[1].timeout_seconds, config.total_timeout)
                self.assertLessEqual(dial.call_args.args[1], config.connect_timeout)
            finally:
                timer.cancel()
                if timer.ident is not None:
                    timer.join()

    def test_public_transport_maps_wrapped_and_bare_socket_timeouts_to_request_timeout(self):
        config = Config(LOCAL)
        server = broker.Broker(config, runtime.build_service(config, resolver=self.h.resolver), bind_and_activate=False)
        self.addCleanup(server.server_close)
        for error in (URLError(SocketTimeout("private detail")), SocketTimeout("private detail")):
            with self.subTest(error=type(error)), patch("lanes.api.http_transport.build_opener", return_value=Mock(open=Mock(side_effect=error))):
                with _dial(server) as client:
                    client.sendall(raw_request(body=json_bytes(PROMPT)))
                    self.assertEqual(read_response(client), (504, "application/json",
                                                             json_bytes({"error": {"code": "request_timeout"}})))

    def test_trickled_connect_response_is_cut_off_at_the_shared_connection_deadline(self):
        config = Config(LOCAL, connect_timeout=0.16, total_timeout=2.0)
        server = broker.Broker(config, runtime.build_service(config, resolver=self.h.resolver), bind_and_activate=False)
        self.addCleanup(server.server_close)
        env = {"HTTPS_PROXY": "http://guest-runtime:synthetic-token@" + MANAGED_PROXY,
               "PORTICO_CONNECT_TIMEOUT": "0.16", "PORTICO_TOTAL_TIMEOUT": "2.0"}
        reader, peer = socketpair()
        raw = Mock(wraps=reader)
        raw.setsockopt.return_value = None
        started, stop = Event(), Event()
        raw.sendall.side_effect = lambda _: started.set()

        def trickle():
            if not started.wait(1):
                return
            try:
                peer.sendall(b"HTTP/1.1 200 Connection Established\r\nX-Test: ")
                for _ in range(12):
                    if stop.wait(0.04):
                        return
                    peer.sendall(b"x")
                peer.sendall(b"\r\n\r\n")
            except OSError:
                pass

        worker = Thread(target=trickle, daemon=True)
        with reader, peer, patch.dict(os.environ, env, clear=True), \
                patch("lanes.api.http_transport._connect_tcp", return_value=raw), \
                patch("ssl.SSLContext.wrap_socket") as wrap:
            worker.start()
            begin = monotonic()
            try:
                with _dial(server) as client:
                    client.sendall(raw_request(body=json_bytes(PROMPT)))
                    self.assertEqual(read_response(client), (504, "application/json",
                                                             json_bytes({"error": {"code": "request_timeout"}})))
                self.assertTrue(started.is_set())
                self.assertLess(monotonic() - begin, 0.32)
                wrap.assert_not_called()
            finally:
                stop.set()
                worker.join()

    def test_tcp_address_fallback_uses_the_remaining_connection_budget(self):
        endpoints = (("192.0.2.1", 3128), ("192.0.2.2", 3128))
        addresses = [(AF_INET, SOCK_STREAM, 0, "", address) for address in endpoints]
        first, second = Mock(), Mock()
        first.connect.side_effect = ConnectionRefusedError()
        remaining = Mock(side_effect=[0.17, 0.16, 0.15, 0.14, 0.06, 0.05])
        with patch.object(http_transport, "getaddrinfo", return_value=addresses), patch.object(http_transport, "socket", side_effect=[first, second]):
            chosen = http_transport._connect_tcp(("egress.invalid", 3128), 0.16, None, remaining=remaining)
        self.assertIs(chosen, second)
        first.connect.assert_called_once_with(endpoints[0])
        first.close.assert_called_once()
        second.connect.assert_called_once_with(endpoints[1])
        self.assertEqual([call.args[0] for call in second.settimeout.call_args_list], [0.06, 0.05])

    def test_stalled_dns_counts_toward_broker_lingering_limit_until_resolved(self):
        config = Config(LOCAL, connect_timeout=0.08, total_timeout=2, concurrent=1)
        server = broker.Broker(config, runtime.build_service(config, resolver=self.h.resolver), bind_and_activate=False)
        self.addCleanup(server.server_close)
        release = Event()
        workers = []

        def resolve(*args, **kwargs):
            workers.append(current_thread())
            release.wait(4)
            return [(AF_INET, SOCK_STREAM, 0, "", ("192.0.2.1", 3128))]

        def call():
            # The reply can arrive before the previous handler releases the only slot.
            server.wait_for_requests(1)
            with _dial(server) as client:
                client.sendall(raw_request(body=json_bytes(PROMPT)))
                return read_response(client)

        env = {"HTTPS_PROXY": "http://" + MANAGED_PROXY}

        with patch.dict(os.environ, env, clear=True), \
                patch.object(http_transport, "getaddrinfo", side_effect=resolve), \
                patch.object(http_transport, "socket", side_effect=ConnectionRefusedError()) as dial:
            try:
                for _ in range(broker.LINGERING_LIMIT):
                    self.assertEqual(call(), (504, "application/json", json_bytes({"error": {"code": "request_timeout"}})))
                self.assertEqual(len(workers), broker.LINGERING_LIMIT)
                for _ in range(4):
                    self.assertEqual(call(), (503, "application/json", json_bytes({"error": {"code": "busy"}})))
                self.assertEqual(len(workers), broker.LINGERING_LIMIT)
            finally:
                release.set()
                for worker in workers:
                    worker.join(1)
            self.assertFalse(any(worker.is_alive() for worker in workers))
            self.assertFalse(server.background)
            self.assertFalse(server.lingering)
            dial.assert_not_called()
            self.assertEqual(call()[0], 502)
            dial.assert_called_once()

    def test_remaining_total_budget_limits_connection(self):
        config = Config(LOCAL, connect_timeout=0.3, total_timeout=0.45)
        server = broker.Broker(config, runtime.build_service(config, resolver=self.h.resolver), bind_and_activate=False)
        self.addCleanup(server.server_close)
        env = {"HTTPS_PROXY": "http://" + MANAGED_PROXY, "PORTICO_CONNECT_TIMEOUT": "0.3",
               "PORTICO_TOTAL_TIMEOUT": "0.45"}

        def sign(*args, **kwargs):
            sleep(0.23)
            Harness._resolve(*args, **kwargs)

        self.h.resolver.side_effect = sign
        release = Event()
        dns_workers = []
        chat_workers = []
        evaluate = runtime.PublicService.evaluate_chat

        def resolve(*_args, **_kwargs):
            dns_workers.append(current_thread())
            release.wait(2)
            return [(AF_INET, SOCK_STREAM, 0, "", ("192.0.2.1", 3128))]

        def track_chat(service, body, deadline):
            chat_workers.append(current_thread())
            return evaluate(service, body, deadline)

        with patch.dict(os.environ, env, clear=True), \
                patch.object(http_transport, "getaddrinfo", side_effect=resolve), \
                patch.object(http_transport, "_connect_tcp", wraps=http_transport._connect_tcp) as connect, \
                patch.object(runtime.PublicService, "evaluate_chat", autospec=True, side_effect=track_chat), \
                patch.object(http_transport, "socket") as dial, patch("ssl.SSLContext.wrap_socket") as wrap:
            raw, tls = dial.return_value, wrap.return_value
            raw.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            tls.send.side_effect = len
            try:
                with _dial(server) as client:
                    client.sendall(raw_request(body=json_bytes(PROMPT)))
                    self.assertEqual(read_response(client), (504, "application/json",
                                                             json_bytes({"error": {"code": "request_timeout"}})))
                connect.assert_called_once()
                self.assertLess(connect.call_args.args[1], config.connect_timeout)
            finally:
                release.set()
                for worker in dns_workers + chat_workers:
                    worker.join(1)
            self.assertEqual(len(dns_workers), 1)
            self.assertEqual(len(chat_workers), 1)
            self.assertFalse(any(worker.is_alive() for worker in dns_workers + chat_workers))
            dial.assert_not_called()
            raw.connect.assert_not_called()
            tls.send.assert_not_called()
            tls.sendall.assert_not_called()

    def test_broker_tunnel_serializes_the_origin_host_in_the_post(self):
        raw, tls = Mock(), Mock()
        raw.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        reply = provider_json()
        sent = bytearray()

        def send(data):
            sent.extend(data)
            return len(data)

        tls.send.side_effect = send
        reader, peer = socketpair()
        tls.makefile.side_effect = reader.makefile
        with reader, peer, patch("lanes.api.http_transport._connect_tcp", return_value=raw) as dial, \
                patch("ssl.SSLContext.wrap_socket", return_value=tls) as wrap:
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(reply)).encode("ascii") + b"\r\n\r\n" + reply)
            status, result = self.proxy_cli()
        dial.assert_called_once()
        self.assertEqual(dial.call_args.args[0], ("egress.invalid", 3128))
        wrap.assert_called_once_with(raw, server_hostname="opencode.ai")
        self.assertTrue(raw.sendall.call_args.args[0].startswith(b"CONNECT opencode.ai:443 HTTP/1.1\r\n"))
        head, separator, body = bytes(sent).partition(b"\r\n\r\n")
        self.assertEqual(separator, b"\r\n\r\n")
        request_line, *headers = head.split(b"\r\n")
        self.assertEqual(request_line, b"POST /inference/go/v1/chat/completions HTTP/1.1")
        self.assertEqual([line.lower() for line in headers if line.lower().startswith(b"host:")],
                         [b"host: opencode.ai"])
        self.assertNotIn(b"proxy-authorization", head.lower())
        self.assertEqual(json.loads(body)["model"], PROMPT["model"])
        self.assertEqual((status, result["reply"]), (0, "hello"))

    def test_broker_proxy_failure_does_not_publish_proxy_credentials(self):
        from http.client import RemoteDisconnected

        connection = Mock(sock=None)
        connection.request.side_effect = RemoteDisconnected("synthetic-token")
        with patch("http.client.HTTPSConnection", return_value=connection):
            status, result = self.proxy_cli()
        self.assert_error((status, result), "upstream_failure")

    def test_authenticated_connect_bytes_bypass_http_client_send_audit(self):
        raw = Mock()
        raw.makefile.return_value = BytesIO(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        observed = []
        active = True
        basic = PROXY_TOKEN

        def capture_audit(event, args):
            if not active or event not in ("urllib.Request", "http.client.connect", "http.client.send"):
                return
            values = args
            if event == "http.client.connect":
                values = (*args[1:], vars(args[0]), args[0]._tunnel_headers)
            observed.append((event, any(value in repr(values).lower() for value in
                                        (basic.lower(), "synthetic@token", "proxy-authorization"))))

        sys.addaudithook(capture_audit)
        try:
            with patch("lanes.api.http_transport._connect_tcp", return_value=raw), \
                    patch("ssl.SSLContext.wrap_socket", side_effect=OSError("synthetic TLS failure")):
                status, result = self.proxy_cli()
        finally:
            active = False
        self.assert_error((status, result), "upstream_failure")
        self.assertIn(("urllib.Request", False), observed)
        if sys.version_info >= (3, 12):
            self.assertIn(("http.client.connect", False), observed)
        self.assertFalse(any(leaked for _, leaked in observed), observed)
        wire = b"".join(call.args[0] for call in raw.sendall.call_args_list)
        self.assertTrue(wire.startswith(b"CONNECT opencode.ai:443 "))
        self.assertIn(f"Proxy-Authorization: Basic {basic}\r\n".encode(), wire)
