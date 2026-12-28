"""Exercise Messages at the gateway, over worker IPC, and through fake HTTPS."""

from base64 import b64encode
from copy import deepcopy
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

from presets.anthropic.adapter import decode_claude
from lanes.api.http_transport import UrllibTransport
from lanes.registration import DRIVERS, read_source
from portico.broker import Broker, Config
from portico.cli import _decode_success
from portico.contracts import Deadline, ErrorCode, ProviderFailure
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


DEFINITION = "presets/anthropic/definition.json"
SEAT = "claude-opus-5-5"
OTHER = "claude-sonnet-5-5"
SECRET = "sk-fixture_key-001234567890"
TOOL = {"type": "function", "function": {"name": "lookup", "description": "Look up a value",
                                         "parameters": {"type": "object"}}}
CALL = {"id": "toolu_test", "type": "function", "function": {"name": "lookup", "arguments": '{"a":1}'}}


def snapshot_with_seat(*, pending=False, fallbacks="default", thinking=True, images=None):
    def read(name):
        raw = read_source(name)
        if name != DEFINITION:
            return raw
        definition = json.loads(raw)
        seat = next(item for item in definition["seats"] if item["id"] == SEAT)
        seat.update(thinking=thinking, fallbacks=fallbacks)
        if pending:
            for item in definition["seats"]:
                item["state"] = "pending-verification"
        if images is not None:
            seat["capabilities"]["images"] = images
        return json_bytes(definition)

    return load_snapshot(registry_bytes(), read, DRIVERS)


def response(*, model=SEAT, stop="end_turn", blocks=None, **extra):
    return dict(type="message", model=model, stop_reason=stop,
                content=[{"type": "text", "text": "answer"}] if blocks is None else blocks, **extra)


class ClaudeTests(TestCase):
    def setUp(self):
        self.snapshot = snapshot_with_seat()
        self.transport = Mock(spec=UrllibTransport)
        self.transport.send.return_value = json_bytes(response())
        self.claim = Mock(return_value=SECRET)
        self.dispatch = Mock(side_effect=self._dispatch)
        self.config = Config(token="synthetic-local-token")

    def _service(self):
        paths = {seat.preset.id: "/fixture.sock" for seat in self.snapshot.enabled.values()}
        return build_lane_service(self.config, self.snapshot, paths)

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

    def _request(self, messages=None, *, deadline=None, **options):
        body = {"model": SEAT, "messages": [{"role": "user", "content": "hi"}] if messages is None else messages,
                **options}
        with patch("runtime.mac.lane_gateway.exchange_with_lane", self.dispatch):
            public, _ = self._service().evaluate_chat(json_bytes(body), deadline or Deadline(monotonic() + 3))
        return public

    def _sealed(self):
        return self.transport.send.call_args.args[0].request

    def _fixed(self, public, code):
        self.assertEqual(json.loads(public.body), {"error": {"code": code}})

    def test_cache_with_and_without_system(self):
        for prompts in ([], ["First", "Second"]):
            with self.subTest(prompts=prompts):
                messages = [{"role": "system", "content": text} for text in prompts]
                self.assertEqual(self._request(messages + [{"role": "user", "content": "hi"}]).status, 200)
                body = json.loads(self._sealed().body)
                self.assertEqual(body["cache_control"], {"type": "ephemeral"})
                if prompts:
                    self.assertEqual(body["system"], [
                        {"type": "text", "text": "First\nSecond", "cache_control": {"type": "ephemeral"}},
                    ])
                else:
                    self.assertNotIn("system", body)

    def test_maps_tools_images_effort_and_fixed_headers_through_mac_worker(self):
        self.transport.send.return_value = json_bytes(response(stop="tool_use", model=OTHER, blocks=[
            {"type": "thinking", "thinking": "private"},
            {"type": "text", "text": "look"},
            {"type": "redacted_thinking", "data": "opaque"},
            {"type": "text", "text": "up"},
            {"type": "tool_use", "id": "toolu_new", "name": "lookup", "input": {"z": 1, "a": "値"}},
        ], usage={"input_tokens": 5, "output_tokens": 3, "cache_creation_input_tokens": 2,
                  "cache_read_input_tokens": 4}))
        second = deepcopy(CALL)
        second["id"] = "toolu_second"
        png = "iVBORw0KGgo="
        history = [
            {"role": "system", "content": [{"type": "text", "text": "Be "}, {"type": "text", "text": "brief"}]},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64," + png}}]},
            {"role": "user", "content": "next"},
            {"role": "assistant", "tool_calls": [CALL, second]},
            {"role": "tool", "tool_call_id": CALL["id"], "content": "first"},
            {"role": "tool", "tool_call_id": second["id"], "content": "second"},
        ]
        public = self._request(history, tools=[TOOL], tool_choice="auto", reasoning_effort="max", max_tokens=19)
        self.assertEqual(public.status, 200)
        self.claim.assert_called_once()
        sealed = self._sealed()
        self.assertEqual((sealed.method, sealed.url), ("POST", "https://api.anthropic.com/v1/messages"))
        self.assertEqual(dict(sealed.headers), {"content-type": "application/json", "x-api-key": SECRET,
            "anthropic-version": "2026-10-21", "anthropic-beta": "server-side-fallback-2026-07-01"})
        use = {"type": "tool_use", "id": CALL["id"], "name": "lookup", "input": {"a": 1}}
        self.assertEqual(json.loads(sealed.body), {
            "model": SEAT, "max_tokens": 19, "cache_control": {"type": "ephemeral"},
            "system": [{"type": "text", "text": "Be brief", "cache_control": {"type": "ephemeral"}}],
            "messages": [
                {"role": "user", "content": [{"type": "image", "source": {
                    "type": "base64", "media_type": "image/png", "data": png}}]},
                {"role": "user", "content": [{"type": "text", "text": "next"}]},
                {"role": "assistant", "content": [use, dict(use, id=second["id"])]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": CALL["id"], "content": "first"},
                    {"type": "tool_result", "tool_use_id": second["id"], "content": "second"},
                ]},
            ],
            "tools": [{"name": "lookup", "description": "Look up a value", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "auto"}, "output_config": {"effort": "max"},
            "thinking": {"type": "adaptive"}, "fallbacks": "default",
        })
        result = json.loads(public.body)
        self.assertEqual((result["model"], result["upstream_model"]), (SEAT, OTHER))
        self.assertEqual(result["choices"][0], {"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": "lookup", "tool_calls": [{
                "id": "toolu_new", "type": "function", "function": {"name": "lookup", "arguments": '{"a":"値","z":1}'},
            }],}})
        self.assertEqual(result["usage"], {"prompt_tokens": 5, "completion_tokens": 3,
                                           "prompt_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 2}})

    def test_disables_thinking_and_fallback_together_with_the_beta_header(self):
        self.snapshot = snapshot_with_seat(fallbacks=None, thinking=False)
        public = self._request(tools=[TOOL], tool_choice="none")
        self.assertEqual(public.status, 200)
        sealed = self._sealed()
        self.assertNotIn("anthropic-beta", dict(sealed.headers))
        self.assertNotIn("upstream_model", json.loads(public.body))
        self.assertEqual(json.loads(sealed.body), {
            "model": SEAT, "max_tokens": 8000, "cache_control": {"type": "ephemeral"}, "messages": [
                {"role": "user", "content": [{"type": "text", "text": "hi"}]}],
            "tools": [{"name": "lookup", "description": "Look up a value", "input_schema": {"type": "object"}}],
            "tool_choice": {"type": "none"},
        })

    def test_public_entry_rejects_invalid_requests_before_dispatch_credentials_or_transport(self):
        user = {"role": "user", "content": "hello"}
        forced = {"type": "function", "function": {"name": "lookup"}}
        for messages, options in (
            ([user, {"role": "system", "content": "late"}], {}),
            ([{"role": "system", "content": "only"}], {}),
            ([{"role": "user", "content": " "}], {}),
            ([user, {"role": "assistant", "content": ""}], {}),
            ([user], {"tools": [TOOL], "tool_choice": forced}),
            ([user], {"tools": [TOOL], "tool_choice": "required"}),
            ([user], {"reasoning_effort": "minimal"}),
            ([user], {"max_tokens": 64001}),
        ):
            with self.subTest(messages=messages, options=options):
                self._fixed(self._request(messages, **options), "invalid_request")
        public = self._request(temperature=0.5)
        self.assertEqual(public.status, 400)
        self.assertEqual(json.loads(public.body), {"error": {
            "code": "invalid_request", "message": "Unsupported top-level field 'temperature'",
        }})
        self.snapshot = snapshot_with_seat(images=["image/jpeg"])
        public = self._request([{"role": "user", "content": [{
            "type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
        }]}])
        self.assertEqual(public.status, 400)
        self.assertEqual(json.loads(public.body), {"error": {
            "code": "invalid_request", "message": "Unsupported image MIME type for 'image_url'",
        }})
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_store_false_does_not_change_the_claude_upstream_body(self):
        self.assertEqual(self._request().status, 200)
        baseline = self._sealed().body
        self.assertEqual(self._request(store=False).status, 200)
        self.assertEqual(self._sealed().body, baseline)
        self.assertNotIn("store", json.loads(self._sealed().body))

    def test_worker_rechecks_input_before_claim_even_if_gateway_is_bypassed(self):
        valid_dispatch = self._dispatch

        def change_payload(path, uid, assignment, payload, deadline, *, request_limit):
            return valid_dispatch(path, uid, assignment, dict(payload, tool_choice="required", tools=[TOOL]), deadline,
                                  request_limit=request_limit)

        self.dispatch.side_effect = change_payload
        self._fixed(self._request(), "upstream_failure")
        self.dispatch.assert_called_once()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_pending_seats_are_absent_at_models_endpoint_and_cannot_dispatch(self):
        self.snapshot = snapshot_with_seat(pending=True)
        service = self._service()
        with Broker(self.config, service, bind_and_activate=False) as server, _dial(server) as client:
            client.sendall(raw_request("GET", "/v1/models", headers=[
                ("Host", self.config.authority), ("Authorization", "Bearer " + self.config.token),
            ]))
            status, _, body = read_response(client)
        self.assertEqual(status, 200)
        pending = {seat.id for seat in self.snapshot.seats.values() if seat.preset.id == "anthropic-api"}
        self.assertEqual(pending, {"claude-fable-5-2", SEAT, OTHER, "claude-haiku-5-5"})
        self.assertTrue(all(self.snapshot.seats[seat].state == "pending-verification" for seat in pending))
        self.assertFalse(pending & {model["id"] for model in json.loads(body)["data"]})
        for seat in pending:
            self._fixed(self._request(model=seat), "unknown_model")
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_buffered_sse_and_cli_show_actual_model(self):
        self.transport.send.return_value = json_bytes(response(model=OTHER))
        public = self._request(stream=True, stream_options={"include_usage": True})
        self.assertEqual(public.status, 200)
        self.assertEqual(public.body.count(b'"upstream_model":"' + OTHER.encode() + b'"'), 3)
        self.assertEqual(_decode_success(public.body, public.content_type.encode())["upstream_model"], OTHER)

    def test_responses_includes_actual_model_and_preserves_usage_shape(self):
        self.transport.send.return_value = json_bytes(response(model=OTHER, usage={
            "input_tokens": 0, "output_tokens": 4, "cache_read_input_tokens": 5,
            "cache_creation_input_tokens": 0,
        }))
        body = json_bytes({"model": SEAT, "input": "hi"})
        with patch("runtime.mac.lane_gateway.exchange_with_lane", self.dispatch):
            public, _ = self._service().evaluate_request(
                body, Deadline(monotonic() + 3), parse=request_input, render=completion)
        self.assertEqual(public.status, 200)
        result = json.loads(public.body)
        self.assertEqual(result["upstream_model"], OTHER)
        self.assertIsNone(result["usage"])

    def test_stop_sequence_end_turn_and_token_limit(self):
        for reason, finish in (("end_turn", "stop"), ("stop_sequence", "stop"), ("max_tokens", "length")):
            with self.subTest(reason=reason):
                result = decode_claude(json_bytes(response(stop=reason)), SEAT)
                self.assertEqual((result.reply, result.finish_reason), ("answer", finish))
        empty = decode_claude(json_bytes(response(stop="max_tokens", blocks=[])), SEAT)
        self.assertEqual((empty.reply, empty.finish_reason), ("", "length"))

    def test_refusal_records_only_fixed_categories(self):
        for category, recorded in (("cyber", "cyber"), ("safety", "unknown"), (SECRET, "unknown")):
            with self.subTest(category=category), self.assertLogs("portico.worker.diagnostics", level="WARNING") as logs:
                self.transport.send.return_value = json_bytes(response(
                    stop="refusal", stop_details={"category": category, "explanation": SECRET}))
                self._fixed(self._request(), "upstream_failure")
            self.assertEqual(logs.output, ["WARNING:portico.worker.diagnostics:Messages refusal category=" + recorded])

    def test_invalid_stop_block_model_usage_and_json_have_fixed_errors(self):
        no_stop = response()
        del no_stop["stop_reason"]
        for blob in (
            b"{", b'{"type":"message","type":"error"}', json_bytes(no_stop),
            json_bytes(response(stop="pause_turn")), json_bytes(response(stop="surprise")),
            json_bytes(response(stop="tool_use")), json_bytes(response(model=42)),
            json_bytes(response(blocks=[{"type": "other", "text": SECRET}])),
            json_bytes(response(blocks=[{"type": "tool_use", "id": "id", "name": "lookup", "input": []}],
                                stop="tool_use")),
            json_bytes(response(usage={"cache_read_input_tokens": True})),
        ):
            with self.subTest(blob=blob):
                with self.assertRaises(ProviderFailure) as error:
                    decode_claude(blob, SEAT)
                self.assertEqual(error.exception.code, ErrorCode.UPSTREAM_FAILURE)

    def test_upstream_error_envelope_and_http_statuses_use_fixed_classification(self):
        for kind, code in (("overloaded_error", "upstream_failure"), ("rate_limit_error", "upstream_failure"),
                           ("authentication_error", "unauthorized"), ("permission_error", "unauthorized"),
                           ("invalid_request_error", "upstream_failure"), (SECRET, "upstream_failure")):
            with self.subTest(kind=kind):
                self.transport.send.return_value = json_bytes({
                    "type": "error", "error": {"type": kind, "message": SECRET},
                })
                self._fixed(self._request(), code)
        for status, code in ((429, "upstream_failure"), (529, "upstream_failure"), (401, "unauthorized")):
            with self.subTest(status=status), patch("lanes.api.http_transport.build_opener") as opener:
                opener.return_value.open.side_effect = HTTPError("https://fixture.invalid", status, SECRET, {}, BytesIO())
                self.transport.send.side_effect = UrllibTransport().send
                self._fixed(self._request(), code)

    def test_reflected_secret_in_text_tools_and_actual_model_is_rejected(self):
        for encoded in (
            SECRET, "".join(f"\\u{ord(char):04x}" for char in SECRET),
            "".join(f"%{ord(char):02X}" for char in SECRET),
            b64encode(SECRET.encode()).decode(), b64encode(SECRET.encode("utf-16-le")).decode(),
        ):
            with self.subTest(encoded=encoded):
                self.transport.send.return_value = json_bytes(response(blocks=[{"type": "text", "text": encoded}]))
                self._fixed(self._request(), "upstream_failure")
        self.transport.send.return_value = json_bytes(response(model=SECRET))
        self._fixed(self._request(), "upstream_failure")
        self.transport.send.return_value = json_bytes(response(stop="tool_use", blocks=[{
            "type": "tool_use", "id": "toolu_out", "name": "lookup", "input": {"escaped": "%73" + SECRET[1:]},
        }]))
        self._fixed(self._request(tools=[TOOL]), "upstream_failure")

    def test_deadline_blocks_dispatch_and_takes_precedence_over_late_payload(self):
        self._fixed(self._request(deadline=Deadline(monotonic() - 1)), "request_timeout")
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()
        def late(authorized):
            sleep(authorized.request.timeout() + 0.02)
            return b"invalid JSON"

        self.transport.send.side_effect = late
        self._fixed(self._request(deadline=Deadline(monotonic() + 0.2)), "request_timeout")
        self.transport.send.assert_called_once()

    def test_mac_template_review_bundle_and_binding_egress(self):
        template = settings.template({})
        self.assertIn("anthropic-api", template["accounts"])
        self.assertIn("anthropic-api", settings.template({}, enabled_only=True)["accounts"])
        config = test_lane_deployment.LaneDeploymentTests().arguments()
        del config["snapshot"]
        config["accounts"]["anthropic-api"] = dict(template["accounts"]["anthropic-api"], uid=450, user="_fixture_api")
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            binary = base / "worker"
            binary.write_bytes(b"synthetic bridge")
            stage = base / "stage"
            digest = verify_review.build(config, binary, stage)
            _, files = verify_review.bundle(stage, digest)
            runtime = json.loads(files["release/lane-runtime.json"][1])
            self.assertEqual(runtime["anthropic-api"]["seats"], config["accounts"]["anthropic-api"]["seats"])
            self.assertEqual(runtime["anthropic-api"]["egress"], "api.anthropic.com:443")
            rows = json.loads(files["release/lane-bindings.json"][1])
            binding = next(row for row in rows if row["lane"] == "anthropic-api")
            self.assertEqual(binding["binding"], config["accounts"]["anthropic-api"]["binding"])
            plist = plistlib.loads(files["jobs/" + config["label"] + ".anthropic-api.plist"][1])
            self.assertEqual(plist["UserName"], "_fixture_api")
            self.assertIn("release/python/" + DEFINITION, files)
