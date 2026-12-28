from tests import require_presets
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch

from lanes.registration import configured_snapshot, source_snapshot
from setup.mac.settings import template
from portico.broker import Config
from portico.contracts import Deadline, ErrorCode, ProviderFailure, ProviderResult, Usage
from portico.worker_exchange import WorkerAssignment
from runtime.common.lane_daemon import LaneDaemon, exchange_with_lane
from runtime.common.lane_gateway import build_lane_service, gateway


class RuntimeAdapterTests(TestCase):
    def job(self, seconds=1):
        return WorkerAssignment("generation", "request", "lane", "driver", "chat.generate", "seat",
                                monotonic() + seconds, 1024, 1024, "lease")

    def test_server_uses_injected_identity_and_rejects_before_reading_request(self):
        for identity in (Mock(return_value=1001), Mock(side_effect=OSError("unavailable identity"))):
            peer = MagicMock()
            launch, validate = Mock(), Mock()
            daemon = LaneDaemon("lane", 1200, {"1000": {"seats": ["seat"]}}, launch=launch, validate=validate,
                                maximum_seconds=1, peer_uid=identity)
            with patch("runtime.common.lane_daemon.receive_worker_request") as receive:
                daemon.serve_peer(peer)
            identity.assert_called_once_with(peer)
            receive.assert_not_called()
            validate.assert_not_called()
            launch.assert_not_called()

    def test_server_rejects_expired_or_overlong_assignments_before_launch(self):
        for seconds in (-1, 2):
            with self.subTest(seconds=seconds):
                launch, validate = Mock(), Mock()
                daemon = LaneDaemon("lane", 1200, {"1000": {"seats": ["seat"]}}, launch=launch, validate=validate,
                                    maximum_seconds=1, peer_uid=lambda _: 1000)
                with patch("runtime.common.lane_daemon.receive_worker_request", return_value=(self.job(seconds), {})):
                    daemon.serve_peer(MagicMock())
                validate.assert_not_called()
                launch.assert_not_called()

    def test_client_rejects_wrong_server_identity_before_exchange(self):
        assignment = self.job()
        identity = Mock(return_value=1001)
        with patch("runtime.common.lane_daemon.socket") as socket, \
             patch("runtime.common.lane_daemon.exchange_with_worker") as exchange:
            with self.assertRaises(ProviderFailure) as failure:
                exchange_with_lane("/fixture/socket", 1000, assignment, {}, Deadline(assignment.expires_at),
                                   peer_uid=identity)
        self.assertEqual(failure.exception.code, ErrorCode.UNAUTHORIZED)
        identity.assert_called_once_with(socket.return_value.__enter__.return_value)
        exchange.assert_not_called()

    def test_gateway_dispatches_with_injected_server_uid_and_exchange(self):
        require_presets("openai_compatible", "gemini")
        snapshot = source_snapshot()
        result = ProviderResult("fixture response", "stop", 0, Usage())
        exchange = Mock(return_value=result)
        owners = {row.preset.id: frozenset({1200 + index, 2200 + index})
                  for index, row in enumerate(snapshot.enabled.values())}
        service = build_lane_service(Config(token="fixture-local-token"), snapshot,
                                     {row.preset.id: "/fixture/socket" for row in snapshot.enabled.values()},
                                     owners, exchange=exchange)
        for seat in (seat for seat in snapshot.enabled.values() if seat.shape == "chat"):
            with self.subTest(seat=seat.id):
                body = json.dumps({"model": seat.id, "messages": [{"role": "user", "content": "question"}]}).encode()
                response, event = service.evaluate_chat(body, Deadline(monotonic() + 1))
                self.assertEqual(response.status, 200)
                self.assertIsNone(event.error_code)
                self.assertEqual(exchange.call_args.args[:2], ("/fixture/socket", owners[seat.preset.id]))
                self.assertEqual(exchange.call_args.args[2].seat, seat.id)

    def test_client_accepts_only_injected_set_and_retains_integer_uid_support(self):
        assignment = self.job()
        for allowed in (1200, {1200}, frozenset({1200, 1201}), frozenset()):
            expected = {allowed} if type(allowed) is int else allowed
            for reported in (0, 1200, 1201, 1202):
                with self.subTest(allowed=allowed, reported=reported), \
                     patch("runtime.common.lane_daemon.socket"), \
                     patch("runtime.common.lane_daemon.exchange_with_worker", return_value="ok") as exchange:
                    call = lambda: exchange_with_lane("/fixture/socket", allowed, assignment, {},
                        Deadline(assignment.expires_at), peer_uid=lambda _: reported)
                    if reported in expected:
                        self.assertEqual(call(), "ok")
                        exchange.assert_called_once()
                    else:
                        with self.assertRaises(ProviderFailure) as failure:
                            call()
                        self.assertEqual(failure.exception.code, ErrorCode.UNAUTHORIZED)
                        exchange.assert_not_called()

    def test_gateway_injects_each_runtime_entry_and_stops_on_invalid_owners(self):
        require_presets("openai_compatible", "gemini")
        snapshot = source_snapshot()
        lanes = sorted({seat.preset.id for seat in snapshot.enabled.values()})
        runtime = {}
        for index, lane in enumerate(lanes):
            seats = [s.id for s in snapshot.seats.values() if s.preset.id == lane]
            runtime[lane] = dict(callers={str(os.geteuid()): {"seats": seats}}, uid=1200 + index,
                                 maximum_seconds=1, response_limit=1024, output_limit=1024, image_limit=1024)
        for lane, account in template({}, enabled_only=True)["accounts"].items():
            if "seats" in account:
                runtime[lane]["seats"] = account["seats"]
        configured = configured_snapshot(snapshot, runtime)
        owners = {lane: frozenset({entry["uid"], entry["uid"] + 100}) for lane, entry in runtime.items()}
        identity = Mock(side_effect=lambda entry: frozenset({entry["uid"], entry["uid"] + 100}))
        build = Mock(return_value="fixture service")
        config = Config(token="fixture-local-token")
        def main(*, service_factory, **_kwargs):
            self.assertEqual(service_factory(config), "fixture service")
            return 0
        with TemporaryDirectory() as directory, patch("portico.broker.main", side_effect=main) as broker, \
             patch("lanes.registration.source_snapshot", return_value=snapshot):
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            self.assertEqual(gateway(base, socket_path=lambda _, lane: "/fixture/" + lane,
                                     build_service=build, lane_owners=identity), 0)
            self.assertCountEqual([call.args[0] for call in identity.call_args_list], list(runtime.values()))
            scoped = build.call_args.args[1]
            self.assertEqual(scoped.enabled, configured.enabled)
            self.assertEqual(scoped.generation, configured.generation)
            build.assert_called_once_with(config, scoped, {lane: "/fixture/" + lane for lane in lanes}, owners,
                                          concurrency={})
            build.reset_mock()
            broker.reset_mock()
            identity.side_effect = ValueError("invalid identity")
            self.assertEqual(gateway(base, socket_path=lambda _, lane: "/fixture/" + lane,
                                     build_service=build, lane_owners=identity), 2)
            build.assert_not_called()
            broker.assert_not_called()
