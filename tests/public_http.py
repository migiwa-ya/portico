from http.client import HTTPResponse
from io import BytesIO
import json
from pathlib import Path
import socket
from unittest.mock import Mock, patch

from portico import broker
from tests import http_support as runtime
from portico import cli
from portico.broker import Broker, Config
from tests.registration_support import fixture_snapshot
from portico.public import CHAT_PATH, PublicService, json_bytes
from tests.http_support import SyntheticAuth
from portico.wire import ADDRESS, AUTHORITY


LOCAL = "portico-local-token-canary-43"
SURROGATE = "hsurr:portico-synthetic-token"
SESSION = "fixture-session"
FIXTURES = Path(__file__).parent / "fixtures"
SNAPSHOT = fixture_snapshot(go_only=True)
CATALOG = SNAPSHOT.catalog
PROMPT = {"model": "glm-5.3-flash", "messages": [{"role": "user", "content": "hello https://example.invalid"}]}
ASSISTANT_TOOL_CALL = {
    "role": "assistant", "content": None, "tool_calls": [
        {"id": "call_read", "type": "function",
         "function": {"name": "read", "arguments": '{"path":"README.md"}'}},
    ],
}
TOOL_RESULT = {"role": "tool", "tool_call_id": "call_read", "content": "file contents"}
NO_USAGE = object()


def start_broker():
    return broker.main([], service_factory=runtime.build_service, config_factory=runtime.config_from_env)


def provider_json(reply="hello", finish="stop", usage=NO_USAGE):
    if usage is NO_USAGE:
        usage = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3,
                 "completion_tokens_details": {"reasoning_tokens": 0},
                 "opencode": {"list_cost": 4, "tokens": {"cache_read": 0}}}
    return json_bytes({
        "choices": [{"message": {"content": reply, "reasoning_content": "private thought"},
                     "finish_reason": finish}],
        "usage": usage,
    })


def provider_sse(parts, finish="stop", *, terminal=True):
    frames = [{"choices": [{"delta": {"content": text}, "finish_reason": None}]}
              for text in parts]
    frames.append({"choices": [{"delta": {"reasoning_content": "private thought"}, "finish_reason": finish}]})
    frames.append({"choices": [], "usage": {"completion_tokens": 1}})
    contents = b"".join(b"data: " + json_bytes(frame) + b"\n\n" for frame in frames)
    return contents + (b"data: [DONE]\n\n" if terminal else b"")


def _dial(server):
    client, accepted = socket.socketpair()
    client.settimeout(2)
    server.process_request(accepted, ("127.0.0.1", 50123))
    return client


def raw_request(method="POST", target=CHAT_PATH, *, body=b"", headers=None, version="HTTP/1.1"):
    if headers is None:
        headers = [("Host", AUTHORITY), ("Authorization", "Bearer " + LOCAL)]
    if method == "POST":
        headers = [*headers, ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
    lead = f"{method} {target} {version}\r\n".encode("ascii")
    return lead + b"".join(f"{key}: {value}\r\n".encode("ascii") for key, value in headers) + b"\r\n" + body


def read_response(client):
    with HTTPResponse(client) as response:
        response.begin()
        return response.status, response.getheader("Content-Type"), response.read()


class Harness:
    def __init__(self, test, *, config=None, catalog=None, routes=None, transport=None):
        self.config = config or Config(LOCAL, session=SESSION)
        self.events = []
        self.resolver = Mock(side_effect=self._resolve)
        self.transport = transport
        if self.transport is None:
            self.transport = Mock()
            self.transport.send.return_value = provider_json()
        preset = SNAPSHOT.seats[PROMPT["model"]].preset
        auth = SyntheticAuth(self.transport, self.resolver, SNAPSHOT)
        self.port = Mock(wraps=preset.codec(auth, timeout=self.config.total_timeout,
                                          response_limit=self.config.upstream_limit,
                                          output_limit=self.config.output_limit,
                                          snapshot=SNAPSHOT, planner=None, egress=None, preset=preset))
        from presets.openai_compatible.codec import GO_ROUTE
        routes = {GO_ROUTE: self.port, **(routes or {})}
        self.service = PublicService(catalog or CATALOG, routes, session=self.config.session,
                                     image_limit=self.config.image_limit, output_limit=self.config.output_limit,
                                     local_token=self.config.token, usage_sink=self.events.append,
                                     presets={GO_ROUTE: preset.chat})
        self.server = Broker(self.config, self.service, bind_and_activate=False)
        test.addCleanup(self.server.server_close)

    @staticmethod
    def _resolve(request, *_args, **_kwargs):
        request.add_header("Authorization", "Bearer " + SURROGATE)

    def http(self, body=PROMPT, *, headers=None):
        if not isinstance(body, bytes):
            body = json_bytes(body)
        return self.raw(raw_request(body=body, headers=headers))

    def raw(self, request):
        with _dial(self.server) as client:
            try:
                client.sendall(request)
            except BrokenPipeError:
                # The broker can close once it has enough bytes to reject the request.
                pass
            return read_response(client)

    def cli(self, body=PROMPT, *, extra_args=(), env=None):
        if not isinstance(body, bytes):
            body = json_bytes(body)
        stdout = BytesIO()

        def connect(address, timeout):
            if address != ADDRESS or not 0 < timeout <= self.config.connect_timeout:
                raise AssertionError("CLI used the wrong address or connect deadline")
            return _dial(self.server)

        with patch("portico.cli.socket.create_connection", side_effect=connect):
            status = cli.run(extra_args, BytesIO(body), stdout, env if env is not None else {
                "PORTICO_LOCAL_TOKEN": self.config.token,
                "PORTICO_BODY_LIMIT": str(self.config.body_limit),
                "PORTICO_OUTPUT_LIMIT": str(self.config.output_limit),
                "PORTICO_CONNECT_TIMEOUT": str(self.config.connect_timeout),
                "PORTICO_TOTAL_TIMEOUT": str(self.config.total_timeout),
            })
        if stdout.getvalue().count(b"\n") != 1:
            raise AssertionError("CLI did not emit exactly one JSON line")
        return status, json.loads(stdout.getvalue())


class PublicHttpFixture:
    def setUp(self):
        self.h = Harness(self)

    def error(self, response, status, code, *, message=None):
        error = {"code": code}
        if message is not None:
            error["message"] = message
        self.assertEqual(response, (status, "application/json", json_bytes({"error": error})))

    def cli_error(self, code, body=PROMPT, *, details=None, **kwargs):
        expected = {"status": "error", "reply": None, "usage": None, "finish_reason": None, "error_code": code}
        if details is not None:
            expected["error_details"] = details
        self.assertEqual(self.h.cli(body, **kwargs), (1, expected))

    def no_calls(self):
        self.h.port.call.assert_not_called()
        self.h.resolver.assert_not_called()
        self.h.transport.send.assert_not_called()
