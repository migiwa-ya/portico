import json
import unittest
from unittest.mock import Mock
from presets.openai_compatible.codec import GO_ROUTE
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from presets.openai_compatible.codec import GO_URL, GO_USER_AGENT
from portico.public import json_bytes
from portico.wire import AUTHORITY
from tests.public_http import PublicHttpFixture, LOCAL, PROMPT, SESSION, SURROGATE, provider_json, provider_sse


class GoHttpTests(PublicHttpFixture, unittest.TestCase):
    def test_go_fixed_wire_and_qwen_guard(self):
        client_headers = [("Host", AUTHORITY), ("Authorization", "Bearer " + LOCAL),
                          ("User-Agent", "caller"), ("X-Opencode-Session", "caller"),
                          ("Proxy-Authorization", "caller"), ("X-Forwarded-Host", "example.invalid")]
        result = self.h.http(dict(PROMPT, model="qwen4-max", stream=True), headers=client_headers)
        self.assertEqual(result[:2], (200, "text/event-stream"))
        request, resolver_id = self.h.resolver.call_args.args
        self.assertEqual(request.full_url, GO_URL)
        self.assertEqual(resolver_id, "custom.opencode")
        self.assertEqual(self.h.resolver.call_args.kwargs["allowed_hosts"], ["opencode.ai"])
        self.assertIs(self.h.resolver.call_args.kwargs["deadline"],
                      self.h.port.call.call_args.args[0].deadline)
        sealed, = self.h.transport.send.call_args.args
        self.assertEqual((sealed.url, sealed.method, sealed.lane_id), (GO_URL, "POST", GO_ROUTE))
        self.assertEqual({key.lower(): value for key, value in sealed.headers}, {
            "content-type": "application/json", "user-agent": GO_USER_AGENT,
            "x-opencode-session": SESSION, "authorization": "Bearer " + SURROGATE,
        })
        self.assertEqual(json.loads(sealed.body), {
            "model": "qwen4-max",
            "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT["messages"][0]["content"]}]}],
            "max_tokens": 8000, "thinking_budget": 1200, "stream": True,
        })
        self.assertEqual((sealed.timeout_seconds, sealed.response_limit_bytes),
                         (self.h.config.total_timeout, self.h.config.upstream_limit))
        self.assertNotIn(LOCAL.encode(), sealed.body)

    def test_upstream_sse_assembled_before_public_json_or_sse(self):
        self.h.transport.send.return_value = provider_sse(["hel", "lo"])
        self.assertEqual(json.loads(self.h.http()[2])["choices"][0]["message"]["content"], "hello")
        body = self.h.http(dict(PROMPT, stream=True))[2]
        self.assertEqual(body.count(b"data: "), 3)
        self.assertIn(b'"content":"hello"', body)
        self.assertNotIn(b"private thought", body)

    def test_empty_length_succeeds_and_preserves_whitespace(self):
        for reply in ("", None):
            for provider in (provider_json(reply, "length"), provider_sse([], "length")):
                self.h.transport.send.return_value = provider
                status, kind, body = self.h.http(dict(PROMPT, stream=True))
                self.assertEqual((status, kind), (200, "text/event-stream"))
                self.assertIn(b'"finish_reason":"length"', body)
                self.assertNotIn(b'"usage"', body)
                code, result = self.h.cli()
                self.assertEqual((code, result["reply"], result["finish_reason"]), (0, "", "length"))
                self.assertIsNone(self.h.events[-1].error_code)
        self.h.transport.send.return_value = provider_json(" ", "length")
        self.assertEqual(self.h.cli()[1]["reply"], " ")

    def test_malformed_upstream_and_interrupted_sse_fail_closed(self):
        for payload in (b'{}', b'{"error":{"message":"secret"}}', b'{"choices":[]}', b'\xff',
                        provider_json(finish="tool_calls"), provider_json(finish="unexpected provider phrase"),
                        provider_sse(["partial"], terminal=False), provider_sse(["partial"]) + b"data: {}\n\n",
                        b'{"choices":[{"message":{"content":"\\ud800"},"finish_reason":"stop"}]}',
                        b'{"choices":[{"message":{"content":"a","content":"b"},"finish_reason":"stop"}]}'):
            with self.subTest(payload=payload):
                self.h.transport.send.return_value = payload
                self.error(self.h.http(dict(PROMPT, stream=True)), 502, "upstream_failure")
                self.cli_error("upstream_failure")

    def test_sse_aggregation_checks_deadline_between_chunks(self):
        from presets.openai_compatible.adapter import decode_public_go
        deadline = Mock(spec=Deadline)
        deadline.remaining.side_effect = (0.02, 0.01, ProviderFailure(ErrorCode.REQUEST_TIMEOUT))
        with self.assertRaises(ProviderFailure) as failure:
            decode_public_go(provider_sse(["one", "two", "three"]), deadline=deadline)
        self.assertEqual(failure.exception.code, ErrorCode.REQUEST_TIMEOUT)

    def test_public_usage_rejects_present_invalid_fields_before_any_sse(self):
        for bad in ({"prompt_tokens": "2"}, {"completion_tokens": True}, {"total_tokens": None},
                    {"prompt_cache_hit_tokens": -1}, {"prompt_tokens_details": {"cached_tokens": False}},
                    {"completion_tokens_details": {"reasoning_tokens": True}},
                    {"completion_tokens_details": []}, {"opencode": {"tokens": {"cache_read": "0"}}},
                    {"opencode": {"list_cost": True}}):
            stream = provider_sse(["reply"]).replace(b'"completion_tokens":1', json_bytes(bad)[1:-1])
            for raw in (provider_json(usage=bad), stream):
                with self.subTest(bad=bad, raw=raw):
                    self.h.transport.send.return_value = raw
                    self.error(self.h.http(), 502, "upstream_failure")
                    request = dict(PROMPT, stream=True, stream_options={"include_usage": True})
                    self.error(self.h.http(request), 502, "upstream_failure")
                    self.cli_error("upstream_failure", request)

    def test_public_usage_preserves_zero_and_distinguishes_missing_fields(self):
        self.h.transport.send.return_value = provider_json(usage={"prompt_tokens": 0})
        self.assertEqual(json.loads(self.h.http()[2])["usage"], {"prompt_tokens": 0})
        self.h.transport.send.return_value = provider_sse(["reply"]).replace(b'"completion_tokens":1',
                                                                            b'"completion_tokens":0')
        request = dict(PROMPT, stream=True, stream_options={"include_usage": True})
        self.assertEqual(self.h.cli(request)[1]["usage"], {"completion_tokens": 0})
