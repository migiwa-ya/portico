"""Exercise timeout isolation with actual HTTPResponse framing over sockets."""

from http.client import HTTPResponse
from io import BytesIO
import json
import socket
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

from portico.broker import Config, LINGERING_LIMIT, LINGERING_RECOVERY
from lanes.api.http_transport import _read_bounded
from presets.openai_compatible.codec import GO_ROUTE
from portico.contracts import Deadline, ErrorCode, ProviderFailure, ProviderResult, SealedRequest, Usage
from portico.public import MODELS_PATH, json_bytes
from tests.http_support import WireTransport
from tests.public_http import (
    Harness, LOCAL, PROMPT, SESSION, SURROGATE, _dial, provider_json, provider_sse, raw_request, read_response,
)


def prompt(text, *, stream=False):
    request = dict(PROMPT, messages=[{"role": "user", "content": text}])
    if stream:
        request.update(stream=True, stream_options={"include_usage": True})
    return request


def message(body):
    return json.loads(body)["messages"][0]["content"][0]["text"]


class HttpTimeoutIsolationTests(unittest.TestCase):
    def wait_for_slot(self, server):
        self.assertTrue(server.slots.acquire(timeout=2))
        server.slots.release()

    def check_isolation(self, h, first_finished):
        deadline = monotonic()
        first = h.http(prompt("first", stream=True))
        self.assertEqual(first, (504, "application/json", b'{"error":{"code":"request_timeout"}}'))
        self.assertLess(monotonic() - deadline, 0.4)
        self.assertEqual(h.events, [])
        # Reading the response body can finish before the handler returns its
        # admission slot in finally. Wait for that handoff, not the stalled I/O.
        self.wait_for_slot(h.server)
        self.assertEqual(h.cli(prompt("second", stream=True)), (
            0, {"status": "ok", "reply": "second", "usage": {"total_tokens": 2},
                "finish_reason": "stop", "error_code": None},
        ))
        self.assertTrue(first_finished.wait(2))
        self.wait_for_slot(h.server)
        self.assertEqual(h.cli(prompt("third"))[1]["reply"], "third")
        self.assertEqual([(event.error_code, event.usage.total_tokens) for event in h.events],
                         [(None, 2), (None, 3)])

    def test_content_length_stall_releases_wire_and_public_slot(self):
        expired = Event()
        finished = Event()
        clock = {}
        seen = []
        transport = WireTransport()
        h = Harness(self, config=Config(LOCAL, session=SESSION, connect_timeout=0.2,
                                        total_timeout=0.2, concurrent=1), transport=transport)

        def sign(request, *_args, **_kwargs):
            request.add_header("Authorization", "Bearer " + SURROGATE + "-" + message(request.data))

        h.resolver.side_effect = sign
        real_send = transport.send

        def observe(request):
            if message(request.body) != "first":
                return real_send(request)
            clock["start"] = monotonic()
            try:
                return real_send(request)
            finally:
                clock["end"] = monotonic()
                expired.set()

        def opener(request, timeout):
            name = message(request.data)
            seen.append((name, request.get_header("Authorization")))
            if name != "first":
                return BytesIO(provider_json(name, usage={"total_tokens": 2 if name == "second" else 3}))

            reader, writer = socket.socketpair()
            reader.settimeout(timeout)
            writer.settimeout(0.1)
            writer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nfirst-")
            incoming = HTTPResponse(reader)
            incoming.begin()
            reader.close()  # HTTPResponse retains the open file.

            def feed():
                try:
                    with writer:
                        sleep(0.48)
                        writer.sendall(b"late-private-reply")
                except OSError:
                    pass
                finally:
                    finished.set()

            Thread(target=feed, daemon=True).start()
            return incoming

        with patch.object(transport, "send", side_effect=observe), patch(
            "lanes.api.http_transport.build_opener", return_value=Mock(open=opener)
        ):
            self.check_isolation(h, finished)
            self.assertTrue(expired.is_set())
            # Verify that the actual upstream reader stopped, not just the public waiter.
            self.assertLess(clock["end"] - clock["start"], 0.36)
        self.assertEqual(seen, [(name, "Bearer " + SURROGATE + "-" + name)
                                for name in ("first", "second", "third")])

    def test_slow_chunk_size_line_obeys_absolute_deadline(self):
        now = 0
        timeouts = []

        class DrippingSocket(socket.socket):
            drip = False

            def settimeout(self, timeout):
                timeouts.append(timeout)
                super().settimeout(timeout)

            def recv_into(self, buffer, *args):
                nonlocal now
                if self.drip:
                    count = super().recv_into(buffer, 1)
                    now += 1
                    return count
                return super().recv_into(buffer, *args)

        first, writer = socket.socketpair()
        with writer, DrippingSocket(fileno=first.detach()) as reader, HTTPResponse(reader) as response:
            writer.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            response.begin()
            reader.drip = True
            writer.sendall(b"00000\r\n\r\n")
            request = SealedRequest(GO_ROUTE, "POST", "https://example.invalid", (), b"", 10, 4096,
                                    Deadline(3))
            with patch("portico.contracts.monotonic", side_effect=lambda: now):
                with self.assertRaises(ProviderFailure) as error:
                    _read_bounded(response, 4096, request)
            self.assertEqual(error.exception.code, ErrorCode.REQUEST_TIMEOUT)
            self.assertEqual(timeouts, [3, 2, 1])
            self.assertEqual(now, 3)

    def check_noncooperative(self, *, stall_port):
        h = Harness(self, config=Config(LOCAL, session=SESSION, connect_timeout=0.15,
                                        total_timeout=0.15, concurrent=1))
        finished = Event()
        actual_port = h.port.call._mock_wraps
        seen = []

        def sign(request, *_args, **_kwargs):
            name = message(request.data)
            if name == "first" and not stall_port:
                sleep(0.5)
            request.add_header("Authorization", "Bearer " + SURROGATE + "-" + name)

        def send(req):
            name = message(req.body)
            seen.append((name, dict(req.headers)["Authorization"]))
            return provider_json(name, usage={"total_tokens": 2 if name == "second" else 3})

        def call(prepared):
            name = prepared.messages[0].content[0].text
            if name != "first":
                if name == "second":
                    self.assertFalse(finished.is_set())
                return actual_port(prepared)
            try:
                if stall_port:
                    sleep(0.5)
                    return ProviderResult(SURROGATE + "-first", "stop", 0, Usage(total_tokens=99))
                return actual_port(prepared)
            finally:
                finished.set()

        h.resolver.side_effect = sign
        h.port.call.side_effect = call
        h.transport.send.side_effect = send
        self.check_isolation(h, finished)
        self.assertEqual(seen, [(name, "Bearer " + SURROGATE + "-" + name) for name in ("second", "third")])
        self.assertEqual(h.resolver.call_count, 2 if stall_port else 3)

    def test_noncooperative_port_cannot_publish_late_result_or_usage(self):
        self.check_noncooperative(stall_port=True)

    def test_noncooperative_resolver_releases_public_slot_without_late_send(self):
        self.check_noncooperative(stall_port=False)

    def test_valid_chunked_reply_keeps_bytes_buffered_with_headers(self):
        transport = WireTransport()
        h = Harness(self, transport=transport)
        body = provider_json("complete chunked reply")
        reader, writer = socket.socketpair()
        with reader, writer:
            chunks = (body[:21], body[21:])
            framed = b"".join(f"{len(part):x}\r\n".encode() + part + b"\r\n" for part in chunks)
            writer.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                           + framed + b"0\r\nX-Synthetic: trailer\r\n\r\n")
            upstream = HTTPResponse(reader)
            upstream.begin()
            with patch("lanes.api.http_transport.build_opener", return_value=Mock(open=Mock(return_value=upstream))):
                self.assertEqual(h.cli()[1]["reply"], "complete chunked reply")

    def test_two_lingering_workers_do_not_consume_public_slots(self):
        h = Harness(self, config=Config(LOCAL, connect_timeout=0.2, total_timeout=0.2, concurrent=1))
        release = Event()
        entered = {name: Event() for name in ("stalled-port", "stalled-resolver")}
        finished = {name: Event() for name in entered}
        sent = []
        actual_port = h.port.call._mock_wraps

        def call(prepared):
            name = prepared.messages[0].content[0].text
            if name not in entered:
                return actual_port(prepared)
            try:
                if name == "stalled-port":
                    entered[name].set()
                    release.wait(3)
                    return ProviderResult(SURROGATE + "-expired", "stop", 0, Usage(total_tokens=99))
                return actual_port(prepared)
            finally:
                finished[name].set()

        def sign(request, *_args, **_kwargs):
            name = message(request.data)
            if name == "stalled-resolver":
                entered[name].set()
                release.wait(3)
            request.add_header("Authorization", "Bearer " + SURROGATE + "-" + name)

        def send(request):
            name = message(request.body)
            sent.append((name, dict(request.headers)["Authorization"]))
            count = {"normal-one": 7, "normal-two": 13, "after": 17}[name]
            return provider_json(name, usage={"total_tokens": count})

        h.port.call.side_effect = call
        h.resolver.side_effect = sign
        h.transport.send.side_effect = send
        try:
            for name in entered:
                with _dial(h.server) as client:
                    client.sendall(raw_request(body=json_bytes(prompt(name))))
                    self.assertTrue(entered[name].wait(1))
                    self.assertEqual(read_response(client)[0], 504)
                    self.assertEqual(client.recv(1), b"")
            for name, count in (("normal-one", 7), ("normal-two", 13)):
                status, _, body = h.http(prompt(name))
                self.assertEqual(status, 200)
                reply = json.loads(body)
                self.assertEqual(reply["choices"][0]["message"]["content"], name)
                self.assertEqual(reply["usage"], {"total_tokens": count})
                self.assertFalse(any(event.is_set() for event in finished.values()))
        finally:
            release.set()
        for event in finished.values():
            self.assertTrue(event.wait(2))
        self.assertEqual(h.cli(prompt("after"))[1]["reply"], "after")
        self.assertEqual(sent, [(name, "Bearer " + SURROGATE + "-" + name)
                                for name in ("normal-one", "normal-two", "after")])
        self.assertEqual([event.usage.total_tokens for event in h.events], [7, 13, 17])

    def test_deadline_shutdown_releases_http_reader_even_without_socket_timeout(self):
        started = Event()
        finished = Event()

        class BlockingSocket(socket.socket):
            reading_body = False

            def settimeout(self, value):
                # Keep recv blocking to isolate the broker's active shutdown path.
                pass

            def recv_into(self, *args, **kwargs):
                if self.reading_body:
                    started.set()
                return super().recv_into(*args, **kwargs)

        transport = WireTransport()
        h = Harness(self, config=Config(LOCAL, connect_timeout=0.2, total_timeout=0.2, concurrent=1),
                    transport=transport)
        original, peer = socket.socketpair()
        reader = BlockingSocket(fileno=original.detach())
        with reader, peer:
            peer.settimeout(1)
            peer.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
            upstream = HTTPResponse(reader)
            upstream.begin()
            reader.reading_body = True
            reader.close()  # Match urllib, which leaves the response file owning the descriptor.
            real_send = transport.send

            def observe(request):
                try:
                    return real_send(request)
                finally:
                    finished.set()

            with patch.object(transport, "send", side_effect=observe), patch(
                "lanes.api.http_transport.build_opener", return_value=Mock(open=Mock(return_value=upstream))
            ):
                with _dial(h.server) as client:
                    client.sendall(raw_request(body=json_bytes(prompt("blocked"))))
                    self.assertTrue(started.wait(1))
                    self.assertEqual(read_response(client), (
                        504, "application/json", b'{"error":{"code":"request_timeout"}}',
                    ))
                    self.assertEqual(client.recv(1), b"")
                self.assertEqual(peer.recv(1), b"")
                self.assertTrue(finished.wait(1))
                self.assertTrue(upstream.closed)
        self.assertEqual(h.events, [])

    def test_chat_backpressure_at_lingering_limit_and_recovery_below_low_water_mark(self):
        h = Harness(self, config=Config(LOCAL, connect_timeout=0.15, total_timeout=0.15, concurrent=1))
        releases = {f"stalled-{index}": Event() for index in range(LINGERING_LIMIT)}
        actual_port = h.port.call._mock_wraps

        def call(prepared):
            release = releases.get(prepared.messages[0].content[0].text)
            if release is not None:
                release.wait(5)
                return ProviderResult("discarded", "stop", 0, Usage(total_tokens=99))
            return actual_port(prepared)

        def wait_for_lingering(count):
            limit = monotonic() + 2
            while monotonic() < limit:
                with h.server.worker_lock:
                    if len(h.server.lingering) == count:
                        return
                sleep(0.005)
            self.fail(f"lingering count did not reach {count}")

        h.port.call.side_effect = call
        busy = (503, "application/json", b'{"error":{"code":"busy"}}')
        try:
            # Response reads can finish before the handler returns its slot.
            # Keep connection admission separate from the lingering worker limit.
            for index, name in enumerate(releases, 1):
                self.assertEqual(h.http(prompt(name))[0], 504)
                self.wait_for_slot(h.server)
                wait_for_lingering(index)
                if index == LINGERING_LIMIT - 1:
                    self.assertEqual(h.http(prompt("healthy below limit"))[0], 200)
                    self.wait_for_slot(h.server)
            before = h.port.call.call_count
            self.assertEqual(h.http(prompt("over limit")), busy)
            self.wait_for_slot(h.server)
            self.assertEqual(h.raw(raw_request("GET", MODELS_PATH))[0], 200)
            self.wait_for_slot(h.server)
            self.assertEqual(h.port.call.call_count, before)

            gates = iter(releases.values())
            for _ in range(LINGERING_LIMIT - LINGERING_RECOVERY):
                next(gates).set()
            wait_for_lingering(LINGERING_RECOVERY)
            self.assertEqual(h.http(prompt("at recovery threshold")), busy)
            self.wait_for_slot(h.server)
            next(gates).set()
            wait_for_lingering(LINGERING_RECOVERY - 1)
            self.assertEqual(h.http(prompt("recovered"))[0], 200)
            self.assertEqual(h.port.call.call_count, before + 1)
            self.assertEqual(len(h.events), 2)
        finally:
            for gate in releases.values():
                gate.set()
            wait_for_lingering(0)

    def test_connection_handler_start_failure_uses_accept_loop_busy_response(self):
        h = Harness(self, config=Config(LOCAL, concurrent=1))
        with patch("portico.broker.socketserver.ThreadingMixIn.process_request",
                   side_effect=RuntimeError("synthetic thread startup failure")):
            self.assertEqual(h.http(), (503, "application/json", b'{"error":{"code":"busy"}}'))
        h.port.call.assert_not_called()
        self.assertEqual(h.http()[0], 200)

    def test_json_null_usage_fails_but_missing_json_and_sse_null_succeed(self):
        h = Harness(self)
        streaming = prompt("request", stream=True)
        failure = (502, "application/json", b'{"error":{"code":"upstream_failure"}}')
        h.transport.send.return_value = provider_json(usage=None)
        self.assertEqual(h.http(), failure)
        self.assertEqual(h.http(streaming), failure)
        for request in (PROMPT, streaming):
            status, result = h.cli(request)
            self.assertEqual((status, result["error_code"], result["usage"]), (1, "upstream_failure", None))

        candidate = json.loads(provider_json(usage=None))
        del candidate["usage"]
        h.transport.send.return_value = json_bytes(candidate)
        self.assertEqual(json.loads(h.http()[2])["usage"], {})
        self.assertIn(b'"usage":{}', h.http(streaming)[2])
        self.assertEqual(h.cli(streaming)[1]["usage"], {})

        h.transport.send.return_value = provider_sse(["reply"]).replace(
            b'"finish_reason":null}]}', b'"finish_reason":null}],"usage":null}', 1
        ).replace(
            b'"completion_tokens":1', b'"completion_tokens":0'
        )
        self.assertEqual(json.loads(h.http()[2])["usage"], {"completion_tokens": 0})
        self.assertIn(b'"usage":{"completion_tokens":0}', h.http(streaming)[2])
        self.assertEqual(h.cli(streaming)[1]["usage"], {"completion_tokens": 0})
