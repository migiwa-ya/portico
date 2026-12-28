from copy import deepcopy
import json
from time import monotonic
import unittest
from unittest.mock import Mock

from lanes.registration import DRIVERS, read_source, source_snapshot
from lanes.presets import registry_bytes
from portico.broker import Config
from portico.catalog import CatalogError
from portico.managed import load_snapshot
from portico.public import json_bytes
from tests import http_support as runtime
from tests.public_http import Harness


class LaneRegistrationTests(unittest.TestCase):
    def test_definition_outside_presets_rejected(self):
        from portico.managed import registration_index

        index = json.loads(registry_bytes())
        index["lanes"][0]["definition"] = "lanes/fixture.json"
        with self.assertRaisesRegex(CatalogError, "invalid definition path"):
            registration_index(json_bytes(index))

    def inputs(self):
        registry = json.loads(registry_bytes())
        go = next(row for row in registry["lanes"] if row["id"] == "opencode-go-api")
        route = dict(go, id="synthetic", binding="synthetic.chat",
                     connector="synthetic.credential", definition="presets/synthetic.json")
        registry["lanes"].append(route)
        definition = {
            "schema_version": 1, "driver": route["driver"], "id": route["id"],
            "shape": "chat", "operation": "chat.generate", "wire": "chat-completions",
            "endpoint": "https://synthetic.invalid:8443/v1/chat",
            "credential": {"binding": route["binding"], "kind": "api-key-header", "header": "x-test-key"},
            "headers": {"x-synthetic-version": "1"}, "request": {"output_tokens_field": "max_completion_tokens"},
            "seats": [{"id": "synthetic-seat", "state": "enabled", "selection": "explicit-only",
                       "upstream_model": "upstream-only", "limits": {"output_min": 1, "output_default": 4, "output_max": 8},
                       "capabilities": {"images": [], "tools": False, "upstream_stream": False}}],
        }
        return registry, definition

    def load(self, registry, definition):
        return load_snapshot(json_bytes(registry),
                             lambda name: json_bytes(definition) if name == "presets/synthetic.json" else read_source(name),
                             DRIVERS)

    def test_new_definition_reaches_fake_credentials_transport(self):
        snapshot = self.load(*self.inputs())
        sent = []

        def send(request):
            sent.append(request)
            return b'{"choices":[{"message":{"content":"synthetic reply"},"finish_reason":"stop"}]}'

        def credentials(request, connector, *, allowed_hosts, deadline):
            self.assertEqual(connector, "synthetic.credential")
            self.assertEqual(allowed_hosts, ["synthetic.invalid"])
            self.assertEqual(request.full_url, "https://synthetic.invalid:8443/v1/chat")
            self.assertIsNone(request.get_header("X-test-key"))
            request.add_header("X-test-key", "fixture-secret")

        harness = Harness(self)
        service = runtime.build_service(harness.config, snapshot=snapshot,
                                        resolver=credentials, transport=Mock(send=send))
        harness.server.service = service
        status, _, body = harness.http({"model": "synthetic-seat", "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "synthetic reply")
        self.assertNotIn(b"synthetic-seat", service.models().body)
        self.assertEqual(len(sent), 1)
        self.assertEqual(dict(sent[0].headers)["X-test-key"], "fixture-secret")
        self.assertEqual(json.loads(sent[0].body), {
            "model": "upstream-only", "messages": [{"role": "user", "content": "hello"}],
            "max_completion_tokens": 4,
        })

    def request(self, service, seat):
        return service.chat(json_bytes({"model": seat, "messages": [{"role": "user", "content": "hello"}]}),
                            monotonic() + 5)

    def test_disabled_pending_unknown_and_unselected_seats_do_not_resolve(self):
        registry, definition = self.inputs()
        seat = definition["seats"][0]
        for state in ("disabled", "pending-verification"):
            with self.subTest(state=state):
                seat["state"] = state
                snapshot = self.load(registry, definition)
                service = runtime.build_service(Config("synthetic-local-token"), snapshot=snapshot)
                response = self.request(service, seat["id"])
                self.assertEqual((response.status, json.loads(response.body)),
                                 (400, {"error": {"code": "unknown_model"}}))
        service = runtime.build_service(Config("synthetic-local-token"), snapshot=source_snapshot())
        for model in ("synthetic-missing", "synthetic-seat", "unknown"):
            response = self.request(service, model)
            self.assertEqual((response.status, json.loads(response.body)),
                             (400, {"error": {"code": "unknown_model"}}))

    def test_invalid_definition_rejects_entire_registry(self):
        registry, definition = self.inputs()
        for field, value in (
                ("wire", "responses"), ("endpoint", "https://synthetic.invalid/v1/chat?"),
                ("headers", {"host": "other.invalid"}),
                ("request", {"output_tokens_field": "wrong"}), ("unexpected", True)):
            with self.subTest(field=field), self.assertRaises(CatalogError):
                self.load(registry, dict(definition, **{field: value}))
        for state in ("enabled", "disabled"):
            duplicate = deepcopy(definition)
            duplicate["seats"][0].update(id="glm-5.3", state=state)
            with self.subTest(state=state), self.assertRaisesRegex(CatalogError, "duplicate seat"):
                self.load(registry, duplicate)
