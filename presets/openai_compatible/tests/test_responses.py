"""Responses wire and deployment coverage using synthetic credentials and HTTPS."""

from base64 import b64encode
from io import BytesIO
import json
from pathlib import Path
import plistlib
from socket import socketpair
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from lanes.api.http_transport import UrllibTransport

from lanes.registration import DRIVERS, read_source
from portico.broker import Broker, Config
from portico.catalog import CatalogError
from portico.contracts import Deadline
from lanes.presets import registry_bytes
from portico.managed import load_snapshot
from portico.public import json_bytes
from portico.responses import completion, request_input
from portico.worker_exchange import exchange_with_worker
from setup.mac import settings, verify_review
from runtime.mac.inference_worker import run_worker
from runtime.mac.lane_gateway import build_lane_service
from setup.mac.tests import test_lane_deployment
from tests.public_http import _dial, raw_request, read_response


DEFINITION = "presets/openai_compatible/lanes/openai-api/definition.json"
LANE = "openai-api"
MODEL = "gpt-6.2-sol"
SECRET = "sk-fixture_key-001234567890"
USER = {"role": "user", "content": "hello"}
TOOL = {"type": "function", "function": {"name": "lookup", "description": "Look up a value",
                                         "parameters": {"type": "object"}}}
FUNCTION = {"type": "function_call", "call_id": "call_new", "name": "lookup", "arguments": '{"n":1}'}


def snapshot_with_seat(change=lambda definition: None):
    def read(name):
        if name != DEFINITION:
            return read_source(name)
        definition = json.loads(read_source(name))
        change(definition)
        return json_bytes(definition)

    return load_snapshot(registry_bytes(), read, DRIVERS)


def message(*parts):
    return {"type": "message", "content": [{"type": "output_text", "text": text} for text in parts]}


def response(**fields):
    return dict({"status": "completed", "model": MODEL, "output": [message("answer")]}, **fields)


class ResponsesTests(TestCase):
    def setUp(self):
        self.snapshot = snapshot_with_seat()
        self.transport = Mock()
        self.transport.send.return_value = json_bytes(response())
        self.claim = Mock(return_value=SECRET)
        self.dispatch = Mock(side_effect=self._dispatch)
        self.config = Config(token="synthetic-local-token")

    def _dispatch(self, path, uid, assignment, payload, deadline, *, request_limit):
        gateway, worker = socketpair()
        credential, peer = socketpair()
        def work():
            try:
                run_worker(worker, credential, assignment, self.snapshot,
                           image_limit=1024, transport=self.transport, claim=self.claim)
            except TimeoutError:
                self.assertLessEqual(assignment.expires_at, monotonic())

        with gateway, worker, credential, peer:
            thread = Thread(target=work)
            thread.start()
            try:
                return exchange_with_worker(gateway, assignment, payload, request_limit=request_limit)
            finally:
                thread.join(2)
                self.assertFalse(thread.is_alive())

    def _service(self):
        paths = {seat.preset.id: "/fixture.sock" for seat in self.snapshot.enabled.values()}
        return build_lane_service(self.config, self.snapshot, paths)

    def _request(self, messages=None, *, deadline=None, responses=None, **options):
        deadline = deadline or Deadline(monotonic() + 3)
        with patch("runtime.mac.lane_gateway.exchange_with_lane", self.dispatch):
            if responses is not None:
                public, _ = self._service().evaluate_request(
                    json_bytes({"model": MODEL, "input": "hi", **responses}), deadline,
                    parse=request_input, render=completion)
            else:
                public, _ = self._service().evaluate_chat(json_bytes(
                    {"model": MODEL, "messages": [USER] if messages is None else messages, **options}), deadline)
        return public

    def _fixed(self, public, code):
        self.assertEqual(json.loads(public.body), {"error": {"code": code}})

    def _sealed(self):
        return self.transport.send.call_args.args[0].request

    def test_chat_store_false_does_not_change_the_responses_upstream_body(self):
        self.assertEqual(self._request().status, 200)
        baseline = self._sealed().body
        self.assertEqual(self._request(store=False).status, 200)
        self.assertEqual(self._sealed().body, baseline)
        # The Responses driver sets its own fixed storage policy.
        self.assertIs(json.loads(baseline)["store"], False)

    def test_maps_full_history_and_tools_over_worker(self):
        self.transport.send.return_value = json_bytes(response(
            model=MODEL + "-snapshot", output=[{"type": "reasoning", "summary": []},
                                               message("first", "second"), FUNCTION],
            usage={"input_tokens": 12, "output_tokens": 7, "total_tokens": 19,
                   "input_tokens_details": {"cached_tokens": 3}, "output_tokens_details": {"reasoning_tokens": 2},
                   "opencode": {"list_cost": 10}}))
        arguments = '{"n": 2}'
        history = [
            {"role": "system", "content": [{"type": "text", "text": "Be "}, {"type": "text", "text": "brief"}]},
            USER,
            {"role": "assistant", "content": "one moment", "tool_calls": [
                {"type": "function", "id": "call_old", "function": {"name": "lookup", "arguments": arguments}}]},
            {"role": "tool", "tool_call_id": "call_old", "content": "found"},
        ]
        public = self._request(history, reasoning_effort="xhigh", max_tokens=32, tools=[TOOL],
                               tool_choice={"type": "function", "function": {"name": "lookup"}})
        self.assertEqual(public.status, 200)
        self.claim.assert_called_once()
        seal = self._sealed()
        self.assertEqual((seal.method, seal.url), ("POST", "https://api.openai.com/v1/responses"))
        self.assertEqual(dict(seal.headers), {"content-type": "application/json", "authorization": "Bearer " + SECRET})
        self.assertEqual(json.loads(seal.body), {
            "model": MODEL, "max_output_tokens": 32, "store": False, "reasoning": {"effort": "xhigh"},
            "tools": [{"type": "function", **TOOL["function"]}],
            "tool_choice": {"type": "function", "name": "lookup"},
            "input": [
                {"type": "message", "role": "developer", "content": [
                    {"type": "input_text", "text": "Be "}, {"type": "input_text", "text": "brief"}]},
                {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "hello"}]},
                {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "one moment"}]},
                dict(FUNCTION, call_id="call_old", arguments=arguments),
                {"type": "function_call_output", "call_id": "call_old", "output": "found"},
            ],
        })
        visible = json.loads(public.body)
        self.assertEqual((visible["model"], visible["upstream_model"]), (MODEL, MODEL + "-snapshot"))
        choice, = visible["choices"]
        self.assertEqual(choice["finish_reason"], "tool_calls")
        self.assertEqual(choice["message"], {"role": "assistant", "content": "firstsecond", "tool_calls": [
            {"id": "call_new", "type": "function", "function": {"name": "lookup", "arguments": '{"n":1}'}}]})
        self.assertEqual(visible["usage"], {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19,
                                          "prompt_tokens_details": {"cached_tokens": 3},
                                          "completion_tokens_details": {"reasoning_tokens": 2}})

    def test_auto_none_and_buffered_sse(self):
        for choice in ("auto", "none"):
            with self.subTest(choice=choice):
                public = self._request(tools=[TOOL], tool_choice=choice, stream=True)
                self.assertEqual(public.status, 200)
                self.assertIn(b"data: [DONE]", public.body)
                body = json.loads(self._sealed().body)
                self.assertEqual(body["tool_choice"], choice)
                self.assertNotIn("stream", body)
                self.assertNotIn("reasoning", body)
        self.assertEqual(self.transport.send.call_count, 2)

    def test_entry_rejects_invalid_requests_without_dispatch_claim_or_send(self):
        for field, value in (("options", {"session": "old"}), ("previous_response_id", "resp_old")):
            with self.subTest(field=field):
                public = self._request(**{field: value})
                self.assertEqual(public.status, 400)
                self.assertEqual(json.loads(public.body), {"error": {
                    "code": "invalid_request", "message": f"Unsupported top-level field '{field}'",
                }})
        for options in ({"reasoning_effort": "max"}, {"tools": [TOOL], "tool_choice": "required"},
                        {"max_tokens": 15}):
            with self.subTest(options=options):
                self._fixed(self._request(**options), "invalid_request")
        self._fixed(self._request([USER, {"role": "system", "content": "too late"}]), "invalid_request")
        self._fixed(self._request([USER, {"role": "tool", "tool_call_id": "unknown", "content": "result"}]),
                    "invalid_request")
        for extra in ({"previous_response_id": "resp_old"}, {"conversation": {"id": "conv_old"}},
                      {"input": [{"type": "item_reference", "id": "msg_old"}]}, {"store": True}):
            with self.subTest(extra=extra):
                self._fixed(self._request(responses=extra), "invalid_request")
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_public_responses_maps_developer_and_projects_model(self):
        self.transport.send.return_value = json_bytes(response(model=MODEL + "-snapshot"))
        public = self._request(responses={"input": [
            {"role": "developer", "content": "be brief"}, USER,
        ]})
        self.assertEqual(public.status, 200)
        self.assertEqual(json.loads(public.body)["upstream_model"], MODEL + "-snapshot")
        self.assertEqual(json.loads(self._sealed().body)["input"][0]["role"], "developer")

    def test_pending_seat_is_hidden_at_models_endpoint(self):
        def pending(definition):
            for seat in definition["seats"]:
                seat["state"] = "pending-verification"

        self.snapshot = snapshot_with_seat(pending)
        self.assertEqual(self.snapshot.seats[MODEL].state, "pending-verification")
        with Broker(self.config, self._service(), bind_and_activate=False) as server, _dial(server) as client:
            client.sendall(raw_request("GET", "/v1/models", headers=[
                ("Host", self.config.authority), ("Authorization", "Bearer " + self.config.token),
            ]))
            status, _, body = read_response(client)
        self.assertEqual(status, 200)
        self.assertNotIn(MODEL, {model["id"] for model in json.loads(body)["data"]})
        self._fixed(self._request(), "unknown_model")
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_completed_and_output_limit(self):
        for status, reason, finish in (("completed", None, "stop"), ("incomplete", "max_output_tokens", "length")):
            with self.subTest(status=status):
                self.transport.send.return_value = json_bytes(response(
                    status=status, incomplete_details={"reason": reason}, output=[message("part")] if reason else []))
                result = json.loads(self._request().body)
                self.assertEqual(result["choices"][0]["finish_reason"], finish)
                self.assertNotIn("upstream_model", result)
        self.transport.send.return_value = json_bytes(response(status="incomplete",
            incomplete_details={"reason": "max_output_tokens"}, output=[dict(FUNCTION, arguments='{"n":')]))
        choice, = json.loads(self._request(tools=[TOOL]).body)["choices"]
        self.assertEqual(choice["finish_reason"], "length")
        self.assertNotIn("tool_calls", choice["message"])

    def test_other_statuses_items_parts_and_malformed_json_are_fixed_errors(self):
        for blob in (
            b"{", b'{"status":"completed","status":"failed"}',
            json_bytes(response(status="incomplete", incomplete_details={"reason": "content_filter"})),
            json_bytes(response(status="incomplete", incomplete_details={"reason": "unknown"})),
            json_bytes(response(status="incomplete", incomplete_details=None)),
            json_bytes(response(status="failed", error={"code": "server_error", "message": SECRET})),
            json_bytes(response(status="queued")), json_bytes(response(status=SECRET)),
            json_bytes(response(output=[{"type": "message", "content": [{"type": "refusal", "refusal": SECRET}]}])),
            json_bytes(response(output=[{"type": "unexpected", "text": SECRET}])),
            json_bytes(response(output=[FUNCTION])),
            json_bytes(response(usage={"output_tokens_details": {"reasoning_tokens": True}})),
        ):
            with self.subTest(blob=blob):
                self.transport.send.return_value = blob
                self._fixed(self._request(), "upstream_failure")

    def test_error_envelopes_use_fixed_classification(self):
        for kind, code in (("authentication_error", "unauthorized"), ("permission_error", "unauthorized"),
                           ("server_error", "upstream_failure"), (SECRET, "upstream_failure")):
            for envelope in ({"type": "error", "error": {"type": kind, "message": SECRET}},
                             {"type": "error", "code": "error", "error": kind, "message": SECRET}):
                with self.subTest(kind=kind):
                    self.transport.send.return_value = json_bytes(envelope)
                    self._fixed(self._request(), code)

    def test_http_errors_do_not_release_the_upstream_body(self):
        self.transport.send.side_effect = UrllibTransport().send
        for status, code in ((401, "unauthorized"), (403, "unauthorized"),
                             (429, "upstream_failure"), (500, "upstream_failure")):
            with self.subTest(status=status), patch("lanes.api.http_transport.build_opener") as opener:
                opener.return_value.open.side_effect = HTTPError(
                    "https://fixture.invalid", status, SECRET, {}, BytesIO(SECRET.encode()))
                self._fixed(self._request(), code)

    def test_reflection_is_rejected_in_text_tools_and_actual_model(self):
        for encoded in (SECRET, "".join(f"\\u{ord(char):04x}" for char in SECRET),
                        "".join(f"%{ord(char):02X}" for char in SECRET),
                        b64encode(SECRET.encode()).decode(), b64encode(SECRET.encode("utf-16-le")).decode()):
            with self.subTest(encoded=encoded):
                self.transport.send.return_value = json_bytes(response(output=[message(encoded)]))
                self._fixed(self._request(), "upstream_failure")
        self.transport.send.return_value = json_bytes(response(model=SECRET))
        self._fixed(self._request(), "upstream_failure")
        self.transport.send.return_value = json_bytes(response(output=[
            dict(FUNCTION, arguments=json.dumps({"result": "%73" + SECRET[1:]}))]))
        self._fixed(self._request(tools=[TOOL]), "upstream_failure")

    def test_deadline_precedes_dispatch_and_late_error(self):
        self._fixed(self._request(deadline=Deadline(monotonic() - 1)), "request_timeout")
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

        def late(authorized):
            sleep(authorized.request.timeout() + 0.02)
            return b"{"

        self.transport.send.side_effect = late
        self._fixed(self._request(deadline=Deadline(monotonic() + 0.2)), "request_timeout")
        self.transport.send.assert_called_once()

    def test_definition_rejects_chat_completion_options_and_unsupported_capabilities(self):
        for change in (
            lambda d: d["request"].update(user_text_blocks=True),
            lambda d: d["request"].update(session_header={"name": "x-session", "default": "fixture"}),
            lambda d: d.update(response={"list_cost_path": ["cost"]}),
            lambda d: d["seats"][0]["effort"].update(rule={"kind": "budget", "cap": 8, "floor": 1, "divisor": 2}),
            lambda d: d["seats"][0]["capabilities"].update(upstream_stream=True),
            lambda d: d["seats"][0]["capabilities"].update(images=["image/png"]),
        ):
            with self.subTest(change=change), self.assertRaises(CatalogError):
                snapshot_with_seat(change)

    def test_mac_template_and_review_manifest_follow_the_registration(self):
        account = settings.template({})["accounts"][LANE]
        self.assertIn(LANE, settings.template({}, enabled_only=True)["accounts"])
        config = test_lane_deployment.LaneDeploymentTests().arguments()
        del config["snapshot"]
        config["accounts"][LANE] = dict(account, uid=450, user="_fixture_api")
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            binary = base / "worker"
            binary.write_bytes(b"synthetic bridge")
            stage = base / "stage"
            digest = verify_review.build(config, binary, stage)
            _, files = verify_review.bundle(stage, digest)
            runtime = json.loads(files["release/lane-runtime.json"][1])
            self.assertEqual(runtime[LANE]["seats"], account["seats"])
            self.assertEqual(runtime[LANE]["egress"], "api.openai.com:443")
            rows = json.loads(files["release/lane-bindings.json"][1])
            binding = next(row for row in rows if row["lane"] == LANE)
            self.assertEqual(binding["binding"], account["binding"])
            plist = plistlib.loads(files["jobs/" + config["label"] + "." + LANE + ".plist"][1])
            self.assertEqual(plist["UserName"], "_fixture_api")
            self.assertIn("release/python/" + DEFINITION, files)
            self.assertIn("release/python/presets/openai_compatible/responses.py", files)
