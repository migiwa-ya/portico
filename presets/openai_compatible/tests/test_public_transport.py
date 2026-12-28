from dataclasses import replace
from email.message import Message as Headers
from io import BytesIO, StringIO
import os
import ssl
from threading import Event
import unittest
from unittest.mock import Mock, patch
from contextlib import redirect_stderr, redirect_stdout
from urllib.response import addinfourl
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from presets.openai_compatible.codec import GO_URL
from portico.public import json_bytes
from tests.http_support import WireTransport
from tests.public_http import Harness, PublicHttpFixture, LOCAL, PROMPT, SURROGATE, _dial, provider_json, raw_request, read_response


class PublicTransportTests(PublicHttpFixture, unittest.TestCase):
    def test_public_transport_uses_fixed_proxy_connect_and_scrubs_headers(self):
        headers = Headers()
        headers["X-Private-Canary"] = SURROGATE
        upstream = addinfourl(BytesIO(provider_json()), headers, GO_URL, code=200)
        upstream.reason = "OK"
        connection = Mock(sock=None)
        connection.getresponse.return_value = upstream
        self.h = Harness(self, transport=WireTransport())
        with patch.dict(os.environ, {"https_proxy": "http://egress.invalid:8888", "no_proxy": "localhost"}, clear=True):
            with patch("http.client.HTTPSConnection", return_value=connection) as dial:
                reply = self.h.http()
        self.assertEqual(reply[0], 200)
        self.assertNotIn(SURROGATE.encode(), reply[2])
        dial.assert_called_once()
        self.assertEqual(dial.call_args.args, ("egress.invalid:8888",))
        connection.set_tunnel.assert_called_once_with("opencode.ai", headers={})
        method, target, _, outgoing = connection.request.call_args.args
        self.assertEqual((method, target), ("POST", "/inference/go/v1/chat/completions"))
        self.assertEqual(outgoing["Authorization"], "Bearer " + SURROGATE)
        self.assertNotIn(LOCAL, str(outgoing))

    def test_public_transport_refuses_redirect_tls_error_and_raw_diagnostics(self):
        from urllib.request import HTTPSHandler
        headers = Headers()
        headers["Location"] = "https://redirect.invalid/"
        headers["X-Private-Canary"] = SURROGATE
        opened = []
        self.h = Harness(self, transport=WireTransport())

        def https_open(handler, request):
            opened.append((request.full_url, request.host, request._tunnel_host))
            self.assertEqual(handler._context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(handler._context.check_hostname)
            result = addinfourl(BytesIO(SURROGATE.encode()), headers, request.full_url, code=302)
            result.msg = SURROGATE
            return result

        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            with patch.dict(os.environ, {"https_proxy": "http://egress.invalid:8888", "no_proxy": "localhost"}, clear=True):
                with patch.object(HTTPSHandler, "https_open", https_open):
                    self.error(self.h.http(), 502, "upstream_failure")
                with patch.object(HTTPSHandler, "https_open", side_effect=ssl.SSLCertVerificationError(SURROGATE)):
                    self.cli_error("upstream_failure")
        self.assertEqual(opened, [(GO_URL, "egress.invalid:8888", "opencode.ai")])
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_resolver_expiry_blocks_send_and_next_request_succeeds(self):
        self.h = Harness(self, config=replace(self.h.config, connect_timeout=0.10, total_timeout=0.10, concurrent=1))

        def resolver(request, *args, deadline, **kwargs):
            if self.h.resolver.call_count == 1:
                Event().wait(deadline.remaining())
                deadline.remaining()
            self.h._resolve(request)

        self.h.resolver.side_effect = resolver
        with _dial(self.h.server) as client:
            client.sendall(raw_request(body=json_bytes(PROMPT)))
            self.error(read_response(client), 504, "request_timeout")
            self.assertEqual(client.recv(1), b"")
        self.h.transport.send.assert_not_called()
        self.assertEqual(self.h.http()[0], 200)

    def test_response_reader_uses_same_absolute_deadline_each_read(self):
        from lanes.api.http_transport import _read_bounded
        original = provider_json()
        sock = Mock()
        upstream = Mock()
        upstream.fp.raw._sock = sock
        deadline = Mock(spec=Deadline)
        deadline.remaining.side_effect = (0.08, 0.06, 0.03, ProviderFailure(ErrorCode.REQUEST_TIMEOUT))
        upstream.read1.return_value = original[:8]
        self.h.http()
        sealed = replace(self.h.transport.send.call_args.args[0], deadline=deadline)
        with self.assertRaises(ProviderFailure) as failure:
            _read_bounded(upstream, len(original), sealed)
        self.assertEqual(failure.exception.code, ErrorCode.REQUEST_TIMEOUT)
        self.assertEqual([call.args for call in sock.settimeout.call_args_list], [(0.08,), (0.03,)])
        self.assertEqual(upstream.read1.call_count, 2)
