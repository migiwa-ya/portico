import base64
from contextlib import redirect_stdout
from email.message import Message
from email.parser import BytesParser
from email.policy import default
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from presets.openai_image.tools import probe_openai_image as probe


KEY = "sk-fake-image-probe-example"
PAID = ["--model", "gpt-image-fake", "--size", "512x512", "--quality", "low", "--yes"]
GUARDS = ["--spend-ok", "--max-images", "2"]


class FakeTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def send(self, request):
        self.requests.append(request)
        status, body, headers = next(self.responses)
        if isinstance(body, Exception):
            raise body
        request.receipt(status, headers)
        return body if isinstance(body, bytes) else json.dumps(body).encode()


class ProbeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.log = self.root / "results.jsonl"
        self.png = probe.synthetic_png()
        self.encoded = base64.b64encode(self.png).decode()

    def invoke(self, args, transport=None):
        stdout = io.StringIO()
        with patch.object(probe, "getpass", return_value=KEY), redirect_stdout(stdout):
            status = probe.main(["--output", str(self.log), *args], transport=transport)
        return status, stdout.getvalue()

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_spend_guard_requires_both_flags_before_models(self):
        for guard in ([], ["--spend-ok"], ["--max-images", "2"]):
            with self.subTest(guard=guard):
                transport = FakeTransport()
                rc, _ = self.invoke(["--stages", "models,generate", *PAID, *guard], transport)
                self.assertEqual(rc, 2)
                self.assertEqual(transport.requests, [])
                self.assertFalse(self.log.exists())

    def test_total_requested_images_checked_before_any_send(self):
        transport = FakeTransport()
        rc, _ = self.invoke(["--stages", "models,generate,edit", *PAID,
                             "--spend-ok", "--max-images", "1"], transport)
        self.assertEqual(rc, 2)
        self.assertEqual(transport.requests, [])

    def test_paid_settings_required(self):
        transport = FakeTransport()
        self.assertEqual(self.invoke(["--stages", "generate", *GUARDS], transport)[0], 2)
        self.assertEqual(transport.requests, [])

    def test_models_is_the_default_and_records_catalog_metadata(self):
        transport = FakeTransport((200, {"data": [
            {"id": "other", "created": 1},
            {"id": "gpt-image-test", "created": 12, "owned_by": "test"},
        ]}, {"x-request-id": "req-test"}))
        rc, stdout = self.invoke([], transport)
        self.assertEqual(rc, 0)
        self.assertIn("models PASS ok", stdout)
        request, = transport.requests
        self.assertEqual((request.seal.method, request.seal.url, request.seal.body),
                         ("GET", "https://api.openai.com/v1/models", b""))
        row, = self.records()
        self.assertEqual(row["models"], [{"id": "gpt-image-test", "created": 12, "owned_by": "test"}])
        self.assertEqual(row["supported_operations"], "unverified")
        self.assertEqual(row["supported_parameters"], "unverified")
        self.assertEqual(row["request_id"], "req-test")

    def test_multipart_and_usage_and_public_files(self):
        usage = {"total_tokens": 13, "input_tokens": 3, "output_tokens": 10,
                 "input_tokens_details": {"image_tokens": 2, "text_tokens": 1}}
        payload = {"data": [{"b64_json": self.encoded, "revised_prompt": "private prompt"}],
                   "usage": usage}
        transport = FakeTransport((200, payload, {}), (200, payload, {}))
        assets = self.root / "images"
        self.log.touch(mode=0o600)
        rc, stdout = self.invoke(["--stages", "generate,edit", *PAID, *GUARDS,
                                  "--save-dir", str(assets)], transport)
        self.assertEqual(rc, 0, stdout)
        generate, edit = [request.seal for request in transport.requests]
        self.assertEqual(generate.url, "https://api.openai.com/v1/images/generations")
        fields = json.loads(generate.body)
        self.assertEqual(fields["n"], 1)
        self.assertEqual(fields["output_format"], "png")
        self.assertEqual(edit.url, "https://api.openai.com/v1/images/edits")
        mime = self.parse_multipart(edit)
        image_part = list(mime.iter_parts())[-1]
        self.assertEqual(image_part.get_param("name", header="content-disposition"), "image[]")
        self.assertEqual(image_part.get_content_type(), "image/png")
        self.assertEqual(image_part.get_payload(decode=True), self.png)
        parts = {p.get_param("name", header="content-disposition"): p for p in mime.iter_parts()}
        self.assertEqual(parts["n"].get_content(), "1")
        self.assertEqual(parts["output_format"].get_content(), "png")
        generate_row, edit_row = self.records()
        self.assertEqual(generate_row["usage"], usage)
        self.assertEqual(edit_row["usage"], usage)
        self.assertNotIn("estimated_cost_usd", generate_row)
        self.assertEqual(edit_row["input_images"], [probe.png_metadata(self.png)])
        self.assertEqual(edit_row["output_images"], [dict(probe.png_metadata(self.png),
                            revised_prompt_present=True, revised_prompt_chars=14)])
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        self.assertEqual(len(list(assets.iterdir())), 2)
        for image in assets.iterdir():
            self.assertEqual(stat.S_IMODE(image.stat().st_mode), 0o600)
            self.assertEqual(image.read_bytes(), self.png)
        for secret in (KEY, self.encoded, "private prompt", *probe.PROMPTS.values()):
            self.assertNotIn(secret, stdout + self.log.read_text())

    def test_edit_accepts_two_reference_files_and_image_field_override(self):
        reference = self.root / "ref.png"
        reference.write_bytes(self.png)
        transport = FakeTransport((200, {"data": [{"b64_json": self.encoded}]}, {}))
        rc, stdout = self.invoke(["--stages", "edit", *PAID, *GUARDS, "--image-field", "image",
                                  "--reference", str(reference), "--reference", str(reference)], transport)
        self.assertEqual(rc, 0, stdout)
        mime = self.parse_multipart(transport.requests[0].seal)
        self.assertTrue(mime.get_boundary())
        parts = [p for p in mime.iter_parts() if p.get_content_type() == "image/png"]
        self.assertEqual([p.get_param("name", header="content-disposition") for p in parts],
                         ["image", "image"])
        self.assertEqual(len(self.records()[0]["input_images"]), 2)
        self.assertEqual(list(self.root.glob("*.png")), [reference])

    @staticmethod
    def parse_multipart(seal):
        media = dict(seal.headers)["content-type"]
        return BytesParser(policy=default).parsebytes(
            f"Content-Type: {media}\r\n\r\n".encode() + seal.body)

    def test_failure_does_not_retry_or_continue_to_edit(self):
        for status, payload, classification in (
            (None, TimeoutError(), "timeout"),
            (503, {"error": {"type": "server_error", "code": "unavailable", "param": None,
                             "message": "private prompt"}}, "http_error"),
            (200, b"{", "invalid_response"),
        ):
            with self.subTest(classification=classification):
                transport = FakeTransport((status, payload, {"x-request-id": "req-failure"}))
                rc, stdout = self.invoke(["--stages", "generate,edit", *PAID, *GUARDS], transport)
                self.assertEqual(rc, 1)
                self.assertIn(classification, stdout)
                self.assertEqual(len(transport.requests), 1)
        row = self.records()[1]
        self.assertEqual(row["http_status"], 503)
        self.assertEqual(row["request_id"], "req-failure")
        self.assertEqual(row["error"], {"type": "server_error", "code": "unavailable", "param": None})
        self.assertNotIn("private prompt", self.log.read_text())

    def test_reflected_key_rejected_in_body_and_request_id(self):
        for value, headers in (({"extra": KEY}, {}), ({}, {"x-request-id": KEY}),
                               ({"extra": base64.b64encode(b"x" + KEY.encode()).decode()}, {})):
            with self.subTest(headers=headers):
                transport = FakeTransport((200, {"data": [], **value}, headers))
                rc, stdout = self.invoke([], transport)
                self.assertEqual(rc, 1)
                self.assertIn("unsafe_response", stdout)
                self.assertNotIn(KEY, stdout + self.log.read_text())

    def test_estimate_uses_only_supplied_rates(self):
        prices = self.root / "prices.json"
        prices.write_text('{"version":"test","usd_per_million_tokens":{"input_tokens_details.image_tokens":8}}')
        transport = FakeTransport((200, {"data": [{"b64_json": self.encoded}],
                                        "usage": {"input_tokens_details": {"image_tokens": 25}}}, {}))
        rc, stdout = self.invoke(["--stages", "generate", *PAID, *GUARDS,
                                  "--price-table", str(prices)], transport)
        self.assertEqual(rc, 0, stdout)
        row, = self.records()
        self.assertEqual(row["estimated_cost_usd"], "0.0002")
        self.assertEqual(row["price_table_version"], "test")

    def test_transport_refuses_redirect(self):
        urls = []

        class Redirect(HTTPSHandler):
            def https_open(self, request):
                urls.append(request.full_url)
                headers = Message()
                headers["Location"] = "https://invalid.example/redirect"
                headers["x-request-id"] = "req-redirect"
                response = addinfourl(io.BytesIO(b"{}"), headers, request.full_url, 302)
                response.msg = "Found"
                return response

        with patch("lanes.api.http_transport._DeadlineHTTPSHandler", return_value=Redirect()):
            rc, stdout = self.invoke([])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL redirect", stdout)
        self.assertEqual(urls, ["https://api.openai.com/v1/models"])
        self.assertEqual(self.records()[0]["http_status"], 302)
