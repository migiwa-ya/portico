"""Regression checks for instance-selected deployment bindings."""

from tests import require_presets

require_presets("openai_compatible", "anthropic", "gemini")

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import unittest


from clients.pi.configure_models import _model_config
from lanes.registration import source_snapshot
from portico import broker
from portico import managed
from portico.wire import AUTHORITY, WireError
from tests.registration_support import fixture_snapshot


PROJECT = Path(__file__).resolve().parents[1]


class DeploymentBindings(unittest.TestCase):
    def test_pi_metadata_overrides_catalog_cost(self):
        seat = source_snapshot().settings["claude-fable-5-2"]
        cost = {"input": 1, "output": 2, "cacheRead": 3, "cacheWrite": 4}
        self.assertEqual(_model_config(seat, {"cost": cost})["cost"], cost)

    def test_pi_max_tokens_prefers_seat_limit_over_metadata(self):
        seats = source_snapshot().settings
        for name, limit in (("claude-opus-5-5", 64000), ("gpt-6.3-astra", 32000)):
            with self.subTest(seat=name):
                self.assertEqual(_model_config(seats[name], {"maxTokens": 1})["maxTokens"], limit)

    def test_pi_max_tokens_defaults_to_seat_value_without_limit(self):
        seat = replace(source_snapshot().settings["claude-opus-5-5"], public_max_tokens_limit=None)
        self.assertEqual(_model_config(seat, {"maxTokens": 1})["maxTokens"], seat.public_max_tokens)

    def test_selected_port_is_loopback_for_listener_host_and_pi(self):
        config = broker.Config.from_env({
            "PORTICO_LOCAL_TOKEN": "test-token-boundary", "PORTICO_PORT": "19281",
            "PORTICO_HOST": "0.0.0.0",
        })
        with broker.Broker(config, object(), bind_and_activate=False) as server:
            self.assertEqual(server.server_address, ("127.0.0.1", 19281))
        start = b"GET /v1/models HTTP/1.1"
        credentials = [b"Bearer test-token-boundary"]
        self.assertIsNotNone(broker._request_head(
            start, {b"host": [b"127.0.0.1:19281"], b"authorization": credentials}, config)[1])
        with self.assertRaises(WireError):
            broker._request_head(start, {b"host": [AUTHORITY.encode()], b"authorization": credentials}, config)
        generation = subprocess.check_output([sys.executable, "-B", "-m", "clients.pi.configure_models",
                                              "--port", "19281"])
        providers = json.loads(generation)["providers"]
        self.assertEqual(set(providers), {"portico"})
        provider = providers["portico"]
        self.assertEqual(provider["baseUrl"], "http://127.0.0.1:19281/v1")
        snapshot = source_snapshot()
        self.assertCountEqual([model["id"] for model in provider["models"]],
                              [seat.id for seat in snapshot.enabled.values() if seat.shape == "chat"])
        bundled = json.loads((PROJECT / "clients/pi/models.json").read_bytes())["providers"]["portico"]
        prices = {
            "claude-fable-5-2": (8, 40, .2, 10),
            "claude-opus-5-5": (4, 20, .2, 5),
            "claude-sonnet-5-5": (2, 10, .1, 2.5),
            "claude-haiku-5-5": (.1, .5, .01, .125),
            "gpt-6.3-astra": (8, 40, .4, 10),
            "gpt-6.2-sol": (2, 10, .1, 2.5),
            "gpt-6.1-terra": (1, 5, .05, 1.25),
            "gpt-6-luna": (.1, .5, .01, .125),
        }
        bundled_ids = fixture_snapshot().enabled.keys()
        legacy_ids = bundled_ids - prices.keys()
        existing = [{k: v for k, v in model.items() if k not in ("cost", "maxTokens")}
                    for model in provider["models"] if model["id"] in legacy_ids]
        self.assertEqual(existing, [{k: v for k, v in model.items() if k != "maxTokens"}
                                    for model in bundled["models"]])
        for model in provider["models"]:
            seat = snapshot.settings[model["id"]]
            self.assertEqual(model["input"], ["text", "image"] if seat.public_mime else ["text"])
            self.assertEqual(model["maxTokens"], seat.public_max_tokens_limit or seat.public_max_tokens)
            efforts = seat.efforts
            self.assertIs(model["reasoning"], bool(efforts))
            if efforts:
                self.assertTrue(model["compat"]["supportsReasoningEffort"])
                self.assertCountEqual((value for value in model["thinkingLevelMap"].values() if value is not None),
                                      efforts)
            else:
                self.assertNotIn("thinkingLevelMap", model)
        pi_models = {model["id"]: model for model in provider["models"] if model["id"] in bundled_ids}
        self.assertEqual({name for name, model in pi_models.items() if "cost" in model}, set(prices) | {"step-5"})
        prices["step-5"] = (1, 2.7, 0, 0)
        for name, cost in prices.items():
            self.assertEqual(pi_models[name]["cost"], dict(zip(("input", "output", "cacheRead", "cacheWrite"), cost)))
        self.assertEqual(pi_models["deepseek-v4.1-flash"]["thinkingLevelMap"], {
            "minimal": None, "low": "low", "medium": None, "high": "high", "xhigh": None, "max": "max",
        })
        for seat in ("hy4", "hy4-flash"):
            self.assertEqual(pi_models[seat]["thinkingLevelMap"]["off"], "none")
        for invalid in ("0", "65536", "127.0.0.1:19281"):
            with self.assertRaises(ValueError):
                broker.Config.from_env({"PORTICO_LOCAL_TOKEN": "test-token-boundary", "PORTICO_PORT": invalid})

    def test_generation_can_bind_connector_but_cannot_rebind_destination(self):
        from lanes.presets import registry_bytes
        from lanes.registration import DRIVERS, read_source

        descriptor = json.loads(registry_bytes())
        selected = descriptor["lanes"][0]
        selected["connector"] = "tenant-2.go"
        snapshot = managed.load_snapshot(json.dumps(descriptor).encode(), read_source, DRIVERS)
        self.assertIn("tenant-2.go", [binding.connector for binding in snapshot.bindings.values()])
        selected["host"] = "replacement.invalid"
        with self.assertRaises(managed.CatalogError):
            managed.load_snapshot(json.dumps(descriptor).encode(), read_source, DRIVERS)
