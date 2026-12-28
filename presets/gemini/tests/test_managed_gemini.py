"""Managed Gemini contract, using synthetic credentials and transport."""

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from io import BytesIO
import json
import socket
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from lanes.api import http_transport
from tests import http_support as runtime
from portico.public import MODELS_PATH, json_bytes, validate_managed_selection
from tests.registration_support import fixture_snapshot

GEMINI_URL = fixture_snapshot().bindings["gemini.generate"].url
from tests.public_http import FIXTURES, Harness, provider_json, raw_request


FLASH = "gemini-3.8-flash"
PRO = "gemini-pro-latest"
HOST = "generativelanguage.googleapis.com"
KEY = "synthetic-gemini-api-key-for-tests"
REQUEST = {"model": FLASH,
           "messages": [{"role": "user", "content": "hello"}]}
OK = {"candidates": [{"finishReason": "STOP", "content": {"role": "model", "parts": [
    {"text": "hidden thought", "thought": True}, {"text": "one", "thoughtSignature": "hidden signature"},
    {"text": " two"},
]}}], "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 4, "totalTokenCount": 19,
                        "thoughtsTokenCount": 3, "cachedContentTokenCount": 6}}
USAGE = {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 19,
         "completion_tokens_details": {"reasoning_tokens": 3}, "prompt_tokens_details": {"cached_tokens": 6}}


class ManagedGeminiTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.snapshot = fixture_snapshot()
        self.proxy = runtime.Proxy("synthetic.invalid:3128")
        self.resolver = Mock(side_effect=self.sign)
        self.h.transport.send.return_value = json_bytes(OK)

    def sign(self, request, connector, *, allowed_hosts, deadline):
        self.assertEqual(connector, "custom.google-gemini")
        self.assertEqual(allowed_hosts, [HOST])
        self.assertIsNone(request.get_header("X-goog-api-key"))
        request.add_header("x-goog-api-key", KEY)

    @contextmanager
    def service(self, snapshot=None, *, real_transport=False):
        snapshot = snapshot or self.snapshot
        service = runtime.build_service(
            self.h.config, snapshot=snapshot, proxy=self.proxy, resolver=self.resolver,
            transport=None if real_transport else self.h.transport,
        )
        with patch.object(self.h.server, "service", service):
            yield

    def assert_success_surfaces(self, request, finish, usage):
        status, _, raw = self.h.http(request)
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(body["choices"], [{"index": 0, "finish_reason": finish,
                                            "message": {"role": "assistant", "content": "one two"}}])
        self.assertEqual(body["usage"], usage)
        streamed = dict(request, stream=True, stream_options={"include_usage": True})
        status, _, raw = self.h.http(streamed)
        self.assertEqual(status, 200)
        delta, end, counts, done = raw.strip().split(b"\n\n")
        self.assertEqual(json.loads(delta[6:])["choices"][0]["delta"]["content"], "one two")
        self.assertEqual(json.loads(end[6:])["choices"][0]["finish_reason"], finish)
        self.assertEqual(json.loads(counts[6:])["usage"], usage)
        self.assertEqual(done, b"data: [DONE]")
        expected = (0, {"status": "ok", "reply": "one two", "finish_reason": finish,
                        "usage": usage, "error_code": None})
        for candidate in (request, streamed):
            self.assertEqual(self.h.cli(candidate), expected)

    def assert_failure_surfaces(self, request, code="upstream_failure", status=502, *, message=None):
        error = {"code": code}
        if message is not None:
            error["message"] = message
        for candidate in (dict(request, stream=False), dict(request, stream=True)):
            expected = (1, {"status": "error", "error_code": code, "reply": None,
                            "usage": None, "finish_reason": None})
            self.assertEqual(self.h.http(candidate), (status, "application/json", json_bytes({"error": error})))
            self.assertEqual(self.h.cli(candidate), expected)

    def test_stop_and_max_tokens_with_body_and_usage_on_all_surfaces(self):
        with self.service():
            self.assert_success_surfaces(REQUEST, "stop", USAGE)
            maximum = deepcopy(OK)
            maximum["candidates"][0]["finishReason"] = "MAX_TOKENS"
            self.h.transport.send.return_value = json_bytes(maximum)
            self.assert_success_surfaces(dict(REQUEST, model=PRO), "length", USAGE)
            self.assertEqual(self.h.transport.send.call_args.args[0].url, GEMINI_URL.format(upstream_model=PRO))

    def test_store_false_does_not_change_the_gemini_upstream_body(self):
        with self.service():
            self.assertEqual(self.h.http(REQUEST)[0], 200)
            baseline = self.h.transport.send.call_args.args[0].body
            self.assertEqual(self.h.http(dict(REQUEST, store=False))[0], 200)
            upstream = self.h.transport.send.call_args.args[0].body
            self.assertEqual(upstream, baseline)
            self.assertNotIn("store", json.loads(upstream))

    def test_cache_thoughts_and_missing_counts_stay_distinct_from_zero(self):
        with self.service():
            result = deepcopy(OK)
            result["usageMetadata"].pop("candidatesTokenCount")
            present = dict(USAGE)
            del present["completion_tokens"]
            self.h.transport.send.return_value = json_bytes(result)
            self.assert_success_surfaces(REQUEST, "stop", present)
            result["usageMetadata"]["candidatesTokenCount"] = 0
            self.h.transport.send.return_value = json_bytes(result)
            self.assert_success_surfaces(REQUEST, "stop", dict(present, completion_tokens=0))
            result.pop("usageMetadata")
            self.h.transport.send.return_value = json_bytes(result)
            self.assert_success_surfaces(REQUEST, "stop", {})

    def test_explicit_empty_text_at_token_limit_is_successful(self):
        payload = {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": ""}]}}],
                   "usageMetadata": {"candidatesTokenCount": 0}}
        with self.service():
            self.h.transport.send.return_value = json_bytes(payload)
            status, _, body = self.h.http(REQUEST)
            self.assertEqual(status, 200)
            result = json.loads(body)
            self.assertEqual(result["choices"][0]["message"]["content"], "")
            self.assertEqual(result["choices"][0]["finish_reason"], "length")
            self.assertEqual(result["usage"], {"completion_tokens": 0})
            self.assertEqual(self.h.cli(REQUEST), (0, {
                "status": "ok", "reply": "", "finish_reason": "length",
                "error_code": None, "usage": {"completion_tokens": 0},
            }))

    def test_fixed_failure_for_d4_empty_multiple_and_malformed_results(self):
        variants = (
            {"candidates": [{"finishReason": "MAX_TOKENS"}]},
            {"candidates": []}, {},
            {"promptFeedback": {"blockReason": "OTHER"}},
            dict(OK, promptFeedback={"blockReason": "OTHER"}),
            {"candidates": [{"finishReason": "SAFETY", "content": OK["candidates"][0]["content"]}]},
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "hidden", "thought": True}]}}]},
            {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"functionCall": {}}]}}]},
            {"candidates": OK["candidates"] * 2},
            dict(OK, usageMetadata={"candidatesTokenCount": True}),
            dict(OK, usageMetadata=None),
        )
        with self.service():
            for fixture in variants:
                with self.subTest(fixture=fixture):
                    self.h.transport.send.return_value = json_bytes(fixture)
                    self.assert_failure_surfaces(REQUEST)

    def test_authenticated_proxy_tunnels_to_each_bound_origin(self):
        class ProxySocket(socket.socket):
            def setsockopt(self, level, option, *args):
                if (level, option) != (socket.IPPROTO_TCP, socket.TCP_NODELAY):
                    super().setsockopt(level, option, *args)

        def proxy_exchange(client, body):
            with client.makefile("rb") as reader:
                client.settimeout(5)
                connect_line = reader.readline()
                connect_headers = read_headers(reader)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                post = reader.readline()
                headers = read_headers(reader)
                outbound_body = reader.read(int(headers[b"content-length"]))
                client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: "
                               + str(len(body)).encode() + b"\r\n\r\n" + body)
                return connect_line, connect_headers, post, headers, outbound_body

        def read_headers(reader):
            headers = {}
            for line in iter(reader.readline, b"\r\n"):
                name, value = line.split(b":", 1)
                headers[name.lower()] = value.strip()
            return headers

        def sign(request, connector, *, allowed_hosts, deadline):
            if connector == "custom.opencode":
                self.assertEqual(allowed_hosts, ["opencode.ai"])
                self.h._resolve(request)
            else:
                self.sign(request, connector, allowed_hosts=allowed_hosts, deadline=deadline)

        key = "Basic " + b64encode(b"guest-runtime:synthetic-proxy-secret").decode()
        self.resolver.side_effect = sign
        cases = (
            ("glm-5.3-flash", "opencode.ai", "/inference/go/v1/chat/completions", provider_json()),
            (FLASH, HOST, f"/v1beta/models/{FLASH}:generateContent", json_bytes(OK)),
        )
        for model, host, path, body in cases:
            client, proxy = socket.socketpair()
            raw = ProxySocket(fileno=client.detach())
            with self.subTest(model=model), raw, proxy, \
                    ThreadPoolExecutor(max_workers=1) as server:
                self.proxy = runtime.Proxy("proxy.invalid:3128", key)
                exchange = server.submit(proxy_exchange, proxy, body)
                # Substitute the dial and TLS encryption. The real socket
                # carries CONNECT, proxy credentials and the origin POST.
                with self.service(real_transport=True), patch.object(http_transport, "_connect_tcp", return_value=raw), \
                        patch("ssl.SSLContext.wrap_socket", side_effect=lambda sock, **_: sock) as tls:
                    request = dict(REQUEST, model=model)
                    result = self.h.http(request)
                connect, connect_headers, post, headers, outbound = exchange.result(timeout=5)
                self.assertEqual(result[0], 200, result)
                self.assertEqual(connect, f"CONNECT {host}:443 HTTP/1.1\r\n".encode())
                self.assertEqual(connect_headers, {b"host": f"{host}:443".encode(),
                                                   b"proxy-authorization": key.encode()})
                self.assertEqual(post, f"POST {path} HTTP/1.1\r\n".encode())
                self.assertEqual(headers[b"host"], host.encode())
                self.assertNotIn(b"proxy-authorization", headers)
                tls.assert_called_once()
                self.assertEqual(tls.call_args.kwargs["server_hostname"], host)
                if model == FLASH:
                    self.assertEqual(headers[b"x-goog-api-key"], KEY.encode())
                    self.assertEqual(json.loads(outbound)["contents"][0]["role"], "user")
                else:
                    self.assertIn(b"authorization", headers)
                    self.assertEqual(json.loads(outbound)["model"], model)
    def test_http_errors_do_not_publish_raw_error_body(self):
        def open_error(request, timeout):
            raise HTTPError(request.full_url, status, "synthetic private account",
                            {}, BytesIO(b'{"error":{"message":"synthetic private account"}}'))

        with self.service(real_transport=True), patch.object(http_transport, "build_opener", return_value=Mock(open=open_error)):
            for status in (400, 404):
                with self.subTest(status=status):
                    self.assert_failure_surfaces(REQUEST)
        with self.service(real_transport=True), patch.object(
                http_transport, "build_opener", return_value=Mock(open=Mock(side_effect=TimeoutError()))):
            self.assert_failure_surfaces(REQUEST, "request_timeout", 504)

    def test_images_turn_order_bindings_and_no_tools_or_gif(self):
        def image(mime, data):
            return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}

        png = b64encode((FIXTURES / "pixel.png").read_bytes()).decode("ascii")
        jpeg = b64encode((FIXTURES / "pixel.jpg").read_bytes()).decode("ascii")
        with self.service():
            for pictures in ((("image/png", png),), (("image/jpeg", jpeg),),
                             (("image/png", png), ("image/jpeg", jpeg))):
                request = dict(REQUEST, max_tokens=65536, messages=[
                    {"role": "system", "content": "system instructions"},
                    {"role": "user", "content": "turn one"},
                    {"role": "assistant", "content": "turn two"},
                    {"role": "user", "content": [{"type": "text", "text": "turn three"},
                                                 *(image(*picture) for picture in pictures)]},
                ])
                self.assert_success_surfaces(request, "stop", USAGE)
                sent = self.h.transport.send.call_args.args[0]
                self.assertEqual((sent.method, sent.url), ("POST", GEMINI_URL.format(upstream_model=FLASH)))
                self.assertEqual(dict((name.lower(), value) for name, value in sent.headers)["x-goog-api-key"], KEY)
                wire = json.loads(sent.body)
                self.assertEqual(wire, {
                    "systemInstruction": {"parts": [{"text": "system instructions"}]},
                    "generationConfig": {"maxOutputTokens": 65536},
                    "contents": [
                        {"role": "user", "parts": [{"text": "turn one"}]},
                        {"role": "model", "parts": [{"text": "turn two"}]},
                        {"role": "user", "parts": [{"text": "turn three"},
                            *({"inline_data": {"mime_type": mime, "data": data}} for mime, data in pictures)]},
                    ],
                })
            self.resolver.reset_mock()
            self.h.transport.send.reset_mock()
            tools = [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]
            history = [
                {"role": "assistant", "tool_calls": [{"id": "call-1", "type": "function",
                                                     "function": {"name": "read", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "call-1", "content": "prior result"},
            ]
            for request in (dict(REQUEST, tools=tools), dict(REQUEST, messages=history),
                            dict(REQUEST, max_tokens=65537), dict(REQUEST, reasoning_effort="low"),
                            dict(REQUEST, session="go-only")):
                self.assert_failure_surfaces(request, "invalid_request", 400)
            gif = {"role": "user", "content": [image("image/gif", "R0lGODlh")]}
            self.assert_failure_surfaces(dict(REQUEST, messages=[gif]), "invalid_request", 400,
                                         message="Unsupported image MIME type for 'image_url'")
            self.resolver.assert_not_called()
            self.h.transport.send.assert_not_called()

    def test_bound_api_key_reflection_and_unexpected_auth_header_fail_closed(self):
        with self.service():
            echoed = deepcopy(OK)
            echoed["candidates"][0]["content"]["parts"] = [{"text": KEY[:10]}, {"text": KEY[10:]}]
            self.h.transport.send.return_value = json_bytes(echoed)
            self.assert_failure_surfaces(REQUEST)
            self.h.transport.send.reset_mock()

            def wrong(request, connector, *, allowed_hosts, deadline):
                self.sign(request, connector, allowed_hosts=allowed_hosts, deadline=deadline)
                request.add_header("Authorization", "Bearer synthetic-wrong-header")

            self.resolver.side_effect = wrong
            self.assert_failure_surfaces(REQUEST, "credential_unavailable", 503)
            self.h.transport.send.assert_not_called()

    def test_regular_seats_and_pending_rollback(self):
        with self.service():
            models = json.loads(self.h.raw(raw_request(method="GET", target=MODELS_PATH))[2])
            ids = [model["id"] for model in models["data"]]
            self.assertIn(FLASH, ids)
            self.assertIn(PRO, ids)
            validate_managed_selection(self.snapshot.catalog, FLASH, FLASH)
            validate_managed_selection(self.snapshot.catalog, PRO, FLASH)
        with self.service(fixture_snapshot(go_only=True)):
            for model in (FLASH, PRO):
                self.assert_failure_surfaces(dict(REQUEST, model=model), "unknown_model", 400)
        self.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()
