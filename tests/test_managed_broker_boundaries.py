"""Registration, request binding and broker limits with synthetic credentials."""

from tests import require_presets

require_presets("openai_compatible", "gemini")

from dataclasses import replace
from hashlib import sha256
import json
import socket
from threading import Event
from time import monotonic
import unittest

from clients.pi.tests.pi_tools_smoke import tool_sse
from presets.openai_compatible.codec import GO_ROUTE, GoOptions, seal_go_request
from lanes.registration import DRIVERS, read_source
from portico.contracts import Deadline, ErrorCode, Message, PreparedCall, ProviderFailure, ToolCall
from portico.managed import load_snapshot
from portico.managed_worker import LIMIT, SIZE, receive
from portico.public import json_bytes
from tests import http_support as runtime
from tests.registration_support import DESCRIPTOR, fixture_snapshot
from tests.public_http import Harness, PROMPT, SURROGATE, provider_json


class ManagedBrokerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.snapshot = fixture_snapshot(go_only=True)

    def service(self, snapshot=None):
        self.h.server.service = runtime.build_service(
            self.h.config, snapshot=snapshot or self.snapshot,
            resolver=self.h.resolver, transport=self.h.transport,
        )

    def test_snapshot_projects_seats_and_leaves_gemini_unroutable(self):
        self.service()
        for name in ("gemini-3.8-flash", "gemini-pro-latest"):
            seat = self.snapshot.seats[name]
            self.assertEqual((seat.state, seat.preset.driver), ("pending-verification", "gemini"))
            self.assertEqual(self.h.http(dict(PROMPT, model=name))[2], b'{"error":{"code":"unknown_model"}}')
        self.assertNotIn("gemini-api", self.h.server.service.routes)
        self.h.transport.send.assert_not_called()

    def test_unknown_binding_and_changed_generation_are_rejected(self):
        descriptor = json.loads(DESCRIPTOR)
        descriptor["lanes"][0]["binding"] = "unknown"
        with self.assertRaises(ValueError):
            load_snapshot(json_bytes(descriptor), read_source, DRIVERS)
        # Registration bytes contribute to the generation even if the JSON is equivalent.
        original = load_snapshot(DESCRIPTOR, read_source, DRIVERS)
        changed = load_snapshot(DESCRIPTOR + b" ", read_source, DRIVERS)
        self.assertNotEqual(original.generation, changed.generation)
        path = json.loads(DESCRIPTOR)["lanes"][0]["definition"]
        changed = load_snapshot(DESCRIPTOR, lambda name: read_source(name) + (b" " if name == path else b""), DRIVERS)
        self.assertNotEqual(original.generation, changed.generation)

    def test_body_seat_generation_and_binding_checked_before_resolver(self):
        deadline = Deadline(monotonic() + 3)
        call = PreparedCall("glm-5.3-flash", GO_ROUTE, "glm-5.3-flash", (Message("user", "Hello"),),
                            8000, GoOptions("session"), deadline)
        req = self.snapshot.bind(call, replace(seal_go_request(call, response_limit_bytes=4096), deadline=deadline))
        auth = runtime.SyntheticAuth(self.h.transport, self.h.resolver, self.snapshot)
        changed_model = req.body.replace(b"glm-5.3-flash", b"glm-5.3")
        for changed in (replace(req, body=changed_model),
                        replace(req, binding=replace(req.binding, digest=sha256(changed_model).digest()), body=changed_model),
                        replace(req, binding=replace(req.binding, generation="wrong")),
                        replace(req, binding=replace(req.binding, binding="unknown")),
                        replace(req, headers=(*req.headers, ("authorization", "injected")))):
            with self.subTest(changed=changed), self.assertRaises(ProviderFailure) as caught:
                auth.exchange(changed, lambda _: None)
            self.assertEqual(caught.exception.code, ErrorCode.INVALID_REQUEST)
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_broker_preserves_go_tool_stream_history_and_secret_scan(self):
        self.service()
        tool = {"type": "function", "function": {"name": "read"}}
        request = dict(PROMPT, stream=True, tools=[tool],
                       session="fixture-session", reasoning_effort="low")
        call = ToolCall("chatcmpl-tool-test", "read", '{"path":"a.txt"}')
        self.h.transport.send.return_value = tool_sse(call)
        first = self.h.http(request)
        self.assertEqual(first[:2], (200, "text/event-stream"))
        self.assertIn(call.id.encode(), first[2])
        sent = self.h.transport.send.call_args.args[0]
        wire = json.loads(sent.body)
        self.assertEqual((wire["stream"], wire["reasoning_effort"], wire["tools"]), (True, "low", [tool]))
        self.assertEqual(dict(sent.headers)["X-opencode-session"], "fixture-session")
        messages = [*request["messages"], {"role": "assistant", "tool_calls": [call.wire()]},
                    {"role": "tool", "content": "fixture result", "tool_call_id": call.id}]
        self.h.transport.send.return_value = provider_json()
        self.assertEqual(self.h.http(dict(request, messages=messages))[0], 200)
        self.assertEqual(json.loads(self.h.transport.send.call_args.args[0].body)["messages"][-1],
                         messages[-1])
        self.h.transport.send.return_value = tool_sse(replace(call, arguments=json.dumps({"path": SURROGATE})))
        failure = self.h.http(request)
        self.assertEqual(failure[0], 502)
        self.assertNotIn(SURROGATE.encode(), failure[2])

    def test_registered_alias_sends_through_managed_broker(self):
        descriptor = json.loads(DESCRIPTOR)
        entry = descriptor["lanes"][0]
        old_path = entry["definition"]
        entry.update(id="alternate", binding="alias.generate")
        definition = json.loads(read_source(old_path))
        definition["id"] = entry["id"]
        definition["credential"]["binding"] = entry["binding"]
        snapshot = load_snapshot(json_bytes(descriptor),
                                 lambda name: json_bytes(definition) if name == old_path else read_source(name),
                                 DRIVERS)
        self.service(snapshot)
        self.assertEqual(self.h.http(PROMPT)[0], 200)
        self.h.resolver.assert_called_once()
        self.h.transport.send.assert_called_once()
        self.assertEqual(self.h.transport.send.call_args.args[0].lane_id, "alternate")

    def test_broker_background_slot_recovers_after_timeout(self):
        self.service()
        registered, release_background, finished = Event(), Event(), Event()

        def delayed(request):
            release = request.deadline.retain_background()
            registered.set()
            try:
                release_background.wait(3)
                return provider_json()
            finally:
                release()
                finished.set()

        self.h.transport.send.side_effect = delayed
        try:
            timed_out = self.h.server.chat(json_bytes(PROMPT), monotonic() + 0.5)
            self.assertTrue(registered.is_set())
            self.assertEqual(timed_out.status, 504)
            self.assertTrue(self.h.server.background)
            self.assertFalse(finished.is_set())
        finally:
            release_background.set()
        self.assertTrue(finished.wait(2))
        self.h.transport.send.side_effect = None
        self.assertEqual(self.h.http(PROMPT)[0], 200)
        self.assertFalse(self.h.server.background)

    def test_control_frame_limits_and_expiry(self):
        left, right = socket.socketpair()
        with left, right:
            right.sendall(SIZE.pack(LIMIT + 1))
            with self.assertRaises(ValueError):
                receive(left, monotonic() + 1)
            with self.assertRaises(TimeoutError):
                receive(left, monotonic() - 1)
