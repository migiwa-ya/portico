from tests import require_presets

require_presets("jev", "openai_compatible")

from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.registration import source_snapshot
from portico import cli
from portico.broker import Config
from portico.operation import OperationResult
from runtime.mac import gateway
from tests.public_http import Harness, PROMPT, SESSION, _dial

MIB = 1024 * 1024
TOKEN = "synthetic-local-token"


class CLILimitsTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.snapshot = source_snapshot()
        self.runtime = {
            seat.preset.id: self.row(seat.preset.id, 120, body_limit=20 * MIB)
            for seat in self.snapshot.enabled.values()
            if seat.shape == "chat" and seat.preset.validate_parameters is None
        }
        self.runtime["opencode-go-api"].update(maximum_seconds=90, body_limit=18 * MIB)
        self.seat = self.snapshot.seats["jev-1.14.0"]
        self.runtime[self.seat.preset.id] = self.row(self.seat.preset.id, 300, seats={
            self.seat.id: {"state": "enabled", "parameters": {}},
        })

    def row(self, lane, timeout, **extra):
        seats = [s.id for s in self.snapshot.seats.values() if s.preset.id == lane]
        return dict(uid=430, callers={str(os.geteuid()): {"seats": seats}}, maximum_seconds=timeout,
                    response_limit=4096, output_limit=2048, image_limit=1024, **extra)

    def request(self, body, **overrides):
        (self.root / "lane-runtime.json").write_text(json.dumps(self.runtime))
        stdin, stdout = Mock(buffer=BytesIO(body)), Mock(buffer=BytesIO())
        with patch.object(gateway, "__file__", str(self.root / "python/runtime/mac/gateway.py")), \
             patch.object(gateway, "run_path", return_value={"load_packages": Mock()}), \
             patch.object(sys, "argv", ["gateway.py", "--cli"]), \
             patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", stdout), \
             patch.dict(os.environ, {name: value for name, value in
                                     {"PORTICO_LOCAL_TOKEN": TOKEN, **overrides}.items()
                                     if value is not None}, clear=True):
            status = gateway.main()
        return status, json.loads(stdout.buffer.getvalue())

    def test_chat_outside_all_caller_sets_is_denied_before_exchange(self):
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1), patch.object(cli, "_exchange") as exchange:
            status, result = self.request(json.dumps(PROMPT).encode())
            self.assertEqual((status, result["error_code"]), (1, "unauthorized"))
            exchange.assert_not_called()

    def test_chat_uses_deployed_defaults_caps_and_reports_oversize(self):
        body = json.dumps(PROMPT).encode() + b" " * (9 * MIB)
        broker = Harness(self, config=Config(TOKEN, session=SESSION, body_limit=18 * MIB))
        with patch.object(cli, "_exchange", wraps=cli._exchange) as exchange, \
             patch.object(cli.socket, "create_connection", side_effect=lambda *_: _dial(broker.server)):
            for overrides, limits in (
                ({}, (18 * MIB, 90)),
                ({"PORTICO_BODY_LIMIT": str(10 * MIB), "PORTICO_TOTAL_TIMEOUT": "2"}, (10 * MIB, 2)),
                ({"PORTICO_BODY_LIMIT": str(40 * MIB), "PORTICO_TOTAL_TIMEOUT": "400"}, (18 * MIB, 90)),
            ):
                with self.subTest(overrides=overrides):
                    self.assertEqual(self.request(body, **overrides)[0], 0)
                    sent, config = exchange.call_args.args
                    self.assertEqual(sent, body)
                    self.assertEqual((config.body_limit, config.total_timeout), limits)
                    self.assertEqual((config.upstream_limit, config.output_limit, config.image_limit),
                                     (4096, 2048, 1024))
            self.assertEqual(broker.transport.send.call_count, 3)
            exchange.reset_mock()
            self.assert_body_limit(self.request(b" " * (19 * MIB)), 18 * MIB, 18 * MIB + 1, truncated=True)
            exchange.assert_not_called()

    def test_chat_accepts_the_token_file(self):
        path = self.root / "local-token"
        path.write_text("synthetic-local-token-from-a-private-file\n")
        path.chmod(0o600)
        body = json.dumps(PROMPT).encode()
        with patch.object(cli, "_exchange", return_value={"status": "ok"}) as exchange:
            self.assertEqual(self.request(body, PORTICO_LOCAL_TOKEN=None, PORTICO_LOCAL_TOKEN_FILE=str(path))[0], 0)
            self.assertEqual(exchange.call_args.args[1].token, path.read_text().strip())
            exchange.reset_mock()
            for overrides in ({"PORTICO_LOCAL_TOKEN_FILE": str(path)},
                              {"PORTICO_LOCAL_TOKEN": None, "PORTICO_LOCAL_TOKEN_FILE": str(path) + "-missing"}):
                status, result = self.request(body, **overrides)
                self.assertEqual((status, result["error_code"]), (1, "invalid_request"))
            exchange.assert_not_called()

    def test_typed_timeout_uses_lane_and_explicit_override(self):
        body = json.dumps({
            "operation": "jev.ask", "model": self.seat.id,
            "input": {"state": "fixture", "questions": {"yes": {"type": "noul", "instructions": "fixture?"}}},
        }).encode()
        with patch("runtime.common.cli_entry.monotonic", return_value=10), \
             patch("runtime.mac.cli_entry.exchange_with_lane", return_value=OperationResult({}, {})) as exchange:
            for overrides, seconds in (({}, 300), ({"PORTICO_TOTAL_TIMEOUT": "120"}, 120),
                                       ({"PORTICO_TOTAL_TIMEOUT": "400"}, 300)):
                with self.subTest(overrides=overrides):
                    self.assertEqual(self.request(body, **overrides)[0], 0)
                    self.assertEqual(exchange.call_args.args[2].expires_at, 10 + seconds)

    def test_typed_body_has_its_own_limit(self):
        body = b'{"operation":"jev.ask","model":"jev-1.14.0"}'
        with patch("runtime.mac.cli_entry.invoke", return_value=OperationResult({}, {})) as invoke:
            self.assert_body_limit(self.request(body + b" " * (16 * MIB)), 16 * MIB, len(body) + 16 * MIB)
            self.assert_body_limit(self.request(body + b" " * 1024, PORTICO_BODY_LIMIT="1024"),
                                   1024, 1025, truncated=True)
            self.assert_body_limit(self.request(body + b" " * (16 * MIB), PORTICO_BODY_LIMIT=str(24 * MIB)),
                                   16 * MIB, len(body) + 16 * MIB)
            invoke.assert_not_called()
            self.runtime["opencode-go-api"]["body_limit"] = MIB
            self.assertEqual(self.request(body + b" " * (2 * MIB))[0], 0)
            invoke.assert_called_once()

    def test_tokenless_typed_request_keeps_limits_and_chat_requires_credentials(self):
        body = b'{"operation":"jev.ask","model":"jev-1.14.0"}'
        with patch("runtime.mac.cli_entry.invoke", return_value=OperationResult({}, {})) as invoke, \
             patch.object(cli, "_exchange") as exchange:
            self.assertEqual(self.request(body, PORTICO_LOCAL_TOKEN="")[0], 0)
            config = invoke.call_args.args[-1]
            self.assertIsNone(config.token)
            self.assertEqual(config.total_timeout, 600)
            self.assert_body_limit(self.request(body, PORTICO_LOCAL_TOKEN="", PORTICO_BODY_LIMIT="32"),
                                   32, 33, truncated=True)
            for payload, overrides, code in (
                (body, {"PORTICO_TOTAL_TIMEOUT": "601"}, "invalid_request"),
                (json.dumps(PROMPT).encode(), {}, "credential_unavailable"),
            ):
                status, result = self.request(payload, PORTICO_LOCAL_TOKEN="", **overrides)
                self.assertEqual((status, result["error_code"]), (1, code))
            invoke.assert_called_once()
            exchange.assert_not_called()

    def test_undeployed_body_errors_have_details(self):
        stdout = BytesIO()
        status = cli.run([], BytesIO(b" " * (9 * MIB)), stdout, {"PORTICO_LOCAL_TOKEN": TOKEN})
        self.assert_body_limit((status, json.loads(stdout.getvalue())),
                               8 * MIB, 8 * MIB + 1, truncated=True)
        broker = Harness(self, config=Config(TOKEN, body_limit=64))
        result = broker.cli(b" " * 128, env={"PORTICO_LOCAL_TOKEN": TOKEN, "PORTICO_BODY_LIMIT": "256"})
        self.assert_body_limit(result, 64, 128)

    def assert_body_limit(self, result, limit, size, *, truncated=False):
        status, envelope = result
        self.assertEqual(status, 1)
        self.assertEqual(envelope["error_code"], "invalid_request")
        size_key = "body_bytes_at_least" if truncated else "body_bytes"
        self.assertEqual(envelope["error_details"], {
            "reason": "body_too_large", size_key: size, "limit_bytes": limit,
        })
