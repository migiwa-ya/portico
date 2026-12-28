"""Responses HTTP contracts through the same broker and authentication ports as chat."""

from base64 import b64encode
from dataclasses import replace
from http.client import HTTPResponse
from queue import Queue
import unittest


from portico.contracts import ToolCall
from presets.openai_compatible.codec import GO_METHOD, GO_URL
from portico.public import json_bytes, read_json
from portico.responses import RESPONSES_PATH
from portico.wire import AUTHORITY
from presets.openai_compatible.tests.test_pi_tools import tool_json, tool_sse
from tests.registration_support import fixture_snapshot, read_pending_go
from tests.public_http import CATALOG, FIXTURES, Harness, LOCAL, _dial, provider_json, provider_sse, raw_request


REQUEST = {"model": "glm-5.3-flash", "input": "hello"}
FUNCTION = {"type": "function", "name": "lookup", "description": "Look up a label",
            "parameters": {"type": "object"}, "strict": True}
CALL = ToolCall("call_1", "lookup", '{"label":"sample"}')
FULL_USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
              "prompt_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 0},
              "completion_tokens_details": {"reasoning_tokens": 0}}


def stream_events(body):
    frames = body.removesuffix(b"\n\n").split(b"\n\n")
    result = []
    for index, frame in enumerate(frames):
        header, data = frame.split(b"\n", 1)
        assert data.startswith(b"data: ")
        event = read_json(data[6:])
        assert header == b"event: " + event["type"].encode() and event["sequence_number"] == index
        result.append(event)
    return result


class ResponsesContractTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def request(self, request=REQUEST, *, headers=None):
        body = request if isinstance(request, bytes) else json_bytes(request)
        return self.h.raw(raw_request(target=RESPONSES_PATH, body=body, headers=headers))

    def assert_error(self, reply, status, code):
        self.assertEqual(reply[:2], (status, "application/json"))
        self.assertEqual(read_json(reply[2]), {"error": {"code": code}})

    def test_json_round_trip_and_usage(self):
        self.h.transport.send.return_value = provider_json(usage=FULL_USAGE)
        reply = self.request(dict(REQUEST, instructions="Be concise", max_output_tokens=500,
                                  reasoning={"effort": "high"}, tools=[], tool_choice="auto",
                                  parallel_tool_calls=False, include=[], store=False))
        self.assertEqual(reply[:2], (200, "application/json"))
        result = read_json(reply[2])
        self.assertTrue(result["id"].startswith("resp_"))
        self.assertEqual((result["object"], result["status"], result["model"]), ("response", "completed", REQUEST["model"]))
        self.assertEqual((result["parallel_tool_calls"], result["tool_choice"], result["tools"]), (False, "auto", []))
        self.assertIsNone(result["incomplete_details"])
        [message] = result["output"]
        self.assertEqual((message["type"], message["role"], message["status"]), ("message", "assistant", "completed"))
        self.assertEqual(message["content"], [{"type": "output_text", "text": "hello", "annotations": [], "logprobs": []}])
        self.assertEqual(result["usage"], {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3,
                                          "input_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 0},
                                          "output_tokens_details": {"reasoning_tokens": 0}})
        self.h.resolver.assert_called_once()
        self.h.transport.send.assert_called_once()
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual((sealed.method, sealed.url), (GO_METHOD, GO_URL))
        payload = read_json(sealed.body)
        self.assertEqual(payload["messages"], [{"role": "system", "content": "Be concise"},
                                               {"role": "user", "content": [{"type": "text", "text": "hello"}]}])
        self.assertEqual((payload["max_tokens"], payload["reasoning_effort"]), (500, "high"))

    def test_text_stream_event_order_and_correlation(self):
        self.h.transport.send.return_value = provider_json(usage=FULL_USAGE)
        receipts = Queue()
        self.h.server.evidence_sink = receipts.put
        with _dial(self.h.server) as connected:
            connected.sendall(raw_request(target=RESPONSES_PATH, body=json_bytes(dict(REQUEST, stream=True))))
            with HTTPResponse(connected) as reply:
                reply.begin()
                self.assertEqual((reply.status, reply.getheader("Content-Type")), (200, "text/event-stream"))
                correlation = reply.getheader("X-Portico-Request-ID")
                events = stream_events(reply.read())
        self.assertEqual([event["type"] for event in events], [
            "response.created", "response.in_progress", "response.output_item.added", "response.content_part.added",
            "response.output_text.delta", "response.output_text.done", "response.content_part.done",
            "response.output_item.done", "response.completed",
        ])
        self.assertEqual(events[0]["response"]["output"], [])
        self.assertEqual(events[4]["delta"], "hello")
        self.assertEqual(events[4]["item_id"], events[-2]["item"]["id"])
        final = events[-1]["response"]
        for state in (events[0]["response"], events[1]["response"], final):
            self.assertIs(state["parallel_tool_calls"], True)
            self.assertEqual((state["tool_choice"], state["tools"]), ("auto", []))
        self.assertIsNone(events[0]["response"]["usage"])
        self.assertEqual(final["id"], correlation)
        self.assertEqual(final["output"], [events[-2]["item"]])
        self.assertEqual(final["usage"]["total_tokens"], 3)
        self.assertEqual(final["usage"]["input_tokens_details"], {"cached_tokens": 1, "cache_write_tokens": 0})
        self.assertEqual(final["usage"]["output_tokens_details"], {"reasoning_tokens": 0})
        self.assertEqual(receipts.get(timeout=2)["id"], correlation)

    def test_usage_with_totals_but_missing_breakdown_is_null_in_json_and_sse(self):
        totals = {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}
        for usage in (totals, {**FULL_USAGE, "prompt_tokens_details": {"cached_tokens": 1}}):
            with self.subTest(usage=usage):
                self.h.transport.send.return_value = provider_json(usage=usage)
                reply = self.request()
                self.assertEqual(reply[0], 200)
                self.assertIsNone(read_json(reply[2])["usage"])
                reply = self.request(dict(REQUEST, stream=True))
                self.assertEqual(reply[0], 200)
                self.assertIsNone(stream_events(reply[2])[-1]["response"]["usage"])

    def test_incomplete_finish_and_missing_usage(self):
        for finish, reason in (("length", "max_output_tokens"), ("content_filter", "content_filter")):
            with self.subTest(finish=finish):
                self.h.transport.send.return_value = provider_json("partial", finish, usage={})
                reply = self.request()
                self.assertEqual(reply[0], 200)
                result = read_json(reply[2])
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["incomplete_details"], {"reason": reason})
                self.assertIsNone(result["usage"])
                terminal = stream_events(self.request(dict(REQUEST, stream=True))[2])[-1]
                self.assertEqual(terminal["type"], "response.incomplete")
                self.assertEqual(terminal["response"]["incomplete_details"], {"reason": reason})

    def test_item_list_with_local_image_and_assistant_message(self):
        encoded = b64encode((FIXTURES / "pixel.png").read_bytes()).decode("ascii")
        image = "data:image/png;base64," + encoded
        request = dict(REQUEST, input=[
            {"role": "developer", "content": "system hint"},
            {"type": "message", "role": "assistant", "id": "msg_previous", "status": "completed",
             "content": [{"type": "output_text", "text": "previous", "annotations": []}]},
            {"role": "user", "content": [{"type": "input_text", "text": "caption"},
                                        {"type": "input_image", "image_url": image, "detail": "auto"}]},
        ])
        self.assertEqual(self.request(request)[0], 200)
        messages = read_json(self.h.transport.send.call_args.args[0].body)["messages"]
        self.assertEqual(messages, [{"role": "system", "content": "system hint"},
                                    {"role": "assistant", "content": [{"type": "text", "text": "previous"}]},
                                    {"role": "user", "content": [{"type": "text", "text": "caption"},
                                                                 {"type": "image_url", "image_url": {"url": image}}]}])

    def test_function_tool_json_stream_and_history(self):
        request = dict(REQUEST, tools=[FUNCTION], tool_choice={"type": "function", "name": CALL.name})
        self.h.transport.send.return_value = tool_json(CALL)
        reply = self.request(request)
        self.assertEqual(reply[0], 200)
        result = read_json(reply[2])
        [call] = result["output"]
        self.assertEqual(result["tool_choice"], request["tool_choice"])
        self.assertEqual(result["tools"], [FUNCTION])
        self.assertEqual((call["type"], call["call_id"], call["name"], call["arguments"]),
                         ("function_call", CALL.id, CALL.name, CALL.arguments))
        sealed = read_json(self.h.transport.send.call_args.args[0].body)
        self.assertEqual(sealed["tools"], [{"type": "function", "function": {k: v for k, v in FUNCTION.items() if k != "type"}}])
        self.assertEqual(sealed["tool_choice"], {"type": "function", "function": {"name": CALL.name}})

        self.h.transport.send.return_value = tool_sse(CALL)
        reply = self.request(dict(request, stream=True))
        self.assertEqual(reply[:2], (200, "text/event-stream"))
        events = stream_events(reply[2])
        self.assertEqual([event["type"] for event in events], [
            "response.created", "response.in_progress", "response.output_item.added",
            "response.function_call_arguments.delta", "response.function_call_arguments.done",
            "response.output_item.done", "response.completed",
        ])
        self.assertEqual(events[3]["delta"], CALL.arguments)
        self.assertEqual(events[-1]["response"]["output"], [events[-2]["item"]])
        for state in (events[0]["response"], events[-1]["response"]):
            self.assertIs(state["parallel_tool_calls"], True)
            self.assertEqual((state["tool_choice"], state["tools"]), (request["tool_choice"], [FUNCTION]))

        self.h.transport.send.return_value = provider_json()
        reply = self.request(dict(REQUEST, input=[
            {"role": "user", "content": "hello"}, call,
            {"type": "function_call_output", "call_id": CALL.id,
             "output": [{"type": "input_text", "text": "result"}]},
        ]))
        self.assertEqual(reply[0], 200)
        messages = read_json(self.h.transport.send.call_args.args[0].body)["messages"]
        self.assertEqual(messages[-2]["tool_calls"], [CALL.wire()])
        self.assertEqual(messages[-1], {"role": "tool", "tool_call_id": CALL.id, "content": "result"})

    def test_required_or_named_tool_cannot_complete_without_a_call(self):
        for choice in ("required", {"type": "function", "name": CALL.name}):
            for stream in (False, True):
                with self.subTest(choice=choice, stream=stream):
                    request = dict(REQUEST, stream=stream, tools=[FUNCTION], tool_choice=choice)
                    self.h.transport.send.return_value = provider_json()
                    self.assert_error(self.request(request), 502, "upstream_failure")
                    self.h.transport.send.return_value = tool_sse(CALL) if stream else tool_json(CALL)
                    reply = self.request(request)
                    self.assertEqual(reply[0], 200)
                    result = stream_events(reply[2])[-1]["response"] if stream else read_json(reply[2])
                    self.assertEqual((result["status"], result["tool_choice"]), ("completed", choice))
                    self.assertEqual(result["output"][0]["call_id"], CALL.id)

    def test_authentication_and_catalog(self):
        catalog = fixture_snapshot(go_only=True, source=read_pending_go).catalog
        self.h = Harness(self, catalog=catalog)
        for authorization in ([], [("Authorization", "Bearer a-different-token")]):
            self.assert_error(self.request(headers=[("Host", AUTHORITY), *authorization]), 401, "unauthorized")
        self.assert_error(self.request(dict(REQUEST, model="unknown")), 400, "unknown_model")
        self.assert_error(self.request(dict(REQUEST, model="synthetic-pending", tools=[FUNCTION])), 400, "unknown_model")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()
        catalog = replace(CATALOG, models=tuple(
            replace(model, public_tools=False) if model.id == REQUEST["model"] else model for model in CATALOG.models))
        self.h = Harness(self, catalog=catalog)
        self.assert_error(self.request(dict(REQUEST, tools=[FUNCTION])), 400, "invalid_request")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_unmappable_input_fails_before_provider(self):
        for changes in (
            {"store": True},
            {"previous_response_id": "resp_previous"}, {"include": ["output.encrypted_content"]},
            {"include": ["reasoning.encrypted_content", "output.encrypted_content"]},
            {"client_metadata": []}, {"client_metadata": {"thread_id": 1}}, {"prompt_cache_key": {}},
            {"reasoning": {"summary": "auto"}}, {"stream": 1},
            {"input": [{"type": "item_reference", "id": "msg_somewhere"}]},
            {"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "file_1"}]}]},
            {"input": [{"role": "assistant", "content": [{"type": "output_text", "text": "x", "annotations": [{}]}]}]},
            {"input": [{"role": "user", "content": [{"type": "input_image", "image_url": "https://example.invalid/img"}]}]},
            {"input": [{"type": "function_call_output", "call_id": CALL.id, "output": "unmatched"}]},
            {"tools": [{}]}, {"tools": [FUNCTION, FUNCTION]},
            {"tools": [FUNCTION], "parallel_tool_calls": False},
        ):
            with self.subTest(changes=changes):
                self.assert_error(self.request(dict(REQUEST, **changes)), 400, "invalid_request")
        self.assert_error(self.request(b'{"model":"glm-5.3-flash","input":"x","input":"y"}'), 400, "invalid_request")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_optional_tools_and_unknown_fields_are_not_forwarded(self):
        offered = [FUNCTION, {"type": "namespace", "name": "group", "tools": [FUNCTION]}, {"type": "web_search"}]
        request = dict(REQUEST, tools=offered, tool_choice="auto", authorization="ignored",
                       base_url="https://example.invalid", reasoning={"effort": "high", "summary": "auto"})
        reply = self.request(request)
        self.assertEqual(reply[0], 200)
        self.assertEqual(read_json(reply[2])["tools"], [FUNCTION])
        sealed = self.h.transport.send.call_args.args[0]
        self.assertEqual(sealed.url, GO_URL)
        upstream = read_json(sealed.body)
        self.assertEqual([tool["function"]["name"] for tool in upstream["tools"]], [FUNCTION["name"]])
        self.assertTrue({"base_url", "authorization", "summary"}.isdisjoint(upstream))

    def test_excluded_forced_tools_fail_before_send(self):
        for tool in ({"type": "namespace", "name": "group"}, {"type": "web_search"}):
            for choice in ("required", tool):
                with self.subTest(tool=tool, choice=choice):
                    self.assert_error(self.request(dict(REQUEST, stream=True, tools=[tool], tool_choice=choice)),
                                      502, "upstream_failure")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_forced_excluded_tool_precedes_parallel_function_constraint(self):
        for offered, choice in (
            ({"type": "web_search", "external_web_access": False}, {"type": "web_search"}),
            ({"type": "namespace", "name": "group"}, {"type": "namespace", "name": "group"}),
        ):
            for parallel in (False, True):
                with self.subTest(choice=choice, parallel=parallel):
                    request = dict(REQUEST, stream=True, tools=[FUNCTION, offered],
                                   tool_choice=choice, parallel_tool_calls=parallel)
                    self.assert_error(self.request(request), 502, "upstream_failure")
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def test_upstream_wire_size_boundary(self):
        for stream, raw in ((False, provider_json()), (True, provider_sse(["hello"]))):
            with self.subTest(stream=stream):
                request = dict(REQUEST, stream=stream)
                self.h = Harness(self, config=replace(self.h.config, upstream_limit=len(raw)))
                self.h.transport.send.return_value = raw
                media_type = "text/event-stream" if stream else "application/json"
                self.assertEqual(self.request(request)[:2], (200, media_type))
                self.h.transport.send.return_value = raw + b" "
                self.assert_error(self.request(request), 502, "response_too_large")

    def test_provider_error_and_reflection_are_json_before_stream(self):
        self.h.transport.send.return_value = provider_json(LOCAL)
        self.assert_error(self.request(dict(REQUEST, stream=True)), 502, "upstream_failure")
        self.h.resolver.assert_called_once()
