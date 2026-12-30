"""Subscription forwarding for a worker with a fixed upstream and credential source."""

from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from http import client
from io import BufferedReader, RawIOBase
import json
import re
import socket
from time import monotonic, time
from urllib.parse import urlsplit

from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.credentials import contains_any_credential
from portico.passthrough import (
    DATA_LIMIT, ERROR_LIMIT, RATE_LIMIT_HEADER_COUNT, FrameSink, InvalidCredential, Request,
    parse_json, valid_prefixed_header,
    request_frame_limit, media_type, valid_retry_after, valid_value, watch_disconnect,
)
from lanes.passthrough import ROUTES, credential_readers
from portico.wire import MAX_HEAD_BYTES, WireError, remaining
from portico.worker_exchange import receive_worker_request

from .http_transport import _connect_tcp, _tls_context
from .worker_http import contains_encoded_credential

CONNECT_SECONDS = 5
# Batched fetches take 1–1.6 s each on Mac; two items plus the next batch take a few seconds, leaving ample room before a stalled bridge returns request_timeout at 30 s.
CLAIM_SECONDS = 30
RESPONSE_HEAD_SECONDS = 30
READ_IDLE_SECONDS = 120


@dataclass(frozen=True)
class Credentials:
    access_token: str = field(repr=False)
    account_id: str = field(default=None, repr=False)

    def headers(self, route):
        if (type(self.access_token) is not str or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", self.access_token)
                or (route.prefix and (not self.access_token.startswith(route.prefix)
                                      or self.access_token == route.prefix))):
            raise WireError()
        headers = {"authorization": "Bearer " + self.access_token}
        if route.credential_format:
            if not valid_value(self.account_id) or not self.account_id:
                raise WireError()
            headers[route.credential_format.account_header] = self.account_id
        return headers


def _disconnect(channel):
    try:
        channel.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class _ResponseSocket(RawIOBase):
    def __init__(self, channel, deadline):
        self.channel = channel
        self.deadline = deadline
        self.head_expires = monotonic() + RESPONSE_HEAD_SECONDS
        self.first_expires = None

    def readable(self):
        return True

    def readinto(self, buffer):
        timeout = self.deadline.remaining()
        if self.head_expires is not None:
            timeout = min(timeout, self.head_expires - monotonic())
        else:
            timeout = min(timeout, READ_IDLE_SECONDS)
            if self.first_expires is not None:
                timeout = min(timeout, self.first_expires - monotonic())
        if timeout <= 0:
            raise TimeoutError()
        self.channel.settimeout(timeout)
        return self.channel.recv_into(buffer)


class _BoundedHeaders(BufferedReader):
    def __init__(self, source):
        super().__init__(source)
        self.head_left = MAX_HEAD_BYTES

    def readline(self, size=-1):
        if self.head_left is None:
            line = super().readline(min(size, MAX_HEAD_BYTES) if size >= 0 else MAX_HEAD_BYTES)
            if not line.endswith(b"\r\n"):
                raise WireError()
            return line
        line = super().readline(self.head_left if size < 0 else min(size, self.head_left))
        self.head_left -= len(line)
        if not line.endswith(b"\r\n") or self.head_left == 0 and line != b"\r\n":
            raise WireError()
        return line


class _Response(client.HTTPResponse):
    def _read_and_discard_trailer(self):
        left = MAX_HEAD_BYTES
        while left > 0:
            line = self.fp.readline(left)
            if line == b"\r\n":
                return
            left -= len(line)
        raise WireError()


def _response(channel, method, deadline):
    # HTTPResponse handles chunk decoding. Supply a bounded reader before it parses headers.
    source = _ResponseSocket(channel, deadline)

    class Adapter:
        def makefile(self, _mode):
            return _BoundedHeaders(source)

    response = _Response(Adapter(), method=method)
    try:
        response.begin()
        response.fp.head_left = None
        source.head_expires = None
        return response, source
    except BaseException:
        response.close()
        raise


def _response_headers(response, route):
    if response.headers.defects:
        raise WireError()
    encoding = response.headers.get_all("Content-Encoding", [])
    if encoding and (len(encoding) != 1 or encoding[0].strip().lower() != "identity"):
        raise WireError()
    sizes = response.headers.get_all("Content-Length", [])
    coding = response.headers.get_all("Transfer-Encoding", [])
    if ((sizes and (len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,10}", sizes[0])))
            or (coding and (sizes or len(coding) != 1 or coding[0].lower() != "chunked"))):
        raise WireError()
    nominated = {part.strip().lower() for value in response.headers.get_all("Connection", [])
                 for part in value.split(",")}
    headers = {}
    for name in route.response_headers:
        values = response.headers.get_all(name, [])
        if not values or name in nominated:
            continue
        if len(values) != 1 or not valid_value(values[0]):
            raise WireError()
        if name != "retry-after" or valid_retry_after(values[0]):
            headers[name] = values[0]
    prefix = route.response_header_prefix
    if prefix:
        budget_headers = headers
        if route.error_body is not None and response.status not in (200, 204, 205, 304):
            budget_headers = {**headers, "content-type": "application/json"}
        budget = MAX_HEAD_BYTES - sum(len(name) + len(value) + 4 for name, value in budget_headers.items())
        count = 0
        for name in dict.fromkeys(name.lower() for name in response.headers.keys()):
            if not name.startswith(prefix) or name in nominated:
                continue
            values = response.headers.get_all(name)
            if len(values) == 1 and valid_prefixed_header(name, values[0], prefix):
                size = len(name) + len(values[0]) + 4
                if size > budget:
                    continue
                headers[name] = values[0]
                budget -= size
                count += 1
                if count == RATE_LIMIT_HEADER_COUNT:
                    break
    return headers


def _read(response, size, deadline):
    deadline.remaining()
    data = response.read1(size)
    deadline.remaining()
    if not data and response.length not in (None, 0):
        raise WireError()
    return data


def _prefix(response, deadline):
    prefix = bytearray()
    while len(prefix) < DATA_LIMIT:
        chunk = _read(response, DATA_LIMIT - len(prefix), deadline)
        if not chunk:
            break
        prefix.extend(chunk)
        first = prefix.lstrip(b"\r\n")
        if first.startswith((b"event:", b"data:", b":")):
            return bytes(prefix)
        if first and not any(marker.startswith(first) for marker in (b"event:", b"data:")):
            break
    raise WireError()


class _ResponseTooLarge(WireError):
    pass


def _bounded_body(response, limit, deadline):
    if response.length is not None and response.length > limit:
        raise _ResponseTooLarge()
    body = bytearray()
    while True:
        chunk = _read(response, min(DATA_LIMIT, limit + 1 - len(body)), deadline)
        if not chunk:
            return bytes(body)
        body.extend(chunk)
        if len(body) > limit:
            raise _ResponseTooLarge()


def _send_body(sink, body):
    for offset in range(0, len(body), DATA_LIMIT):
        sink.data(body[offset:offset + DATA_LIMIT])


def _check_response(text, secrets, *, clipped=False):
    if (contains_any_credential(text, secrets, normalize_unicode=True)
            or any(contains_encoded_credential(text, secret, clipped=clipped) for secret in secrets)):
        raise WireError()


def _stream(response, first, limit, deadline, sink, secrets):
    # A credential cannot contain a line break. Release complete lines immediately.
    # Bound an unfinished line with overlap for escaped characters and Base64 groups.
    overlap = 6 * max(map(len, secrets)) + 8
    pending = bytearray()
    size = 0
    data = first
    while data:
        size += len(data)
        if size > limit:
            raise WireError()
        end = max(data.rfind(b"\n"), data.rfind(b"\r")) + 1
        if end:
            pending.extend(data[:end])
            _check_response(pending.decode("utf-8", "replace"), secrets, clipped=True)
            _send_body(sink, bytes(pending))
            pending.clear()
        pending.extend(data[end:])
        if len(pending) >= DATA_LIMIT + overlap:
            _check_response(pending.decode("utf-8", "replace"), secrets, clipped=True)
            _send_body(sink, bytes(pending[:-overlap]))
            del pending[:-overlap]
        data = _read(response, DATA_LIMIT, deadline)
    if pending:
        _check_response(pending.decode("utf-8", "replace"), secrets, clipped=True)
        _send_body(sink, bytes(pending))


def _relay(response, source, request, assignment, deadline, sink, secrets):
    status = response.status
    route = request.route
    headers = _response_headers(response, route)
    for name, value in headers.items():
        _check_response(name, secrets)
        _check_response(value, secrets)
    content_type = media_type(headers)
    # Prefix detection consumes bytes and reduces HTTPResponse.length.
    declared_length = response.length
    if status != 200:
        limit = min(request.limit(status, headers), assignment.response_limit_bytes)
        if route.error_body is not None:
            body = b""
            if status != 401 and content_type == "application/json":
                try:
                    body = _bounded_body(response, min(limit, ERROR_LIMIT), deadline)
                except _ResponseTooLarge:
                    pass
        else:
            if declared_length is not None and declared_length > limit:
                raise WireError()
            _bounded_body(response, min(limit, ERROR_LIMIT), deadline)
        if status in (204, 205, 304):
            sink.start(status, headers)
            return
        reason = {401: "unauthorized", 429: "rate_limited"}.get(status, "error")
        code = f"{route.provider}_upstream_{reason}"
        headers["content-type"] = "application/json"
        if route.error_body is not None:
            payload = route.error_body(status, code, upstream=True, body=body)
            if len(payload) > min(assignment.response_limit_bytes, ERROR_LIMIT):
                payload = route.error_body(status, code, upstream=True)
        else:
            payload = json.dumps({"error": {"code": code}}).encode("ascii")
        _check_response(payload.decode("utf-8"), secrets)
        sink.start(status, headers)
        _send_body(sink, payload)
        return
    if request.json_success(headers):
        limit = min(request.limit(status, headers), assignment.response_limit_bytes)
        body = _bounded_body(response, limit, deadline)
        if request.method == "GET":
            json.loads(body.decode("utf-8"))
        else:
            parse_json(body)
        _check_response(body.decode("utf-8"), secrets)
        sink.start(status, headers)
        _send_body(sink, body)
        return
    if request.method == "GET":
        raise WireError()
    source.first_expires = monotonic() + READ_IDLE_SECONDS
    first = None
    if route.sniff_sse and "content-type" not in headers:
        first = _prefix(response, deadline)
        headers["content-type"] = "text/event-stream"
    elif content_type != "text/event-stream":
        raise WireError()
    limit = min(request.limit(status, headers), assignment.response_limit_bytes)
    if declared_length is not None and declared_length > limit:
        raise WireError()
    if first is None:
        first = _read(response, DATA_LIMIT, deadline)
    if not first or len(first) > limit:
        raise WireError()
    source.first_expires = None
    sink.start(status, headers)
    _stream(response, first, limit, deadline, sink, secrets)


def _https_connection(host, port, deadline, expires):
    def time_left():
        return min(deadline.remaining(), remaining(expires))

    connection = client.HTTPSConnection(host, port, context=_tls_context(), timeout=time_left())
    connection._create_connection = partial(_connect_tcp, remaining=time_left, deadline=deadline, public_only=True)
    return connection


def forward(request, assignment, deadline, sink, *, upstream_url, credentials, connect=None):
    """Forward only to the lane's fixed origin. The connector is injectable for tests."""
    if upstream_url != request.route.endpoint:
        raise WireError()
    request.validate()
    origin = urlsplit(upstream_url)
    claim_deadline = Deadline(min(deadline.expires_at, monotonic() + CLAIM_SECONDS))
    with deadline.interrupt_with(claim_deadline.cancel):
        identity = credentials(claim_deadline)
    claim_deadline.remaining()
    headers = {**request.headers, **identity.headers(request.route), "host": origin.hostname, "accept-encoding": "identity"}
    if request.method == "POST":
        headers["content-length"] = str(len(request.body))
    connect_expires = min(deadline.expires_at, monotonic() + CONNECT_SECONDS)
    upstream = (_https_connection(origin.hostname, 443, deadline, connect_expires) if connect is None
                else connect(origin.hostname, 443, timeout=remaining(connect_expires)))
    with closing(upstream):
        upstream.connect()
        remaining(connect_expires)
        channel = upstream.sock
        with deadline.interrupt_with(lambda: _disconnect(channel)):
            channel.settimeout(min(CONNECT_SECONDS, deadline.remaining()))
            upstream.request(request.method, request.target, body=request.body or None, headers=headers)
            response, source = _response(channel, request.method, deadline)
            with response:
                _relay(response, source, request, assignment, deadline, sink, (identity.access_token,))


def run_passthrough_worker(channel, assignment, *, upstream_url, credentials, connect=None,
                           check_expiry=False, clock=time):
    expires = assignment.expires_at
    route = ROUTES[assignment.lane_id]
    credential = credential_readers().get(route.credential_kind)
    received, payload = receive_worker_request(channel, expires, limit=request_frame_limit(route))
    if received != assignment or assignment.operation != route.operation:
        raise WireError()
    deadline = Deadline(expires)
    sink = FrameSink(channel, expires, route)

    def authorize(budget):
        identity = credentials(budget)
        if check_expiry and credential:
            try:
                exp = credential.expiry(identity.access_token)
            except ValueError:
                raise credential.invalid() from None
            sink.subscription_credential(exp)
            now = clock()
            if exp <= now:
                raise _SubscriptionExpired()
            if exp - now < credential.warning_seconds:
                sink.subscription_expiring(exp)
        return identity

    with watch_disconnect(channel, deadline.cancel):
        error = None
        try:
            forward(Request.from_wire(payload, route), assignment, deadline, sink,
                    upstream_url=upstream_url, credentials=authorize, connect=connect)
        except (TimeoutError, socket.timeout):
            error = ErrorCode.REQUEST_TIMEOUT
        except _SubscriptionExpired:
            _credential_error(sink, 401, credential.expired_code, credential.expired_message)
        except InvalidCredential as failure:
            _credential_error(sink, 502, failure.public_code)
        except ProviderFailure as failure:
            if failure.code == ErrorCode.CREDENTIAL_UNAVAILABLE:
                _credential_error(sink, 502, f"{route.provider}_subscription_credential_unavailable")
            else:
                error = (ErrorCode.REQUEST_TIMEOUT if failure.code == ErrorCode.REQUEST_TIMEOUT
                         else ErrorCode.UPSTREAM_FAILURE)
        except (EOFError, OSError, ValueError, TypeError, RecursionError, client.HTTPException):
            error = ErrorCode.UPSTREAM_FAILURE
        try:
            deadline.remaining()
        except ProviderFailure:
            return
        sink.finish(error)
        channel.shutdown(socket.SHUT_WR)


class _SubscriptionExpired(Exception):
    pass


def _credential_error(sink, status, code, message=None):
    sink.start(status, {"content-type": "application/json"})
    if sink.route.error_body is not None:
        sink.data(sink.route.error_body(status, code))
        return
    error = {"code": code}
    if message:
        error["message"] = message
    sink.data(json.dumps({"error": error}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
