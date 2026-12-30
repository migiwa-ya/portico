from tests import require_presets

require_presets("openai_compatible", "gemini")

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, redirect_stderr
from io import StringIO
import json
from pathlib import Path
import plistlib
from socket import socketpair
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.registration import configured_snapshot, source_snapshot
from portico.broker import Broker, Config
from portico.contracts import Deadline, ErrorCode, ProviderResult, Usage
from runtime.mac.lane_daemon import LaneDaemon
from setup.mac.lane_deployment import render
from runtime.mac.lane_gateway import build_lane_service, gateway
from setup.mac.tests import test_lane_deployment
from tests.public_http import _dial, raw_request, read_response


@contextmanager
def mock_channel(entry, connect):
    with entry:
        channel = Mock(wraps=entry)
        channel.connect = connect
        yield channel


class LaneGatewayTests(TestCase):
    secret = "synthetic-worker-only-key-12345"
    config = Config(token="local-application-token")
    jobs = (("opencode-go-api", "glm-5.3-flash"), ("gemini-api", "gemini-3.8-flash"))

    def runtime(self):
        snapshot = source_snapshot()
        accounts = test_lane_deployment.LaneDeploymentTests().arguments()["accounts"]
        runtime = {}
        for lane, account in accounts.items():
            seats = [s.id for s in snapshot.seats.values() if s.preset.id == lane]
            runtime[lane] = dict(callers={"501": {"seats": seats}}, uid=430, maximum_seconds=5,
                                 response_limit=4096, output_limit=2048, image_limit=1024)
            if "seats" in account:
                runtime[lane]["seats"] = account["seats"]
        return runtime

    def test_both_lanes_dispatch_through_one_http_gateway(self):
        settings = test_lane_deployment.LaneDeploymentTests().arguments()

        def broker_main(*, argv, service_factory, config_factory, evidence_sink, on_ready, retiring):
            config = config_factory({"PORTICO_LOCAL_TOKEN": self.config.token})
            service = service_factory(config)
            with Broker(config, service, bind_and_activate=False, evidence_sink=evidence_sink) as server:
                def request(method, target, body=b"", *, token=self.config.token):
                    with _dial(server) as client:
                        client.sendall(raw_request(method, target, body=body, headers=[
                            ("Host", config.authority), ("Authorization", "Bearer " + token),
                        ]))
                        status, _, content = read_response(client)
                    return status, json.loads(content)

                logged = Event()
                with patch("runtime.mac.diagnostics._write", side_effect=lambda *_: logged.set()) as diagnostic:
                    status, reply = request("GET", "/v1/models", token="synthetic-invalid-bearer")
                    self.assertTrue(logged.wait(1))
                self.assertEqual((status, reply), (401, {"error": {"code": "unauthorized"}}))
                diagnostic.assert_called_once()
                self.assertEqual(diagnostic.call_args.args[1], "gateway_local_auth_rejected status=401")

                status, models = request("GET", "/v1/models")
                self.assertEqual(status, 200)
                self.assertEqual({row["id"] for row in models["data"]}, {
                    seat.id for seat in settings["snapshot"].enabled.values() if seat.selection == "regular"
                })
                for lane, model in self.jobs:
                    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]}).encode()
                    status, response = request("POST", "/v1/chat/completions", body)
                    self.assertEqual(status, 200)
                    self.assertEqual(response["choices"][0]["message"]["content"], lane)

                operation_seats = {seat.id for seat in settings["snapshot"].seats.values() if seat.shape == "op"}
                self.assertTrue(operation_seats)
                self.assertFalse(operation_seats & {row["id"] for row in models["data"]})
                for model in {"unregistered", *operation_seats}:
                    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]}).encode()
                    self.assertEqual(request("POST", "/v1/chat/completions", body),
                                     (400, {"error": {"code": "unknown_model"}}))
            return 0

        with ExitStack() as stack:
            base = Path(stack.enter_context(TemporaryDirectory()))
            files, _ = render(**settings)
            (base / "lane-runtime.json").write_bytes(files["lane-runtime.json"][1])
            sockets = {}
            for lane, _ in self.jobs:
                plist = plistlib.loads(files[settings["label"] + "." + lane + ".plist"][1])
                path = Path(plist["Sockets"]["Requests"]["SockPathName"]).relative_to(settings["root"])
                sockets[str(base / path)] = lane

            stack.enter_context(patch("runtime.common.lane_gateway.os.geteuid", return_value=settings["caller_uid"]))
            stack.enter_context(patch("runtime.mac.lane_gateway.sys", SimpleNamespace(
                platform="darwin", version_info=(3, 13), stderr=StringIO())))
            stack.enter_context(patch("portico.broker.main", side_effect=broker_main))
            stack.enter_context(patch("runtime.mac.lane_daemon.peer_uid", return_value=0))
            stack.enter_context(patch("runtime.mac.lane_daemon.caller_uid", return_value=settings["caller_uid"]))
            authorize = stack.enter_context(patch("runtime.mac.worker_auth.MacWorkerAuth.authorize"))
            transport = stack.enter_context(patch("lanes.api.http_transport.UrllibTransport.send"))
            exchange = stack.enter_context(patch("runtime.common.worker_supervisor.WorkerSupervisor.exchange",
                side_effect=lambda assignment, *_: ProviderResult(assignment.lane_id, "stop", 0, Usage())))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=len(sockets)))
            futures = []

            def open_channel(*_):
                entry, peer = socketpair()
                stack.enter_context(peer)

                def connect(path):
                    lane = sockets[path]
                    daemon = LaneDaemon(lane, settings["accounts"][lane]["uid"],
                                        json.loads(files["lane-runtime.json"][1])[lane]["callers"],
                                        launch=None, validate=lambda _: None, maximum_seconds=60)
                    futures.append(pool.submit(daemon.serve_peer, peer))

                return mock_channel(entry, connect)

            stack.enter_context(patch("runtime.common.lane_daemon.socket", side_effect=open_channel))
            self.assertEqual(gateway(base), 0)
            for future in futures:
                future.result(timeout=5)

        assignments = [(call.args[0], call.args[1]) for call in exchange.call_args_list]
        self.assertEqual([(job.lane_id, job.seat) for job, _ in assignments], list(self.jobs))
        configured = configured_snapshot(settings["snapshot"], json.loads(files["lane-runtime.json"][1]))
        for job, payload in assignments:
            self.assertEqual(job.generation, configured.generation)
            self.assertEqual(payload["messages"], [{"role": "user", "content": "hi"}])
        authorize.assert_not_called()
        transport.assert_not_called()

    def test_entry_serializes_a_fixed_failure_without_exception_arguments(self):
        lane, model = self.jobs[0]
        snapshot = source_snapshot()
        service = build_lane_service(self.config, snapshot,
                                     {seat.preset.id: "/fixture.sock" for seat in snapshot.enabled.values()})
        body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]})
        with patch("runtime.mac.lane_gateway.exchange_with_lane", side_effect=RuntimeError(self.secret)):
            response, event = service.evaluate_chat(body.encode(), Deadline(monotonic() + 2))
        self.assertEqual(event.error_code, ErrorCode.UPSTREAM_FAILURE)
        self.assertNotIn(self.secret, repr((response, event)))

    def test_deployed_gateway_logs_only_the_public_failure(self):
        lane, model = self.jobs[0]
        body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]}).encode()
        runtime = self.runtime()
        stderr = StringIO()

        def broker_main(*, argv, service_factory, config_factory, evidence_sink, on_ready, retiring):
            config = config_factory({"PORTICO_LOCAL_TOKEN": "local-application-token"})
            self.assertEqual(config.total_timeout, 5)
            service = service_factory(config)
            with Broker(config, service, bind_and_activate=False, evidence_sink=evidence_sink) as server:
                with _dial(server) as client:
                    request = raw_request(body=body, headers=[
                        ("Host", config.authority), ("Authorization", "Bearer " + config.token),
                    ])
                    client.sendall(request)
                    response = read_response(client)
            self.assertEqual(response[0], 502)
            self.assertNotIn(self.secret, repr(response))
            return 0

        with TemporaryDirectory() as directory, redirect_stderr(stderr):
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps(runtime))
            with patch("runtime.mac.lane_gateway.sys", SimpleNamespace(
                       platform="darwin", version_info=(3, 13), stderr=stderr)), \
                 patch("runtime.common.lane_gateway.os.geteuid", return_value=501), \
                 patch("portico.broker.main", side_effect=broker_main), \
                 patch("runtime.mac.worker_auth.MacWorkerAuth.authorize") as authorize, \
                 patch("lanes.api.http_transport.UrllibTransport.send") as transport, \
                 patch("runtime.mac.lane_gateway.exchange_with_lane", side_effect=RuntimeError(self.secret)):
                self.assertEqual(gateway(base), 0)
            authorize.assert_not_called()
            transport.assert_not_called()
        self.assertIn("portico_gateway_request", stderr.getvalue())
        self.assertNotIn(self.secret, stderr.getvalue())

    def test_gateway_rejects_empty_extra_or_mismatched_runtime_lanes(self):
        runtime = self.runtime()
        lane = self.jobs[0][0]
        invalid = ({}, dict(runtime, extra=runtime[lane]),
                   {name: dict(row, callers={}) for name, row in runtime.items()})
        with TemporaryDirectory() as directory, \
             patch("runtime.mac.lane_gateway.sys", SimpleNamespace(platform="darwin", version_info=(3, 13))), \
             patch("runtime.common.lane_gateway.os.geteuid", return_value=501), \
             patch("portico.broker.main") as main:
            base = Path(directory)
            for settings in invalid:
                (base / "lane-runtime.json").write_text(json.dumps(settings))
                self.assertEqual(gateway(base), 2)
            main.assert_not_called()

    def test_gateway_rejects_invalid_lane_uid_before_starting_broker(self):
        runtime = self.runtime()
        lane = self.jobs[0][0]
        with TemporaryDirectory() as directory, \
             patch("runtime.mac.lane_gateway.sys", SimpleNamespace(platform="darwin", version_info=(3, 13))), \
             patch("runtime.common.lane_gateway.os.geteuid", return_value=501), \
             patch("portico.broker.main") as main:
            base = Path(directory)
            for uid in (None, 0, -1, True, "430"):
                with self.subTest(uid=uid):
                    runtime[lane]["uid"] = uid
                    (base / "lane-runtime.json").write_text(json.dumps(runtime))
                    self.assertEqual(gateway(base), 2)
            main.assert_not_called()

    def test_service_passes_explicit_owners_and_retains_launchd_default(self):
        snapshot = source_snapshot()
        seat = next(seat for seat in snapshot.enabled.values() if seat.shape == "chat")
        paths = {seat.preset.id: "/synthetic" for seat in snapshot.enabled.values()}
        owners = {lane: frozenset({0, 430}) for lane in paths}
        for supplied in (None, owners):
            with self.subTest(owners=supplied), \
                 patch("runtime.mac.lane_gateway.exchange_with_lane", return_value=ProviderResult("ok", "stop", 0, Usage())) as exchange:
                service = build_lane_service(self.config, snapshot, paths, supplied)
                body = json.dumps({"model": seat.id, "messages": [{"role": "user", "content": "hi"}]}).encode()
                response, event = service.evaluate_chat(body, Deadline(monotonic() + 1))
                self.assertEqual(response.status, 200)
                self.assertIsNone(event.error_code)
                self.assertEqual(exchange.call_args.args[:2],
                                 ("/synthetic", frozenset({0}) if supplied is None else owners[seat.preset.id]))
