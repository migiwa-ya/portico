"""Expected Go seats and outbound effort policies."""

import json
from time import monotonic
import unittest

from lanes.registration import DRIVERS, read_source, source_snapshot
from portico.catalog import CatalogError, TokenPricing
from portico.chat import ChatInput, Delivery, token_limit
from portico.contracts import Deadline, Message
from portico.core import InvalidRequest
from lanes.presets import registry_bytes
from portico.managed import load_snapshot


IMAGES = ("image/jpeg", "image/png")
COMMON_EFFORT = ("high", "low", "max")
SEATS = {
    "qwen4-max": ("enabled", "regular", 2, 262144, IMAGES, True, ("low", "high", "xhigh", "max")),
    "kimi-k3.1-pro": ("enabled", "regular", 1, 1048576, IMAGES, True, COMMON_EFFORT),
    "glm-5.3": ("enabled", "regular", 1, 131072, (), True, COMMON_EFFORT),
    "glm-5.3-flash": ("enabled", "regular", 1, 131072, IMAGES, True, COMMON_EFFORT),
    "deepseek-v4.1-flash": ("enabled", "regular", 1, 384000, IMAGES, True, COMMON_EFFORT),
    "deepseek-v4-pro": ("enabled", "regular", 1, 384000, (), True, COMMON_EFFORT),
    "hy4": ("enabled", "regular", 1, 65536, IMAGES, True, ("high", "none")),
    "step-5": ("enabled", "explicit-only", 1, 65536, (), True, ("low", "medium", "high", "xhigh", "max")),
    "kimi-k3": ("enabled", "regular", 1, 1048576, IMAGES, True, ("max",)),
    "qwen3.8-max": ("enabled", "regular", 1, 131072, IMAGES, True, ("low", "medium", "xhigh")),
    "qwen3.8-flash": ("enabled", "regular", 1, 131072, IMAGES, True, ("low", "medium", "xhigh")),
    "qwen3.7-plus": ("enabled", "regular", 1, 65536, IMAGES, True, ()),
    "longcat-2.5": ("enabled", "regular", 1, 262144, IMAGES, True, ()),
    "hy4-flash": ("enabled", "regular", 1, 65536, IMAGES, True, ("high", "none")),
    "glm-5.4": ("enabled", "regular", 1, 131072, IMAGES, True, COMMON_EFFORT),
    "deepseek-v4.1-flash-fast": ("enabled", "regular", 1, 384000, IMAGES, True, COMMON_EFFORT),
}


class GoDefinitionTests(unittest.TestCase):
    def test_registered_seats_and_limits(self):
        snapshot = source_snapshot()
        models = {model.id: model for model in snapshot.catalog.models if model.lane_id == "opencode-go-api"}
        self.assertEqual(set(models), set(SEATS))
        for seat, expected in SEATS.items():
            model = models[seat]
            with self.subTest(seat=seat):
                self.assertEqual((model.state, model.selection, model.output_min, model.public_max_tokens_limit,
                                  model.public_mime, model.public_tools, model.efforts), expected)
                self.assertTrue(model.upstream_stream)
                self.assertEqual(model.upstream_model, seat)
                self.assertEqual(seat in snapshot.enabled, expected[0] == "enabled")
                self.assertEqual(token_limit(model, None), 8000)
                self.assertEqual(token_limit(model, expected[2]), expected[2])
                self.assertEqual(token_limit(model, expected[3]), expected[3])
                for invalid in (expected[2] - 1, expected[3] + 1):
                    with self.assertRaises(InvalidRequest):
                        token_limit(model, invalid)
        self.assertEqual(models["step-5"].pricing_usd_per_million_tokens, TokenPricing(1, 2.7))

    def test_effort_projection(self):
        snapshot = source_snapshot()
        for seat, (state, _, _, _, _, _, values) in SEATS.items():
            if state != "enabled":
                continue
            for supplied in (None, *values):
                cases = [(6000, supplied, None)]
                if seat == "qwen4-max":
                    cases = [(2, None, 1), (1001, None, 500), (6000, None, 1200)]
                elif seat == "kimi-k3.1-pro":
                    cases = [(6000, "low", None)]
                for limit, effort, budget in cases:
                    with self.subTest(seat=seat, supplied=supplied, limit=limit):
                        request = ChatInput((Message("user", "sample"),), limit, None, supplied,
                                            Delivery.COMPLETE, None, None)
                        call = snapshot.seats[seat].preset.chat.prepare(
                            snapshot.catalog, snapshot.settings[seat], request, None, Deadline(monotonic() + 1))
                        self.assertEqual((call.upstream.options.effort, call.upstream.options.thinking_budget),
                                         (effort, budget))

    def test_invalid_go_definition_rejects_the_snapshot(self):
        path = "presets/openai_compatible/lanes/opencode-go-api/definition.json"
        source = read_source(path)
        registry = registry_bytes()

        def reject(data):
            with self.assertRaises(CatalogError):
                load_snapshot(registry, lambda name: data if name == path else read_source(name), DRIVERS)

        reject(source.replace(b'"schema_version": 1', b'"schema_version": 1, "schema_version": 1'))
        for field, values in (
            ("limits", ({"output_max": 7999}, {"output_max": True})),
            ("effort_rule", ({"divisor": 0}, {"floor": 2})),
            ("pricing_usd_per_million_tokens", ({"input": True}, {"input": -1}, {"input": "1"},
                                                {"cache_read": -1}, {"cache_write": True})),
        ):
            for changed in values:
                with self.subTest(field=field, changed=changed):
                    definition = json.loads(source)
                    seat_id = "step-5" if field == "pricing_usd_per_million_tokens" else "qwen4-max"
                    seat = next(row for row in definition["seats"] if row["id"] == seat_id)
                    target = seat["effort"]["rule"] if field == "effort_rule" else seat[field]
                    target.update(changed)
                    reject(json.dumps(definition).encode())
