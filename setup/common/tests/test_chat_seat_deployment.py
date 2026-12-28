from tests import require_presets

require_presets("anthropic", "openai_compatible", "gemini")

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from presets.anthropic.tests.test_claude import response as claude_response
from presets.openai_compatible.tests.test_responses import FUNCTION, message, response
from lanes.registration import configured_snapshot, source_snapshot
from portico.broker import Broker, Config
from portico.contracts import ProviderResult, Usage
from runtime.linux.lane_gateway import gateway
from setup.linux import settings as linux_settings, verify_review as linux_review
from setup.mac import settings as mac_settings
from setup.mac.tests import test_lane_deployment
from setup.mac.verify_review import approved_files as mac_review
from tests.public_http import _dial, raw_request, read_response

CLAUDE = ("claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
OPENAI_API = "openai-api"
GPT = ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna")
SEATS = {*CLAUDE, *GPT}
PRESETS = Path(__file__).resolve().parents[3] / "presets"


def activate(accounts, enabled):
    for lane in ("anthropic-api", OPENAI_API):
        account = accounts[lane]
        for name, seat in account["seats"].items():
            seat["state"] = "enabled" if name in enabled else "pending-verification"
        if not enabled.intersection(account["seats"]):
            del accounts[lane]


class ChatSeatDeploymentTests(TestCase):
    def test_templates_require_empty_parameters_and_an_enabled_seat_per_account(self):
        snapshot = source_snapshot()
        expected = {"anthropic-api": CLAUDE, OPENAI_API: GPT}
        for make in (lambda: mac_settings.template({}), linux_settings.template):
            for lane, names in expected.items():
                with self.subTest(platform=make, lane=lane):
                    account = make()["accounts"][lane]
                    self.assertEqual(account["seats"], {
                        name: {"state": "enabled", "parameters": {}} for name in names
                    })
                    for seat in account["seats"].values():
                        seat["state"] = "pending-verification"
                    with self.assertRaisesRegex(ValueError, "requires at least one enabled seat"):
                        configured_snapshot(snapshot, {lane: account})
                    account["seats"][names[0]]["state"] = "enabled"
                    for invalid in (None, [], "", {"unexpected": True}):
                        account["seats"][names[0]]["parameters"] = invalid
                        with self.assertRaisesRegex(ValueError, "expected empty seat parameters"):
                            configured_snapshot(snapshot, {lane: account})

    def test_reviews_reject_pending_only_accounts(self):
        for lane in ("anthropic-api", OPENAI_API):
            with self.subTest(lane=lane):
                mac = test_lane_deployment.LaneDeploymentTests().arguments()
                del mac["snapshot"]
                mac["accounts"][lane] = dict(mac_settings.template({})["accounts"][lane],
                                             uid=450, user="_fixture_api")
                linux = linux_settings.template(enabled_only=True)
                linux["accounts"][lane] = linux_settings.template()["accounts"][lane]
                for review, settings in ((mac_review, mac), (linux_review.approved_files, linux)):
                    for seat in settings["accounts"][lane]["seats"].values():
                        seat["state"] = "pending-verification"
                    with self.assertRaisesRegex(ValueError, f"chat lane {lane} requires"):
                        review(settings)

    def test_linux_review_and_gateway_for_all_partial_and_absent_seats(self):
        config = Config(token="synthetic-seat-test-token")
        for expected in (SEATS, {CLAUDE[0], GPT[0]}, {CLAUDE[-1]}, {GPT[1]}, set()):
            with self.subTest(enabled=expected), TemporaryDirectory() as tmp:
                from lanes.presets import using
                with using({"anthropic": {}, "openai_compatible": {}, "gemini": {}, "github": {}}):
                    settings = linux_settings.template()
                activate(settings["accounts"], expected)
                review = linux_review.approved_files(settings)
                expected_lanes = {lane for lane, names in (("anthropic-api", CLAUDE), (OPENAI_API, GPT))
                                  if expected.intersection(names)}
                self.assertEqual(set(json.loads(review["enabled-lanes.json"][1])),
                                 {"opencode-go-api", "gemini-api"} | expected_lanes)
                base = Path(tmp)
                (base / "lane-runtime.json").write_bytes(review["lane-runtime.json"][1])

                def broker_main(*, service_factory, **_kwargs):
                    with Broker(config, service_factory(config), bind_and_activate=False) as server:
                        def request(method, path, payload=None):
                            with _dial(server) as client:
                                client.sendall(raw_request(method, path, headers=[
                                    ("Host", config.authority), ("Authorization", "Bearer " + config.token),
                                ], body=json.dumps(payload).encode() if payload else b""))
                                status, _, body = read_response(client)
                            return status, json.loads(body)

                        status, models = request("GET", "/v1/models")
                        self.assertEqual(status, 200)
                        self.assertEqual({row["id"] for row in models["data"]} & SEATS, expected)
                        for name in sorted(SEATS):
                            status, body = request("POST", "/v1/chat/completions", {
                                "model": name, "messages": [{"role": "user", "content": "hello"}],
                            })
                            if name in expected:
                                self.assertEqual(status, 200)
                                self.assertEqual(body["choices"][0]["message"]["content"], "OK")
                            else:
                                self.assertEqual((status, body), (400, {"error": {"code": "unknown_model"}}))
                    return 0

                with using(settings["presets"]), patch("portico.broker.main", side_effect=broker_main) as start, \
                     patch("runtime.common.lane_gateway.os.geteuid", return_value=settings["callers"]["default"]["uid"]), \
                     patch("runtime.linux.lane_gateway.exchange_with_lane",
                           return_value=ProviderResult("OK", "stop", 0, Usage())) as exchange:
                    self.assertEqual(gateway(base), 0)
                start.assert_called_once()
                self.assertEqual({call.args[2].seat for call in exchange.call_args_list}, expected)

    def run_readme_probe(self, section, send):
        preset = {"Claude": "anthropic", "OpenAI": "openai_compatible"}[section]
        readme = PRESETS / preset / "README.md"
        script = readme.read_text().split(f"## {section} API preflight checks\n", 1)[1]
        script = script.split("<<'PYTHON'\n", 1)[1].split("\nPYTHON\n", 1)[0]
        output = StringIO()
        with patch("getpass.getpass", return_value="sk-fixture-probe-key"), \
             patch("lanes.api.http_transport.UrllibTransport.send", side_effect=send), redirect_stdout(output):
            try:
                exec(compile(script, str(readme), "exec"), {})
            except SystemExit as error:
                self.assertEqual(error.code, 0)
        return output.getvalue().splitlines()

    def test_claude_readme_probe_uses_current_definition(self):
        def send(authorized):
            authorized.check(authorized.seal)
            body = json.loads(authorized.request.body)
            self.assertIn(body["model"], CLAUDE)
            self.assertEqual(authorized.request.url, "https://api.anthropic.com/v1/messages")
            return json.dumps(claude_response(model=body["model"])).encode()

        self.assertEqual(self.run_readme_probe("Claude", send), [name + " PASS" for name in CLAUDE])

    def test_openai_api_readme_probe_uses_current_definition(self):
        model = GPT[0]

        def send(authorized):
            authorized.check(authorized.seal)
            body = json.loads(authorized.request.body)
            self.assertEqual(body["model"], model)
            self.assertEqual(authorized.request.url, "https://api.openai.com/v1/responses")
            if "tools" in body:
                self.assertEqual(body["tool_choice"], {"type": "function", "name": "lookup"})
                return json.dumps(response(model=model, output=[FUNCTION])).encode()
            if isinstance(body["input"], list):
                self.assertEqual(body["input"][-1]["output"], "OK")
            return json.dumps(response(model=model, output=[message("OK")])).encode()

        self.assertEqual(self.run_readme_probe("OpenAI", send), [
            f"{name} PASS {model}" for name in ("output_min", "output_default", "output_max")
        ] + [f"{effort} PASS {model} {model}" for effort in ("low", "medium", "high", "xhigh", "max")])
