"""Tool-call regressions through the public HTTP handler and Go auth boundary."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from clients.pi.tests.pi_tools_smoke import DONE, EXPECTED, MODEL, SEED, SmokeUpstream, choice, sse_frames, tool_sse
from portico.contracts import ToolCall
from presets.openai_compatible.codec import GoDecodeError
from portico.public import json_bytes, read_json
from presets.openai_compatible.adapter import decode_public_go
from tests.public_http import CATALOG, Harness, LOCAL, PROMPT, SURROGATE


TOOLS = [
    {"type": "function", "function": {
        "name": name, "description": f"{name} a workspace file", "strict": False,
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    }} for name in ("read", "write")
]
CALL = ToolCall("call_read", "read", '{"path":"input.txt"}')
EMPTY_LENGTH_EVENT = b'event: error\ndata: {"error":{"code":"empty_body_length"}}\n\n'


def tool_json(call):
    return json.dumps({"choices": [{"message": {"role": "assistant", "content": None,
                                               "tool_calls": [call.wire()]},
                                    "finish_reason": "tool_calls"}]}).encode()


def assistant(call):
    return {"role": "assistant", "tool_calls": [call]}


def tool_result(call_id, content):
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def events(body):
    frames = body.split(b"\n\n")
    assert frames[-2:] == [b"data: [DONE]", b""]
    return [read_json(frame[6:]) for frame in frames[:-2]]


class PiToolsTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)
        self.request = dict(PROMPT, tools=TOOLS, max_tokens=8000, stream=True, stream_options={"include_usage": True})

    def assert_error(self, response, status, code):
        self.assertEqual(response[0], status)
        self.assertEqual(read_json(response[2]), {"error": {"code": code}})

    def test_pi_wire_read_write_loop_through_broker(self):
        self.h.transport.send.side_effect = SmokeUpstream().send
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "input.txt").write_text(SEED + "\n", encoding="utf-8")
            request = dict(self.request, messages=[{"role": "system", "content": "Use the available tools."},
                                                  *PROMPT["messages"]])
            for action in ("read", "write"):
                status, kind, body = self.h.http(request)
                self.assertEqual((status, kind), (200, "text/event-stream"))
                delta, finish, usage = events(body)
                self.assertEqual(finish["choices"][0]["finish_reason"], "tool_calls")
                self.assertEqual(usage["usage"]["total_tokens"], 3)
                call = delta["choices"][0]["delta"]["tool_calls"][0]
                self.assertEqual(call.pop("index"), 0)
                self.assertEqual(call["function"]["name"], action)
                args = json.loads(call["function"]["arguments"])
                self.assertEqual(args["path"], "input.txt" if action == "read" else "output.txt")
                path = root / args["path"]
                if action == "read":
                    content = path.read_text(encoding="utf-8")
                else:
                    self.assertEqual(args["content"], EXPECTED)
                    path.write_text(args["content"], encoding="utf-8")
                    content = "file written"
                request["messages"] += [assistant(call), tool_result(call["id"], content)]
            status, _, body = self.h.http(request)
            self.assertEqual(status, 200)
            delta, finish, _usage = events(body)
            self.assertEqual(delta["choices"][0]["delta"]["content"], DONE)
            self.assertEqual(finish["choices"][0]["finish_reason"], "stop")
            self.assertEqual((root / "output.txt").read_bytes(), EXPECTED.encode())
            self.assertEqual(self.h.transport.send.call_count, 3)

    def test_json_named_choice_and_cli_aggregation(self):
        named = {"type": "function", "function": {"name": "read"}}
        req = dict(PROMPT, tools=TOOLS, tool_choice=named)
        self.h.transport.send.return_value = tool_json(CALL)
        status, _, body = self.h.http(req)
        self.assertEqual(status, 200)
        msg = read_json(body)["choices"][0]["message"]
        self.assertEqual(msg, {"role": "assistant", "content": None, "tool_calls": [CALL.wire()]})
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual(read_json(sealed.body)["tool_choice"], named)
        for stream in (False, True):
            self.h.transport.send.return_value = tool_sse(CALL) if stream else tool_json(CALL)
            status, result = self.h.cli(dict(req, stream=stream))
            self.assertEqual((status, result["status"], result["finish_reason"]), (0, "ok", "tool_calls"))
            self.assertEqual((result["reply"], result["tool_calls"]), ("", [CALL.wire()]))

    def test_invalid_tools_and_history_never_reach_authentication(self):
        self.assertEqual(self.h.http(dict(self.request, baseURL="https://bad.invalid")),
                         (400, "application/json", json_bytes({"error": {
                             "code": "invalid_request", "message": "Unsupported top-level field",
                         }})))
        for changes in (
            {"tools": [dict(TOOLS[0], server_url="https://bad.invalid")]},
            {"tools": [TOOLS[0], TOOLS[0]]}, {"tool_choice": {"type": "function", "function": {"name": "missing"}}},
            {"messages": [*PROMPT["messages"], tool_result(CALL.id, "unmatched")]},
            {"messages": [*PROMPT["messages"], assistant(CALL.wire())]},
            {"messages": [*PROMPT["messages"], assistant(CALL.wire()), tool_result("unknown", "mismatch")]},
        ):
            with self.subTest(changes=changes):
                self.assert_error(self.h.http(dict(self.request, **changes)), 400, "invalid_request")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_pi_can_replay_history_after_disabling_tools(self):
        messages = [*PROMPT["messages"], assistant(CALL.wire()), tool_result(CALL.id, "file content")]
        request = dict(self.request, messages=messages, tools=[])
        self.assertEqual(self.h.http(request)[0], 200)
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual(read_json(sealed.body)["tools"], [])

    def test_verified_go_seats_accept_public_tool_requests(self):
        verified = {MODEL, "glm-5.3", "deepseek-v4.1-flash", "deepseek-v4-pro",
                    "qwen4-max", "kimi-k3.1-pro", "hy4", "step-5",
                    "kimi-k3", "qwen3.8-max", "qwen3.8-flash", "qwen3.7-plus",
                    "longcat-2.5", "hy4-flash", "glm-5.4", "deepseek-v4.1-flash-fast"}
        self.assertEqual({model.id for model in CATALOG.models if model.state == "enabled" and model.public_tools},
                         verified)
        request = dict(self.request, stream=False)
        del request["stream_options"]
        for model in sorted(verified):
            with self.subTest(model=model):
                self.h.transport.send.reset_mock()
                self.h.transport.send.return_value = tool_json(CALL)
                status, _, body = self.h.http(dict(request, model=model))
                self.assertEqual(status, 200, body)
                self.assertEqual(read_json(body)["choices"][0]["message"]["tool_calls"], [CALL.wire()])
                self.h.transport.send.assert_called_once()
                self.assertEqual(read_json(self.h.transport.send.call_args.args[0].body)["tools"], TOOLS)

    def test_tool_disabled_seat_rejects_requests_before_send(self):
        catalog = replace(CATALOG, models=tuple(
            replace(model, public_tools=False) if model.id == MODEL else model for model in CATALOG.models))
        gateway = Harness(self, catalog=catalog)
        self.assert_error(gateway.http(dict(self.request, model=MODEL)), 400, "invalid_request")
        gateway.resolver.assert_not_called()
        gateway.transport.send.assert_not_called()

    def test_parallel_calls_are_ordered_by_index_and_require_terminal(self):
        first = dict(CALL.wire(), index=0)
        second_call = ToolCall("call_write", "write", '{"path":"output.txt"}')
        second = dict(second_call.wire(), index=1)
        frames = sse_frames(choice({"tool_calls": [second, first]}), choice({}, "tool_calls"))
        self.h.transport.send.return_value = frames
        status, _, body = self.h.http(self.request)
        self.assertEqual(status, 200)
        self.assertEqual(events(body)[0]["choices"][0]["delta"]["tool_calls"], [first, second])
        for broken in (frames.removesuffix(b"data: [DONE]\n\n"),
                       sse_frames(choice({"tool_calls": [second]}), choice({}, "tool_calls")),
                       tool_sse(ToolCall(CALL.id, CALL.name, '{"path":')),
                       tool_sse(ToolCall(CALL.id, "unregistered", CALL.arguments))):
            with self.subTest(body=broken):
                self.h.transport.send.return_value = broken
                self.assert_error(self.h.http(self.request), 502, "upstream_failure")

    def test_tool_arguments_do_not_publish_credentials(self):
        for token in (LOCAL, SURROGATE):
            escaped = "".join(f"\\u{ord(char):04x}" for char in token)
            self.h.transport.send.return_value = tool_sse(ToolCall(CALL.id, CALL.name, '{"path":"' + escaped + '"}'))
            response = self.h.http(self.request)
            self.assert_error(response, 502, "upstream_failure")
            self.assertNotIn(token.encode(), response[2])
            self.assertNotIn(escaped.encode(), response[2])

    def test_escaped_surrogate_is_detected_in_decoded_keys_and_values(self):
        credential = 'hsurr:tool-"quote"-\\slash'

        def resolve(request, *_args, **_kwargs):
            request.add_header("Authorization", "Bearer " + credential)

        self.h.resolver.side_effect = resolve
        for data in ({"outer": [{credential: "ordinary"}]}, {"outer": [{"path": credential}]}):
            arguments = json.dumps(data)
            self.assertNotIn(credential, arguments)
            self.h.transport.send.return_value = tool_sse(ToolCall(CALL.id, CALL.name, arguments))
            self.assert_error(self.h.http(self.request), 502, "upstream_failure")

    def test_unknown_finish_precedes_later_empty_length_event(self):
        first = b'data: {"choices":[{"delta":{},"finish_reason":"unknown"}]}\n\n'
        self.h.transport.send.return_value = first + EMPTY_LENGTH_EVENT
        self.assert_error(self.h.http(dict(PROMPT, stream=True)), 502, "upstream_failure")

    def test_sse_rejects_null_or_wrong_fragment_types_before_later_error(self):
        first = dict(CALL.wire(), index=0)
        for fragment in ({"function": {"arguments": None}}, {"function": {"name": None}},
                         {"function": {"arguments": 1}}, {"function": {"name": []}},
                         {"id": None}, {"type": None}, {"function": None}):
            with self.subTest(fragment=fragment):
                frames = sse_frames(choice({"tool_calls": [first]}),
                                    choice({"tool_calls": [dict(fragment, index=0)]}))
                self.h.transport.send.return_value = frames.removesuffix(b"data: [DONE]\n\n") + EMPTY_LENGTH_EVENT
                self.assert_error(self.h.http(self.request), 502, "upstream_failure")
                self.h.transport.send.return_value = frames.replace(
                    b"data: [DONE]\n\n", sse_frames(choice({}, "tool_calls"))
                )
                self.assert_error(self.h.http(self.request), 502, "upstream_failure")

    def test_sse_counts_utf8_bytes_across_calls_before_later_error(self):
        first = ToolCall("call_read", "read", '{"path":"一"}')
        second = ToolCall("call_write", "write", '{"path":"二"}')
        items = [dict(call.wire(), index=index) for index, call in enumerate((first, second))]
        size = sum(len(text.encode("utf-8")) for call in (first, second)
                   for text in (call.id, call.name, call.arguments))
        normal = sse_frames(choice({"tool_calls": items[:1]}),
                            choice({"tool_calls": items[1:]}), choice({}, "tool_calls"))
        self.assertEqual(decode_public_go(normal, allow_tools=True, tool_byte_limit=size).tool_calls,
                         (first, second))
        before_finish = sse_frames(choice({"tool_calls": items[:1]}), choice({"tool_calls": items[1:]}))
        with self.assertRaises(GoDecodeError):
            decode_public_go(before_finish.removesuffix(b"data: [DONE]\n\n") + EMPTY_LENGTH_EVENT,
                             allow_tools=True, tool_byte_limit=size - 1)
