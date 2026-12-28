"""Subscription HTTP contracts and bounded streaming IPC."""

from base64 import b64decode, b64encode
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
from errno import ENOTCONN, ESHUTDOWN
from hmac import compare_digest
from http import HTTPStatus
import json
import re
from select import select
from struct import Struct
from threading import Event, Thread
from contextlib import contextmanager
from time import monotonic
from typing import Callable, Optional, Protocol

from .contracts import ErrorCode, ProviderFailure
from .managed_worker import _invalid_constant, _receive, decode, remaining, send
from .wire import MAX_HEAD_BYTES, WireError

VERSION = re.compile(r"[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}(?:-[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?(?:\+[0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?")
STREAM_LIMIT = 32 * 1024 * 1024
ERROR_LIMIT = 64 * 1024
DATA_LIMIT = 32 * 1024
HEADER_LIMIT = 8192
REQUEST_SECONDS = 5
TOTAL_SECONDS = 1800
MODELS_SECONDS = 60
WRITE_SECONDS = 30
RESPONSE_HEADERS = frozenset(("content-type", "retry-after"))
JSON_TYPES = ("application/json", "application/json; charset=utf-8", "application/json;charset=utf-8")
RATE_LIMIT_HEADER_COUNT = 32
FRAME = Struct("!cI")


class ErrorBody(Protocol):
    """For upstream errors, body=None requests a compact fallback without details."""

    def __call__(self, status: int, code: str, *, upstream: bool = False,
                 body: Optional[bytes] = None) -> bytes: ...


class InvalidCredential(ProviderFailure):
    public_code: str

    def __init__(self):
        super().__init__(ErrorCode.CREDENTIAL_UNAVAILABLE)


@dataclass(frozen=True)
class CredentialReader:
    maximum: int
    parse: Callable[[bytes, str], str]
    expiry: Callable[[str], int]
    invalid: type[InvalidCredential]
    expired_code: str
    expired_message: str
    warning_seconds: int


@dataclass(frozen=True)
class CredentialFormat:
    account_id: Callable[[str], str]
    account_header: str
    reader: Callable[[], CredentialReader]


@dataclass(frozen=True)
class Route:
    lane: str
    operation: str
    endpoint: str
    path: str
    request_headers: frozenset
    body_limit: int
    credential_kind: str
    prefix: str = ""
    models_path: str = ""
    post_query: str = ""
    required_header_values: tuple = ()
    response_headers: frozenset = RESPONSE_HEADERS

    json_post_response: bool = False
    sniff_sse: bool = False
    error_body: Optional[ErrorBody] = None
    response_header_prefix: str = ""
    credential_format: Optional[CredentialFormat] = None

    @property
    def provider(self):
        return self.operation.partition(".")[0]


def request_frame_limit(route):
    return 4 * ((route.body_limit + 2) // 3) + 6 * MAX_HEAD_BYTES + 4096


class RequestTooLarge(WireError):
    pass


def valid_value(value):
    return (type(value) is str and len(value) <= HEADER_LIMIT
            and all(32 <= ord(char) < 127 or 160 <= ord(char) <= 255 for char in value))


def is_target(start, route):
    parts = start.split(b" ")
    return len(parts) > 1 and parts[1].split(b"?", 1)[0] in {path.encode() for path in (route.path, route.models_path) if path}


def request_head(start, headers, config, route):
    parts = start.split(b" ")
    if len(parts) != 3 or parts[2] not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise WireError()
    method, target, protocol = (part.decode("ascii") for part in parts)
    path, query, version = target.partition("?client_version=")
    if method == "POST" and target == route.path:
        version = None
    elif method == "POST" and route.post_query and target == route.path + "?" + route.post_query:
        version = route.post_query
    elif (method != "GET" or not route.models_path or path != route.models_path
          or not query or len(version) > 128 or not VERSION.fullmatch(version)):
        raise WireError()
    models = bool(route.models_path and version is not None)
    if headers.get(b"host") != [config.authority.encode()] or any(
        name in headers for name in (b"origin", b"transfer-encoding", b"content-encoding", b"upgrade")
    ):
        raise WireError()
    auth = headers.get(b"authorization", [])
    if len(auth) > 1:
        raise WireError()
    scheme, _, token = (auth[0] if auth else b"").partition(b" ")
    if scheme.lower() != b"bearer" or not compare_digest(token, config.token.encode("ascii")):
        raise ProviderFailure(ErrorCode.UNAUTHORIZED)
    lengths = headers.get(b"content-length", [b"0"] if models else [])
    if len(lengths) != 1 or not re.fullmatch(rb"[0-9]+", lengths[0]):
        raise WireError()
    digits = lengths[0].lstrip(b"0")
    if len(digits) > len(str(route.body_limit)) or (length := int(digits or b"0")) > route.body_limit:
        raise RequestTooLarge()
    if models and length:
        raise WireError()
    nominated = {part.strip().lower() for value in headers.get(b"connection", []) for part in value.split(b",")}
    forwarded = {}
    required_values = dict(route.required_header_values)
    for name in route.request_headers:
        values = headers.get(name.encode())
        if name == "expect" or values is None:
            continue
        if len(values) != 1 or not valid_value(value := values[0].decode("latin-1")):
            raise WireError()
        if name in required_values and value != required_values[name]:
            raise WireError()
        if name.encode() not in nominated:
            forwarded[name] = value
    _request_fields(version, forwarded, route)
    return protocol, version, length, forwarded


def _request_fields(version, headers, route):
    if (type(headers) is not dict or headers.keys() - route.request_headers
            or any(not valid_value(value) for value in headers.values())
            or sum(len(name) + len(value) + 4 for name, value in headers.items()) > MAX_HEAD_BYTES
            or any(headers.get(name, value) != value for name, value in route.required_header_values)):
        raise WireError()
    if version is None or route.post_query and version == route.post_query:
        if headers.get("content-type", "").lower() not in JSON_TYPES:
            raise WireError()
    elif not route.models_path or type(version) is not str or len(version) > 128 or not VERSION.fullmatch(version):
        raise WireError()


@dataclass(frozen=True, repr=False)
class Request:
    version: object
    headers: dict
    body: bytes
    route: Route

    def validate(self):
        _request_fields(self.version, self.headers, self.route)
        if len(self.body) > self.route.body_limit:
            raise RequestTooLarge()
        if self.method == "POST":
            if type(parse_json(self.body)) is not dict:
                raise WireError()
        elif self.body:
            raise WireError()

    def wire(self):
        return {"version": self.version, "headers": self.headers,
                "body": b64encode(self.body).decode("ascii")}

    @classmethod
    def from_wire(cls, payload, route):
        if payload.keys() != {"version", "headers", "body"} or type(payload["body"]) is not str:
            raise WireError()
        request = cls(payload["version"], payload["headers"], b64decode(payload["body"], validate=True), route)
        request.validate()
        return request

    @property
    def target(self):
        if self.method == "GET":
            return self.route.models_path + "?client_version=" + self.version
        return self.route.path + ("?" + self.version if self.version else "")

    @property
    def method(self):
        return "GET" if self.route.models_path and self.version is not None else "POST"

    def json_success(self, headers):
        return media_type(headers) == "application/json" and (self.method == "GET" or self.route.json_post_response)

    def limit(self, status, headers):
        if status != 200:
            return ERROR_LIMIT
        if self.method == "GET":
            return self.route.body_limit
        if self.json_success(headers) or media_type(headers) == "text/event-stream":
            return STREAM_LIMIT
        return ERROR_LIMIT


def media_type(headers):
    return headers.get("content-type", "").partition(";")[0].strip().lower()


def valid_retry_after(value):
    if re.fullmatch(r"[0-9]{1,10}", value):
        return True
    if not re.fullmatch(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} "
                             r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
                             r"[0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT", value):
        return False
    try:
        parsedate_to_datetime(value)
    except ValueError:
        return False
    return True


def valid_prefixed_header(name, value, prefix):
    return (bool(prefix) and name.startswith(prefix) and re.fullmatch(r"[a-z0-9-]{1,96}", name)
            and valid_value(value) and len(value) <= 256)


def check_start(status, headers, route=None):
    if type(status) is not int or not 200 <= status <= 599 or type(headers) is not dict:
        raise WireError()
    extra = headers.keys() - (route.response_headers if route else RESPONSE_HEADERS)
    prefix = route.response_header_prefix if route else ""
    if (len(extra) > RATE_LIMIT_HEADER_COUNT
            or any(not valid_prefixed_header(name, headers[name], prefix) for name in extra)
            or any(not valid_value(value) for value in headers.values())
            or sum(len(name) + len(value) + 4 for name, value in headers.items()) > MAX_HEAD_BYTES
            or ("retry-after" in headers and not valid_retry_after(headers["retry-after"]))):
        raise WireError()


def parse_json(body):
    return json.loads(body.decode("utf-8"), parse_constant=_invalid_constant)


def _frame(channel, kind, data, expires):
    channel.settimeout(remaining(expires))
    channel.sendall(FRAME.pack(kind, len(data)) + data)


class FrameSink:
    """Synchronously write one frame at a time to the downstream peer."""

    def __init__(self, channel, expires, route=None):
        self.channel = channel
        self.expires = expires
        self.route = route

    def _send(self, kind, data):
        _frame(self.channel, kind, data, min(self.expires, monotonic() + WRITE_SECONDS))

    def start(self, status, headers):
        check_start(status, headers, self.route)
        self._send(b"S", json.dumps([status, headers]).encode("ascii"))

    def data(self, data):
        if not 0 < len(data) <= DATA_LIMIT:
            raise WireError()
        self._send(b"D", data)

    def subscription_credential(self, expires):
        self._send(b"C", str(expires).encode("ascii"))

    def subscription_expiring(self, expires):
        self._send(b"W", str(expires).encode("ascii"))

    def finish(self, error=None):
        self._send(b"E" if error else b"F", error.value.encode("ascii") if error else b"")


def stream_exchange(channel, assignment, payload, deadline, sink, route, *, on_expiring=None, on_credential=None):
    """Read frames in order, stopping reads while the next hop is writing."""
    expires = deadline.expires_at
    request = Request.from_wire(payload, route)
    send(channel, {"assignment": asdict(assignment), "payload": payload}, expires, limit=request_frame_limit(route))
    started = False
    size = 0
    expiry_callbacks = {b"C": on_credential, b"W": on_expiring}
    seen_expiry = set()
    while True:
        deadline.remaining()
        kind, length = FRAME.unpack(_receive(channel, FRAME.size, expires))
        if kind == b"S" and not started and 0 < length <= 6 * MAX_HEAD_BYTES:
            status, headers = decode(_receive(channel, length, expires))
            check_start(status, headers, route)
            if (status == 200 and not request.json_success(headers)
                    and (request.method != "POST" or media_type(headers) != "text/event-stream")):
                raise WireError()
            limit = min(request.limit(status, headers), assignment.response_limit_bytes)
            sink.start(status, headers)
            started = True
        elif kind in expiry_callbacks and not started and kind not in seen_expiry and 1 <= length <= 12:
            expiration = _receive(channel, length, expires)
            callback = expiry_callbacks[kind]
            if callback is not None:
                if not expiration.isdigit() or int(expiration) > 253402300799:
                    raise WireError()
                callback(int(expiration))
            seen_expiry.add(kind)
        elif kind == b"D" and started and 0 < length <= DATA_LIMIT:
            size += length
            if size > limit:
                raise WireError()
            sink.data(_receive(channel, length, expires))
        elif kind == b"E" and 0 < length <= 64:
            code = ErrorCode(_receive(channel, length, expires).decode("ascii"))
            if code not in (ErrorCode.BUSY, ErrorCode.REQUEST_TIMEOUT, ErrorCode.UPSTREAM_FAILURE):
                raise WireError()
            raise ProviderFailure(code)
        elif kind == b"F" and started and length == 0 and (status != 200 or size):
            channel.settimeout(remaining(expires))
            if channel.recv(1):
                raise WireError()
            return
        else:
            raise WireError()


@contextmanager
def watch_disconnect(channel, cancel):
    """The one-request protocol allows no further inbound data during a response."""
    done = Event()

    def watch():
        try:
            while not done.is_set():
                if select([channel], [], [], 0.05)[0]:
                    if not done.is_set():
                        cancel()
                    return
        except (OSError, ValueError):
            cancel()

    thread = Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


class HttpSink:
    def __init__(self, connection, protocol, deadline):
        self.connection = connection
        self.protocol = protocol
        self.deadline = deadline
        self.started = False
        self.disconnected = False
        self.chunked = False
        self.no_body = False

    def disconnect(self):
        self.disconnected = True
        self.deadline.cancel()

    def write(self, data):
        self.deadline.remaining()
        try:
            self.connection.send(data, min(self.deadline.expires_at, monotonic() + WRITE_SECONDS))
        except OSError as failure:
            if isinstance(failure, ConnectionError) or failure.errno in (ENOTCONN, ESHUTDOWN):
                self.disconnect()
            raise

    def start(self, status, headers):
        self.started = True
        self.no_body = status in (204, 205, 304)
        self.chunked = self.protocol == "HTTP/1.1" and not self.no_body
        phrase = HTTPStatus(status).phrase if status in HTTPStatus._value2member_map_ else ""
        lines = [f"{self.protocol} {status} {phrase}", "Connection: close", "Cache-Control: no-store"]
        if self.chunked:
            lines.append("Transfer-Encoding: chunked")
        lines.extend(f"{name}: {value}" for name, value in headers.items())
        self.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))

    def data(self, data):
        if self.no_body:
            raise WireError()
        self.write(f"{len(data):x}\r\n".encode() + data + b"\r\n" if self.chunked else data)

    def finish(self):
        if self.chunked:
            self.write(b"0\r\n\r\n")
