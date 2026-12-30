import base64
from dataclasses import replace
from http.client import HTTPConnection, HTTPResponse
from io import BytesIO, StringIO
import json
import logging
import os
from pathlib import Path
from queue import Queue
import socket
from subprocess import run
from tempfile import TemporaryDirectory
import sys
from threading import Barrier, Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr, redirect_stdout

from portico import broker
from tests import http_support as runtime
from portico import cli
from portico.broker import Broker, Config
from portico.catalog import CatalogError
from tests.registration_support import fixture_snapshot, read_pending_go
from portico.contracts import ErrorCode, ProviderFailure
from presets.openai_compatible.codec import GO_ROUTE
from portico.public import CHAT_PATH, MODELS_PATH, PublicService, json_bytes
from portico.responses import RESPONSES_PATH
from portico.wire import ADDRESS, AUTHORITY, MAX_HEAD_BYTES, SocketIO
from tests.public_http import (
    LOCAL, SURROGATE, SESSION, FIXTURES, SNAPSHOT, CATALOG, PROMPT, ASSISTANT_TOOL_CALL, TOOL_RESULT,
    start_broker, provider_json, provider_sse, _dial, raw_request, read_response, Harness, PublicHttpFixture
)


class PublicHttpTests(PublicHttpFixture, unittest.TestCase):
    def listen(self):
        server = self.h.server
        server.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        server.server_address = ("127.0.0.1", 0)
        try:
            server.server_bind()
        except PermissionError:
            # Exercise the same upload and drain over a socket pair when bind is denied.
            return None
        server.server_activate()
        server.config = replace(server.config, port=server.server_address[1])
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server.server_address

    def test_registered_models_only(self):
        status, content_type, body = self.h.raw(raw_request("GET", MODELS_PATH))
        self.assertEqual((status, content_type), (200, "application/json"))
        listing = json.loads(body)
        self.assertEqual(listing["object"], "list")
        self.assertEqual([model["id"] for model in listing["data"]],
                         [m.id for m in CATALOG.models if m.state == "enabled" and m.selection == "regular"])
        self.no_calls()

    def test_fixed_http_request_targets(self):
        cases = [("POST", MODELS_PATH), ("GET", CHAT_PATH), ("CONNECT", AUTHORITY),
                 ("POST", "http://" + AUTHORITY + CHAT_PATH), ("GET", MODELS_PATH + "?"),
                 ("GET", "//v1/models"), ("GET", "/v1/%6dodels"), ("GET", "/")]
        for method, target in cases:
            with self.subTest(method=method, target=target):
                self.error(self.h.raw(raw_request(method, target)), 400, "invalid_request")
        self.no_calls()

    def test_host_origin_and_duplicate_bearer_rejection(self):
        auth = ("Authorization", "Bearer " + LOCAL)
        host = ("Host", AUTHORITY)
        for headers in ([auth], [("Host", "localhost:18765"), auth], [("Host", "127.0.0.1"), auth],
                        [host, host, auth], [host, auth, ("aUtHoRiZaTiOn", auth[1])],
                        [host, auth, ("Origin", "null")], [host, auth, ("Origin", "")]):
            with self.subTest(headers=headers):
                self.error(self.h.http(headers=headers), 400, "invalid_request")
        self.no_calls()

    def test_wrong_and_missing_bearer_rejected_on_both_routes(self):
        for method, target in [("GET", MODELS_PATH), ("POST", CHAT_PATH)]:
            for extra in ([], [("Authorization", "Basic " + LOCAL)], [("Authorization", "Bearer incorrect-token")]):
                self.error(self.h.raw(raw_request(method, target, headers=[("Host", AUTHORITY), *extra])),
                           401, "unauthorized")
        self.cli_error("unauthorized", env={"PORTICO_LOCAL_TOKEN": "incorrect-local-token"})
        self.cli_error("credential_unavailable", env={})
        self.no_calls()

    def test_framing_rejects_duplicate_length_chunking_and_get_body(self):
        body = json_bytes(PROMPT)
        request = raw_request(body=body)
        for key in (b"Content-Length: 1", b"Transfer-Encoding: chunked",
                    b"Content-Encoding: gzip", b"Content-Type: application/json", b"X-Invalid : name"):
            with self.subTest(key=key):
                self.error(self.h.raw(request.replace(b"\r\n\r\n", b"\r\n" + key + b"\r\n\r\n", 1)),
                           400, "invalid_request")
        self.error(self.h.raw(raw_request("GET", MODELS_PATH).replace(b"\r\n\r\n", b"\r\nContent-Length: 1\r\n\r\n")),
                   400, "invalid_request")
        self.no_calls()

    def test_header_limit_boundary(self):
        prefix = raw_request("GET", MODELS_PATH)[:-2] + b"X-Padding: "
        exactly = prefix + b"a" * (MAX_HEAD_BYTES - len(prefix) - 4) + b"\r\n\r\n"
        self.assertEqual(self.h.raw(exactly)[0], 200)
        self.error(self.h.raw(exactly.replace(b"\r\n\r\n", b"a\r\n\r\n")), 400, "invalid_request")
        self.no_calls()

    def test_body_schema_rejects_unknown_keys_duplicates_invalid_roles_and_extra_json(self):
        for bad in (
            dict(PROMPT, tools="rejected"), dict(PROMPT, reasoning_effort="rejected"),
            b'{"model":"glm-5.3-flash","model":"glm-5.3-flash","messages":[]}',
            b'{"model":"glm-5.3-flash","messages":[{"role":"user","content":"a","content":"b"}]}',
            json_bytes(PROMPT) * 2, b"\xff", b"\xef\xbb\xbf" + json_bytes(PROMPT), b'["bad"]',
            {"messages": PROMPT["messages"]}, dict(PROMPT, messages=[]),
            dict(PROMPT, messages=[{"role": "tool", "content": "bad"}]),
            dict(PROMPT, messages=[{"role": "assistant", "content": "", "tool_calls": []}]),
            dict(PROMPT, messages=[{"role": "user", "content": None}]),
            dict(PROMPT, messages=[{"role": "user", "content": [{"type": "text", "text": "t", "url": "file:///tmp/t"}]}]),
            dict(PROMPT, stream="true"), dict(PROMPT, stream_options={"include_usage": True}),
            dict(PROMPT, stream=True, stream_options={"include_usage": 1}),
            dict(PROMPT, stream=True, stream_options={"include_usage": True, "extra": True}),
        ):
            with self.subTest(body=bad):
                self.error(self.h.http(bad), 400, "invalid_request")
                self.cli_error("invalid_request", bad)
        self.cli_error("invalid_request", extra_args=("--model",))
        self.no_calls()

    def test_unknown_top_level_fields_only_echo_safe_names(self):
        safe = ("url", "proxy", "temperature", "effort", "thinking_budget", "n", "provider", "selection", "a" * 64)
        unsafe = ("Authorization", "baseURL", "baseUrl", "", "a" * 65, "abc\n", "日本語")
        for key in safe + unsafe:
            with self.subTest(key=key):
                bad = dict(PROMPT, **{key: "rejected"})
                message = "Unsupported top-level field"
                if key in safe:
                    message += f" '{key}'"
                self.error(self.h.http(bad), 400, "invalid_request", message=message)
                self.cli_error("invalid_request", bad)
        self.no_calls()
        token = "synthetic_local_token"
        self.h = Harness(self, config=Config(token, session=SESSION))
        headers = [("Host", AUTHORITY), ("Authorization", "Bearer " + token)]
        response = self.h.http(dict(PROMPT, **{token: "rejected"}), headers=headers)
        self.error(response, 400, "invalid_request", message="Unsupported top-level field")
        self.no_calls()

    def test_store_false_does_not_change_the_chat_completions_upstream_body(self):
        self.assertEqual(self.h.http(PROMPT)[0], 200)
        baseline = self.h.transport.send.call_args.args[0].body
        self.assertEqual(self.h.http(dict(PROMPT, store=False))[0], 200)
        upstream = self.h.transport.send.call_args.args[0].body
        self.assertEqual(upstream, baseline)
        self.assertNotIn("store", json.loads(upstream))

    def test_store_rejects_every_value_except_false(self):
        for value in (True, "false", None, 0, 1, [], {}):
            with self.subTest(value=value):
                bad = dict(PROMPT, store=value)
                self.error(self.h.http(bad), 400, "invalid_request",
                           message="Only false is supported for 'store'.")
                self.cli_error("invalid_request", bad)
        self.no_calls()

    def test_unlisted_disabled_and_pending_zero_calls(self):
        catalog = fixture_snapshot(go_only=True, source=read_pending_go).catalog
        catalog = replace(catalog, models=tuple(
            replace(model, state="disabled") if model.id == "qwen4-max" else model for model in catalog.models))
        self.h = Harness(self, catalog=catalog)
        listing = json.loads(self.h.raw(raw_request("GET", MODELS_PATH))[2])
        for model_id in ("qwen4-max", "synthetic-pending", "gemini-3.8-flash", "gemini-pro-latest", "GLM-5.3-FLASH",
                         "not-in-table"):
            self.assertNotIn(model_id, [row["id"] for row in listing["data"]])
            body = dict(PROMPT, model=model_id)
            self.error(self.h.http(body), 400, "unknown_model")
            self.cli_error("unknown_model", body)
        self.no_calls()

    def test_chat_output_token_fields_share_the_same_upstream_limit(self):
        for fields in ({"max_completion_tokens": 512}, {"max_tokens": 512},
                       {"max_tokens": 512, "max_completion_tokens": 512}):
            with self.subTest(fields=fields):
                self.assertEqual(self.h.http(dict(PROMPT, **fields))[0], 200)
                upstream = json.loads(self.h.transport.send.call_args.args[0].body)
                self.assertEqual(upstream["max_tokens"], 512)
                self.assertNotIn("max_completion_tokens", upstream)

    def test_chat_output_token_fields_reject_conflicts_invalid_values_and_seat_limits(self):
        self.error(self.h.http(dict(PROMPT, max_tokens=512, max_completion_tokens=513)),
                   400, "invalid_request")
        self.error(self.h.http(dict(PROMPT, max_tokens=1, max_completion_tokens=True)),
                   400, "invalid_request")
        seat = next(model for model in CATALOG.models if model.id == PROMPT["model"])
        for key in ("max_tokens", "max_completion_tokens"):
            for value in ("512", 512.0, None, 0, -1, True, seat.public_max_tokens_limit + 1):
                with self.subTest(key=key, value=value):
                    self.error(self.h.http(dict(PROMPT, **{key: value})), 400, "invalid_request")
            with self.subTest(key=key, model="qwen4-max"):
                self.error(self.h.http(dict(PROMPT, model="qwen4-max", **{key: 1})),
                           400, "invalid_request")
        self.no_calls()

    def test_opencode_245_stream_with_tools_and_output_limit(self):
        tools = [
            {"type": "function", "function": {
                "name": f"tool_{index}", "description": "Example tool",
                "parameters": {"type": "object", "properties": {}}, "strict": True,
            }}
            for index in range(12)
        ]
        request = dict(PROMPT, max_completion_tokens=32000, stream=True,
                       stream_options={"include_usage": True}, tools=tools)
        self.h.transport.send.return_value = provider_sse(["hello"])
        status, content_type, body = self.h.http(request)
        self.assertEqual((status, content_type), (200, "text/event-stream"))
        frames = body.rstrip().split(b"\n\n")
        self.assertEqual(frames[-1], b"data: [DONE]")
        self.assertEqual(json.loads(frames[-2][6:])["usage"], {"completion_tokens": 1})
        upstream = json.loads(self.h.transport.send.call_args.args[0].body)
        self.assertEqual(upstream["max_tokens"], 32000)
        self.assertEqual(upstream["tools"], tools)

    def test_assistant_reasoning_content_is_discarded(self):
        for history in ([{"role": "assistant", "content": "earlier reply"}],
                        [ASSISTANT_TOOL_CALL, TOOL_RESULT]):
            for reasoning in ("", "discard this thought", None):
                with self.subTest(tool_calls=len(history) == 2, reasoning=reasoning):
                    incoming = [*PROMPT["messages"], dict(history[0], reasoning_content=reasoning),
                                *history[1:]]
                    self.assertEqual(self.h.http(dict(PROMPT, messages=incoming))[0], 200)
                    upstream = json.loads(self.h.transport.send.call_args.args[0].body)
                    self.assertEqual(upstream["messages"][1:], history)
                    for message in upstream["messages"]:
                        self.assertNotIn("reasoning_content", message)

    def test_reasoning_content_rejects_invalid_types_and_roles(self):
        for history in ([{"role": "assistant", "content": "earlier reply"}],
                        [ASSISTANT_TOOL_CALL, TOOL_RESULT]):
            for reasoning in (7, {}, []):
                with self.subTest(tool_calls=len(history) == 2, reasoning=reasoning):
                    messages = [*PROMPT["messages"], dict(history[0], reasoning_content=reasoning),
                                *history[1:]]
                    self.error(self.h.http(dict(PROMPT, messages=messages)), 400, "invalid_request")
        for history in ([{"role": "system", "content": "instruction"}],
                        PROMPT["messages"], [ASSISTANT_TOOL_CALL, TOOL_RESULT]):
            with self.subTest(role=history[-1]["role"]):
                messages = [*history[:-1], dict(history[-1], reasoning_content="")]
                self.error(self.h.http(dict(PROMPT, messages=messages)), 400, "invalid_request")
        self.no_calls()

    def test_opencode_245_deepseek_tool_result_with_empty_reasoning_content(self):
        tools = [{"type": "function", "function": {
            "name": "read", "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                           "required": ["path"]}, "strict": True,
        }}]
        messages = [*PROMPT["messages"], dict(ASSISTANT_TOOL_CALL, reasoning_content=""), TOOL_RESULT]
        request = dict(PROMPT, model="deepseek-v4-pro", messages=messages, max_completion_tokens=32000,
                       stream=True, stream_options={"include_usage": True}, tools=tools)
        self.h.transport.send.return_value = provider_sse(["file summary"])
        status, content_type, body = self.h.http(request)
        self.assertEqual((status, content_type), (200, "text/event-stream"))
        self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
        upstream = json.loads(self.h.transport.send.call_args.args[0].body)
        self.assertEqual(upstream["messages"][1:], [ASSISTANT_TOOL_CALL, TOOL_RESULT])
        self.assertEqual(upstream["max_tokens"], 32000)
        self.assertEqual(upstream["tools"], tools)

    def test_expect_continue(self):
        body = json_bytes(PROMPT)
        headers = [("Host", AUTHORITY), ("Authorization", "Bearer " + LOCAL),
                   ("Expect", "100-CoNtInUe")]
        for eager in (False, True):
            with self.subTest(eager=eager), _dial(self.h.server) as client:
                head = raw_request(body=body, headers=headers)[:-len(body)]
                client.sendall(head + (body if eager else b""))
                with client.makefile("rb", buffering=0) as wire:
                    self.assertEqual(wire.readline(), b"HTTP/1.1 100 Continue\r\n")
                    self.assertEqual(wire.readline(), b"\r\n")
                if not eager:
                    client.sendall(body)
                self.assertEqual(read_response(client)[0], 200)

    def test_expect_early_rejections(self):
        limit = self.h.config.body_limit
        receipts = Queue()
        self.h.server.evidence_sink = receipts.put
        for authorized, expectation, length, status in (
            (False, "100-continue", 1, 401),
            (True, "100-continue", limit + 1, 413),
            (True, "unsupported", 1, 417),
            (True, "100-continue, 100-continue", 1, 417),
            (True, "100-continue", 1, 417),
        ):
            headers = [("Host", AUTHORITY), ("Expect", expectation)]
            if authorized:
                headers.append(("Authorization", "Bearer " + LOCAL))
            if status == 417 and expectation == "100-continue":
                headers.append(("Expect", expectation))
            with self.subTest(status=status, expectation=expectation):
                closed = Event()
                close_request = self.h.server.close_request

                def close_and_signal(request):
                    close_request(request)
                    closed.set()

                with patch.object(self.h.server, "close_request", side_effect=close_and_signal), _dial(self.h.server) as client:
                    head = raw_request(headers=headers).replace(
                        b"Content-Length: 0", f"Content-Length: {length}".encode())
                    client.sendall(head)
                    self.assertTrue(client.recv(64, socket.MSG_PEEK).startswith(f"HTTP/1.1 {status} ".encode()))
                    actual, _, payload = read_response(client)
                    self.assertEqual(actual, status)
                    self.assertEqual(client.recv(1), b"")
                    self.assertTrue(closed.wait(timeout=1), "handler waited for an upload after the final response")
                    receipt = receipts.get(timeout=2)
                    if status == 413:
                        self.assertIn(f"exceeds the {limit}-byte limit", json.loads(payload)["error"]["message"])
                        self.assertEqual(receipt["reason"], "body_limit_exceeded")
                    elif status == 417:
                        self.assertEqual(json.loads(payload)["error"], {
                            "code": "expectation_failed",
                            "message": "Expect value is not supported; only 100-continue is accepted",
                        })
                        self.assertEqual(receipt["reason"], "expect_unsupported")
        self.no_calls()

    def test_expect_on_models_and_http_10(self):
        headers = [("Host", AUTHORITY), ("Authorization", "Bearer " + LOCAL),
                   ("Expect", "100-continue")]
        with _dial(self.h.server) as client:
            client.sendall(raw_request("GET", MODELS_PATH, headers=headers))
            with client.makefile("rb", buffering=0) as wire:
                self.assertEqual(wire.readline(), b"HTTP/1.1 100 Continue\r\n")
                self.assertEqual(wire.readline(), b"\r\n")
            self.assertEqual(read_response(client)[0], 200)
        headers[-1] = ("Expect", "unsupported")
        self.assertEqual(self.h.raw(raw_request(body=json_bytes(PROMPT), headers=headers, version="HTTP/1.0"))[0], 200)

    def test_body_limit_boundary(self):
        raw = json_bytes(PROMPT)
        self.h = Harness(self, config=replace(self.h.config, body_limit=len(raw)))
        message = f"Request body is {len(raw) + 1} bytes and exceeds the {len(raw)}-byte limit"
        self.error(self.h.http(raw + b" "), 413, "invalid_request", message=message)
        details = {"reason": "body_too_large", "limit_bytes": len(raw)}
        self.cli_error("invalid_request", raw + b" ",
                       details=dict(details, body_bytes_at_least=len(raw) + 1))
        self.cli_error("invalid_request", raw + b" ", env={"PORTICO_LOCAL_TOKEN": LOCAL},
                       details=dict(details, body_bytes=len(raw) + 1))
        self.no_calls()
        self.assertEqual(self.h.http(raw)[0], 200)
        self.assertEqual(self.h.cli(raw)[0], 0)

    def test_oversize_content_length_rejects_before_body_and_logs_receipt(self):
        limit = self.h.config.body_limit
        receipts = Queue()
        self.h.server.evidence_sink = receipts.put
        for target in (CHAT_PATH, "/v1/responses"):
            with self.subTest(target=target):
                head = raw_request(target=target).replace(b"Content-Length: 0", f"Content-Length: {limit + 1}".encode())
                with _dial(self.h.server) as client, patch.object(SocketIO, "body") as read_body:
                    client.sendall(head)
                    with HTTPResponse(client) as response:
                        response.begin()
                        self.error((response.status, response.getheader("Content-Type"), response.read()),
                                   413, "invalid_request",
                                   message=f"Request body is {limit + 1} bytes and exceeds the {limit}-byte limit")
                        self.assertEqual(response.getheader("Connection"), "close")
                        request_id = response.getheader("X-Portico-Request-ID")
                    self.assertEqual(client.recv(1), b"")
                    read_body.assert_not_called()
                self.assertEqual(receipts.get(timeout=2), {
                    "id": request_id, "http": 413, "pid": os.getpid(),
                    "provider_result": "no_completion", "reason": "body_limit_exceeded",
                })
        self.no_calls()

    def test_oversize_upload_finishes_writing_before_reading_413(self):
        limit = 64 * 1024
        self.h = Harness(self, config=replace(self.h.config, body_limit=limit))
        address = self.listen()

        def connect():
            if address is not None:
                return socket.create_connection(address, timeout=3)
            client = _dial(self.h.server)
            client.settimeout(3)
            return client

        body = b"x" * (4 * 1024 * 1024)
        headers = [("Host", self.h.server.config.authority), ("Authorization", "Bearer " + LOCAL)]
        message = f"Request body is {len(body)} bytes and exceeds the {limit}-byte limit"
        for target, request_headers, status, code in (
            (CHAT_PATH, headers, 413, "invalid_request"),
            ("/v1/responses", headers, 413, "invalid_request"),
            (CHAT_PATH, headers[:1], 401, "unauthorized"),
        ):
            with self.subTest(target=target, status=status), connect() as client:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024)
                result = Queue()
                request = raw_request(target=target, body=body, headers=request_headers)

                def upload():
                    try:
                        client.sendall(request)
                    except OSError as error:
                        result.put(error)
                    else:
                        result.put(None)

                writer = Thread(target=upload, daemon=True)
                writer.start()
                writer.join(4)
                self.assertFalse(writer.is_alive())
                self.assertIsNone(result.get_nowait())
                self.error(read_response(client), status, code, message=message if status == 413 else None)
                self.assertEqual(client.recv(1), b"")

        client = HTTPConnection(*(address or self.h.server.config.address), timeout=3)
        self.addCleanup(client.close)
        if address is None:
            client.sock = connect()
        else:
            client.connect()
        client.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32 * 1024)
        client.request("POST", CHAT_PATH, body, dict([*headers, ("Content-Type", "application/json")]))
        with client.getresponse() as response:
            self.error((response.status, response.getheader("Content-Type"), response.read()),
                       413, "invalid_request", message=message)
        self.no_calls()

    def test_rejected_upload_closes_at_the_earlier_deadline_despite_progress(self):
        for drain_seconds, total_timeout in ((0.35, 3), (3, 0.35)):
            with self.subTest(drain_seconds=drain_seconds, total_timeout=total_timeout):
                self.h = Harness(self, config=replace(self.h.config, body_limit=1, connect_timeout=0.25,
                                                     total_timeout=total_timeout))
                closed = Event()
                close_request = self.h.server.close_request

                def close(request):
                    close_request(request)
                    closed.set()

                with patch.object(broker, "REJECTED_BODY_SECONDS", drain_seconds), patch.object(
                    self.h.server, "close_request", side_effect=close
                ), _dial(self.h.server) as client:
                    client.sendall(raw_request().replace(b"Content-Length: 0", b"Content-Length: 4096"))
                    self.error(read_response(client), 413, "invalid_request",
                               message="Request body is 4096 bytes and exceeds the 1-byte limit")
                    self.assertEqual(client.recv(1), b"")
                    self.assertFalse(closed.is_set())
                    stop_at = monotonic() + 1.5
                    while monotonic() < stop_at and not closed.wait(0.03):
                        try:
                            client.sendall(b"x")
                        except ConnectionError:
                            break
                    self.assertTrue(closed.wait(0.1))
                self.no_calls()

    def test_rejected_uploads_have_separate_capacity_and_stop_at_content_length(self):
        with patch.object(broker, "LINGERING_LIMIT", 1):
            self.h = Harness(self, config=replace(self.h.config, body_limit=1, concurrent=1))
        closed = Queue()
        close_request = self.h.server.close_request

        def close(request):
            close_request(request)
            closed.put(request)

        head = raw_request().replace(b"Content-Length: 0", b"Content-Length: 4")
        with patch.object(self.h.server, "close_request", side_effect=close), _dial(self.h.server) as first:
            first.sendall(head)
            self.assertEqual(read_response(first)[0], 413)
            self.assertEqual(first.recv(1), b"")
            self.assertTrue(closed.empty())
            with _dial(self.h.server) as rejected:
                rejected.sendall(head)
                self.assertEqual(read_response(rejected)[0], 413)
                closed.get(timeout=1)
            self.assertEqual(self.h.raw(raw_request("GET", MODELS_PATH))[0], 200)
            closed.get(timeout=1)
            self.assertTrue(closed.empty())
            first.sendall(b"xxxx")
            closed.get(timeout=1)
        self.no_calls()

    def test_default_image_limit_accepts_four_mib_and_rejects_one_more_byte(self):
        limit = 4 * 1024 * 1024
        self.assertEqual(self.h.config.image_limit, limit)
        for size, status in ((limit, 200), (limit + 1, 400)):
            with self.subTest(size=size):
                png = b"\x89PNG\r\n\x1a\n".ljust(size, b"X")
                url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}]
                response = self.h.http(dict(PROMPT, messages=messages))
                if status == 400:
                    self.error(response, status, "invalid_request",
                               message=f"Decoded image is {size} bytes and exceeds the {limit}-byte limit for 'image_url'")
                else:
                    self.assertEqual(response[0], status)
        self.assertEqual(self.h.transport.send.call_count, 1)

    def test_image_limit_mime_and_role(self):
        png = (FIXTURES / "pixel.png").read_bytes()
        jpeg = (FIXTURES / "pixel.jpg").read_bytes()
        self.h = Harness(self, config=replace(self.h.config, image_limit=len(png)))

        def image(media, data):
            return {"type": "image_url",
                    "image_url": {"url": "data:" + media + ";base64," + base64.b64encode(data).decode()}}

        def payload(*blocks, model="glm-5.3-flash", role="user"):
            return {"model": model, "messages": [{"role": role, "content": list(blocks)}]}

        receipts = Queue()
        self.h.server.evidence_sink = receipts.put
        for body, reason, message in (
            (payload(image("image/jpeg", png)), "image_signature_mismatch",
             "Image signature does not match MIME type for 'image_url'"),
            (payload(image("image/png", png + b"x")), "image_limit_exceeded",
             f"Decoded image is {len(png) + 1} bytes and exceeds the {len(png)}-byte limit for 'image_url'"),
            (payload(image("image/png", png), model="glm-5.3"), "image_mime_unsupported",
             "Unsupported image MIME type for 'image_url'"),
            (payload({"type": "image_url", "image_url": {"url": "data:image/png;base64,++++?"}}),
             "image_base64_invalid", "Invalid image Base64 for 'image_url'"),
        ):
            with self.subTest(reason=reason):
                self.error(self.h.http(body), 400, "invalid_request", message=message)
                self.cli_error("invalid_request", body)
                for _ in range(2):
                    receipt = receipts.get(timeout=2)
                    self.assertTrue(receipt.pop("id").startswith("chatcmpl-"))
                    self.assertEqual(receipt, {"http": 400, "pid": os.getpid(),
                                               "provider_result": "no_completion", "reason": reason})
        for body in (payload(image("image/png", png), role="system"),
                     payload({"type": "image_url", "image_url": {"url": "https://example.invalid/image"}}),
                     payload({"type": "image_url", "image_url": {"url": "file:///tmp/image"}})):
            self.error(self.h.http(body), 400, "invalid_request")
            self.cli_error("invalid_request", body)
        self.no_calls()
        config = self.h.config
        for mime, data in (("image/png", png), ("image/jpeg", jpeg)):
            self.h = Harness(self, config=replace(config, image_limit=len(data)))
            block = image(mime, data)
            body = payload(block, block, {"type": "text", "text": "caption"})
            body["messages"].extend([{"role": "assistant", "content": "Previous reply"},
                                     {"role": "user", "content": [block]}])
            self.assertEqual(self.h.http(body)[0], 200)
            upstream = json.loads(self.h.transport.send.call_args.args[0].body)
            self.assertEqual(upstream["messages"], body["messages"])
            self.assertEqual(self.h.cli(body)[0], 0)
            size = len(json_bytes(body))
            self.h = Harness(self, config=replace(self.h.config, body_limit=size - 1))
            self.error(self.h.http(body), 413, "invalid_request",
                       message=f"Request body is {size} bytes and exceeds the {size - 1}-byte limit")
            self.no_calls()

    def test_image_framing_checks_signature_without_decoding_pixels(self):
        for mime, signature in (("png", b"\x89PNG\r\n\x1a\n"), ("jpeg", b"\xff\xd8\xff")):
            for data, status in ((signature[:-1], 400), (signature, 200)):
                url = f"data:image/{mime};base64," + base64.b64encode(data).decode()
                messages = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}]
                self.assertEqual(self.h.http(dict(PROMPT, messages=messages))[0], status)

    def test_json_sse_and_cli_normalize_the_same_result(self):
        expected_usage = {
            "prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
            "completion_tokens_details": {"reasoning_tokens": 0}, "prompt_tokens_details": {"cached_tokens": 0}, "cost": 4,
        }
        _, _, response = self.h.http()
        data = json.loads(response)
        self.assertEqual(data["object"], "chat.completion")
        self.assertGreater(data["created"], 0)
        self.assertEqual(data["choices"], [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                                            "finish_reason": "stop"}])
        self.assertEqual(data["usage"], expected_usage)
        expected_cli = (0, {"status": "ok", "error_code": None, "reply": "hello",
                            "finish_reason": "stop", "usage": expected_usage})
        self.assertEqual(self.h.cli(), expected_cli)
        stream = dict(PROMPT, stream=True, stream_options={"include_usage": True})
        status, content_type, body = self.h.http(stream)
        self.assertEqual((status, content_type), (200, "text/event-stream"))
        self.assertNotIn(b"private thought", body)
        self.assertNotIn(b"opencode", body)
        frames = body.rstrip().split(b"\n\n")
        self.assertEqual(frames[-1], b"data: [DONE]")
        delta, end, usage = (json.loads(frame[6:]) for frame in frames[:-1])
        self.assertEqual(delta["choices"], [{"index": 0, "delta": {"role": "assistant", "content": "hello"},
                                             "finish_reason": None}])
        self.assertEqual(end["choices"], [{"index": 0, "delta": {}, "finish_reason": "stop"}])
        self.assertEqual((usage["choices"], usage["usage"]), ([], expected_usage))
        self.assertEqual(self.h.cli(stream), expected_cli)
        self.assertIsNone(self.h.cli(dict(stream, stream_options={"include_usage": False}))[1]["usage"])

    def test_unavailable_resolver_and_upstream_fixed_errors(self):
        self.h.resolver.side_effect = RuntimeError("raw secret: " + SURROGATE)
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            self.error(self.h.http(), 503, "credential_unavailable")
            self.cli_error("credential_unavailable")
        self.h.transport.send.assert_not_called()
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.h.resolver.side_effect = self.h._resolve
        for upstream_status in (401, 403):
            self.h.transport.send.side_effect = ProviderFailure(ErrorCode.UNAUTHORIZED, upstream_status)
            self.error(self.h.http(), 401, "unauthorized")
            self.cli_error("unauthorized")
        self.h.transport.send.side_effect = ConnectionResetError("raw secret: " + SURROGATE)
        self.error(self.h.http(), 502, "upstream_failure")

    def test_credentials_never_reach_public_output_or_logs(self):
        with redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out:
            for secret in (LOCAL, SURROGATE):
                for text in (secret, secret.encode("utf-16-le").decode("utf-8"),
                             base64.b64encode(secret.encode()).decode(),
                             base64.b64encode(secret.encode("utf-16-le")).decode()):
                    for response in (provider_json(text), provider_sse([text[:7], text[7:]])):
                        self.h.transport.send.return_value = response
                        self.error(self.h.http(dict(PROMPT, stream=True)), 502, "upstream_failure")
                        self.cli_error("upstream_failure")
            self.h.transport.send.return_value = provider_json(finish=SURROGATE)
            self.error(self.h.http(), 502, "upstream_failure")
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        self.assertTrue(all(event.error_code == ErrorCode.UPSTREAM_FAILURE for event in self.h.events))

    def test_canaries_absent_from_wire_logs_events_files_and_process_boundary(self):
        logs = StringIO()
        handler = logging.StreamHandler(logs)
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        with TemporaryDirectory() as directory, patch("subprocess.Popen") as child:
            original = os.getcwd()
            try:
                os.chdir(directory)
                self.h.transport.send.return_value = provider_sse([SURROGATE[:7], SURROGATE[7:]])
                with _dial(self.h.server) as client:
                    client.sendall(raw_request(body=json_bytes(dict(PROMPT, stream=True))))
                    wire = b"".join(iter(lambda: client.recv(4096), b""))
                self.cli_error("upstream_failure", dict(PROMPT, stream=True))
                files = {path.relative_to(directory).as_posix(): path.read_bytes()
                         for path in Path(directory).rglob("*") if path.is_file()}
            finally:
                os.chdir(original)
        self.assertIn(b"502 Bad Gateway", wire)
        child.assert_not_called()
        self.assertEqual(files, {})
        for token in (LOCAL, SURROGATE):
            for encoding in ("utf-8", "utf-16-le"):
                for marker in (token.encode(encoding), base64.b64encode(token.encode(encoding))):
                    for observed in (wire, logs.getvalue().encode(), repr(self.h.events).encode()):
                        self.assertNotIn(marker, observed)
        self.assertEqual(logs.getvalue(), "")

    def test_upstream_wire_size_boundary(self):
        for stream, raw in ((False, provider_json()), (True, provider_sse(["hello"]))):
            with self.subTest(stream=stream):
                request = dict(PROMPT, stream=stream)
                self.h = Harness(self, config=replace(self.h.config, upstream_limit=len(raw)))
                self.h.transport.send.return_value = raw
                media_type = "text/event-stream" if stream else "application/json"
                self.assertEqual(self.h.http(request)[:2], (200, media_type))
                self.assertEqual(self.h.cli(request)[0], 0)
                self.h.transport.send.return_value = raw + b" "
                self.error(self.h.http(request), 502, "response_too_large")
                self.cli_error("response_too_large", request)

    def test_output_boundary_including_sse_envelope(self):
        stream = dict(PROMPT, stream=True, stream_options={"include_usage": True})
        self.h.transport.send.return_value = provider_json("界" * 300)
        body_limit = len(self.h.http(stream)[2])
        self.h = Harness(self, config=replace(self.h.config, output_limit=body_limit))
        self.h.transport.send.return_value = provider_json("界" * 300)
        self.assertEqual(len(self.h.http(stream)[2]), body_limit)
        self.h.transport.send.return_value = provider_json("界" * 301)
        self.error(self.h.http(stream), 502, "upstream_failure")

    def test_disconnect_while_reading_does_not_call_provider(self):
        full = raw_request(body=json_bytes(PROMPT))
        with _dial(self.h.server) as client:
            client.sendall(full[:-4])
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(client.recv(1), b"")
        self.no_calls()

    def test_disconnect_while_waiting_closes_lane_and_releases_capacity(self):
        cases = (
            (CHAT_PATH, PROMPT, False),
            (CHAT_PATH, dict(PROMPT, stream=True), True),
            (RESPONSES_PATH, {"model": PROMPT["model"], "input": "hello"}, False),
        )
        for target, payload, half_close in cases:
            with self.subTest(target=target, stream=payload.get("stream", False)):
                h = Harness(self, config=replace(self.h.config, total_timeout=10, concurrent=1))
                ready = Event()
                receipts = Queue()
                h.server.evidence_sink = receipts.put

                gateway, lane = socket.socketpair()
                with gateway, lane, _dial(h.server) as client:
                    lane.settimeout(1)

                    def send(request):
                        if h.transport.send.call_count == 1:
                            with request.deadline.interrupt_with(lambda: gateway.shutdown(socket.SHUT_RDWR)):
                                ready.set()
                                gateway.recv(1)
                        return provider_json()

                    h.transport.send.side_effect = send
                    client.sendall(raw_request(target=target, body=json_bytes(payload)))
                    self.assertTrue(ready.wait(1))
                    if half_close:
                        client.shutdown(socket.SHUT_WR)
                    else:
                        client.close()
                    self.assertEqual(lane.recv(1), b"")
                    if half_close:
                        self.assertEqual(client.recv(1), b"")
                    h.server.wait_for_requests(1)
                    receipt = receipts.get(timeout=1)
                    self.assertEqual(receipt["provider_result"], "client_disconnected")
                    self.assertIsNone(receipt["http"])
                    self.assertEqual(h.events, [])
                    self.assertEqual(h.raw(raw_request(target=target, body=json_bytes(payload)))[0], 200)

    def test_silent_clients_do_not_hold_authenticated_capacity(self):
        self.h = Harness(self, config=replace(self.h.config, concurrent=1))
        with _dial(self.h.server) as silent:
            silent.sendall(b"POST /v1/chat/completions HTTP/1.1\r\n")
            self.assertEqual(self.h.http()[0], 200)
            silent.settimeout(2.8)
            self.error(read_response(silent), 504, "request_timeout")

    def test_authenticated_upload_keeps_its_slot_until_completion(self):
        self.h = Harness(self, config=replace(self.h.config, concurrent=1))
        with _dial(self.h.server) as uploading:
            body = json_bytes(PROMPT)
            head = raw_request(body=body).split(b"\r\n\r\n")[0]
            uploading.sendall(head + b"\r\nExpect: 100-continue\r\n\r\n")
            self.assertEqual(uploading.recv(1024), b"HTTP/1.1 100 Continue\r\n\r\n")
            self.error(self.h.http(), 503, "busy")
            self.error(self.h.http(headers=[("Host", self.h.config.authority)]), 401, "unauthorized")
            uploading.sendall(body)
            self.assertEqual(read_response(uploading)[0], 200)

    def test_ingress_deadline_covers_slow_header_progress(self):
        self.h = Harness(self, config=replace(self.h.config, connect_timeout=0.12, total_timeout=1))
        with _dial(self.h.server) as client:
            for part in (b"POST ", b"/v1/", b"chat/"):
                try:
                    client.sendall(part)
                except BrokenPipeError:
                    break
                sleep(0.045)
            self.error(read_response(client), 504, "request_timeout")
        self.no_calls()

    def test_ingress_deadline_rejects_incomplete_body_without_provider(self):
        self.h = Harness(self, config=replace(self.h.config, connect_timeout=0.05, total_timeout=1))
        request = raw_request(body=json_bytes(PROMPT))
        with _dial(self.h.server) as client:
            client.sendall(request[:-1])
            self.error(read_response(client), 504, "request_timeout")
        self.no_calls()

    def test_total_deadline_releases_capacity_without_external_signal(self):
        self.h = Harness(self, config=replace(self.h.config, connect_timeout=0.15, total_timeout=0.15, concurrent=1))

        def send(request):
            if self.h.transport.send.call_count == 1:
                Event().wait(request.deadline.remaining())
                request.deadline.remaining()
            return provider_json()

        self.h.transport.send.side_effect = send
        with _dial(self.h.server) as client:
            client.sendall(raw_request(body=json_bytes(dict(PROMPT, stream=True))))
            self.error(read_response(client), 504, "request_timeout")
            self.assertEqual(client.recv(1), b"")
        self.assertEqual(self.h.http()[0], 200)
        self.assertEqual([event.error_code for event in self.h.events], [None])

    def test_parallel_requests_keep_messages_credentials_and_results_separate(self):
        barrier = Barrier(2, timeout=1)
        self.h = Harness(self, config=replace(self.h.config, concurrent=2))

        keys = {"alpha": SURROGATE + "-first", "beta": SURROGATE + "-second"}

        def resolve(request, *_args, **_kwargs):
            text = json.loads(request.data)["messages"][0]["content"][0]["text"]
            request.add_header("Authorization", "Bearer " + keys[text])
            barrier.wait()

        def send(sealed):
            text = json.loads(sealed.body)["messages"][0]["content"][0]["text"]
            self.assertEqual(dict(sealed.headers)["Authorization"], "Bearer " + keys[text])
            return provider_json(text)

        self.h.resolver.side_effect = resolve
        self.h.transport.send.side_effect = send
        with _dial(self.h.server) as first, _dial(self.h.server) as second:
            for client, text in ((first, "alpha"), (second, "beta")):
                body = json_bytes(dict(PROMPT, messages=[{"role": "user", "content": text}]))
                client.sendall(raw_request(body=body))
            one, two = (json.loads(read_response(client)[2]) for client in (first, second))
        self.assertEqual([data["choices"][0]["message"]["content"] for data in (one, two)], ["alpha", "beta"])
        self.assertNotEqual(one["id"], two["id"])
        self.assertEqual(self.h.resolver.call_count, 2)
        self.assertIsNot(self.h.resolver.call_args_list[0].args[0], self.h.resolver.call_args_list[1].args[0])

    def test_cli_connection_failure_no_upstream_fallback(self):
        attempt = ConnectionRefusedError("raw error " + SURROGATE)
        stdout = BytesIO()
        with patch("portico.cli.socket.create_connection", side_effect=attempt) as connect:
            rc = cli.run([], BytesIO(json_bytes(PROMPT)), stdout, {"PORTICO_LOCAL_TOKEN": LOCAL})
        self.assertEqual((rc, json.loads(stdout.getvalue())["error_code"]), (1, "upstream_failure"))
        connect.assert_called_once_with(ADDRESS, self.h.config.connect_timeout)
        self.no_calls()

    def test_cli_dial_timeout_is_fixed_and_never_retried(self):
        stdout = BytesIO()
        with patch("portico.cli.socket.create_connection", side_effect=socket.timeout("raw")) as connect:
            rc = cli.run([], BytesIO(json_bytes(PROMPT)), stdout, {"PORTICO_LOCAL_TOKEN": LOCAL})
        self.assertEqual((rc, json.loads(stdout.getvalue())["error_code"]), (1, "request_timeout"))
        connect.assert_called_once()
        self.no_calls()

    def test_cli_subprocess_single_fixed_error_has_no_stderr(self):
        command = [sys.executable, "-B", "-m", "portico.cli", "--extra"]
        env = {"PYTHONPATH": str(FIXTURES.parent.parent)}
        for token in (LOCAL, SURROGATE):
            self.assertNotIn(token, repr((command, env)))
        result = run(command, input=json_bytes(PROMPT), env=env, capture_output=True, check=False)
        self.assertEqual((result.returncode, result.stderr), (1, b""))
        self.assertEqual(result.stdout.count(b"\n"), 1)
        self.assertEqual(json.loads(result.stdout)["error_code"], "invalid_request")

    def test_startup_calls_fixed_bind_only_after_validation(self):
        environment = {"PORTICO_LOCAL_TOKEN": LOCAL}
        with patch("portico.broker.Broker") as start, patch.object(os, "environ", environment), patch.object(
            runtime, "source_snapshot", return_value=SNAPSHOT
        ) as snapshot, redirect_stderr(StringIO()) as err:
            self.assertEqual(start_broker(), 0, err.getvalue())
            snapshot.assert_called_once_with()
            start.assert_called_once()
            config, service = start.call_args.args
            self.assertEqual(config.token, LOCAL)
            self.assertEqual(service.routes[GO_ROUTE].timeout, config.total_timeout)
            self.assertEqual(service.chat(json_bytes(PROMPT), monotonic() + 1).status, 200)

        with patch("portico.broker.Broker") as start, patch.object(os, "environ", environment):
            with patch.object(runtime, "source_snapshot", side_effect=CatalogError("unsupported schema")):
                with redirect_stderr(StringIO()) as err:
                    self.assertEqual(start_broker(), 2)
            self.assertEqual(err.getvalue(), "invalid_request\n")
            start.assert_not_called()

        with patch.object(Broker, "server_bind") as bind, patch.object(Broker, "server_activate"):
            with Broker(self.h.config, self.h.service) as real:
                self.assertEqual(real.server_address, ("127.0.0.1", 18765))
            bind.assert_called_once()

        with patch.dict(os.environ, environment, clear=True), patch.object(
            Broker, "server_bind", side_effect=OSError("private endpoint")
        ), redirect_stderr(StringIO()) as log:
            self.assertEqual(start_broker(), 1)
            self.assertEqual(log.getvalue(), "listen_failed\n")

        with patch.dict(os.environ, environment, clear=True), patch.object(
            Broker, "server_bind"
        ), patch.object(Broker, "server_activate"), patch.object(
            Broker, "serve_forever", autospec=True
        ) as serve, redirect_stderr(StringIO()) as log:
            self.assertEqual(start_broker(), 0)
            self.assertEqual(log.getvalue(), f"portico broker ready address={AUTHORITY}\n")
            self.assertEqual(serve.call_args.args[0].server_address, ADDRESS)

    def test_invalid_configuration_stops_before_listener_and_upstream(self):
        for overrides in ({"PORTICO_SESSION": LOCAL}, {"PORTICO_TOTAL_TIMEOUT": "1e20"},
                          {"PORTICO_CONNECT_TIMEOUT": "0.0009"}, {"PORTICO_TOTAL_TIMEOUT": "600.001"}):
            with self.subTest(overrides=overrides), patch.dict(
                os.environ, {"PORTICO_LOCAL_TOKEN": LOCAL, **overrides}, clear=True
            ):
                with patch.object(broker, "Broker") as listener, patch.object(
                    runtime, "build_routes", return_value=({}, {})
                ) as adapter, redirect_stderr(StringIO()) as stderr:
                    self.assertEqual(start_broker(), 2)
                self.assertEqual(stderr.getvalue(), "invalid_request\n")
                listener.assert_not_called()
                adapter.assert_not_called()
                self.no_calls()
        self.assertEqual(Config(LOCAL, connect_timeout=0.001, total_timeout=600).total_timeout, 600)

    def test_broker_concurrency_default_and_override(self):
        env = {"PORTICO_LOCAL_TOKEN": LOCAL}
        self.assertEqual(Config(LOCAL).concurrent, 24)
        self.assertEqual(Config.from_env(env).concurrent, 24)
        self.assertEqual(Config.from_env(dict(env, PORTICO_CONCURRENT="31")).concurrent, 31)

    def test_startup_validates_limits_and_route_registry(self):
        for key, val in (("PORTICO_CONCURRENT", "0"), ("PORTICO_TOTAL_TIMEOUT", "nan"),
                         ("PORTICO_OUTPUT_LIMIT", "-1"), ("PORTICO_CONNECT_TIMEOUT", "61"),
                         ("PORTICO_SESSION", "bad\r\nheader")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                runtime.config_from_env({"PORTICO_LOCAL_TOKEN": LOCAL, key: val})
        with self.assertRaises(CatalogError):
            PublicService(CATALOG, {}, session=SESSION, image_limit=128,
                          output_limit=1024, local_token=LOCAL)
