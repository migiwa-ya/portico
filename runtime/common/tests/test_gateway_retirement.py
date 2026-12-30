import contextlib
import io
import os
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from lanes.presets import using
from portico import broker
from runtime.common import lane_gateway


class GatewayRetirementTests(unittest.TestCase):
    def test_managed_gateway_requires_activation_and_direct_start_binds(self):
        with TemporaryDirectory() as directory, using({}), patch.dict(os.environ, {}, clear=True):
            base = Path(directory)
            (base / "lane-runtime.json").write_text("{}")
            activate = Mock(side_effect=OSError)
            os.environ["PORTICO_LOCAL_TOKEN"] = "fixture-token-1234"

            def start():
                return lane_gateway.gateway(base, socket_path=self.fail, build_service=Mock(),
                                            lane_owners=self.fail, listener_factory=activate)

            with patch.object(broker.Broker, "server_bind", side_effect=OSError) as bind, \
                    contextlib.redirect_stderr(io.StringIO()):
                os.environ["PORTICO_GATEWAY_SOCKET"] = "1"
                self.assertEqual(start(), 1)
                activate.assert_called_once_with(("127.0.0.1", 18765))
                bind.assert_not_called()
                del os.environ["PORTICO_GATEWAY_SOCKET"]
                self.assertEqual(start(), 1)
                bind.assert_called_once()
                activate.assert_called_once()

    def test_activated_gateway_closes_only_its_copy_on_retirement(self):
        config = broker.Config("fixture-token-1234", port=18888)
        manager, peer = socket.socketpair()
        with manager, peer, contextlib.redirect_stderr(io.StringIO()):
            inherited = manager.dup()
            activate = Mock(return_value=inherited)
            retiring = Event()
            result = broker.main(argv=[], service_factory=lambda _: object(), config_factory=lambda _: config,
                                 listener_factory=activate, retiring=retiring, on_ready=retiring.set)
            self.assertEqual(result, 75)
            activate.assert_called_once_with(config.address)
            self.assertEqual(inherited.fileno(), -1)
            peer.sendall(b"queued")
            self.assertEqual(manager.recv(6), b"queued")

    def test_watcher_ignores_missing_and_unchanged_review(self):
        with TemporaryDirectory() as directory:
            review = Path(directory) / "review.json"
            review.write_bytes(b"same review")
            baseline = lane_gateway._deployment_identity(review)
            replacement = review.with_suffix(".new")
            replacement.write_bytes(review.read_bytes())

            retiring = Event()
            checked = []

            def polls():
                yield
                self.assertFalse(retiring.is_set())
                checked.append("unchanged")
                review.unlink()
                yield
                self.assertFalse(retiring.is_set())
                checked.append("missing")
                review.touch()
                yield
                self.assertFalse(retiring.is_set())
                checked.append("empty")
                replacement.replace(review)
                yield

            with contextlib.redirect_stderr(io.StringIO()) as log:
                lane_gateway._watch_deployment(review, baseline, retiring, polls())
            self.assertTrue(retiring.is_set())
            self.assertEqual(checked, ["unchanged", "missing", "empty"])
            self.assertEqual(log.getvalue(), "portico_gateway_retire reason=deployment_changed\n")

    def test_retirement_refuses_new_connections_and_drains_active_handler(self):
        self._check_drain(finish=True)

    def test_retirement_times_out_with_active_handler(self):
        self._check_drain(finish=False)

    def _check_drain(self, *, finish):
        retiring, started, release, drained, exited = (Event() for _ in range(5))
        config = broker.Config.from_env({"PORTICO_LOCAL_TOKEN": "fixture-token-1234"})
        result = []

        def handle(_server, _request, _started):
            started.set()
            release.wait(3)

        def drain(server, timeout):
            drained.set()
            return original_drain(server, timeout)

        original_drain = broker.Broker.wait_for_requests
        request, peer = socket.socketpair()
        with request, peer, contextlib.ExitStack() as stack:
            # An unbound socket supports the broker's serve loop without a TCP bind.
            server = stack.enter_context(broker.Broker(config, object(), bind_and_activate=False,
                                                       retiring=retiring))
            stack.enter_context(patch.object(broker, "Broker", return_value=server))
            stack.enter_context(patch.object(type(server), "finish_request", handle))
            stack.enter_context(patch.object(type(server), "wait_for_requests", drain))

            def run():
                result.append(broker.main(argv=[], service_factory=lambda _: object(),
                                          config_factory=lambda _: config, retiring=retiring,
                                          retirement_timeout=2 if finish else 0.01))
                exited.set()

            worker = Thread(target=run, daemon=True)
            server.process_request(request, None)
            worker.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertTrue(server.verify_request(None, None))
                retiring.set()
                self.assertTrue(drained.wait(1))
                self.assertEqual(server.fileno(), -1)
                rejected, client = socket.socketpair()
                with rejected, client, patch.object(server, "get_request", return_value=(rejected, None)):
                    client.settimeout(1)
                    server._handle_request_noblock()
                    self.assertEqual(client.recv(1), b"")
                if finish:
                    self.assertFalse(exited.wait(0.05))
                    release.set()
                self.assertTrue(exited.wait(1))
                self.assertEqual(result, [75])
            finally:
                release.set()
                retiring.set()
                worker.join(3)
