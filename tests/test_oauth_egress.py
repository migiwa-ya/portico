from dataclasses import replace
from email.message import Message
from io import BytesIO
import json
from socket import AF_INET, AF_INET6, SHUT_WR, SOCK_STREAM, socketpair
from threading import Thread
from time import monotonic
from unittest import TestCase, mock
from urllib.parse import parse_qs
from urllib.response import addinfourl

from lanes.api import http_transport
from lanes.api.oauth import parse_tokens
from lanes.registration import configured_snapshot
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.managed_worker import SIZE
from portico.operation import OperationResult
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from runtime.common.inference_worker import run_worker
from setup.common.lane_deployment import deployment_inputs
from runtime.common.limits import DEFAULT_LIMITS
from adapters.file import template_ref
from setup.common.settings import template_accounts
from runtime.common.worker_auth import WorkerAuth
from runtime.linux.bridge import Bridge, send_request, validate_bindings
from lanes.api.google_oauth import OAUTH_SHAPE
from tests import oauth_lane as lane

KEY = {"v": 1, "client_id": "123-fixture.apps.googleusercontent.com",
       "client_secret": "synthetic_client_secret_123", "refresh_token": "1//fixture_refresh_token_456"}
VALUE = json.dumps(KEY)
ACCESS = "synthetic.access.token.789"
PROXY = "synthetic_proxy_token_012"
TOKENS = {"access_token": ACCESS, "token_type": "bEaReR", "expires_in": 120, "scope": lane.SCOPE}


class FakeTransport:
    def __init__(self, *, url=lane.DATA_URL, reflected=None, token_failure=None, connection_extra=None):
        self.requests = []
        self.url = url
        self.reflected = reflected
        self.token_failure = token_failure
        self.connection_extra = connection_extra or {}

    def send(self, authorized):
        request = authorized.request
        authorized.check(authorized.seal)
        self.requests.append((request, getattr(authorized, "public_only", False)))
        if request.url == lane.TOKEN_URL:
            if self.token_failure is not None:
                raise self.token_failure
            return json.dumps(TOKENS).encode()
        if request.url == lane.MCP_URL:
            return json.dumps({"connection": {"url": self.url, "token": PROXY}, **self.connection_extra}).encode()
        return json.dumps({"value": self.reflected or "data"}, ensure_ascii=True).encode()


class OAuthEgressTests(TestCase):
    def run_job(self, transport, *, value=VALUE, inputs=None, through_bridge=False):
        snapshot = lane.snapshot()
        assignment = self.assignment(snapshot)
        entry, worker = socketpair()
        bridge, credential = socketpair()
        with entry, worker, bridge, credential:
            raw = (" " + value + "\n").encode()
            if through_bridge:
                uid = 501
                row = {"credential_shape": OAUTH_SHAPE, "lane": lane.LANE, "uid": uid, "shape": "op", "credential_format": "oauth-refresh",
                       "cgroup": "/system.slice/portico-worker.service", "binding": {
                           "kind": "file", "name": "fixture",
                       }}
                peer = mock.Mock()
                peer.authenticate.return_value = uid
                service = Bridge([row], peer, lambda _row, _expires: (raw.decode(), None))
                service.transition(uid, "control", b"G", assignment)
                send_request(credential, b"K", assignment, 1)
                service.handle(bridge, "key")
            else:
                bridge.sendall(SIZE.pack(len(raw)) + raw)
                bridge.shutdown(SHUT_WR)
            thread = Thread(target=run_worker, args=(worker, credential, assignment, snapshot),
                            kwargs={"image_limit": 1024, "transport": transport})
            thread.start()
            try:
                return exchange_with_worker(entry, assignment, {
                    "operation": lane.OP, "model": lane.SEAT, "input": {} if inputs is None else inputs,
                }, snapshot=snapshot)
            finally:
                thread.join()

    def assignment(self, snapshot):
        return WorkerAssignment(snapshot.generation, "request", lane.LANE, lane.LANE, lane.OP,
                                lane.SEAT, monotonic() + 5, 8192, 8192, "lease")

    def auth(self, transport):
        snapshot = lane.snapshot()
        assignment = self.assignment(snapshot)
        seat = snapshot.seats[lane.SEAT]
        policy = snapshot.bindings[seat.preset.binding]
        request = snapshot.bind_operation(seat, SealedRequest(
            lane.LANE, "POST", lane.MCP_URL, policy.headers_for(lane.SEAT), b"{}", 5, 8192,
            Deadline(assignment.expires_at)), lane.OP)
        return WorkerAuth(None, assignment, snapshot, transport=transport, claim=lambda _: VALUE), request

    def test_worker_end_to_end(self):
        transport = FakeTransport()
        self.assertEqual(self.run_job(transport, through_bridge=True).result, {"value": "data"})
        (token, token_public), (fixed, fixed_public), (dynamic, dynamic_public) = transport.requests
        self.assertEqual((token.method, token.url, token.headers, token_public), (
            "POST", lane.TOKEN_URL, (("content-type", "application/x-www-form-urlencoded"),), False))
        self.assertEqual(parse_qs(token.body.decode()), {
            "grant_type": ["refresh_token"], **{key: [value] for key, value in KEY.items() if key != "v"},
        })
        self.assertNotIn(KEY["client_secret"], repr(token))
        self.assertEqual(dict(fixed.headers), {"authorization": "Bearer " + ACCESS, lane.PROJECT: "reviewed-project",
                                               "content-type": "application/json"})
        self.assertEqual((fixed.url, fixed_public), (lane.MCP_URL, False))
        self.assertEqual((dynamic.method, dynamic.url, dynamic.headers, dynamic_public),
                         ("GET", lane.DATA_URL, ((lane.HEADER, PROXY),), True))
        isolated = FakeTransport()
        auth, request = self.auth(isolated)
        for changes in ({"url": lane.TOKEN_URL}, {"method": "GET"}, {"body": b"x"}, {"headers": ()}):
            with self.assertRaises(ProviderFailure):
                auth.authorize(replace(request, **changes))
        self.assertEqual(isolated.requests, [])

    def test_worker_uses_large_frame_only_for_oauth(self):
        padded = VALUE.replace("{", "{" + " " * (1022 - len(VALUE)), 1)
        self.assertEqual(self.run_job(FakeTransport(), value=padded).result, {"value": "data"})
        for value in (VALUE + "x", padded.replace("{", "{xxx", 1)):
            transport = FakeTransport()
            with self.assertRaises(ProviderFailure) as caught:
                self.run_job(transport, value=value)
            self.assertEqual(caught.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
            self.assertEqual(transport.requests, [])

    def test_reflection_and_caller_url(self):
        for secret in (ACCESS, KEY["refresh_token"], KEY["client_secret"], PROXY):
            for options in ({"reflected": secret}, {"connection_extra": {"ignored": secret}}):
                with self.subTest(options=tuple(options)), self.assertRaises(ProviderFailure) as caught:
                    self.run_job(FakeTransport(**options))
                self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
                self.assertNotIn(secret, str(caught.exception))
        transport = FakeTransport()
        with self.assertRaises(ProviderFailure) as caught:
            self.run_job(transport, inputs={"url": lane.DATA_URL})
        self.assertEqual(caught.exception.code, ErrorCode.INVALID_REQUEST)
        self.assertEqual(transport.requests, [])

    def test_refresh_at_sixty_seconds_remaining(self):
        transport = FakeTransport()
        auth, request = self.auth(transport)
        with mock.patch("lanes.api.oauth.monotonic", side_effect=[100, 100, 159, 160, 160]):
            for _ in range(3):
                auth.authorize(request)
        self.assertEqual([request.url for request, _ in transport.requests], [lane.TOKEN_URL] * 2)

    def test_token_response_validation(self):
        self.assertEqual(parse_tokens(json.dumps(TOKENS).encode(), lane.SCOPE, ()), (ACCESS, 120))
        for key in ("access_token", "token_type", "expires_in"):
            with self.subTest(missing=key), self.assertRaises(ProviderFailure):
                parse_tokens(json.dumps({k: v for k, v in TOKENS.items() if k != key}).encode(), lane.SCOPE, ())
        for key, values in {
            "access_token": [1, "short", ACCESS + "\n", "x" * 4097],
            "token_type": [False, "basic"], "expires_in": [False, 0, -1, 120.0, "120"],
            "scope": [[], lane.SCOPE + "-other"], "refresh_token": [None, KEY["refresh_token"]],
        }.items():
            for value in values:
                with self.subTest(key=key), self.assertRaises(ProviderFailure) as caught:
                    parse_tokens(json.dumps({**TOKENS, key: value}).encode(), lane.SCOPE, ())
                self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)

    def test_token_exchange_failure_classification(self):
        for failure, code in (
            (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 400), ErrorCode.UNAUTHORIZED),
            (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 503), ErrorCode.UPSTREAM_FAILURE),
            (ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE), ErrorCode.RESPONSE_TOO_LARGE),
            (TimeoutError(KEY["client_secret"]), ErrorCode.REQUEST_TIMEOUT),
            (OSError(KEY["client_secret"]), ErrorCode.UPSTREAM_FAILURE),
        ):
            transport = FakeTransport(token_failure=failure)
            with self.subTest(code=code), self.assertRaises(ProviderFailure) as caught:
                self.run_job(transport)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(len(transport.requests), 1)
            self.assertNotIn(KEY["client_secret"], str(caught.exception))

    def test_dynamic_url_rules(self):
        host = "one.two.prod.fixture.invalid"
        unsafe = [
            f"http://{host}/files/result", f"https://user@{host}/files/result",
            "https://8.8.8.8/files/result", "https://[::1]/files/result",
            f"https://{host}:444/files/result", f"https://{host}:/files/result",
            f"https://one.{host}/files/result", "https://one.prod.fixture.invalid/files/result",
            f"https://{host}.other.invalid/files/result", f"https://{host}./files/result",
            *(f"https://{host}{path}" for path in (
                "/elsewhere/result", "/files/../a", "/files/./a", "/files/%2E/a", "/files/%252e/a",
                "/files/a%2fb", "/files/a%5cb", "/files/a%00", "/files/a%7f", "/files/a%C2%85", "/files/..;x/a",
                "/files/a\\b", "/files/a?x=1", "/files/a#", "/files/a?", "/files/a\nb",
            )),
        ]
        for url in unsafe:
            transport = FakeTransport(url=url)
            with self.subTest(url=url), self.assertRaises(ProviderFailure) as caught:
                self.run_job(transport)
            self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
            self.assertEqual(len(transport.requests), 2)
        self.assertEqual(self.run_job(FakeTransport(url=f"https://{host}:443/api/contents/item")).result,
                         {"value": "data"})

    def test_dynamic_method_header_and_handle(self):
        transport = FakeTransport()
        auth, request = self.auth(transport)
        decoder = lambda _: OperationResult({}, {})
        with self.assertRaises(ProviderFailure):
            auth.acquire_origin(request, object_path=("connection",), url_key="url",
                                header_fields={"authorization": "token"})
        self.assertEqual(transport.requests, [])
        handle = auth.acquire_origin(request, object_path=("connection",), url_key="url",
                                     header_fields={lane.HEADER: "token"})
        for selected, method, suffix in ((object(), "GET", ""), (handle, "POST", ""), (handle, "GET", "../other")):
            with self.assertRaises(ProviderFailure):
                auth.exchange_origin(selected, method, decoder, path_suffix=suffix)
        self.assertEqual(len(transport.requests), 2)
        base = FakeTransport(url="https://one.two.prod.fixture.invalid")
        auth, request = self.auth(base)
        handle = auth.acquire_origin(request, object_path=("connection",), url_key="url",
                                     header_fields={lane.HEADER: "token"})
        auth.exchange_origin(handle, "GET", decoder, path_suffix="files/result")
        self.assertEqual(base.requests[-1][0].url, lane.DATA_URL)
        # Reusing the legitimate field is allowed; other locations are still inspected.
        auth.acquire_origin(request, object_path=("connection",), url_key="url", header_fields={lane.HEADER: "token"})
        base.connection_extra = {"reflected": PROXY}
        with self.assertRaises(ProviderFailure):
            auth.acquire_origin(request, object_path=("connection",), url_key="url",
                                header_fields={lane.HEADER: "token"})

    def test_dynamic_resolves_once_and_dials_only_checked_addresses(self):
        def answer(ip):
            if ":" in ip:
                return AF_INET6, SOCK_STREAM, 6, "", (ip, 443, 0, 0)
            return AF_INET, SOCK_STREAM, 6, "", (ip, 443)

        good = answer("8.8.8.8")
        for ip in ("0.0.0.0", "127.0.0.1", "169.254.1.2", "10.1.2.3", "100.64.1.2",
                   "192.0.2.1", "198.18.0.1", "224.0.0.1", "192.31.196.1", "192.88.99.1", "240.0.0.1",
                   "::1", "2620:4f:8000::1", "::ffff:8.8.8.8", "fc00::1", "fe80::1", "2001:db8::1", "2002:0808:0808::1"):
            with mock.patch.object(http_transport, "getaddrinfo", return_value=[good, answer(ip)]) as dns, \
                  mock.patch.object(http_transport, "socket") as socket:
                with self.subTest(ip=ip), self.assertRaises(OSError):
                    http_transport._connect_tcp(("fixture.invalid", 443), 1, None,
                                                remaining=lambda: 1, public_only=True)
                dns.assert_called_once()
                socket.assert_not_called()
        with mock.patch.object(http_transport, "getaddrinfo", return_value=[good]) as dns, \
              mock.patch.object(http_transport, "socket") as socket:
            http_transport._connect_tcp(("fixture.invalid", 443), 1, None,
                                        remaining=lambda: 1, public_only=True)
            dns.assert_called_once()
            socket.return_value.connect.assert_called_once_with(good[-1])

    def test_dynamic_redirect_never_followed(self):
        transport = FakeTransport()
        auth, request = self.auth(transport)
        handle = auth.acquire_origin(request, object_path=("connection",), url_key="url",
                                     header_fields={lane.HEADER: "token"})
        auth._transport = http_transport.UrllibTransport()
        opened = []

        def redirect(handler, request):
            self.assertTrue(handler.public_only)
            opened.append(request.full_url)
            headers = Message()
            headers["Location"] = lane.DATA_URL + "/elsewhere"
            response = addinfourl(BytesIO(b""), headers, request.full_url, 302)
            response.msg = "Found"
            return response

        with mock.patch.object(http_transport._DeadlineHTTPSHandler, "https_open", redirect):
            with self.assertRaises(ProviderFailure) as caught:
                auth.exchange_origin(handle, "GET", lambda _: OperationResult({}, {}))
        self.assertEqual(caught.exception.status, 302)
        self.assertEqual(opened, [lane.DATA_URL])


def credential_cases():
    yield {"value": " " + VALUE + "\r\n", "expected": True}
    yield {"value": VALUE.replace("{", "{" + " " * (1024 - len(VALUE)), 1), "expected": True}
    for case in (
        VALUE + "x", VALUE.replace("{", '{"v":1,', 1), VALUE.replace("{", '{"\\u0076":1,', 1),
        VALUE.replace("{", '{"extra":1,', 1),
        *(json.dumps({k: v for k, v in KEY.items() if k != missing}) for missing in KEY),
        VALUE.replace("{", "{\t", 1), VALUE.replace("{", "{\x1f", 1), VALUE.replace("{", "{é", 1),
        VALUE.replace("{", "{" + " " * 1024, 1),
    ):
        yield {"value": case, "expected": False}
    for key, values in {
        "v": [True, 2, "1", 1.0], "client_id": ["", "1-A.apps.googleusercontent.com", "9" * 33 + "-a.apps.googleusercontent.com"],
        "client_secret": [None, "A" * 15, "A" * 129, "portico-sdk-local-test", "portico-b-dummy-local-test"],
        "refresh_token": ["1//" + "A" * 15, "1//" + "A" * 513, "1//" + "A" * 16 + "!"],
    }.items():
        for invalid in values:
            yield {"value": json.dumps({**KEY, key: invalid}), "expected": False}
    for bootstrap in (VALUE, KEY["client_secret"], "synthetic_client"):
        yield {"value": VALUE, "bootstrap": bootstrap, "expected": False}
    # Escaping a bootstrap occurrence in the JSON source cannot hide it in a field.
    yield {"value": VALUE.replace("synthetic_client", r"\u0073ynthetic_client"),
           "bootstrap": "synthetic_client", "expected": False}


class OAuthBindingTests(TestCase):
    def test_deployment_rows_and_approved_header(self):
        source = lane.snapshot(configured=False)
        accounts = template_accounts(source, identity=lambda lane, i: (501 + i, "lane" + str(i)), template_ref=template_ref)
        row = accounts[lane.LANE]
        row["binding"] = dict(kind="file", name="fixture")
        self.assertEqual(row["credential_format"], "oauth-refresh")
        self.assertNotIn("prefix", row)
        row["credential_headers"][lane.PROJECT] = "reviewed-project"
        settings = dict(caller_uid=502, caller_gid=503, bridge_user="bridge", bridge_uid=504,
                        snapshot=source, limits=DEFAULT_LIMITS, interpreter="/python",
                        account_name_pattern=r"[a-z0-9]+")
        runtime, (binding_row,) = deployment_inputs(accounts, **settings)
        self.assertEqual(binding_row["credential_format"], "oauth-refresh")
        self.assertNotIn("prefix", binding_row)
        self.assertEqual(runtime[lane.LANE]["egress"], ["service.fixture.invalid:443", "oauth.fixture.invalid:443"])
        self.assertEqual(configured_snapshot(source, runtime).generation, lane.snapshot().generation)
        linux_row = {**binding_row, "credential_shape": OAUTH_SHAPE, "cgroup": "/system.slice/portico-worker.service"}
        self.assertEqual(validate_bindings([linux_row]), {row["uid"]: linux_row})
        with self.assertRaises(ValueError):
            validate_bindings([{**linux_row, "prefix": "prefix"}])
        row["prefix"] = "prefix"
        with self.assertRaises(ValueError):
            deployment_inputs(accounts, **settings)
