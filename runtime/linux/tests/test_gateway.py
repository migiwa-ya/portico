from tests import require_presets

require_presets("openai_compatible", "gemini", "jev")

from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
from socket import AF_UNIX, SHUT_WR, SOCK_STREAM, socket, socketpair
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.linux.tests import require_linux

require_linux()

from lanes.registration import configured_snapshot
from setup.linux.settings import source_snapshot
from portico.broker import Broker, Config
from portico.chat import DEFAULT_CHAT_BODY_LIMIT
from portico.contracts import Deadline, ProviderResult, Usage
from portico.managed_worker import LIMIT, receive, send
from portico.public import json_bytes
from runtime.common.inference_worker import run_worker
from runtime.common.lane_daemon import LaneDaemon
from runtime.common.paths import lane_socket_path
from runtime.linux.bridge import Bridge
from runtime.linux.cli_entry import invoke
from runtime.linux.lane_gateway import build_lane_service, gateway
from tests.public_http import _dial, provider_json, provider_sse, raw_request, read_response
from setup.linux.tests.support import KEY, row


def runtime_entry(uid=430, *, lane):
    seats = [s for s in source_snapshot().seats.values() if s.preset.id == lane]
    entry = dict(uid=uid, callers={str(os.geteuid()): {"seats": [s.id for s in seats]}}, maximum_seconds=5,
                 response_limit=4096, output_limit=2048, image_limit=1024)
    if seats[0].preset.parameters_template is not None:
        entry["seats"] = {s.id: {"state": s.state, "parameters": s.preset.parameters_template} for s in seats}
    return entry


def invalid_runtime_entries(lane, other):
    missing_uid = runtime_entry(lane=lane)
    del missing_uid["uid"]
    return (None, False, 430, "430", [], {}, missing_uid, runtime_entry(lane=other),
            *(runtime_entry(uid, lane=lane) for uid in (None, 0, -1, True, False, "430", 430.0, [], {})))


class GatewayTests(TestCase):
    def test_chat_deadline_uses_deployment_limit_and_clamps_environment_overrides(self):
        snapshot = source_snapshot()
        runtime = {seat.preset.id: dict(runtime_entry(lane=seat.preset.id), maximum_seconds=400)
                   for seat in snapshot.enabled.values()}
        runtime["opencode-go-api"]["maximum_seconds"] = 300
        env = {"PORTICO_LOCAL_TOKEN": "synthetic-local-token"}

        def main(*, config_factory, **_):
            for overrides, expected in (
                ({}, (300, 5)),
                ({"PORTICO_TOTAL_TIMEOUT": "120"}, (120, 5)),
                ({"PORTICO_TOTAL_TIMEOUT": "400"}, (300, 5)),
                ({"PORTICO_CONNECT_TIMEOUT": "350"}, (300, 300)),
                ({"PORTICO_TOTAL_TIMEOUT": "2"}, (2, 2)),
            ):
                with self.subTest(overrides=overrides):
                    config = config_factory(dict(env, **overrides))
                    self.assertEqual((config.total_timeout, config.connect_timeout), expected)
            for invalid in ("", "nan", "601"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    config_factory(dict(env, PORTICO_TOTAL_TIMEOUT=invalid))
            return 0

        with TemporaryDirectory() as directory, patch("portico.broker.main", side_effect=main):
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            self.assertEqual(gateway(base), 0)

    def test_chat_body_limit_uses_deployment_and_clamps_environment_overrides(self):
        snapshot = source_snapshot()
        runtime = {seat.preset.id: runtime_entry(lane=seat.preset.id) for seat in snapshot.enabled.values()}
        lane = "opencode-go-api"
        env = {"PORTICO_LOCAL_TOKEN": "synthetic-local-token"}
        configured = []

        def main(*, config_factory, **_):
            configured.extend(config_factory(dict(env, **override)).body_limit for override in (
                {}, {"PORTICO_BODY_LIMIT": str(16 * 1024 * 1024)}, {"PORTICO_BODY_LIMIT": str(64 * 1024 * 1024)},
            ))
            with self.assertRaises(ValueError):
                config_factory(dict(env, PORTICO_BODY_LIMIT="0"))
            return 0

        with TemporaryDirectory() as directory, patch("portico.broker.main", side_effect=main):
            base = Path(directory)
            path = base / "lane-runtime.json"
            path.write_text(json.dumps(runtime))
            self.assertEqual(gateway(base), 0)
            self.assertEqual(configured, [DEFAULT_CHAT_BODY_LIMIT, 16 * 1024 * 1024, DEFAULT_CHAT_BODY_LIMIT])
            configured.clear()
            runtime[lane]["body_limit"] = 24 * 1024 * 1024
            path.write_text(json.dumps(runtime))
            self.assertEqual(gateway(base), 0)
            self.assertEqual(configured, [24 * 1024 * 1024, 16 * 1024 * 1024, 24 * 1024 * 1024])
            runtime[lane]["body_limit"] = 64 * 1024 * 1024 + 1
            path.write_text(json.dumps(runtime))
            self.assertEqual(gateway(base), 2)

    def test_near_32_mib_chat_reaches_worker_and_synthetic_upstream(self):
        snapshot = source_snapshot()
        lane = "opencode-go-api"
        uid = os.geteuid()
        body_limit = DEFAULT_CHAT_BODY_LIMIT
        deployed_limit = 40 * 1024 * 1024
        image_limit = 4194304
        runtime = {seat.preset.id: dict(runtime_entry(lane=seat.preset.id), maximum_seconds=60,
                                      body_limit=deployed_limit, image_limit=image_limit)
                   for seat in snapshot.enabled.values()}
        snapshot = configured_snapshot(snapshot, runtime)
        image = b64encode(b"\x89PNG\r\n\x1a\n".ljust(image_limit, b"x")).decode("ascii")
        block = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}}
        text = {"type": "text", "text": ""}
        payload = {"model": "glm-5.3-flash", "messages": [{"role": "user", "content": [block, text]}]}
        text["text"] = "界" * ((body_limit - len(json_bytes(payload))) // 3)
        body = json_bytes(payload)
        self.assertLessEqual(body_limit - len(body), 2)

        def upstream(authorized):
            sealed = authorized.request
            self.assertGreater(len(sealed.body), LIMIT)
            self.assertTrue(json.loads(sealed.body)["messages"] == payload["messages"])
            return provider_json()

        transport = Mock()
        transport.send.side_effect = upstream
        with ExitStack() as stack:
            base = Path(stack.enter_context(TemporaryDirectory()))
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            path = Path(lane_socket_path(base, lane))
            path.parent.mkdir()
            listener = stack.enter_context(socket(AF_UNIX, SOCK_STREAM))
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(5)
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))

            @contextmanager
            def launch(assignment, _uid):
                parent, worker = socketpair()
                sender, credential = socketpair()
                with parent, worker, sender, credential:
                    done = pool.submit(run_worker, worker, credential, assignment, snapshot,
                                       image_limit=image_limit, body_limit=deployed_limit,
                                       claim=lambda _: KEY, transport=transport)
                    try:
                        yield parent
                    finally:
                        done.result(timeout=5)

            daemon = LaneDaemon(lane, runtime[lane]["uid"], runtime[lane]["callers"], launch=launch, snapshot=snapshot,
                                runtime=runtime[lane], validate=lambda _: None, maximum_seconds=60,
                                peer_uid=lambda _: uid)

            def serve_lane():
                peer, _ = listener.accept()
                daemon.serve_peer(peer)

            def main(*, config_factory, service_factory, **_):
                config = config_factory({"PORTICO_LOCAL_TOKEN": "synthetic-local-token",
                                         "PORTICO_BODY_LIMIT": str(body_limit)})
                with Broker(config, service_factory(config), bind_and_activate=False) as server:
                    done = pool.submit(serve_lane)
                    with _dial(server) as client:
                        client.settimeout(30)
                        client.sendall(raw_request(body=body, headers=[("Host", config.authority),
                                                                       ("Authorization", "Bearer " + config.token)]))
                        status, _, reply = read_response(client)
                    done.result(timeout=5)
                    self.assertEqual(status, 200, reply)
                return 0

            stack.enter_context(patch("runtime.linux.lane_daemon.peer_uid", return_value=0))
            stack.enter_context(patch("portico.broker.main", side_effect=main))
            sends = stack.enter_context(patch("portico.worker_exchange.send", wraps=send))
            reads = stack.enter_context(patch("portico.worker_exchange.receive", wraps=receive))
            self.assertEqual(gateway(base), 0)
        self.assertEqual([call.kwargs["limit"] for call in sends.call_args_list if "payload" in call.args[1]],
                         [4 * body_limit + 4096, 4 * deployed_limit + 4096])
        self.assertEqual([call.kwargs["limit"] for call in reads.call_args_list if call.kwargs["limit"] != LIMIT],
                         [4 * deployed_limit + 4096] * 2)
        transport.send.assert_called_once()

    def test_json_and_sse_chat_reach_upstream_past_sixty_seconds(self):
        snapshot = source_snapshot()
        lane = "opencode-go-api"
        uid = os.geteuid()
        runtime = {seat.preset.id: dict(runtime_entry(lane=seat.preset.id), maximum_seconds=300)
                   for seat in snapshot.enabled.values()}
        snapshot = configured_snapshot(snapshot, runtime)
        bridge = Bridge([dict(row(), lane=lane, uid=runtime[lane]["uid"])], None, lambda *_: (KEY, None))
        start = monotonic()
        now = start
        transport = Mock()
        image = b64encode(b"\x89PNG\r\n\x1a\n".ljust(runtime[lane]["image_limit"], b"x")).decode("ascii")
        block = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}}

        def upstream(authorized):
            nonlocal now
            sealed = authorized.request
            self.assertEqual(sealed.deadline.expires_at, start + 300)
            self.assertEqual(sealed.timeout(), 300)
            payload = json.loads(sealed.body)
            self.assertEqual(payload["messages"][0]["content"], [block, block])
            now += 61
            self.assertEqual(sealed.timeout(), 239)
            return provider_sse(["hello"]) if payload.get("stream") else provider_json()

        transport.send.side_effect = upstream
        with ExitStack() as stack:
            base = Path(stack.enter_context(TemporaryDirectory()))
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            path = Path(lane_socket_path(base, lane))
            path.parent.mkdir()
            listener = stack.enter_context(socket(AF_UNIX, SOCK_STREAM))
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(2)
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))

            @contextmanager
            def launch(assignment, lane_uid):
                self.assertEqual(bridge.transition(lane_uid, "control", b"G", assignment), b"\x01")
                parent, worker = socketpair()
                sender, credential = socketpair()
                with parent, worker, sender, credential:
                    sender.sendall(bridge.transition(lane_uid, "key", b"K", assignment))
                    sender.shutdown(SHUT_WR)
                    done = pool.submit(run_worker, worker, credential, assignment, snapshot,
                                       image_limit=runtime[lane]["image_limit"], transport=transport)
                    try:
                        yield parent
                    finally:
                        done.result(timeout=2)
                        bridge.transition(lane_uid, "control", b"R", assignment)

            daemon = LaneDaemon(lane, runtime[lane]["uid"], runtime[lane]["callers"], launch=launch,
                                validate=lambda _: None, maximum_seconds=runtime[lane]["maximum_seconds"],
                                peer_uid=lambda _: uid)

            def serve_lane():
                peer, _ = listener.accept()
                daemon.serve_peer(peer)

            def main(*, config_factory, service_factory, **_):
                nonlocal now
                config = config_factory({"PORTICO_LOCAL_TOKEN": "synthetic-local-token"})
                self.assertEqual(config.total_timeout, 300)
                with Broker(config, service_factory(config), bind_and_activate=False) as server:
                    for stream, content_type in ((False, "application/json"), (True, "text/event-stream")):
                        with self.subTest(stream=stream):
                            now = start
                            done = pool.submit(serve_lane)
                            body = json.dumps({"model": "glm-5.3-flash", "stream": stream,
                                               "messages": [{"role": "user", "content": [block, block]}]}).encode()
                            with _dial(server) as client:
                                client.sendall(raw_request(body=body, headers=[("Host", config.authority),
                                               ("Authorization", "Bearer " + config.token)]))
                                status, media, reply = read_response(client)
                            done.result(timeout=2)
                            self.assertEqual((status, media), (200, content_type))
                            self.assertIn(b"hello", reply)
                            if stream:
                                self.assertTrue(reply.endswith(b"data: [DONE]\n\n"))
                return 0

            for module in ("portico.broker", "portico.contracts", "portico.public", "portico.managed_worker",
                           "portico.wire", "runtime.common.lane_daemon", "runtime.linux.bridge"):
                stack.enter_context(patch(module + ".monotonic", side_effect=lambda: now))
            stack.enter_context(patch("runtime.linux.lane_daemon.peer_uid", return_value=0))
            stack.enter_context(patch("portico.broker.main", side_effect=main))
            self.assertEqual(gateway(base), 0)
        self.assertEqual(transport.send.call_count, 2)

    def test_gateway_keeps_receipt_and_adds_local_auth_diagnostic(self):
        snapshot = source_snapshot()
        runtime = {seat.preset.id: runtime_entry(lane=seat.preset.id) for seat in snapshot.enabled.values()}
        output = StringIO()

        def main(*, evidence_sink, **_):
            evidence_sink({"local_auth_rejected": True, "id": "chatcmpl-1", "http": 401})
            return 0

        with TemporaryDirectory() as directory, patch("portico.broker.main", side_effect=main), redirect_stderr(output):
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            self.assertEqual(gateway(base), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[0], "gateway_local_auth_rejected")
        self.assertTrue(lines[1].startswith("portico_gateway_request "))

    def test_operation_entry_uses_registered_ipc_without_claim_or_send(self):
        from portico.operation import OperationResult
        snapshot = source_snapshot()
        seat = snapshot.seats["jev-1.14.0"]
        runtime = {seat.preset.id: dict(runtime_entry(lane=seat.preset.id), seats={
            seat.id: {"state": "enabled", "parameters": {}},
        })}
        payload = {"operation": "jev.ask", "model": seat.id,
                   "input": {"state": "fixture", "questions": {"yes": {"type": "noul", "instructions": "fixture?"}}}}
        expected = OperationResult({"answers": {}}, {})
        with TemporaryDirectory() as directory, \
             patch("runtime.linux.cli_entry.source_snapshot", return_value=snapshot), \
             patch("runtime.linux.cli_entry.exchange_with_lane", return_value=expected) as ipc, \
             patch("adapters.file.FileSource.resolve") as resolve, \
             patch("lanes.api.http_transport.UrllibTransport.send") as send:
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            self.assertEqual(invoke(base, payload, Config(token="synthetic-local-token")), expected)
            self.assertEqual(ipc.call_args.args[1], frozenset({0}))
            self.assertEqual(ipc.call_args.args[2].operation, "jev.ask")
            self.assertEqual(ipc.call_args.kwargs["snapshot"].seats[seat.id].state, "enabled")
            resolve.assert_not_called(); send.assert_not_called()

    def test_http_entry_dispatches_typed_ipc_with_zero_claims_and_upstream(self):
        snapshot = source_snapshot()
        paths = {seat.preset.id: "/fixture.sock" for seat in snapshot.enabled.values()}
        service = build_lane_service(Config(token="synthetic-local-token"), snapshot, paths)
        with patch("runtime.linux.lane_gateway.exchange_with_lane", return_value=ProviderResult("IPC", "stop", 0, Usage())) as ipc, \
             patch("runtime.common.worker_auth.WorkerAuth.authorize") as auth, \
             patch("adapters.file.FileSource.resolve") as resolve, \
             patch("lanes.api.http_transport.UrllibTransport.send") as send:
            for model in ("glm-5.3-flash", "gemini-3.8-flash"):
                request = json.dumps({"model": model, "messages": [{"role": "user", "content": "hello"}]}).encode()
                response, event = service.evaluate_chat(request, Deadline(monotonic() + 5))
                self.assertIsNone(event.error_code)
                self.assertEqual(json.loads(response.body)["choices"][0]["message"]["content"], "IPC")
            self.assertEqual(ipc.call_count, 2)
            self.assertEqual([call.args[2].seat for call in ipc.call_args_list], ["glm-5.3-flash", "gemini-3.8-flash"])
            self.assertEqual([call.args[1] for call in ipc.call_args_list], [frozenset({0})] * 2)
            auth.assert_not_called(); resolve.assert_not_called(); send.assert_not_called()

    def test_gateway_passes_runtime_owner_sets_through_common_service_to_ipc(self):
        snapshot = source_snapshot()
        lanes = sorted({seat.preset.id for seat in snapshot.enabled.values()})
        runtime = {lane: runtime_entry(430 + index, lane=lane) for index, lane in enumerate(lanes)}
        config = Config(token="synthetic-local-token")

        def main(*, service_factory, **_kwargs):
            service = service_factory(config)
            for seat in (seat for seat in snapshot.enabled.values() if seat.shape == "chat"):
                request = json.dumps({"model": seat.id, "messages": [{"role": "user", "content": "hello"}]}).encode()
                response, event = service.evaluate_chat(request, Deadline(monotonic() + 5))
                self.assertEqual(response.status, 200)
                self.assertIsNone(event.error_code)
                self.assertEqual(json.loads(response.body)["choices"][0]["message"]["content"], "IPC")
            return 0

        with TemporaryDirectory() as directory, \
             patch("portico.broker.main", side_effect=main) as broker, \
             patch("runtime.linux.lane_gateway.build_lane_service", wraps=build_lane_service) as build, \
             patch("runtime.linux.lane_gateway.exchange_with_lane", return_value=ProviderResult("IPC", "stop", 0, Usage())) as ipc:
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            self.assertEqual(gateway(base), 0)
            broker.assert_called_once()
            build.assert_called_once()
            self.assertEqual(build.call_args.args[3], {lane: frozenset({0}) for lane in lanes})
            self.assertEqual(ipc.call_count, sum(seat.shape == "chat" for seat in snapshot.enabled.values()))
            self.assertEqual([call.args[1] for call in ipc.call_args_list], [frozenset({0})] * ipc.call_count)

    def test_gateway_rejects_malformed_runtime_before_starting_broker(self):
        lanes = sorted({seat.preset.id for seat in source_snapshot().enabled.values()})
        runtime = {lane: runtime_entry(lane=lane) for lane in lanes}
        with TemporaryDirectory() as directory, patch("portico.broker.main") as broker, \
             patch("runtime.linux.lane_gateway.build_lane_service") as build:
            base = Path(directory)
            for entry in invalid_runtime_entries("gemini-api", "opencode-go-api"):
                with self.subTest(entry=entry):
                    runtime["gemini-api"] = entry
                    (base / "lane-runtime.json").write_text(json.dumps(runtime))
                    self.assertEqual(gateway(base), 2)
            broker.assert_not_called()
            build.assert_not_called()
