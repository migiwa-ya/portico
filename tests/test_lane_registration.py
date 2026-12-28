import ast
from http.client import HTTPResponse
import json
import re
import socket
from time import monotonic
import unittest
from unittest.mock import Mock
from urllib.parse import urlsplit

from lanes.registration import ROOT, read_source
from portico.broker import Broker, Config
from lanes.presets import registry_bytes
from portico.managed import load_snapshot
from portico.plugins import LanePlugin, build_drivers
from portico.public import json_bytes
from tests import http_support as runtime


class LaneRegistrationTests(unittest.TestCase):
    def test_duplicate_driver_rejected_even_with_same_register(self):
        drivers = {"shared": Mock()}
        with self.assertRaisesRegex(ValueError, "duplicate driver: shared"):
            build_drivers([LanePlugin("first", drivers), LanePlugin("second", drivers)])

    def test_duplicate_credential_kind_rejected(self):
        from lanes.plugins import OAUTH
        from portico.credential_shapes import API_KEY_SHAPE

        for name in ("bearer", "api-key-header", "oauth-refresh", "custom"):
            plugins = [OAUTH, LanePlugin("first", {}, credential_kinds={"custom": Mock()},
                                          credential_shapes={"custom": API_KEY_SHAPE}),
                       LanePlugin("second", {}, credential_kinds={name: Mock()},
                                  credential_shapes={name: API_KEY_SHAPE})]
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "duplicate credential kind"):
                build_drivers(plugins)

    def test_empty_registry_serves_empty_models(self):
        drivers = build_drivers(())
        self.assertEqual(drivers, {})
        snapshot = load_snapshot(json_bytes({"schema_version": 1, "lanes": []}), self.fail, drivers)
        self.assertEqual(snapshot.seats, {})
        self.assertEqual(snapshot.catalog.models, ())

        config = Config("synthetic-local-token")
        service = runtime.build_service(config, snapshot=snapshot)
        with Broker(config, service, bind_and_activate=False) as server:
            wire, peer = socket.socketpair()
            with wire, peer:
                peer.settimeout(2)
                peer.sendall(f"GET /v1/models HTTP/1.1\r\nHost: {config.authority}\r\n"
                             f"Authorization: Bearer {config.token}\r\n\r\n".encode())
                server.finish_request(wire, monotonic())
                with HTTPResponse(peer) as response:
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read()), {"object": "list", "data": []})

    def test_core_has_no_lane_or_setup_imports(self):
        forbidden = {"lanes", "runtime", "setup", "go", "public_go", "gemini", "vm", "mac", "mac_auth"}
        for file in (ROOT / "portico").rglob("*.py"):
            with self.subTest(file=file.relative_to(ROOT)):
                for node in ast.walk(ast.parse(file.read_text())):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or "", *(alias.name for alias in node.names)]
                    else:
                        continue
                    self.assertFalse({part for name in names for part in name.split(".")} & forbidden)


    def test_core_has_no_provider_names(self):
        names = re.compile(r"anthropic|codex|claude|openai|gemini|google", re.I)
        for path in (ROOT / "portico").rglob("*.py"):
            with self.subTest(file=path.relative_to(ROOT)):
                tree = ast.parse(path.read_text())
                self.assertIsNone(names.search(ast.dump(tree)))

    def test_core_and_setup_do_not_embed_registered_provider_values(self):
        rows = json.loads(registry_bytes())["lanes"]
        exact = {row["id"] for row in rows}
        forbidden = {"PORTICO_GO_SESSION"}
        for row in rows:
            definition = json.loads(read_source(row["definition"]))
            forbidden.update((row["binding"], row["connector"]))
            if row["shape"] == "op":
                forbidden.update(row["operations"])
                exact.update(seat["upstream_model"] for seat in definition["seats"])
            endpoint = urlsplit(definition["endpoint"])
            forbidden.update((endpoint.hostname, definition["credential"]["binding"], row["connector"]))
            forbidden.update(definition.get("headers", {}).values())
            forbidden.update(definition.get("fallback_headers", {}).values())
            exact.update(seat["id"] for seat in definition["seats"])
            if "header" in definition["credential"]:
                forbidden.add(definition["credential"]["header"])
            session = definition.get("request", {}).get("session_header")
            if session is not None:
                forbidden.update(session.values())

        for package in ("portico", "setup", "runtime"):
            for path in (ROOT / package).rglob("*.py"):
                relative = path.relative_to(ROOT)
                if "tests" in relative.parts:
                    continue
                tree = ast.parse(path.read_text(), filename=str(relative))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        self.assertNotIn(node.value, exact, f"{relative}:{node.lineno}")
                        for value in forbidden:
                            self.assertNotIn(value, node.value, f"{relative}:{node.lineno}")
