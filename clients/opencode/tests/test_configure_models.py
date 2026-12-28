from tests import require_presets

require_presets("openai_compatible", "gemini")

import json
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock

from clients.opencode.configure_models import configuration
from tests.registration_support import fixture_snapshot, read_pending_go
from portico.public import MODELS_PATH
from portico.wire import TCP_HOST, TCP_PORT
from tests.public_http import Harness, raw_request


class ConfigureModelsTests(unittest.TestCase):
    def generate(self, *args):
        return subprocess.run(
            [sys.executable, "-B", "-m", "clients.opencode.configure_models", *args],
            env=dict(os.environ, PORTICO_LOCAL_TOKEN="synthetic-opencode-secret"),
            capture_output=True, text=True,
        )

    def test_json_shape_and_token_reference(self):
        result = self.generate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("synthetic-opencode-secret", result.stdout + result.stderr)
        config = json.loads(result.stdout)
        self.assertEqual(set(config), {"$schema", "provider"})
        self.assertEqual(config["$schema"], "https://opencode.ai/config.json")
        self.assertEqual(set(config["provider"]), {"portico"})
        provider = config["provider"]["portico"]
        self.assertEqual(set(provider), {"npm", "name", "options", "models"})
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["name"], "Portico")
        self.assertEqual(provider["options"], {
            "baseURL": f"http://{TCP_HOST}:{TCP_PORT}/v1",
            "apiKey": "{env:PORTICO_LOCAL_TOKEN}",
        })
        self.assertEqual(provider["models"]["glm-5.3-flash"], {
            "name": "glm-5.3-flash",
            "attachment": True, "tool_call": True,
        })
        self.assertFalse(provider["models"]["glm-5.3"]["attachment"])
        for seat in ("glm-5.3", "deepseek-v4.1-flash", "deepseek-v4-pro", "qwen4-max", "kimi-k3.1-pro", "hy4",
                     "kimi-k3", "qwen3.8-max", "qwen3.8-flash", "qwen3.7-plus", "longcat-2.5", "hy4-flash",
                     "glm-5.4", "deepseek-v4.1-flash-fast"):
            with self.subTest(seat=seat):
                self.assertTrue(provider["models"][seat]["tool_call"])
        self.assertEqual(provider["models"]["gemini-3.8-flash"]["limit"]["context"], 1048576)

    def test_models_match_public_listing(self):
        catalog = fixture_snapshot(source=read_pending_go).catalog
        routes = {seat.lane_id: Mock() for seat in catalog.models if seat.state == "enabled"}
        gateway = Harness(self, catalog=catalog, routes=routes)
        status, _, body = gateway.raw(raw_request("GET", MODELS_PATH))
        self.assertEqual(status, 200)
        models = configuration(catalog, TCP_PORT)["provider"]["portico"]["models"]
        self.assertEqual(list(models), [seat["id"] for seat in json.loads(body)["data"]])
        self.assertNotIn("codex-cli", models)
        self.assertNotIn("claude-code", models)
        self.assertNotIn("synthetic-pending", models)
        self.assertNotIn("step-5", models)
        gateway.transport.send.assert_not_called()

    def test_port_bounds(self):
        for port in ("1", "65535"):
            with self.subTest(port=port):
                result = self.generate("--port", port)
                self.assertEqual(result.returncode, 0, result.stderr)
                options = json.loads(result.stdout)["provider"]["portico"]["options"]
                self.assertEqual(options["baseURL"], f"http://{TCP_HOST}:{port}/v1")
        for port in ("-1", "0", "65536", "1.5", "host"):
            with self.subTest(port=port):
                result = self.generate("--port", port)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
