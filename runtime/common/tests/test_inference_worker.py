from tests import require_presets

require_presets("openai_compatible", "gemini")

from dataclasses import replace
from email.message import Message
from io import BytesIO
import json
import ssl
from socket import SHUT_WR, socketpair
from threading import Thread
from time import monotonic
from unittest import TestCase
from unittest.mock import patch
from urllib.response import addinfourl

from lanes.api import http_transport

from lanes.registration import source_snapshot
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed_worker import SIZE
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from runtime.common.inference_worker import run_worker


class MacInferenceWorkerTests(TestCase):
    secret = "synthetic-worker-key-12345"

    def run_job(self, seat_id, text, *, bad_model=False, extra_key_bytes=False, default_transport=False, **changes):
        snapshot = source_snapshot()
        preset = snapshot.enabled[seat_id].preset
        assignment = WorkerAssignment(snapshot.generation, "request", preset.id, preset.driver,
                                      preset.operation, seat_id, monotonic() + 2, 8192, 8192, "lease")
        assignment = replace(assignment, **changes)
        headers = []

        class Transport:
            def send(inner_self, authorized):
                headers.append(dict(authorized.request.headers))
                if preset.driver == "gemini":
                    body = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": text}]}}]}
                else:
                    body = {"choices": [{"finish_reason": "stop", "message": {"content": text}}]}
                return json.dumps(body).encode()

        entry, worker = socketpair()
        bridge, credential = socketpair()
        with entry, worker, bridge, credential:
            raw = self.secret.encode()
            bridge.sendall(SIZE.pack(len(raw)) + raw + (b"x" if extra_key_bytes else b""))
            bridge.shutdown(SHUT_WR)
            thread = Thread(target=run_worker, args=(worker, credential, assignment, snapshot),
                            kwargs={"image_limit": 1024, "transport": None if default_transport else Transport()})
            thread.start()
            payload = {"model": "other" if bad_model else seat_id,
                       "messages": [{"role": "user", "content": "question"}]}
            try:
                result = exchange_with_worker(entry, assignment, payload)
            except ProviderFailure as failure:
                result = failure
            finally:
                thread.join()
        return result, headers

    def test_both_drivers_apply_credential_in_worker(self):
        for seat_id, name, value in (
                ("glm-5.3-flash", "authorization", "Bearer " + self.secret),
                ("gemini-3.8-flash", "x-goog-api-key", self.secret)):
            with self.subTest(seat=seat_id):
                result, headers = self.run_job(seat_id, "answer")
                self.assertEqual(len(headers), 1)
                self.assertEqual(headers[0][name], value)
                self.assertEqual(result.reply, "answer")
                self.assertNotIn(self.secret, repr(result))

    def test_reflection_is_replaced_with_fixed_error(self):
        result, headers = self.run_job("gemini-3.8-flash", self.secret)
        self.assertEqual(len(headers), 1)
        self.assertEqual(result.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertNotIn(self.secret, repr(result))

    def test_invalid_request_and_credential_frame_prevent_send(self):
        for options, code in (({"bad_model": True}, ErrorCode.INVALID_REQUEST),
                              ({"extra_key_bytes": True}, ErrorCode.CREDENTIAL_UNAVAILABLE)):
            with self.subTest(code=code):
                result, headers = self.run_job("glm-5.3-flash", "answer", **options)
                self.assertEqual(result.code, code)
                self.assertEqual(headers, [])

    def test_wrong_assignment_prevents_send(self):
        for field in ("generation", "lane_id", "driver", "operation", "seat"):
            with self.subTest(field=field):
                result, headers = self.run_job("glm-5.3-flash", "answer", **{field: "other"})
                self.assertEqual(result.code, ErrorCode.INVALID_REQUEST)
                self.assertEqual(headers, [])

    def test_worker_transport_rejects_redirect_and_tls_name_error(self):
        opened = []

        def https_open(handler, request):
            opened.append(request.full_url)
            self.assertTrue(handler._context.check_hostname)
            self.assertEqual(handler._context.verify_mode, ssl.CERT_REQUIRED)
            headers = Message()
            headers["Location"] = "https://unapproved.invalid/"
            redirected = addinfourl(BytesIO(b"fixture"), headers, request.full_url, code=302)
            redirected.msg = "fixture redirect"
            return redirected

        with patch.object(http_transport.HTTPSHandler, "https_open", https_open):
            result, _ = self.run_job("glm-5.3-flash", "", default_transport=True)
        self.assertEqual(result.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertEqual(len(opened), 1)
        with patch.object(http_transport.HTTPSHandler, "https_open",
                          side_effect=ssl.SSLCertVerificationError(self.secret)) as https:
            result, _ = self.run_job("glm-5.3-flash", "", default_transport=True)
        https.assert_called_once()
        self.assertEqual(result.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertNotIn(self.secret, repr(result))

        original_send = http_transport.UrllibTransport._send

        def expire(transport, request, **kwargs):
            with patch("portico.contracts.monotonic", return_value=request.deadline.expires_at):
                return original_send(transport, request, **kwargs)

        with patch.object(http_transport.UrllibTransport, "_send", expire), \
                patch.object(http_transport, "_connect_tcp") as dial:
            result, _ = self.run_job("glm-5.3-flash", "", default_transport=True)
        dial.assert_not_called()
        self.assertEqual(result.code, ErrorCode.REQUEST_TIMEOUT)
