import json
import unittest
from portico.wire import AUTHORITY
from tests.public_http import PublicHttpFixture, FIXTURES, PROMPT


class PiHttpTests(PublicHttpFixture, unittest.TestCase):
    def test_pinned_pi_wire_fixture_and_token_limit(self):
        pi = json.loads((FIXTURES / "pi-v0.85.1.json").read_bytes())
        self.assertEqual(pi["release"], "v0.85.1")
        self.assertIn("--no-tools", pi["argv"])
        self.assertIn("Synthetic", pi["system_message_source"])
        compat = pi["models_json"]["providers"]["portico"]
        self.assertEqual(compat["baseUrl"], "http://" + AUTHORITY + "/v1")
        req = pi["request"]
        self.assertEqual(req[compat["compat"]["maxTokensField"]], compat["models"][0]["maxTokens"])
        messages = {
            "tool_choice": None,
            "temperature": "Unsupported top-level field 'temperature'",
            "thinking_budget": "Unsupported top-level field 'thinking_budget'",
            "baseURL": "Unsupported top-level field",
            "Authorization": "Unsupported top-level field",
            "prompt_cache_key": "Unsupported top-level field 'prompt_cache_key'",
        }
        for key, value in pi["reject_extra"].items():
            self.error(self.h.http(dict(req, **{key: value})), 400, "invalid_request", message=messages[key])
        for value in (0, 131073, 8000.0, True, "8000", None):
            self.error(self.h.http(dict(req, max_tokens=value)), 400, "invalid_request")
        self.no_calls()
        self.assertEqual(self.h.http(req)[:2], (200, "text/event-stream"))
        self.assertEqual(self.h.cli(dict(req, store=False))[0], 0)
        for call in self.h.transport.send.call_args_list:
            outgoing = json.loads(call.args[0].body)
            self.assertEqual(outgoing["max_tokens"], 8000)
            expected = [
                dict(message, content=[{"type": "text", "text": message["content"]}])
                if message["role"] == "user" and isinstance(message["content"], str) else message
                for message in req["messages"]
            ]
            self.assertEqual(outgoing["messages"], expected)
            self.assertTrue(set(outgoing) <= {"max_tokens", "messages", "model", "reasoning_effort", "stream"})
