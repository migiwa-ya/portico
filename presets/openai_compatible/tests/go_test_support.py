"""Recording fakes and network isolation for Go contract tests."""

from contextlib import contextmanager
from dataclasses import replace
import socket
from unittest.mock import patch

from presets.openai_compatible.tests.cases import TEST_AUTHORIZATION
from presets.openai_compatible.codec import GO_ROUTE
from portico.contracts import Auth, ErrorCode, HttpTransport, ProviderFailure
from presets.openai_compatible.codec import GO_METHOD, GO_URL


@contextmanager
def no_network():
    def forbidden(*args, **kwargs):
        raise AssertionError("fixture attempted to use the network")
    with patch.object(socket, "socket", forbidden), \
            patch.object(socket, "create_connection", forbidden), \
            patch.object(socket, "getaddrinfo", forbidden):
        yield


class Observation:
    def __init__(self):
        self.auth = []
        self.requests = []


FIXTURE_RESPONSE_LIMIT = 4096


class StubTransport(HttpTransport):
    def __init__(self, case, observation):
        self.case = case
        self.observation = observation

    def send(self, request):
        self.observation.requests.append({
            "url": request.url, "method": request.method, "timeout": request.timeout_seconds,
            "headers": dict(request.headers), "body": request.body.decode(),
        })
        if self.case.http_status is not None:
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, self.case.http_status)
        if self.case.transport_error is not None:
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if len(self.case.payload) > request.response_limit_bytes:
            raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
        return self.case.payload


class StubAuth(Auth):
    def __init__(self, transport, observation, *, available=True):
        self.transport = transport
        self.observation = observation
        self.available = available
        self.decoder_error = None

    def exchange(self, request, decoder):
        if (request.lane_id, request.method, request.url) != (GO_ROUTE, GO_METHOD, GO_URL):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        self.observation.auth.append({"connection": "custom.opencode", "hosts": ["opencode.ai"]})
        if not self.available:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        signed = replace(request, headers=(*request.headers, ("authorization", TEST_AUTHORIZATION)))
        body = self.transport.send(signed)
        try:
            return decoder(body)
        except (ValueError, TypeError, IndexError, AttributeError, KeyError) as error:
            self.decoder_error = error
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None
