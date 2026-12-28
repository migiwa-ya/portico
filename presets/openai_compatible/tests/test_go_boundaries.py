"""Offline catalog and Go adapter boundary tests."""

from dataclasses import replace
import unittest

from presets.openai_compatible.tests.cases import CASES
from presets.openai_compatible.tests.go_test_support import FIXTURE_RESPONSE_LIMIT, Observation, StubAuth, StubTransport

from presets.openai_compatible import codec as go
from presets.openai_compatible.codec import GO_ROUTE, GoAdapter, GoOptions, seal_go_request
from portico.contracts import ErrorCode, Message, PreparedCall, ProviderFailure


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.observation = Observation()
        self.transport = StubTransport(CASES[0], self.observation)
        self.call = PreparedCall("hy4", GO_ROUTE, "hy4", (Message("user", "sample"),), 25, GoOptions("stub"))

    def test_provider_rejects_wrong_route_before_auth(self):
        auth = StubAuth(self.transport, self.observation)
        adapter = GoAdapter(auth, response_limit_bytes=FIXTURE_RESPONSE_LIMIT)
        with self.assertRaises(ProviderFailure) as error:
            adapter.call(replace(self.call, lane_id="gemini-api"))
        self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
        self.assertEqual(self.observation.auth, [])
        self.assertEqual(self.observation.requests, [])

    def test_auth_stub_rechecks_fixed_endpoint_and_method(self):
        auth = StubAuth(self.transport, self.observation)
        request = seal_go_request(self.call, response_limit_bytes=FIXTURE_RESPONSE_LIMIT)
        self.assertNotIn("authorization", dict(request.headers))
        variants = (
            replace(request, url=request.url.replace("https", "http")),
            replace(request, url=request.url.replace("opencode.ai", "example.test")),
            replace(request, url=request.url.replace("opencode.ai", "opencode.ai:444")),
            replace(request, url=request.url + "/other"),
            replace(request, method="GET"),
            replace(request, lane_id="gemini-api"),
        )
        for bad_request in variants:
            with self.subTest(url=bad_request.url, method=bad_request.method, route=bad_request.lane_id):
                with self.assertRaises(ProviderFailure) as error:
                    auth.exchange(bad_request, go.decode_go_json)
                self.assertEqual(error.exception.code, ErrorCode.INVALID_REQUEST)
        self.assertEqual(self.observation.auth, [])
        self.assertEqual(self.observation.requests, [])

    def test_auth_unavailable_does_not_send(self):
        auth = StubAuth(self.transport, self.observation, available=False)
        adapter = GoAdapter(auth, response_limit_bytes=FIXTURE_RESPONSE_LIMIT)
        with self.assertRaises(ProviderFailure) as error:
            adapter.call(self.call)
        self.assertEqual(error.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
        self.assertEqual(len(self.observation.auth), 1)
        self.assertEqual(self.observation.requests, [])

    def test_response_limit_is_passed_to_the_transport(self):
        auth = StubAuth(self.transport, self.observation)
        limit = len(CASES[0].payload)
        response = GoAdapter(auth, response_limit_bytes=limit).call(self.call)
        self.assertEqual(response.reply, "Reply")
        with self.assertRaises(ProviderFailure) as error:
            GoAdapter(auth, response_limit_bytes=limit - 1).call(self.call)
        self.assertEqual(error.exception.code, ErrorCode.RESPONSE_TOO_LARGE)
        self.assertIsNone(auth.decoder_error)
        self.assertEqual(len(self.observation.requests), 2)
