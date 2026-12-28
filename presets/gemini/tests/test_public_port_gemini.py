"""Exercise the provider-neutral public Port with a synthetic Gemini route."""

from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from portico.broker import Config
from portico.chat import ChatInput, Delivery, NEUTRAL_CHAT
from portico.contracts import ErrorCode, PreparedCall, ProviderFailure, ProviderResult, SealedRequest, Usage
from portico.core import InvalidRequest
from portico.public import MODELS_PATH, json_bytes, validate_managed_selection
from tests.public_http import CATALOG, FIXTURES, Harness, LOCAL, PROMPT, SESSION, raw_request


FLASH = "gemini-3.8-flash"
PRO = "gemini-pro-latest"
ROUTE = "gemini-api"
DESTINATION = "https://gemini.example.invalid/generate"
SEATS = {FLASH: ("fixture-flash", 256), PRO: ("fixture-pro", 768)}
FIXTURE = json.loads((FIXTURES / "gemini-contract.json").read_bytes())


def enabled_catalog(*, flash_state="enabled"):
    return replace(CATALOG, models=tuple(
        replace(model, state=flash_state if model.id == FLASH else "enabled",
                upstream_model=SEATS[model.id][0], public_max_tokens=SEATS[model.id][1],
                public_max_tokens_limit=SEATS[model.id][1])
        if model.id in SEATS else model for model in CATALOG.models
    ))


def decode_fixture(body):
    result = json.loads(body)
    choice, = result["candidates"]
    parts = choice["content"]["parts"]
    reply = "".join(part["text"] for part in parts if not part.get("thought"))
    reasoning_chars = sum(len(part["text"]) for part in parts if part.get("thought"))
    finish = {"STOP": "stop", "MAX_TOKENS": "length"}[choice["finishReason"]]
    usage = result.get("usageMetadata", {})
    return ProviderResult(reply, finish, reasoning_chars, Usage(
        usage.get("promptTokenCount"), usage.get("candidatesTokenCount"), usage.get("totalTokenCount"),
        usage.get("thoughtsTokenCount"), usage.get("cachedContentTokenCount"),
    ))


class GeminiStub:
    def __init__(self):
        self.port = Mock()
        self.port.call.side_effect = self._call
        self.auth = Mock()
        self.auth.exchange.side_effect = self._exchange
        self.resolver = Mock(return_value="fixture-gemini-credential")
        self.transport = Mock(side_effect=self._send)
        self.thinking = None

    def _call(self, call):
        call.deadline.remaining()
        if call.lane_id != ROUTE or call.options is not None:
            raise AssertionError("Gemini must receive the common call without Go options")
        if (call.upstream_model, call.max_tokens) != SEATS[call.model_id]:
            raise AssertionError("unexpected fixed Gemini seat mapping")
        body = {
            "model": call.upstream_model,
            "contents": [{"role": message.role, "parts": [{"text": message.content}]} for message in call.messages],
            "generationConfig": {"maxOutputTokens": call.max_tokens},
        }
        if self.thinking is not None:
            body["generationConfig"]["thinkingConfig"] = self.thinking
        request = SealedRequest(ROUTE, "POST", DESTINATION, (("content-type", "application/json"),),
                                json_bytes(body), 1, 16384, call.deadline)
        return self.auth.exchange(request, decode_fixture)

    def _exchange(self, request, decoder):
        if (request.lane_id, request.method, request.url) != (ROUTE, "POST", DESTINATION):
            raise AssertionError("unexpected Gemini auth route")
        request.timeout()
        model = json.loads(request.body)["model"]
        try:
            key = self.resolver(model)
        except RuntimeError:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        authorized = replace(request, headers=(*request.headers, ("authorization", "Bearer " + key)))
        request.timeout()
        body = self.transport(authorized)
        request.timeout()
        return decoder(body)

    @staticmethod
    def _send(request):
        upstream = json.loads(request.body)["model"]
        return json_bytes(FIXTURE[{"fixture-flash": "flash", "fixture-pro": "pro"}[upstream]])


class PublicPortGeminiTests(unittest.TestCase):
    def setUp(self):
        self.stub = GeminiStub()
        self.h = Harness(self, catalog=enabled_catalog(), routes={ROUTE: self.stub.port})

    def request(self, seat=FLASH, **options):
        return dict(PROMPT, model=seat, **options)

    def no_go(self):
        self.h.port.call.assert_not_called()
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()

    def counts(self, port, auth, resolver, transport):
        self.assertEqual((self.stub.port.call.call_count, self.stub.auth.exchange.call_count,
                          self.stub.resolver.call_count, self.stub.transport.call_count),
                         (port, auth, resolver, transport))
        self.no_go()

    def test_common_prepared_call_and_fixed_auth_route_from_http_and_cli(self):
        request = self.request()
        self.assertEqual(self.h.http(request)[0], 200)
        self.assertEqual(self.h.cli(request)[0], 0)
        self.counts(2, 2, 2, 2)
        prepared = self.stub.port.call.call_args_list[0].args[0]
        self.assertIsInstance(prepared, PreparedCall)
        self.assertEqual(replace(prepared, deadline=None),
                         replace(self.stub.port.call.call_args_list[1].args[0], deadline=None))
        self.assertEqual((prepared.model_id, prepared.lane_id, prepared.upstream_model, prepared.max_tokens, prepared.options),
                         (FLASH, ROUTE, "fixture-flash", 256, None))
        for opened in self.stub.auth.exchange.call_args_list:
            sealed = opened.args[0]
            self.assertEqual((sealed.url, sealed.lane_id, sealed.method), (DESTINATION, ROUTE, "POST"))
            self.assertEqual(sealed.headers, (("content-type", "application/json"),))
        for sent in self.stub.transport.call_args_list:
            request = sent.args[0]
            self.assertNotIn(LOCAL, str(request.headers))

    def test_flash_and_pro_are_regular_and_next_default_remains_flash(self):
        catalog = self.h.service.catalog
        default, batch, fallback = FLASH, FLASH, FLASH
        validate_managed_selection(catalog, default, batch, fallback)
        listed = json.loads(self.h.raw(raw_request("GET", MODELS_PATH))[2])["data"]
        self.assertIn(FLASH, [model["id"] for model in listed])
        self.assertIn(PRO, [model["id"] for model in listed])
        self.counts(0, 0, 0, 0)
        self.assertEqual(self.h.http(self.request(default))[0], 200)
        self.assertEqual(self.h.cli(self.request(batch))[1]["reply"], "flash answer")
        pro = self.request(PRO)
        choice = json.loads(self.h.http(pro)[2])["choices"][0]
        self.assertEqual((choice["message"]["content"], choice["finish_reason"]), ("pro answer", "length"))
        self.assertEqual(self.h.cli(pro)[1]["reply"], "pro answer")
        self.assertEqual(self.h.cli(self.request(default))[1]["reply"], "flash answer")
        self.assertEqual([call.args[0].upstream_model for call in self.stub.port.call.call_args_list],
                         ["fixture-flash", "fixture-flash", "fixture-pro", "fixture-pro", "fixture-flash"])
        self.assertEqual([call.args[0].max_tokens for call in self.stub.port.call.call_args_list],
                         [256, 256, 768, 768, 256])
        self.counts(5, 5, 5, 5)

    def test_pro_in_managed_selection_and_no_implicit_resolution(self):
        catalog = self.h.service.catalog
        for selection in ((PRO, FLASH, FLASH), (FLASH, PRO, FLASH), (FLASH, FLASH, PRO)):
            with self.subTest(selection=selection):
                validate_managed_selection(catalog, *selection)
        missing = {"messages": [{"role": "user", "content": "Please use " + PRO}]}
        with patch.object(self.h.service, "enabled", wraps=self.h.service.enabled) as enabled:
            self.assertEqual(self.h.http(missing)[0], 400)
            self.assertEqual(self.h.cli(missing)[1]["error_code"], "invalid_request")
            enabled.get.assert_not_called()
        self.counts(0, 0, 0, 0)
        mention = self.request(messages=missing["messages"])
        self.assertEqual(self.h.http(mention)[0], 200)
        self.stub.resolver.assert_called_once_with("fixture-flash")
        self.assertEqual(self.stub.port.call.call_args.args[0].model_id, FLASH)

    def test_no_pro_resolution_on_disabled_flash_empty_length_or_upstream_error(self):
        disabled = Harness(self, catalog=enabled_catalog(flash_state="disabled"),
                           routes={ROUTE: self.stub.port})
        request = self.request()
        with patch.object(disabled.service, "enabled", wraps=disabled.service.enabled) as enabled:
            self.assertEqual(disabled.http(request)[0], 400)
            self.assertEqual(disabled.cli(request)[1]["error_code"], "unknown_model")
            self.assertEqual([call.args for call in enabled.get.call_args_list], [(FLASH,), (FLASH,)])
        self.counts(0, 0, 0, 0)
        with patch.object(self.h.service, "enabled", wraps=self.h.service.enabled) as enabled:
            self.stub.transport.side_effect = None
            self.stub.transport.return_value = json_bytes(FIXTURE["empty"])
            self.assertEqual(self.h.http(dict(request, stream=True))[0], 200)
            self.assertEqual(self.h.cli(request)[1]["finish_reason"], "length")
            self.stub.transport.side_effect = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 500)
            self.assertEqual(self.h.http(dict(request, stream=True))[2],
                             b'{"error":{"code":"upstream_failure"}}')
            self.assertEqual(self.h.cli(request)[1]["error_code"], "upstream_failure")
            self.assertEqual([call.args for call in enabled.get.call_args_list], [(FLASH,)] * 4)
        self.assertEqual([call.args for call in self.stub.resolver.call_args_list], [("fixture-flash",)] * 4)
        self.assertTrue(all(json.loads(call.args[0].body)["model"] == "fixture-flash"
                            for call in self.stub.transport.call_args_list))
        self.counts(4, 4, 4, 4)

    def test_effort_never_synthesized_or_accepted(self):
        for field in ("effort", "reasoning_effort", "thinking_budget"):
            body = self.request(**{field: "low"})
            error = {"code": "invalid_request"}
            if field != "reasoning_effort":
                error["message"] = f"Unsupported top-level field '{field}'"
            self.assertEqual(self.h.http(body), (400, "application/json", json_bytes({"error": error})))
            self.assertEqual(self.h.cli(body)[1]["error_code"], "invalid_request")
        seat = self.h.service.enabled[FLASH]
        with self.assertRaises(InvalidRequest):
            NEUTRAL_CHAT.prepare(self.h.service.catalog, seat,
                                 ChatInput( (), 256, None, "low", Delivery.COMPLETE, None, None),
                                 SESSION, None)
        self.counts(0, 0, 0, 0)
        self.assertEqual(self.h.http(self.request())[0], 200)
        sent = json.loads(self.stub.transport.call_args.args[0].body)
        self.assertEqual(sent["generationConfig"], {"maxOutputTokens": 256})
        self.assertNotIn("reasoning_effort", sent)
        self.assertNotIn("thinking_budget", sent)

    def test_thinking_and_result_mapping_preserve_zero_and_omit_unknown(self):
        self.stub.thinking = {"thinkingBudget": 32}
        flash = self.request(stream=True, stream_options={"include_usage": True})
        response = self.h.http(flash)
        self.assertEqual(response[:2], (200, "text/event-stream"))
        self.assertIn(b'"reasoning_tokens":0', response[2])
        self.assertNotIn(b"cached_tokens", response[2])
        self.assertNotIn(b"internal flash", response[2])
        self.assertEqual(self.h.cli(flash)[1]["reply"], "flash answer")
        wire = json.loads(self.stub.transport.call_args.args[0].body)
        self.assertEqual(wire["generationConfig"], {"maxOutputTokens": 256, "thinkingConfig": {"thinkingBudget": 32}})

        pro = self.h.cli(self.request(PRO))[1]
        self.assertEqual(pro["usage"], {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8,
                                        "prompt_tokens_details": {"cached_tokens": 0}})
        self.assertEqual(pro["finish_reason"], "length")
        self.assertEqual([(event.lane_id, event.model_id, event.usage) for event in self.h.events], [
            (ROUTE, FLASH, Usage(6, 2, 8, 0, None)),
            (ROUTE, FLASH, Usage(6, 2, 8, 0, None)),
            (ROUTE, PRO, Usage(5, 3, 8, None, 0)),
        ])
        self.assertTrue(all(event.guard is None and event.elapsed_seconds >= 0 for event in self.h.events))

    def test_production_pending_and_auth_failure_never_fall_back_to_go(self):
        production = Harness(self, config=Config(LOCAL), routes={ROUTE: self.stub.port})
        listings = json.loads(production.raw(raw_request("GET", MODELS_PATH))[2])
        for seat in (FLASH, PRO):
            self.assertNotIn(seat, [model["id"] for model in listings["data"]])
            self.assertEqual(production.http(self.request(seat))[2], b'{"error":{"code":"unknown_model"}}')
            self.assertEqual(production.cli(self.request(seat))[1]["error_code"], "unknown_model")
        production.port.call.assert_not_called()
        production.resolver.assert_not_called()
        production.transport.send.assert_not_called()
        self.counts(0, 0, 0, 0)

        self.stub.resolver.side_effect = RuntimeError("private auth diagnostics")
        self.assertEqual(self.h.http(self.request())[2], b'{"error":{"code":"credential_unavailable"}}')
        self.assertEqual(self.h.cli(self.request())[1]["error_code"], "credential_unavailable")
        self.counts(2, 2, 2, 0)
        self.stub.resolver.side_effect = None
        self.stub.transport.side_effect = ProviderFailure(ErrorCode.UNAUTHORIZED, 401)
        self.assertEqual(self.h.http(self.request())[2], b'{"error":{"code":"unauthorized"}}')
        self.assertEqual(self.h.cli(self.request())[1]["error_code"], "unauthorized")
        self.counts(4, 4, 4, 2)
        self.assertEqual([call.args for call in self.stub.resolver.call_args_list], [("fixture-flash",)] * 4)
