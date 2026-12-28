from base64 import b64encode
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from time import monotonic
import unittest
from unittest.mock import patch
import warnings

from presets.openai_compatible.adapter import GO_RESPONSE, decode_chat_completions
from lanes.registration import read_source, source_snapshot
from tests.registration_support import fixture_snapshot, read_pending_go
from portico.catalog import Catalog
from portico.contracts import Deadline, ErrorCode, ProviderFailure, ToolCall
from portico.public import PublicService
from runtime.common.limits import DEFAULT_LIMITS
from presets.openai_compatible.tools import probe_go_tools as probe


KEY = "synthetic+probe/key=42"
SEAT = "glm-5.3-flash"
CALL = ToolCall("call_1", probe.TOOL_NAME, '{"value":"portico-probe"}')
REPLY = "private synthetic response"
REASONING = "private synthetic reasoning"


def response(*, calls=(), content=None, finish="stop", stream=False):
    message = {"content": content, "reasoning_content": REASONING}
    if calls:
        message["tool_calls"] = [
            dict(call.wire(), index=index) if stream else call.wire()
            for index, call in enumerate(calls)
        ]
    event = {"choices": [{"delta" if stream else "message": message, "finish_reason": finish}]}
    body = json.dumps(event).encode()
    return b"data: " + body + b"\n\ndata: [DONE]\n\n" if stream else body


def call_response(stream=False):
    return response(calls=(CALL,), finish="tool_calls", stream=stream)


class FakeTransport:
    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.requests = []

    def send(self, request):
        request.check(request.seal)
        self.requests.append(request)
        outcome = next(self.outcomes)
        if isinstance(outcome, tuple):
            status, body = outcome
            request.project_error(status, json.dumps(body).encode())
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class ProbeTests(unittest.TestCase):
    def run_probe(self, outcomes, *args, key=KEY, select=None):
        transport = FakeTransport(outcomes)
        stdout, stderr = StringIO(), StringIO()
        with (patch.object(probe, "getpass", return_value=key) as prompt,
              patch.object(probe, "UrllibTransport", return_value=transport),
              patch.object(probe, "select_seats", side_effect=select or probe.select_seats),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = probe.main(list(args))
        records = [json.loads(line) for line in stdout.getvalue().splitlines()]
        return status, records, stdout.getvalue() + stderr.getvalue(), transport.requests, prompt

    def test_round_trip_in_both_modes(self):
        event = json.loads(call_response())
        event["choices"][0]["message"]["tool_calls"][0]["index"] = 0
        status, rows, output, requests, prompt = self.run_probe(
            [json.dumps(event).encode(), response(content=REPLY),
             call_response(True), response(content=REPLY, stream=True)], "--seat", SEAT)
        self.assertEqual(status, 0)
        self.assertEqual(rows, [
            {"check": "tools", "seat": SEAT, "mode": mode, "stage": stage, "classification": "pass"}
            for mode in ("json", "sse") for stage in ("call", "continuation")
        ] + [{"check": "tools", "candidates": [SEAT]}])
        prompt.assert_called_once()
        for index, request in enumerate(requests):
            self.assertEqual(dict(request.request.headers)["authorization"], "Bearer " + KEY)
            self.assertEqual(request.seal.timeout_seconds, 60)
            self.assertIsNotNone(request.seal.deadline)
            body = json.loads(request.seal.body)
            self.assertEqual(body.get("stream", False), index >= 2)
            self.assertNotIn("tool_choice", body)
            self.assertNotIn(REASONING, request.seal.body.decode())
            if index % 2:
                self.assertEqual(body["messages"][-2]["tool_calls"], [CALL.wire()])
                self.assertEqual(body["messages"][-1]["content"], "ok")
                self.assertEqual(body["messages"][-1]["tool_call_id"], CALL.id)
        for private in (KEY, REPLY, REASONING, CALL.arguments, CALL.id):
            self.assertNotIn(private, output)

    def test_effort_values_and_http_error(self):
        error = {"code": "invalid_effort", "message": "Unsupported reasoning effort"}
        status, rows, output, requests, _ = self.run_probe(
            [response(content=REPLY), (400, {"error": error, "extra": KEY}), response(content=" ")],
            "--check", "effort", "--seat", "qwen3.8-max")
        self.assertEqual(status, 1)
        self.assertEqual([row["effort"] for row in rows[:-1]], ["low", "medium", "xhigh"])
        self.assertEqual([row["classification"] for row in rows[:-1]],
                         ["pass", "upstream_http_400", "decode_error"])
        self.assertEqual(rows[1]["upstream_error"], error)
        self.assertEqual(rows[-1], {"check": "effort", "candidates": []})
        for request, row in zip(requests, rows):
            body = json.loads(request.seal.body)
            self.assertEqual(body["reasoning_effort"], row["effort"])
            self.assertNotIn("tools", body)
            self.assertNotIn("stream", body)
        for private in (KEY, REPLY, REASONING):
            self.assertNotIn(private, output)

    def test_effort_omission_and_lane_remap(self):
        status, rows, _, requests, _ = self.run_probe(
            [response(content=REPLY)] * 5, "--check", "effort", "--seat", "longcat-2.5",
            "--seat", "kimi-k3", "--seat", "kimi-k3.1-pro")
        self.assertEqual(status, 0)
        self.assertEqual([row["effort"] for row in rows[:-1]], [None, "max", "high", "low", "max"])
        bodies = [json.loads(request.seal.body) for request in requests]
        self.assertNotIn("reasoning_effort", bodies[0])
        self.assertEqual([body["reasoning_effort"] for body in bodies[1:]], ["max", "low", "low", "low"])

    def test_image_mime_and_failure_skip_text_only(self):
        status, rows, output, requests, _ = self.run_probe(
            [response(content=REPLY), (415, {"error": {"code": 42, "message": "Unsupported image"}})],
            "--check", "image", "--seat", "glm-5.3", "--seat", "hy4-flash")
        self.assertEqual(status, 1)
        self.assertEqual([row["mime"] for row in rows[:-1]], ["image/png", "image/jpeg"])
        self.assertEqual([row["classification"] for row in rows[:-1]], ["pass", "upstream_http_415"])
        self.assertEqual(rows[1]["upstream_error"], {"code": 42, "message": "Unsupported image"})
        self.assertEqual(rows[-1], {"check": "image", "candidates": []})
        for request, row in zip(requests, rows):
            body = json.loads(request.seal.body)
            self.assertEqual(body["model"], "hy4-flash")
            self.assertNotIn("tools", body)
            url = body["messages"][0]["content"][1]["image_url"]["url"]
            self.assertEqual(url, "data:" + row["mime"] + ";base64," + b64encode(probe.IMAGES[row["mime"]]).decode())
            self.assertNotIn(url, output)
        self.assertNotIn(REPLY, output)

    def test_combined_checks_redact_errors_and_continue(self):
        encoded = b64encode(KEY.encode()).decode()
        error = (400, {"error": {"code": encoded, "message": "invalid " + KEY}})
        status, rows, output, requests, prompt = self.run_probe(
            [error, error, response(content=REPLY), call_response(), response(content=REPLY),
             call_response(True), response(content=REPLY, stream=True)],
            "--seat", "kimi-k3", "--check", "effort", "--check", "image", "--check", "tools")
        self.assertEqual(status, 1)
        self.assertEqual(len(requests), 7)
        prompt.assert_called_once()
        self.assertEqual([row["check"] for row in rows if "candidates" in row], ["effort", "image", "tools"])
        for row in (rows[0], rows[2]):
            self.assertEqual(row["upstream_error"], {"code": "[redacted]", "message": "[redacted]"})
        for private in (KEY, encoded, REPLY, REASONING):
            self.assertNotIn(private, output)

    def test_failed_first_stage_classifications(self):
        cases = (
            (response(content=REPLY), "no_tool_call"),
            (response(calls=(ToolCall("call_1", "other", "{}"),), finish="tool_calls"), "wrong_tool"),
            (response(calls=(ToolCall("call_1", probe.TOOL_NAME, '{"value":"private"}'),),
                      finish="tool_calls"), "wrong_arguments"),
            (ProviderFailure(ErrorCode.UNAUTHORIZED, 401), "upstream_http_401"),
            (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 302), "upstream_http_302"),
            (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 503), "upstream_http_503"),
            (b"private malformed response", "decode_error"),
            (response(calls=(CALL,), finish="stop"), "decode_error"),
            (call_response(True), "decode_error"),
            (ProviderFailure(ErrorCode.REQUEST_TIMEOUT), "timeout"),
            (ProviderFailure(ErrorCode.UPSTREAM_FAILURE), "transport_error"),
        )
        for outcome, classification in cases:
            with self.subTest(classification=classification, outcome=outcome):
                status, rows, output, requests, _ = self.run_probe(
                    [outcome, response(content=REPLY), call_response(True), response(content=REPLY, stream=True)], "--seat", SEAT)
                self.assertEqual(status, 1)
                self.assertEqual(rows[0]["classification"], classification)
                self.assertEqual(rows[-1], {"check": "tools", "candidates": []})
                self.assertEqual(len(requests), 4)
                self.assertNotIn("private", output)

    def test_json_decode_details_and_control(self):
        def event(message, finish="tool_calls", **fields):
            return json.dumps(dict(fields, choices=[{"message": message, "finish_reason": finish}])).encode()

        def tool_call(**changes):
            return {"tool_calls": [dict(CALL.wire(), **changes)]}

        def function(**changes):
            return tool_call(function=dict(CALL.wire()["function"], **changes))

        cases = (
            (call_response(True), "body_sse_for_json"),
            (b"private invalid JSON", "body_not_json"),
            (b'{"choices":[]}', "no_choices"),
            (event(None), "no_message"),
            (event({"content": {"private": "value"}}), "content_type"),
            (event({"reasoning_content": 1}), "content_type"),
            (event({"tool_calls": None}), "tool_calls_type"),
            (event(tool_call(id=None)), "tool_call_id_missing"),
            (event(tool_call(id="private invalid id")), "tool_call_id_type"),
            (event(tool_call(type="private type")), "tool_call_type_value"),
            (event(function(name=["private name"])), "function_name_type"),
            (event(function(arguments={"private": "value"})), "arguments_type_object"),
            (event(function(arguments=["private argument"])), "arguments_type"),
            (event(function(arguments='{"private":')), "arguments_not_json"),
            (event(function(arguments="[]")), "arguments_not_json"),
            (event(tool_call(), "stop"), "finish_reason_stop"),
            (event({}, "tool_calls"), "finish_reason_tool_calls"),
            (event(tool_call(), "length"), "finish_reason_length"),
            (event(tool_call(), "content_filter"), "finish_reason_content_filter"),
            (event(tool_call(), "private finish"), "finish_reason_other"),
            (event(tool_call(), None), "finish_reason_missing"),
            (event(tool_call(), "stop", usage={"total_tokens": "private usage"}), "unknown"),
            (b'{"error":{"code":"empty_body_length"}}', "unknown"),
        )
        for body, detail in cases:
            with self.subTest(detail=detail, body=body):
                status, rows, output, requests, _ = self.run_probe(
                    [body, response(content=REPLY), call_response(True), response(content=REPLY, stream=True)],
                    "--seat", SEAT)
                self.assertEqual(status, 1)
                self.assertEqual(rows[0], dict(check="tools", seat=SEAT, mode="json", stage="call",
                                               classification="decode_error", detail=detail,
                                               **({"error_type": ("ProviderFailure" if b'"error"' in body
                                                                  else "GoDecodeError")}
                                                  if detail == "unknown" else {})))
                self.assertEqual(rows[1], dict(check="tools", seat=SEAT, mode="json", stage="control", classification="pass"))
                self.assertEqual(rows[-1], {"check": "tools", "candidates": []})
                self.assertNotIn("private", output)
                self.assertNotIn(CALL.id, output)
                self.assertNotIn(CALL.arguments, output)
                self.assertEqual(len(requests), 4)
                control = json.loads(requests[1].seal.body)
                self.assertNotIn("tools", control)
                self.assertNotIn("tool_choice", control)
                self.assertNotIn("stream", control)

    def test_json_tool_call_rejects_invalid_index(self):
        event = json.loads(call_response())
        call = event["choices"][0]["message"]["tool_calls"][0]
        for index in (1, False, "0", -1, 0.0, None):
            with self.subTest(index=index):
                call["index"] = index
                body = json.dumps(event).encode()
                with self.assertRaises(probe.GoDecodeError) as error:
                    decode_chat_completions(body, rules=GO_RESPONSE, allow_tools=True)
                self.assertEqual(error.exception.code, ErrorCode.UPSTREAM_FAILURE)
                self.assertEqual(str(error.exception), "upstream_failure")
                _, rows, output, _, _ = self.run_probe(
                    [body, response(content=REPLY), call_response(True), response(content=REPLY, stream=True)],
                    "--seat", SEAT)
                self.assertEqual(rows[0], dict(check="tools", seat=SEAT, mode="json", stage="call",
                                               classification="decode_error", detail="tool_call_index"))
                self.assertNotIn("private", output)

    def test_json_validation_order_with_multiple_errors(self):
        function = CALL.wire()["function"]
        cases = (
            ({"tool_calls": [None]}, "tool_call_not_object", {}),
            ({"tool_calls": [dict(CALL.wire(), index=0, refusal="private")]},
             "tool_call_extra_keys", {"extra_keys": ["refusal"]}),
            ({"tool_calls": [dict(CALL.wire(), type="bad"), dict(CALL.wire(), index=0)]},
             "tool_call_index", {}),
            ({"tool_calls": [{"id": None, "type": "bad", "function": None}]}, "function_not_object", {}),
            ({"tool_calls": [dict(CALL.wire(), type="bad", function=dict(function, arguments={}))]},
             "arguments_type_object", {}),
            ({"tool_calls": [dict(CALL.wire(), type="bad", function=dict(function, arguments="["))]},
             "tool_call_type_value", {}),
            ({"tool_calls": [dict(CALL.wire(), id="bad id", function=dict(function, arguments="["))]},
             "arguments_not_json", {}),
            ({"tool_calls": [dict(CALL.wire(), index=0, type="bad", function=dict(function, index=7))]},
             "function_extra_keys", {"extra_keys": ["index"]}),
            ({"content": 1, "tool_calls": [None], "refusal": "private"},
             "content_type", {"message_extra_keys": ["refusal"]}),
            ({"function_call": None, "content": 1, "tool_calls": [None], "refusal": "private"},
             "message_function_call", {"message_extra_keys": ["refusal", "other"]}),
        )
        for message, detail, fields in cases:
            with self.subTest(detail=detail):
                body = json.dumps({"choices": [{"message": message, "finish_reason": "stop"}]}).encode()
                with self.assertRaises(probe.GoDecodeError):
                    decode_chat_completions(body, rules=GO_RESPONSE, allow_tools=True)
                _, rows, output, _, _ = self.run_probe(
                    [body, response(content=REPLY), call_response(True), response(content=REPLY, stream=True)],
                    "--seat", SEAT)
                self.assertEqual(rows[0], dict(check="tools", seat=SEAT, mode="json", stage="call",
                                               classification="decode_error", detail=detail, **fields))
                self.assertNotIn("private", output)

    def test_message_extra_keys_do_not_cause_a_decode_error(self):
        event = json.loads(call_response())
        event["choices"][0]["message"].update(refusal="private", custom="private")
        body = json.dumps(event).encode()
        self.assertEqual(decode_chat_completions(body, rules=GO_RESPONSE, allow_tools=True).tool_calls, (CALL,))
        status, rows, output, _, _ = self.run_probe(
            [body, response(content=REPLY), call_response(True), response(content=REPLY, stream=True)],
            "--seat", SEAT)
        self.assertEqual(status, 0)
        self.assertEqual(rows[0]["classification"], "pass")
        self.assertNotIn("private", output)

    def test_control_failure_has_its_own_detail(self):
        status, rows, _, requests, _ = self.run_probe(
            [response(content=REPLY), call_response(), call_response(True), response(content=REPLY, stream=True)],
            "--seat", SEAT)
        self.assertEqual(status, 1)
        self.assertEqual(rows[0]["classification"], "no_tool_call")
        self.assertEqual(rows[1], dict(check="tools", seat=SEAT, mode="json", stage="control",
                                       classification="decode_error", detail="tool_call_type"))
        self.assertEqual(len(requests), 4)

    def test_sse_failure_does_not_send_control(self):
        status, rows, _, requests, _ = self.run_probe(
            [call_response(), response(content=REPLY), b"data: private"], "--seat", SEAT)
        self.assertEqual(status, 1)
        self.assertEqual([(row["mode"], row["stage"]) for row in rows[:-1]],
                         [("json", "call"), ("json", "continuation"), ("sse", "call")])
        self.assertEqual(rows[-2]["detail"], "unknown")
        self.assertEqual(rows[-2]["error_type"], "GoDecodeError")
        self.assertEqual(len(requests), 3)

    def test_deepseek_continuation_rejected(self):
        error = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 400)
        error.args = ("private upstream error requiring reasoning_content",)
        seat = "deepseek-v4-pro"
        before = read_source(probe.DEFINITION)
        status, rows, output, requests, _ = self.run_probe(
            [call_response(), error, call_response(True), error], "--seat", seat)
        self.assertEqual(status, 1)
        self.assertEqual([row["classification"] for row in rows[:-1]],
                         ["pass", "continuation_rejected"] * 2)
        self.assertEqual(rows[-1], {"check": "tools", "candidates": []})
        self.assertEqual(read_source(probe.DEFINITION), before)
        self.assertNotIn("private", output)
        for request in requests:
            self.assertNotIn(b"reasoning_content", request.seal.body)

    def test_continuation_requires_text_and_stop(self):
        for outcome in (response(), response(content=REPLY, finish="length"), call_response()):
            with self.subTest(outcome=outcome):
                status, rows, _, _, _ = self.run_probe(
                    [call_response(), outcome, call_response(True), response(content=REPLY, stream=True)],
                    "--seat", SEAT)
                self.assertEqual(status, 1)
                self.assertEqual(rows[1]["classification"], "decode_error")
                self.assertEqual([row["stage"] for row in rows[:-1]],
                                 ["call", "continuation", "call", "continuation"])

    def test_nonstream_seat_only_sends_json(self):
        def read(name):
            data = read_source(name)
            if name != probe.DEFINITION:
                return data
            definition = json.loads(data)
            for seat in definition["seats"]:
                if seat["id"] == SEAT:
                    seat["capabilities"]["upstream_stream"] = False
            return json.dumps(definition).encode()

        select_seats = probe.select_seats
        status, rows, _, requests, _ = self.run_probe(
            [call_response(), response(content=REPLY)], "--seat", SEAT,
            select=lambda seats: select_seats(seats, read=read))
        self.assertEqual(status, 0)
        self.assertEqual([row["mode"] for row in rows[:-1]], ["json", "json"])
        self.assertEqual(len(requests), 2)

    def test_default_and_explicit_pending_seat_selection(self):
        original = fixture_snapshot(source=read_pending_go)
        _, selected = probe.select_seats([], read=read_pending_go)
        self.assertEqual(selected, tuple(seat.id for seat in original.enabled.values()
                                         if seat.preset.id == probe.GO_ROUTE))
        pending = "synthetic-pending"
        self.assertNotIn(pending, selected)

        def read(name):
            data = read_pending_go(name)
            if name != probe.DEFINITION:
                return data
            definition = json.loads(data)
            for seat in definition["seats"]:
                if seat["id"] == SEAT:
                    seat["capabilities"]["tools"] = False
            return json.dumps(definition).encode()

        snapshot, selected = probe.select_seats([pending], read=read)
        self.assertEqual(selected, (pending,))
        self.assertTrue(snapshot.enabled[pending].public_tools)
        self.assertFalse(snapshot.seats[SEAT].public_tools)
        self.assertFalse(original.seats[pending].public_tools)
        self.assertEqual(original.seats[pending].state, "pending-verification")

    def test_unknown_seat_fails_before_prompt_or_send(self):
        status, rows, output, requests, prompt = self.run_probe([], "--seat", "unknown:private")
        self.assertEqual(status, 2)
        self.assertEqual(rows, [])
        self.assertEqual(requests, [])
        self.assertNotIn("private", output)
        prompt.assert_not_called()

    def test_invalid_key_does_not_fall_back_to_environment(self):
        with patch.dict(os.environ, {"OPENCODE_API_KEY": KEY, "OPENCODE_GO_API_KEY": KEY}):
            for key in ("", "contains space", "非ASCII"):
                with self.subTest(key=key):
                    status, rows, output, requests, prompt = self.run_probe([], "--seat", SEAT, key=key)
                    self.assertEqual(status, 2)
                    self.assertEqual(rows, [])
                    self.assertEqual(requests, [])
                    self.assertNotIn(KEY, output)
                    prompt.assert_called_once()

    def test_unrecognized_argument_is_not_echoed(self):
        stderr = StringIO()
        with redirect_stderr(stderr), patch.object(probe, "getpass") as prompt:
            with self.assertRaises(SystemExit) as error:
                probe.main(["--" + KEY])
        self.assertEqual(error.exception.code, 2)
        self.assertEqual(stderr.getvalue(), "Invalid probe arguments.\n")
        prompt.assert_not_called()

    def test_getpass_fallback_is_blocked(self):
        def fallback(_prompt):
            warnings.warn("private echo fallback", probe.GetPassWarning)
            self.fail("getpass fallback would read an echoed key")

        stderr = StringIO()
        with redirect_stderr(stderr), patch.object(probe, "getpass", side_effect=fallback):
            self.assertEqual(probe.main(["--seat", SEAT]), 2)
        self.assertNotIn("private", stderr.getvalue())

    def test_reflected_response_is_blocked_in_plain_and_encoded_forms(self):
        variants = (KEY, "synthetic%2Bprobe%2Fkey%3D42", b64encode(KEY.encode()).decode(),
                    b64encode(KEY.encode("utf-16-le")).decode(),
                    "".join(f"\\u{ord(char):04x}" for char in KEY))
        for variant in variants:
            with self.subTest(variant=variant):
                status, rows, output, requests, _ = self.run_probe(
                    [call_response(), response(content=variant),
                     call_response(True), response(content=REPLY, stream=True)], "--seat", SEAT)
                self.assertEqual(status, 1)
                self.assertNotEqual(rows[1]["classification"], "pass")
                self.assertEqual(len(requests), 4)
                self.assertNotIn(variant, output)
                self.assertNotIn(KEY, output)

    def test_diagnostic_output_omits_reflected_values(self):
        variants = (KEY, "synthetic%2Bprobe%2Fkey%3D42", b64encode(KEY.encode()).decode(),
                    b64encode(KEY.encode("utf-16-le")).decode(),
                    "".join(f"\\u{ord(char):04x}" for char in KEY))
        for variant in variants:
            with self.subTest(variant=variant):
                for location, detail, extra_keys in (
                    ("call", "tool_call_extra_keys", ["audio", "other", "other"]),
                    ("index", "tool_call_index", None),
                    ("function", "function_extra_keys", ["audio", "index", "other", "other"]),
                    ("arguments", "arguments_type_object", None),
                ):
                    with self.subTest(location=location):
                        raw_call = dict(CALL.wire(), id=variant)
                        function = raw_call["function"]
                        if location == "arguments":
                            function["arguments"] = {variant: variant}
                        elif location == "index":
                            raw_call["index"] = variant
                        else:
                            target = raw_call if location == "call" else function
                            target.update({variant: variant, "private name": variant,
                                           "index": 0 if location == "call" else variant, "audio": variant})
                        message = {"content": variant, "tool_calls": [raw_call],
                                   "reasoning": variant, variant: variant}
                        body = json.dumps({"choices": [{"message": message, "finish_reason": variant}]}).encode()
                        status, rows, output, requests, _ = self.run_probe(
                            [body, response(content=variant), call_response(True),
                             response(content=REPLY, stream=True)], "--seat", SEAT)
                        self.assertEqual(status, 1)
                        self.assertEqual(rows[0]["detail"], detail)
                        self.assertEqual(rows[0]["message_extra_keys"], ["reasoning", "other"])
                        self.assertEqual(rows[0].get("extra_keys"), extra_keys)
                        self.assertEqual(rows[1]["classification"], "transport_error")
                        self.assertEqual(len(requests), 4)
                        self.assertNotIn("private name", output)
                        self.assertNotIn(variant, output)
                        self.assertNotIn(KEY, output)

    def test_output_reflection_is_blocked(self):
        status, rows, output, requests, _ = self.run_probe([call_response()], "--seat", SEAT, key=SEAT)
        self.assertEqual(status, 1)
        self.assertEqual(rows, [])
        self.assertEqual(len(requests), 1)
        self.assertEqual(output, "Probe output blocked.\n")

    def test_wire_body_matches_public_route_for_both_stages(self):
        status, _, _, measured, _ = self.run_probe(
            [call_response(), response(content=REPLY),
             call_response(True), response(content=REPLY, stream=True)], "--seat", SEAT)
        self.assertEqual(status, 0)
        snapshot = source_snapshot()
        preset = snapshot.seats[SEAT].preset
        transport = FakeTransport([call_response(), response(content=REPLY),
                                   call_response(True), response(content=REPLY, stream=True)])
        for stream in (False, True):
            delivery = probe.Delivery.BUFFERED_STREAM if stream else probe.Delivery.COMPLETE
            route = preset.codec(probe.ProbeAuth(KEY, transport, delivery), timeout=60,
                                 response_limit=DEFAULT_LIMITS["response_limit"],
                                 output_limit=DEFAULT_LIMITS["output_limit"], snapshot=snapshot,
                                 planner=None, egress=None, preset=preset)
            catalog = Catalog(1, (snapshot.settings[SEAT],))
            public = PublicService(catalog, {preset.id: route}, session="portico-default",
                                   image_limit=DEFAULT_LIMITS["image_limit"],
                                   output_limit=DEFAULT_LIMITS["output_limit"], local_token=None,
                                   presets={preset.id: preset.chat})
            user = {"role": "user", "content": probe.PROMPT}
            assistant = {"role": "assistant", "content": None, "tool_calls": [CALL.wire()]}
            tool = {"role": "tool", "content": "ok", "tool_call_id": CALL.id}
            for messages in ([user], [user, assistant, tool]):
                body = json.dumps(dict(model=SEAT, messages=messages, stream=stream,
                                       tools=[probe.TOOL])).encode()
                result, _ = public.evaluate_chat(body, Deadline(monotonic() + 60))
                self.assertEqual(result.status, 200, result.body)
        self.assertEqual([request.seal.body for request in measured],
                         [request.seal.body for request in transport.requests])
