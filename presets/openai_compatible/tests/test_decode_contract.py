"""Check the Go provider Port's JSON and SSE response types."""

import unittest

from presets.openai_compatible.tests.go_test_support import Observation, no_network
from presets.openai_compatible.tests.cases import Case, response, sse
from presets.openai_compatible.tests.go_test_support import FIXTURE_RESPONSE_LIMIT, StubAuth, StubTransport
from presets.openai_compatible.codec import GO_ROUTE
from presets.openai_compatible.codec import GoOptions
from portico.contracts import ErrorCode, PreparedCall
from presets.openai_compatible.codec import GoAdapter, GoDecodeError


class DecodeContractTests(unittest.TestCase):
    def call(self, payload, *, stream=False):
        case = Case("contract", "hy4", payload=payload)
        observation = Observation()
        auth = StubAuth(StubTransport(case, observation), observation)
        adapter = GoAdapter(auth, response_limit_bytes=FIXTURE_RESPONSE_LIMIT)
        request = PreparedCall(case.model, GO_ROUTE, case.model, (), 100, GoOptions("fixture", stream))
        with no_network():
            return adapter.call(request)

    def assert_decode_failure(self, payload, *, stream=False):
        with self.assertRaises(GoDecodeError) as error:
            self.call(payload, stream=stream)
        self.assertEqual(error.exception.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertEqual(str(error.exception), "upstream_failure")

    def test_json_rejects_non_text_content(self):
        for content in (["fixture"], [], {}, 0, False):
            with self.subTest(content=content):
                self.assert_decode_failure(response(reply=content))

    def test_json_rejects_non_text_finish_reason(self):
        self.assert_decode_failure(response(finish=0))

    def test_sse_rejects_non_text_finish_reason_even_if_later_replaced(self):
        self.assert_decode_failure(sse(
            {"choices": [{"finish_reason": 0}]},
            {"choices": [{"finish_reason": "stop"}]},
        ), stream=True)

    def test_sse_rejects_non_text_content(self):
        self.assert_decode_failure(sse(
            {"choices": [{"delta": {"content": 7}}]},
        ), stream=True)

    def test_json_preserves_missing_null_and_empty_fields(self):
        for payload, finish in (
            (b'{"choices":[{"message":{}}]}', None),
            (response(reply=None, finish=None), None),
            (response(reply="", finish=""), ""),
        ):
            with self.subTest(payload=payload):
                result = self.call(payload)
                self.assertEqual((result.reply, result.finish_reason), ("", finish))

    def test_sse_preserves_missing_null_and_empty_fields(self):
        result = self.call(sse(
            {"choices": [{"delta": {"content": ""}, "finish_reason": ""}]},
            {"choices": [{"delta": {"content": None}, "finish_reason": None}]},
            {"choices": [{}]},
        ), stream=True)
        self.assertEqual((result.reply, result.finish_reason), ("", ""))
