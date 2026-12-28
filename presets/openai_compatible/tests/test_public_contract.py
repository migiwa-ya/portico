from base64 import b64encode
from email.message import Message as Headers
from http import HTTPStatus
from io import BytesIO
import json
import os
from pathlib import Path
from subprocess import run
import sys
from threading import Event
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler


from portico import broker
from tests import http_support as runtime
from portico import cli
from tests.registration_support import fixture_snapshot, read_pending_go
from portico.contracts import ToolCall
from portico.core import InvalidRequest
from presets.openai_compatible.codec import GO_METHOD, GO_URL
from portico.public import json_bytes, parse_tool_calls

from tests.public_http import CATALOG, Config, FIXTURES, Harness, LOCAL, PROMPT, SESSION, SURROGATE, provider_json, provider_sse
from tests.public_http import _dial, raw_request, read_response


GO_MESSAGES = [{"role": "user", "content": [{"type": "text", "text": PROMPT["messages"][0]["content"]}]}]
EXPLICIT_EMPTY_ERROR = {"error": {"code": "empty_body_length"}}
MANAGED_PROXY = "egress.invalid:3128"
CEILINGS = {
    "glm-5.3-flash": 131072,
    "glm-5.3": 131072,
    "deepseek-v4.1-flash": 384000,
    "deepseek-v4-pro": 384000,
    "qwen4-max": 262144,
    "kimi-k3.1-pro": 1048576,
    "hy4": 65536,
    "step-5": 65536,
    "kimi-k3": 1048576,
    "qwen3.8-max": 131072,
    "qwen3.8-flash": 131072,
    "qwen3.7-plus": 65536,
    "longcat-2.5": 262144,
    "hy4-flash": 65536,
    "glm-5.4": 131072,
    "deepseek-v4.1-flash-fast": 384000,
}
IMAGE_MODELS = (
    "deepseek-v4.1-flash", "hy4", "kimi-k3.1-pro", "qwen4-max", "glm-5.3-flash",
    "kimi-k3", "qwen3.8-max", "qwen3.8-flash", "qwen3.7-plus", "longcat-2.5",
    "hy4-flash", "glm-5.4", "deepseek-v4.1-flash-fast",
)


class PublicContractFixture:
    def setUp(self):
        self.h = Harness(self)

    def assert_error(self, response, code):
        self.assertEqual(response, (1, {
            "status": "error", "reply": None, "usage": None, "finish_reason": None, "error_code": code,
        }))


class PublicContractTests(PublicContractFixture, unittest.TestCase):
    def test_cli_preserves_go_tool_call_id(self):
        name = "fixture_read"
        call = ToolCall("chatcmpl-tool-fixture", name, '{"path":"test.txt"}').wire()
        request = dict(PROMPT, tools=[{"type": "function", "function": {"name": name}}], tool_choice="auto")
        payload = {"choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                                "finish_reason": "tool_calls"}]}
        self.h.transport.send.return_value = json_bytes(payload)
        status, envelope = self.h.cli(request)
        self.assertEqual((status, envelope["finish_reason"], envelope["tool_calls"]), (0, "tool_calls", [call]))
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual((sealed.method, sealed.url), (GO_METHOD, GO_URL))
        self.assertEqual(json.loads(sealed.body)["tools"], request["tools"])
        self.assertEqual(json.loads(sealed.body)["tool_choice"], "auto")

    def test_cli_json_tool_call_indexes_are_optional_and_omitted_from_public_result(self):
        name = "fixture_read"
        calls = [ToolCall(f"call_{index}", name, "{}").wire() for index in range(2)]
        request = dict(PROMPT, tools=[{"type": "function", "function": {"name": name}}])
        indexed = [dict(call, index=index) for index, call in enumerate(calls)]
        for upstream_calls in (indexed, calls, [calls[0], indexed[1]]):
            with self.subTest(upstream_calls=upstream_calls):
                self.h.transport.send.return_value = json_bytes({"choices": [{
                    "message": {"tool_calls": upstream_calls}, "finish_reason": "tool_calls",
                }]})
                status, envelope = self.h.cli(request)
                self.assertEqual((status, envelope["tool_calls"]), (0, calls))

    def test_public_parse_tool_calls_rejects_index(self):
        call = ToolCall("call_0", "fixture_read", "{}").wire()
        with self.assertRaises(InvalidRequest):
            parse_tool_calls([dict(call, index=0)])

    def test_cli_rejects_escaped_proxy_password_in_decoded_tool_arguments(self):
        password = 'proxy-"quote"-\\slash'
        authorization = "Basic " + b64encode(("guest-runtime:" + password).encode("ascii")).decode("ascii")
        proxy = runtime.Proxy(MANAGED_PROXY, authorization, password)
        self.h.server.service = runtime.build_service(
            self.h.config, resolver=self.h.resolver, transport=self.h.transport, proxy=proxy,
        )
        name = "fixture_read"
        request = dict(PROMPT, tools=[{"type": "function", "function": {"name": name}}])
        for data in ({"outer": [{password: "ordinary"}]}, {"outer": [{"path": password}]}):
            arguments = json.dumps(data)
            self.assertNotIn(password, arguments)
            call = ToolCall("chatcmpl-tool-fixture", name, arguments).wire()
            self.h.transport.send.return_value = json_bytes({
                "choices": [{"message": {"content": None, "tool_calls": [call]}, "finish_reason": "tool_calls"}],
            })
            self.assert_error(self.h.cli(request), "upstream_failure")

    def test_image_forwarding_preserves_order_and_data_for_unchecked_go_models(self):
        parts = [{"type": "text", "text": "compare these"}]
        for mime, filename in (("image/jpeg", "pixel.jpg"), ("image/png", "pixel.png")):
            data = b64encode((FIXTURES / filename).read_bytes()).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
        messages = [{"role": "user", "content": parts}]
        for model in IMAGE_MODELS:
            with self.subTest(model=model):
                self.h.transport.send.reset_mock()
                request = dict(PROMPT, model=model, messages=messages)
                self.assertEqual(self.h.cli(request)[0], 0)
                self.assertEqual(self.h.http(request)[0], 200)
                self.assertEqual(self.h.transport.send.call_count, 2)
                for call in self.h.transport.send.call_args_list:
                    wire = json.loads(call.args[0].body)
                    self.assertEqual((wire["model"], wire["messages"]), (model, messages))

    def test_image_seats_models_reject_mime_types_outside_jpeg_and_png(self):
        samples = (("image/gif", b"GIF89a"), ("image/webp", b"RIFF\x04\x00\x00\x00WEBP"),
                   ("image/bmp", b"BM"))
        error = (400, "application/json", json_bytes({"error": {
            "code": "invalid_request", "message": "Unsupported image MIME type for 'image_url'",
        }}))
        for model in IMAGE_MODELS:
            for mime, data in samples:
                with self.subTest(model=model, mime=mime):
                    encoded = b64encode(data).decode("ascii")
                    part = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}
                    request = dict(PROMPT, model=model, messages=[{"role": "user", "content": [part]}])
                    self.assert_error(self.h.cli(request), "invalid_request")
                    self.assertEqual(self.h.http(request), error)
                    self.h.resolver.assert_not_called()
                    self.h.transport.send.assert_not_called()

    def test_images_are_rejected_before_send_for_text_only_and_unavailable_seats(self):
        data = b64encode((FIXTURES / "pixel.png").read_bytes()).decode("ascii")
        messages = [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
        ]}]
        snapshot = fixture_snapshot(go_only=True, source=read_pending_go)
        self.h = Harness(self, catalog=snapshot.catalog)
        for model, code in (("glm-5.3", "invalid_request"), ("deepseek-v4-pro", "invalid_request"),
                            ("synthetic-pending", "unknown_model")):
            with self.subTest(model=model):
                request = dict(PROMPT, model=model, messages=messages)
                self.assert_error(self.h.cli(request), code)
                error = {"code": code}
                if code == "invalid_request":
                    error["message"] = "Unsupported image MIME type for 'image_url'"
                self.assertEqual(self.h.http(request), (400, "application/json", json_bytes({"error": error})))
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_broker_wire_contract(self):
        request = dict(PROMPT, max_tokens=7000, reasoning_effort="low", session="ssr-text-P04-C02")
        response = self.h.cli(request)
        self.assertEqual(response, (0, {
            "status": "ok", "reply": "hello", "finish_reason": "stop", "error_code": None,
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
                      "completion_tokens_details": {"reasoning_tokens": 0},
                      "prompt_tokens_details": {"cached_tokens": 0}, "cost": 4},
        }))
        self.h.resolver.assert_called_once()
        self.h.transport.send.assert_called_once()
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual((sealed.method, sealed.url), (GO_METHOD, GO_URL))
        headers = {name.lower(): value for name, value in sealed.headers}
        self.assertEqual(headers["authorization"], "Bearer " + SURROGATE)
        self.assertEqual(headers["x-opencode-session"], request["session"])
        self.assertNotIn(LOCAL, repr(headers))
        self.assertEqual(json.loads(sealed.body), dict(PROMPT, messages=GO_MESSAGES,
                                                      max_tokens=7000, reasoning_effort="low"))
    def test_resolver_failure_does_not_send(self):
        self.h.resolver.side_effect = RuntimeError(SURROGATE)
        self.assert_error(self.h.cli(), "credential_unavailable")
        self.h.resolver.assert_called_once()
        self.h.transport.send.assert_not_called()

    def test_cli_executable_rejects_arguments(self):
        path = Path(cli.__file__).resolve().parents[1]
        result = run([sys.executable, "-B", "-m", "portico.cli", "--direct"],
                     input=json_bytes(PROMPT), capture_output=True, timeout=5,
                     env={"PYTHONPATH": os.fspath(path), "PORTICO_LOCAL_TOKEN": LOCAL, "NO_PROXY": "*"})
        self.assertEqual(result.stderr, b"")
        self.assertEqual(result.stdout.count(b"\n"), 1)
        self.assert_error((result.returncode, json.loads(result.stdout)), "invalid_request")

    def test_arguments_rejected_before_reading_input(self):
        for args in (("--direct",), ("unexpected",), ("--direct", "extra")):
            with self.subTest(args=args):
                stdin, stdout = Mock(), BytesIO()
                status = cli.run(args, stdin, stdout, {})
                self.assert_error((status, json.loads(stdout.getvalue())), "invalid_request")
                stdin.read.assert_not_called()

    def test_cli_auth_cannot_publish_an_echoed_surrogate(self):
        self.h.transport.send.return_value = provider_json(reply=SURROGATE)
        self.assert_error(self.h.cli(), "upstream_failure")

    def test_broker_defaults_to_sixty_seconds(self):
        config = runtime.config_from_env({"PORTICO_LOCAL_TOKEN": LOCAL})
        service = runtime.build_service(config, resolver=self.h.resolver, transport=self.h.transport)
        server = broker.Broker(config, service, bind_and_activate=False)
        self.addCleanup(server.server_close)
        self.assertEqual(config.total_timeout, 60.0)
        http_started = monotonic()
        with _dial(server) as client:
            client.sendall(raw_request(body=json_bytes(PROMPT)))
            self.assertEqual(read_response(client)[0], 200)
        http_finished = monotonic()
        http = self.h.transport.send.call_args.args[0]
        self.assertEqual(http.timeout_seconds, 60.0)
        self.assertLessEqual(http_started + 60.0, http.deadline.expires_at)
        self.assertLessEqual(http.deadline.expires_at, http_finished + 60.0)
        self.assertEqual(Config.from_env({"PORTICO_TOTAL_TIMEOUT": "90"}, allow_missing_token=True).total_timeout, 90.0)
        with self.assertRaises(ValueError):
            Config.from_env({"PORTICO_TOTAL_TIMEOUT": "601"}, allow_missing_token=True)

    def test_broker_timeout_returns_while_resolver_is_blocked_and_prevents_send(self):
        self.h = Harness(self, config=Config(LOCAL, connect_timeout=0.2, total_timeout=0.2))
        entered, release, finished = Event(), Event(), Event()
        sent = self.h.transport.send

        def resolve(*args, **kwargs):
            entered.set()
            release.wait(3)
            Harness._resolve(*args, **kwargs)

        def evaluate(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            finally:
                finished.set()

        original = runtime.PublicService.evaluate_chat
        self.h.resolver.side_effect = resolve
        try:
            with patch.object(runtime.PublicService, "evaluate_chat", autospec=True, side_effect=evaluate):
                result = self.h.http()
            self.assertEqual(result, (504, "application/json", json_bytes({"error": {"code": "request_timeout"}})))
            self.assertTrue(entered.is_set())
            self.assertFalse(finished.is_set())
        finally:
            release.set()
        self.assertTrue(finished.wait(2))
        sent.assert_not_called()
        self.h.resolver.side_effect = Harness._resolve
        self.assertEqual(self.h.http()[0], 200)

    def test_model_ceilings_match_audit_and_reject_one_above_each_ceiling(self):
        catalog = CATALOG
        self.assertEqual({model.id: model.public_max_tokens_limit for model in catalog.models
                          if model.state == "enabled"}, CEILINGS)
        for model, ceiling in CEILINGS.items():
            with self.subTest(model=model):
                request = dict(PROMPT, model=model, max_tokens=ceiling)
                self.assertEqual(self.h.http(request)[0], 200)
                self.assertEqual(json.loads(self.h.transport.send.call_args.args[0].body)["max_tokens"], ceiling)
                request["max_tokens"] += 1
                self.h.transport.send.reset_mock()
                self.assert_error(self.h.cli(request), "invalid_request")
                self.h.transport.send.assert_not_called()


    def test_relay_limits_work_in_json_and_sse_and_bad_types_never_send(self):
        for stream in (False, True):
            for model, max_tokens in (("glm-5.3-flash", 7000), ("glm-5.3-flash", 65536),
                                      ("glm-5.3", 32768), ("deepseek-v4.1-flash", 32768)):
                with self.subTest(model=model, max_tokens=max_tokens, stream=stream):
                    request = dict(PROMPT, model=model, max_tokens=max_tokens, stream=stream)
                    self.assertEqual(self.h.cli(request)[0], 0)
                    self.assertEqual(json.loads(self.h.transport.send.call_args.args[0].body)["max_tokens"],
                                     max_tokens)
        self.h.resolver.reset_mock()
        self.h.transport.send.reset_mock()
        for value in (0, -1, 7000.0, False, "7000", None, 131073):
            with self.subTest(value=value):
                self.assert_error(self.h.cli(dict(PROMPT, max_tokens=value)), "invalid_request")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_effort_uses_the_seat_vocabulary_and_existing_guards(self):
        for model, effort, expected in (
            ("hy4", "none", {"reasoning_effort": "none"}),
            ("glm-5.3", "low", {"reasoning_effort": "low"}),
            ("qwen4-max", "xhigh", {"thinking_budget": 500}),
            ("kimi-k3.1-pro", "max", {"reasoning_effort": "low"}),
        ):
            with self.subTest(model=model, effort=effort):
                code, _ = self.h.cli(dict(PROMPT, model=model, reasoning_effort=effort, max_tokens=1000))
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(self.h.transport.send.call_args.args[0].body), {
                    "model": model, "messages": GO_MESSAGES, "max_tokens": 1000, **expected,
                })
        self.h.transport.send.reset_mock()
        for model, effort in (("glm-5.3", "xhigh"), ("hy4", "low"), ("qwen4-max", "none"),
                              ("glm-5.3-flash", None), ("glm-5.3-flash", False), ("glm-5.3-flash", "")):
            with self.subTest(model=model, effort=effort):
                self.assert_error(self.h.cli(dict(PROMPT, model=model, reasoning_effort=effort)), "invalid_request")
        self.h.transport.send.assert_not_called()

    def test_session_is_per_call_and_defaults_are_not_mutated(self):
        for session in ("ssr-dlr-P1-C1", "ssr-text-P1-C1", "ssr-flr-P1-C1", "A" * 128):
            with self.subTest(session=session):
                self.assertEqual(self.h.http(dict(PROMPT, session=session))[0], 200)
                self.assertEqual(dict(self.h.transport.send.call_args.args[0].headers)["X-opencode-session"],
                                 session)
        self.assertEqual(self.h.http(PROMPT)[0], 200)
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual(dict(sealed.headers)["X-opencode-session"], SESSION)
        self.assertEqual(json.loads(sealed.body)["max_tokens"], 8000)

    def test_session_rejects_invalid_values_and_cannot_forward_local_token(self):
        for value in ("", "A" * 129, "日本語", "foo/bar", " leading", "a\r\nb", None, False, {}, LOCAL):
            with self.subTest(value=value):
                self.assert_error(self.h.cli(dict(PROMPT, session=value)), "invalid_request")
        self.assert_error(self.h.cli(dict(PROMPT, session="bad\x00header")), "invalid_request")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_inherited_local_token_is_checked_directly_before_session_forwarding(self):
        request = dict(PROMPT, session=LOCAL)
        self.assert_error(self.h.cli(request), "invalid_request")
        prefixed = Harness(self, config=Config(LOCAL, session="prefix-" + LOCAL))
        self.assert_error(prefixed.cli(), "invalid_request")
        prefixed.resolver.assert_not_called()
        prefixed.transport.send.assert_not_called()
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()
        self.h.transport.send.return_value = provider_json(reply=LOCAL)
        self.assert_error(self.h.cli(), "upstream_failure")

    def test_routing_inputs_are_strict(self):
        for key in ("baseURL", "Authorization", "url", "destination", "headers"):
            self.assert_error(self.h.cli(dict(PROMPT, **{key: "https://example.invalid"})), "invalid_request")
        self.assert_error(self.h.cli(dict(PROMPT, model="unknown")), "unknown_model")
        self.h.transport.send.assert_not_called()

    def test_empty_body_length_success_preserves_requested_usage(self):
        usage = {"total_tokens": 7003, "opencode": {"list_cost": 0}}
        expected = (0, {"status": "ok", "reply": "", "finish_reason": "length",
                        "error_code": None, "usage": {"total_tokens": 7003, "cost": 0}})
        self.h.transport.send.return_value = provider_json(reply=None, finish="length", usage=usage)
        status, _, body = self.h.http(PROMPT)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "")
        self.assertEqual(self.h.cli(PROMPT), expected)

        self.h.transport.send.return_value = provider_sse([], finish="length").replace(
            b'{"completion_tokens":1}', json_bytes(usage))
        request = dict(PROMPT, stream=True, stream_options={"include_usage": True})
        self.assertEqual(self.h.http(request)[:2], (200, "text/event-stream"))
        self.assertEqual(self.h.cli(request), expected)

    def test_explicit_empty_body_error_is_distinct_from_a_completed_outcome(self):
        error = json_bytes(EXPLICIT_EMPTY_ERROR)
        for stream, raw in ((False, error), (True, b"data: " + error + b"\n\n"),
                            (True, b"event: error\ndata: " + error + b"\n\n"),
                            (True, b"event:error\r\n:comment\r\ndata: " + error + b"\r\n\r\n")):
            with self.subTest(stream=stream, raw=raw):
                self.h.transport.send.return_value = raw
                request = dict(PROMPT, stream=stream)
                self.assertEqual(self.h.http(request), (502, "application/json", error))
                self.assert_error(self.h.cli(request), "empty_body_length")

    def test_invalid_sse_error_events_do_not_create_explicit_empty_error(self):
        for body in (b"event: error\n\ndata: " + json_bytes(EXPLICIT_EMPTY_ERROR),
                     b"event: error\ndata: [DONE]\n\n", b"event: error\n" + provider_sse(["ok"]),
                     b"event: error\ndata: {\"error\":{\"code\":\"other\"}}\n\n"):
            with self.subTest(body=body):
                self.h.transport.send.return_value = body
                self.assert_error(self.h.cli(dict(PROMPT, stream=True)), "upstream_failure")

    def test_non_success_upstream_http_status_takes_precedence_over_error_body(self):
        self.h = Harness(self, transport=runtime.WireTransport())
        for status in (302, 400, 401, 403, 502):
            with self.subTest(status=status):
                payloads = []

                def reject_http(*_args):
                    payload = BytesIO(json_bytes(EXPLICIT_EMPTY_ERROR))
                    payload.read = Mock(side_effect=AssertionError("read non-2xx body"))
                    payloads.append(payload)
                    raise HTTPError(GO_URL, status, HTTPStatus(status).phrase, Headers(), payload)

                code = "unauthorized" if status in (401, 403) else "upstream_failure"
                http_status = 401 if code == "unauthorized" else 502
                with patch.object(HTTPSHandler, "https_open", side_effect=reject_http):
                    self.assertEqual(self.h.http(PROMPT), (http_status, "application/json",
                                                      json_bytes({"error": {"code": code}})))
                    self.assert_error(self.h.cli(PROMPT), code)
                self.assertEqual(len(payloads), 2)
                for payload in payloads:
                    self.assertTrue(payload.closed)
                    payload.read.assert_not_called()

    def test_cost_preserves_positive_zero_and_missing_in_json_and_sse(self):
        for raw_usage, expected_cost in (({"opencode": {"list_cost": 0.000146}}, 0.000146),
                                         ({"opencode": {"list_cost": 0}}, 0), ({}, None)):
            expected_usage = {} if expected_cost is None else {"cost": expected_cost}
            self.h.transport.send.return_value = provider_json(usage=raw_usage)
            self.assertEqual(self.h.cli()[1]["usage"], expected_usage)
            self.assertEqual(json.loads(self.h.http(PROMPT)[2])["usage"], expected_usage)
            self.h.transport.send.return_value = provider_sse(["hello"]).replace(
                b'{"completion_tokens":1}', json_bytes(raw_usage))
            stream = dict(PROMPT, stream=True, stream_options={"include_usage": True})
            self.assertEqual(self.h.cli(stream)[1]["usage"], expected_usage)
            self.assertIsNone(self.h.cli(dict(PROMPT, stream=True))[1]["usage"])

    def test_invalid_provider_cost_is_an_error_and_never_exposes_raw_usage(self):
        for value in (False, -1, "0", None, {}):
            with self.subTest(value=value):
                self.h.transport.send.return_value = provider_json(usage={"opencode": {"list_cost": value}})
                self.assert_error(self.h.cli(PROMPT), "upstream_failure")
        self.h.transport.send.return_value = provider_json(usage={"opencode": {"list_cost": 1}}).replace(
            b'"list_cost":1', b'"list_cost":1e1000')
        self.assert_error(self.h.cli(), "upstream_failure")

    def test_broker_cannot_return_a_numeric_local_token_as_cost(self):
        token = "1234567890123456"
        harness = Harness(self, config=Config(token, session=SESSION))
        harness.transport.send.return_value = provider_json(usage={"opencode": {"list_cost": int(token)}})
        self.assert_error(harness.cli(PROMPT), "upstream_failure")
        self.assertIsNone(harness.events[-1].usage.list_cost)
