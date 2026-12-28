"""Exercise the OpenAI-compatible wire contract with a fake upstream."""

import base64
import json
import unittest

from clients.opencode.configure_models import configuration
from clients.pi.tests.pi_tools_smoke import tool_sse
from lanes.registration import source_snapshot
from portico.contracts import ToolCall
from portico.wire import TCP_PORT
from tests.public_http import FIXTURES, Harness, PROMPT, provider_sse


class OpencodeHttpTests(unittest.TestCase):
    def test_image_and_tool_round_trip_in_aggregated_sse(self):
        gateway = Harness(self)
        model = PROMPT["model"]
        seat = configuration(source_snapshot().catalog, TCP_PORT)["provider"]["portico"]["models"][model]
        self.assertTrue(seat["attachment"])
        self.assertTrue(seat["tool_call"])

        png = base64.b64encode((FIXTURES / "pixel.png").read_bytes()).decode("ascii")
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "Describe the image and call lookup."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}},
        ]}]
        tool = {"type": "function", "function": {
            "name": "lookup", "parameters": {"type": "object", "properties": {}},
        }}
        call = ToolCall("call_lookup", "lookup", "{}")
        gateway.transport.send.side_effect = [tool_sse(call), provider_sse(["one ", "pixel"])]
        request = {"model": model, "messages": messages, "tools": [tool], "stream": True,
                   "max_tokens": 8000}

        delta, finish = self.frames(gateway.http(request))
        self.assertEqual(delta["model"], model)
        self.assertEqual(delta["choices"][0]["delta"]["tool_calls"], [dict(call.wire(), index=0)])
        self.assertEqual(finish["choices"][0]["finish_reason"], "tool_calls")
        sent = json.loads(gateway.transport.send.call_args.args[0].body)
        self.assertEqual(sent["messages"], messages)
        self.assertEqual(sent["tools"], [tool])
        self.assertEqual(sent["max_tokens"], 8000)

        history = [*messages, {"role": "assistant", "tool_calls": [call.wire()]},
                   {"role": "tool", "tool_call_id": call.id, "content": "one pixel"}]
        delta, finish = self.frames(gateway.http(dict(request, messages=history)))
        self.assertEqual(delta["choices"][0]["delta"]["content"], "one pixel")
        self.assertEqual(finish["choices"][0]["finish_reason"], "stop")
        sent = json.loads(gateway.transport.send.call_args.args[0].body)
        self.assertEqual(sent["messages"][-2:], [dict(history[-2], content=None), history[-1]])
        self.assertEqual(gateway.transport.send.call_count, 2)

    def frames(self, response):
        status, content_type, body = response
        self.assertEqual((status, content_type), (200, "text/event-stream"))
        frames = body.split(b"\n\n")
        self.assertEqual(frames[-2:], [b"data: [DONE]", b""])
        self.assertTrue(all(frame.startswith(b"data: ") for frame in frames[:-2]))
        return [json.loads(frame[6:]) for frame in frames[:-2]]
