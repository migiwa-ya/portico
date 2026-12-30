from base64 import b64encode
from dataclasses import replace
from email.message import Message
from http.client import IncompleteRead
from io import BytesIO
import os
from pathlib import Path
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from presets.openai_compatible.tests.go_test_support import no_network
from presets.openai_compatible.tests.cases import TEST_AUTHORIZATION, response, sse

from tests.http_support import WireTransport, SyntheticAuth
from presets.openai_compatible.codec import GO_ROUTE
from presets.openai_compatible.codec import GoOptions
from lanes.api import http_transport, worker_http
from portico.contracts import ErrorCode, PreparedCall, ProviderFailure, ProviderResult, Usage
from presets.openai_compatible.codec import GO_URL, GoAdapter, decode_go_json, seal_go_request


class ObsResponse(BytesIO):
    def __init__(self, body, length=None):
        super().__init__(body)
        self.length = length
        self.read_sizes = []

    def read(self, size):
        self.read_sizes.append(size)
        return super().read(size)


class WorkerHttpTests(unittest.TestCase):
    def setUp(self):
        self.prepared = PreparedCall("test", GO_ROUTE, "test", (), 80, GoOptions("session"))
        self.sealed = seal_go_request(self.prepared, response_limit_bytes=4096)
        boundary = no_network()
        boundary.__enter__()
        self.addCleanup(boundary.__exit__, None, None, None)

    @staticmethod
    def sign(request, connection, *, allowed_hosts, deadline):
        request.add_unredirected_header("Authorization", TEST_AUTHORIZATION)

    def assert_failure(self, expected, action, *, status=None):
        with self.assertRaises(ProviderFailure) as raised:
            action()
        self.assertEqual((raised.exception.code, raised.exception.status), (expected, status))
        self.assertEqual(str(raised.exception), expected.value)

    def test_response_limit_and_truncation(self):
        for length, payload, expected in (
            (None, b"1234", None),
            (None, b"12345", ErrorCode.RESPONSE_TOO_LARGE),
            (3, b"12", ErrorCode.UPSTREAM_FAILURE),
        ):
            with self.subTest(length=length, payload=payload):
                fake = ObsResponse(payload, length)
                opener = Mock()
                opener.open.return_value = fake
                request = replace(self.sealed, response_limit_bytes=4)
                with patch.object(http_transport, "build_opener", return_value=opener):
                    action = lambda: WireTransport().send(request)
                    if expected is None:
                        self.assertEqual(action(), payload)
                    else:
                        self.assert_failure(expected, action)
                self.assertLessEqual(max(fake.read_sizes), 5)
                self.assertTrue(fake.closed)

    def test_rechecks_response_limit_before_decoding(self):
        transport = Mock()
        transport.send.return_value = b"x" * 4097
        decoder = Mock()
        auth = SyntheticAuth(transport, self.sign)
        self.assert_failure(ErrorCode.RESPONSE_TOO_LARGE, lambda: auth.exchange(self.sealed, decoder))
        decoder.assert_not_called()

    def test_response_limit_preserves_mutation_outcome_uncertainty(self):
        credentials = SyntheticAuth(None, self.sign)
        for response in (b"x" * 4097, ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)):
            for mutation, expected in ((True, ErrorCode.OUTCOME_UNKNOWN), (False, ErrorCode.RESPONSE_TOO_LARGE)):
                with self.subTest(mutation=mutation, from_transport=isinstance(response, ProviderFailure)):
                    transport = Mock()
                    transport.send.side_effect = [response]
                    decoder = Mock()
                    self.assert_failure(expected, lambda: worker_http.exchange(
                        self.sealed, decoder, credentials, transport, mutation=mutation))
                    decoder.assert_not_called()

    def test_other_mutation_failures_remain_outcome_unknown(self):
        credentials = SyntheticAuth(None, self.sign)
        for response in (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, request_sent=True), b"{"):
            with self.subTest(from_transport=isinstance(response, ProviderFailure)):
                transport = Mock()
                transport.send.side_effect = [response]
                self.assert_failure(ErrorCode.OUTCOME_UNKNOWN, lambda: worker_http.exchange(
                    self.sealed, decode_go_json, credentials, transport, mutation=True))

    def test_http_errors_keep_status_only_and_close_without_reading(self):
        for status, code in (
            (401, ErrorCode.UNAUTHORIZED), (403, ErrorCode.UNAUTHORIZED), (429, ErrorCode.UPSTREAM_FAILURE),
        ):
            with self.subTest(status=status):
                body = ObsResponse(b"synthetic diagnostic")
                error = HTTPError(GO_URL, status, "synthetic reason", {}, body)
                opener = SimpleNamespace(open=Mock(side_effect=error))
                with patch.object(http_transport, "build_opener", return_value=opener):
                    self.assert_failure(code, lambda: WireTransport().send(self.sealed), status=status)
                self.assertTrue(body.closed)
                self.assertEqual(body.read_sizes, [])

    def test_tls_timeout_and_interrupted_body_have_fixed_errors(self):
        for error in (ssl.SSLCertVerificationError("fixture"), TimeoutError("fixture"),
                      IncompleteRead(b"fixture", 5)):
            with self.subTest(error=error):
                opener = SimpleNamespace(open=Mock(side_effect=error))
                with patch.object(http_transport, "build_opener", return_value=opener):
                    self.assert_failure(ErrorCode.UPSTREAM_FAILURE, lambda: WireTransport().send(self.sealed))
                self.assertEqual(opener.open.call_args.kwargs, {"timeout": 600})

    def test_real_urllib_handlers_refuse_redirects_through_environment_proxy(self):
        headers = Message()
        headers["Location"] = "https://example.invalid/"
        opens = []

        def https_open(handler, request):
            self.assertEqual(handler._context.verify_mode, ssl.CERT_REQUIRED)
            self.assertTrue(handler._context.check_hostname)
            opens.append((request.full_url, request.host, request._tunnel_host))
            result = addinfourl(BytesIO(b""), headers, request.full_url, code=302)
            result.msg = "Found"
            return result

        with patch.dict(os.environ, {"https_proxy": "http://egress.invalid:8888", "no_proxy": "localhost"}, clear=True), \
                patch.object(HTTPSHandler, "https_open", https_open):
            self.assert_failure(ErrorCode.UPSTREAM_FAILURE, lambda: WireTransport().send(self.sealed), status=302)
        self.assertEqual(opens, [(GO_URL, "egress.invalid:8888", "opencode.ai")])

    def test_sends_via_environment_proxy_with_fixed_connect_target(self):
        payload = response()
        reply = addinfourl(BytesIO(payload), Message(), GO_URL, code=200)
        reply.reason = "OK"
        connection = Mock(sock=None)
        connection.getresponse.return_value = reply
        auth = SyntheticAuth(WireTransport(), self.sign)
        with patch.dict(os.environ, {"https_proxy": "http://egress.invalid:8888", "no_proxy": "localhost"}, clear=True), \
                patch("http.client.HTTPSConnection", return_value=connection) as dial:
            result = auth.exchange(self.sealed, decode_go_json)
        self.assertEqual(result.reply, "Reply")
        dial.assert_called_once()
        self.assertEqual(dial.call_args.args, ("egress.invalid:8888",))
        connection.set_tunnel.assert_called_once_with("opencode.ai", headers={})
        connection.request.assert_called_once()
        method, path, body, headers = connection.request.call_args.args
        self.assertEqual((method, path, body), ("POST", "/inference/go/v1/chat/completions", self.sealed.body))
        self.assertEqual(headers["Host"], "opencode.ai")
        self.assertEqual(headers["Authorization"], TEST_AUTHORIZATION)

    def _check_inherited_keylog(self, code):
        with TemporaryDirectory() as tmp:
            keylog = Path(tmp, "tls.keys")
            subprocess.run([sys.executable, "-BS", "-c", dedent(code), str(keylog)],
                           cwd=Path(__file__).resolve().parents[3], env={"SSLKEYLOGFILE": str(keylog)},
                           check=True, timeout=10)
            self.assertFalse(keylog.exists())

    def test_tls_context_does_not_open_inherited_keylog(self):
        self._check_inherited_keylog("""
            import os, ssl, sys
            from unittest.mock import patch

            assert os.environ["SSLKEYLOGFILE"] == sys.argv[1]
            from lanes.api import http_transport
            with patch.object(ssl, "create_default_context",
                              side_effect=AssertionError("factory can enable SSLKEYLOGFILE")):
                context = http_transport._tls_context()
            if sys.platform == "darwin":
                assert "SSLKEYLOGFILE" not in os.environ
            elif sys.platform != "linux":
                assert os.environ["SSLKEYLOGFILE"] == sys.argv[1]
            assert getattr(context, "keylog_filename", None) is None
            assert context.verify_mode == ssl.CERT_REQUIRED
            assert context.check_hostname
        """)

    @unittest.skipUnless(sys.platform == "linux", "Linux startup key log policy")
    def test_linux_startup_removes_inherited_keylog_before_tls(self):
        self._check_inherited_keylog("""
            import os, ssl, subprocess, sys

            assert os.environ["SSLKEYLOGFILE"] == sys.argv[1]
            from lanes.api import http_transport

            def check_removed():
                assert "SSLKEYLOGFILE" not in os.environ
                # With no env override, exec inherits the native environment.
                subprocess.run([sys.executable, "-IBS", "-c",
                                "import os; assert 'SSLKEYLOGFILE' not in os.environ"], check=True)

            check_removed()
            ssl.create_default_context()
            http_transport._tls_context()
            check_removed()
        """)

    def test_tls_context_uses_the_os_bundle_on_macos(self):
        calls = []
        with patch.object(http_transport.sys, "platform", "darwin"), \
                patch.object(ssl.SSLContext, "load_verify_locations", lambda self, **kw: calls.append(kw)), \
                patch.object(ssl.SSLContext, "load_default_certs",
                             side_effect=AssertionError("python.org builds have no default bundle")):
            http_transport._tls_context()
        self.assertEqual(calls, [{"cafile": http_transport.MACOS_ROOTS}])

    def test_chat_rejects_encoded_bearer_with_only_the_key_known(self):
        secret = TEST_AUTHORIZATION.split()[1]
        reply = b64encode(TEST_AUTHORIZATION.encode()).decode()
        result = ProviderResult(reply, "stop", 0, Usage())
        self.assert_failure(ErrorCode.UPSTREAM_FAILURE, lambda: worker_http.checked_result(result, (secret,)))

    def test_rejects_credential_reflected_in_json_usage_or_assembled_sse(self):
        token = TEST_AUTHORIZATION.split()[1]
        transport = Mock()
        auth = SyntheticAuth(transport, self.sign)
        adapter = GoAdapter(auth, response_limit_bytes=4096)
        cases = (
            (self.prepared, response(reply=token)),
            (self.prepared, response(reply=b64encode(b"x" + TEST_AUTHORIZATION.encode()).decode())),
            (self.prepared, response(usage={"opencode": {"extra": token}})),
            (replace(self.prepared, options=GoOptions("session", stream=True)), sse(
                {"choices": [{"delta": {"content": token[:5]}}]},
                {"choices": [{"delta": {"content": token[5:]}}]},
            )),
        )
        for call, payload in cases:
            with self.subTest(payload=payload):
                transport.send.return_value = payload
                self.assert_failure(ErrorCode.UPSTREAM_FAILURE, lambda: adapter.call(call))
