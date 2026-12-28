"""Exercise the stream protocol with a synthetic route and no enabled presets."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from http.client import HTTPConnection
import socket
import sys
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.api.passthrough_worker import Credentials, run_passthrough_worker
from lanes.passthrough import FORMATS, OPERATIONS, ROUTES, build_index, route_index
from lanes.presets import using
from portico.broker import Config
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.credential_shapes import API_KEY_SHAPE
from portico.passthrough import Request, RequestTooLarge, Route, request_head, stream_exchange
from portico.plugins import LanePlugin
from portico.wire import WireError
from portico.worker_exchange import WorkerAssignment
from runtime.common.lane_daemon import LaneDaemon
from runtime.linux.bridge import Bridge

ROUTE = Route("sample", "sample.stream", "https://example.invalid/events", "/events",
              frozenset({"content-type", "x-test"}), 64, "bearer", prefix="demo-")
PLUGIN = LanePlugin("fixture", {}, passthrough_routes=(ROUTE,))


class PassthroughTests(TestCase):
    def setUp(self):
        selected = self.enterContext(using({}))
        selected.rows = [dict(id=ROUTE.lane, shape="passthrough", operation=ROUTE.operation)]
        selected.route_plugins = ("lanes.example",)
        self.enterContext(patch.dict(sys.modules, {"lanes.example": SimpleNamespace(PLUGIN=PLUGIN)}))
        self.job = WorkerAssignment("generation", "id", ROUTE.lane, ROUTE.lane, ROUTE.operation, ROUTE.lane,
                                    monotonic() + 5, 1024, ROUTE.body_limit, "lease")
        self.request = Request(None, {"content-type": "application/json"}, b"{}", ROUTE)

    def test_selected_index_and_duplicates(self):
        self.assertEqual(dict(ROUTES), {ROUTE.lane: ROUTE})
        self.assertEqual(dict(OPERATIONS), {ROUTE.operation: ROUTE})
        self.assertFalse(FORMATS)
        with patch("lanes.passthrough.import_module", side_effect=AssertionError):
            self.assertIs(route_index().routes[ROUTE.lane], ROUTE)
        for other in (replace(ROUTE, operation="other.stream"), replace(ROUTE, lane="other")):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                build_index([PLUGIN, LanePlugin("other", {}, passthrough_routes=(other,))])

    def test_authentication_precedes_length_and_header_checks(self):
        config = Config("synthetic-local-token")
        headers = {b"host": [config.authority.encode()], b"authorization": [b"Bearer wrong"],
                   b"content-type": [b"application/json"], b"content-length": [b"65"], b"x-test": [b"a", b"b"]}

        def parse():
            return request_head(b"POST /events HTTP/1.1", headers, config, ROUTE)

        with self.assertRaises(ProviderFailure) as failure:
            parse()
        self.assertEqual(failure.exception.code, ErrorCode.UNAUTHORIZED)
        headers[b"authorization"] = [b"Bearer " + config.token.encode()]
        with self.assertRaises(RequestTooLarge):
            parse()
        headers[b"content-length"] = [b"64"]
        with self.assertRaises(WireError):
            parse()
        headers[b"x-test"] = [b"value"]
        headers[b"connection"] = [b"x-test"]
        self.assertEqual(parse()[2:], (64, self.request.headers))

    def test_capacity_and_single_use_claim(self):
        seat = SimpleNamespace(shape="passthrough", preset=SimpleNamespace(id=ROUTE.lane))
        daemon = LaneDaemon(ROUTE.lane, 420, {}, launch=self.fail, snapshot=SimpleNamespace(enabled={"s": seat}),
                            validate=self.fail, maximum_seconds=1800, peer_uid=self.fail, runtime={"concurrency": 2})
        self.assertEqual(len(daemon._supervisor._slots[420]), 2)
        row = dict(uid=420, lane=ROUTE.lane, shape="passthrough", prefix=ROUTE.prefix, concurrency=2,
                   binding=dict(kind="file", name="sample"), credential_shape=API_KEY_SHAPE, cgroup="/fixture")
        resolve = Mock(side_effect=OSError)
        bridge = Bridge([row], None, resolve)
        for lease in ("lease", "other"):
            bridge.transition(420, "control", b"G", replace(self.job, lease=lease))
        for job in (replace(self.job, operation="wrong"), replace(self.job, lease="third")):
            with self.assertRaises(PermissionError):
                bridge.transition(420, "control", b"G", job)
        with self.assertRaises(OSError):
            bridge.transition(420, "key", b"K", self.job)
        with self.assertRaises(PermissionError):
            bridge.transition(420, "key", b"K", self.job)
        resolve.assert_called_once()

    def exchange(self, response, job):
        client, worker = socket.socketpair()
        upstream, peer = socket.socketpair()

        class Connection(HTTPConnection):
            def connect(self):
                self.sock = upstream

        sink = Mock()
        with client, worker, upstream, peer, ThreadPoolExecutor(1) as pool:
            peer.sendall(response)
            peer.shutdown(socket.SHUT_WR)
            task = pool.submit(copy_context().run, run_passthrough_worker, worker, job, upstream_url=ROUTE.endpoint,
                               credentials=lambda _: Credentials("demo-token"), connect=Connection)
            try:
                stream_exchange(client, job, self.request.wire(), Deadline(job.expires_at), sink, ROUTE)
            finally:
                task.result()
            self.assertIn(b"authorization: Bearer demo-token", peer.recv(4096))
        return sink

    def test_upstream_headers_and_stream_limit(self):
        response = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Private: no\r\nContent-Length: 4\r\n\r\ndata"
        sink = self.exchange(response, self.job)
        sink.start.assert_called_once_with(200, {"content-type": "text/event-stream"})
        sink.data.assert_called_once_with(b"data")
        with self.assertRaises(ProviderFailure) as failure:
            self.exchange(response, replace(self.job, response_limit_bytes=3))
        self.assertEqual(failure.exception.code, ErrorCode.UPSTREAM_FAILURE)

    def test_upstream_error_is_redacted(self):
        response = b"HTTP/1.1 429 Busy\r\nRetry-After: 5\r\nContent-Length: 6\r\n\r\nsecret"
        sink = self.exchange(response, self.job)
        sink.start.assert_called_once_with(429, {"retry-after": "5", "content-type": "application/json"})
        sink.data.assert_called_once_with(b'{"error": {"code": "sample_upstream_rate_limited"}}')
