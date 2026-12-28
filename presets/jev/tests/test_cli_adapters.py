import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from lanes.registration import source_snapshot
from portico.broker import Config
from portico.contracts import ErrorCode, ProviderFailure
from presets.jev.tests.test_jev import ENABLED_SETTINGS, PAYLOAD
from runtime.common.cli_entry import invoke


class CliAdapterTests(TestCase):
    def test_cli_uses_injected_socket_path_and_server_uid(self):
        snapshot = source_snapshot()
        seat = snapshot.seats[PAYLOAD["model"]]
        runtime = {
            "callers": {str(os.geteuid()): {"seats": [seat.id]}}, "seats": ENABLED_SETTINGS,
            "maximum_seconds": 1, "response_limit": 1024, "output_limit": 1024,
        }
        with TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps({seat.preset.id: runtime}))
            path, exchange = Mock(return_value="/fixture/socket"), Mock(return_value="fixture result")
            owners = Mock(return_value=frozenset({1200, 1201}))
            result = invoke(base, PAYLOAD,
                            Config(token="fixture-local-token"), socket_path=path, exchange=exchange, lane_owners=owners,
                            snapshot=snapshot)
            self.assertEqual(result, "fixture result")
            path.assert_called_once_with(base, seat.preset.id)
            self.assertEqual(exchange.call_args.args[:2], ("/fixture/socket", frozenset({1200, 1201})))
            owners.assert_called_once_with(runtime)

    def test_cli_invalid_owner_is_rejected_before_exchange(self):
        snapshot = source_snapshot()
        seat = snapshot.seats[PAYLOAD["model"]]
        runtime = {
            "callers": {str(os.geteuid()): {"seats": [seat.id]}}, "seats": ENABLED_SETTINGS,
            "maximum_seconds": 1, "response_limit": 1024, "output_limit": 1024,
        }
        with TemporaryDirectory() as directory:
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps({seat.preset.id: runtime}))
            exchange = Mock()
            with self.assertRaises(ProviderFailure) as failure:
                invoke(base, PAYLOAD,
                       Config(token="fixture-local-token"), socket_path=Mock(return_value="/fixture/socket"),
                       exchange=exchange, lane_owners=Mock(side_effect=ValueError("invalid identity")),
                       snapshot=snapshot)
            self.assertEqual(failure.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
            exchange.assert_not_called()
