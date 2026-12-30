"""Run the public loopback broker with a selected authentication adapter."""

from dataclasses import dataclass, replace
from errno import ENOTCONN, ESHUTDOWN
from select import POLLIN, poll, select
from http import HTTPStatus
import os
from queue import Empty, Queue
import re
import socket
import socketserver
import stat
import sys
from functools import partial
from hmac import compare_digest
from threading import BoundedSemaphore, Lock, Thread
from time import monotonic
from typing import Optional

from . import responses
from .contracts import Deadline, ErrorCode, ProviderFailure
from .public import CHAT_PATH, MODELS_PATH, SESSION_PATTERN, error_response
from .wire import TCP_HOST, TCP_PORT, ConnectionClosed, SocketIO, WireError, content_length

from uuid import uuid4

MIN_TIMEOUT = 0.001
MAX_TIMEOUT = 600.0
AUTH_LIMIT = 32
AUTH_SECONDS = 2.0
LINGERING_LIMIT = 8
LINGERING_RECOVERY = 4
DISCONNECT_CHECK_SECONDS = 0.05
REJECTED_BODY_SECONDS = 10.0
MAX_DISCARD_BYTES = 9_999_999_999
EXPECT_UNSUPPORTED_MESSAGE = "Expect value is not supported; only 100-continue is accepted"

READY_PREFIX = "portico broker ready address="
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~+/-]{16,256}={0,2}")
TOKEN_FILE_READ_LIMIT = 4096


def read_local_token(path):
    if not os.path.isabs(path):
        raise ValueError("local token file path must be absolute")
    try:
        # Check the opened inode, and never block on a FIFO or follow a link.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) not in (0o600, 0o400)):
                raise ValueError("invalid local token file metadata")
            raw = source.read(TOKEN_FILE_READ_LIMIT + 1)
            if len(raw) > TOKEN_FILE_READ_LIMIT:
                raise ValueError("local token file is too large")
            token = raw.strip(b"\r\n").decode("ascii")
    except FileNotFoundError:
        raise FileNotFoundError("local token file is missing") from None
    except (OSError, UnicodeError):
        raise ValueError("cannot read local token file") from None
    if len(token) < 32 or not TOKEN_PATTERN.fullmatch(token):
        raise ValueError("invalid local token file contents")
    return token


def local_token_from_env(env):
    if "PORTICO_LOCAL_TOKEN_FILE" in env:
        if "PORTICO_LOCAL_TOKEN" in env:
            raise ValueError("local token sources are mutually exclusive")
        return read_local_token(env["PORTICO_LOCAL_TOKEN_FILE"])
    return env.get("PORTICO_LOCAL_TOKEN") or None


def _check_timeout(timeout):
    if type(timeout) not in (int, float) or not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        raise ValueError("invalid broker timeout")


@dataclass(frozen=True)
class Config:
    token: Optional[str]
    session: Optional[str] = None
    body_limit: int = 8 * 1024 * 1024
    image_limit: int = 4 * 1024 * 1024
    upstream_limit: int = 32 * 1024 * 1024
    output_limit: int = 1024 * 1024
    concurrent: int = 24
    connect_timeout: float = 5.0
    total_timeout: float = 60.0
    allow_missing_token: bool = False
    port: int = TCP_PORT
    total_timeout_override: Optional[float] = None

    @property
    def address(self):
        return TCP_HOST, self.port

    @property
    def authority(self):
        return f"{TCP_HOST}:{self.port}"

    def __post_init__(self):
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("invalid local broker port")
        if not self.allow_missing_token and (not self.token or not TOKEN_PATTERN.fullmatch(self.token)):
            raise ValueError("invalid local token")
        if self.session is not None and not SESSION_PATTERN.fullmatch(self.session):
            raise ValueError("invalid session")
        if self.session is not None and self.token == self.session:
            raise ValueError("local token matches session")
        for limit in (self.body_limit, self.image_limit, self.upstream_limit, self.output_limit, self.concurrent):
            if type(limit) is not int or limit < 1:
                raise ValueError("invalid broker limit")
        for timeout in (self.connect_timeout, self.total_timeout):
            _check_timeout(timeout)
        if self.connect_timeout > self.total_timeout:
            raise ValueError("connection timeout exceeds total timeout")

    @classmethod
    def from_env(cls, env, *, allow_missing_token=False, session=None, maximum_seconds=None,
                 maximum_body_bytes=None):
        values = {"token": local_token_from_env(env),
                  "session": session,
                  "allow_missing_token": allow_missing_token}
        for field in ("body_limit", "image_limit", "upstream_limit", "output_limit", "concurrent",
                      "connect_timeout", "total_timeout", "port"):
            value = getattr(cls, field)
            if field == "body_limit" and maximum_body_bytes is not None:
                value = maximum_body_bytes
            elif field == "total_timeout" and maximum_seconds is not None:
                value = float(maximum_seconds)
            values[field] = type(value)(env.get("PORTICO_" + field.upper(), value))
        if "PORTICO_TOTAL_TIMEOUT" in env:
            values["total_timeout_override"] = values["total_timeout"]
        if maximum_body_bytes is not None:
            values["body_limit"] = min(values["body_limit"], maximum_body_bytes)
        if maximum_seconds is not None:
            for field in ("total_timeout", "connect_timeout"):
                _check_timeout(values[field])
            values["total_timeout"] = min(values["total_timeout"], maximum_seconds)
            values["connect_timeout"] = min(values["connect_timeout"], values["total_timeout"])
        return cls(**values)


def _request_head(start, headers, config):
    parts = start.split(b" ")
    if len(parts) != 3 or parts[2] not in (b"HTTP/1.1", b"HTTP/1.0"):
        raise WireError()
    method, target, _ = parts
    if (method, target) not in (
        (b"GET", MODELS_PATH.encode()), (b"POST", CHAT_PATH.encode()), (b"POST", responses.RESPONSES_PATH.encode()),
    ):
        raise WireError()
    if headers.get(b"host") != [config.authority.encode()] or any(
        key in headers for key in (b"origin", b"transfer-encoding", b"content-encoding")
    ):
        raise WireError()
    credentials = headers.get(b"authorization", [])
    if len(credentials) > 1:
        raise WireError()
    authorization = credentials[0] if credentials else b""
    scheme, _, token = authorization.partition(b" ")
    if scheme.lower() != b"bearer" or not compare_digest(token, config.token.encode("ascii")):
        return target, None
    if method == b"GET":
        if b"content-length" in headers:
            content_length(headers, 0)
        return target, 0
    content_types = headers.get(b"content-type", [])
    if len(content_types) != 1 or content_types[0].lower() not in (
        b"application/json", b"application/json; charset=utf-8", b"application/json;charset=utf-8"
    ):
        raise WireError()
    return target, content_length(headers)


class _UnsupportedExpectation(WireError):
    pass


def _expects_continue(start, headers):
    if not start.endswith(b" HTTP/1.1") or b"expect" not in headers:
        return False
    values = headers[b"expect"]
    if len(values) != 1 or values[0].lower() != b"100-continue":
        raise _UnsupportedExpectation()
    return True


def _wire_response(response, correlation=None, *, protocol="HTTP/1.1", retry_after=None):
    status = HTTPStatus(response.status)
    head = (f"{protocol} {status.value} {status.phrase}\r\n"
            f"Content-Type: {response.content_type}\r\nContent-Length: {len(response.body)}\r\n"
            "Cache-Control: no-store\r\nConnection: close\r\n")
    if retry_after is not None:
        head += f"Retry-After: {retry_after}\r\n"
    if correlation:
        head += f"X-Portico-Request-ID: {correlation}\r\n"
    head += "\r\n"
    return head.encode("ascii") + response.body


@dataclass
class _Admission:
    started: float
    slot: BoundedSemaphore

    def admit(self, slots):
        if monotonic() >= self.started + AUTH_SECONDS:
            raise TimeoutError()
        if not slots.acquire(blocking=False):
            return False
        self.slot.release()
        self.slot = slots
        return True


class Broker(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, config, service, *, bind_and_activate=True, evidence_sink=None, retiring=None):
        if config.allow_missing_token or config.token is None:
            raise ValueError("broker requires a local token")
        self.config = config
        self.service = service
        self.evidence_sink = evidence_sink
        self.retiring = retiring
        self.auth_slots = BoundedSemaphore(AUTH_LIMIT)
        self.slots = BoundedSemaphore(config.concurrent)
        # Rejected uploads and unfinished inference work have independent limits.
        self.discard_slots = BoundedSemaphore(LINGERING_LIMIT)
        self.worker_lock = Lock()
        self.running = set()
        self.background = {}
        self.lingering = set()
        self.chat_paused = False
        self.request_queue_size = min(config.concurrent, 128)
        super().__init__(config.address, _Handler, bind_and_activate=bind_and_activate)

    def verify_request(self, request, client_address):
        return self.retiring is None or not self.retiring.is_set()

    def wait_for_requests(self, timeout):
        # Drain headers first so no handler can still move into an authenticated slot.
        deadline = monotonic() + timeout
        for slots, count in ((self.auth_slots, AUTH_LIMIT), (self.slots, self.config.concurrent)):
            acquired = 0
            try:
                for _ in range(count):
                    if not slots.acquire(timeout=max(0, deadline - monotonic())):
                        return
                    acquired += 1
            finally:
                for _ in range(acquired):
                    slots.release()

    def process_request(self, request, client_address):
        admission = _Admission(monotonic(), self.auth_slots)
        if not self.auth_slots.acquire(blocking=False):
            self._reject_busy(request)
            return
        try:
            super().process_request(request, admission)
        except RuntimeError:
            self.auth_slots.release()
            self._reject_busy(request)
        except BaseException:
            self.auth_slots.release()
            raise

    def _reject_busy(self, request):
        try:
            request.setblocking(False)
            request.sendall(_wire_response(error_response(ErrorCode.BUSY)))
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def finish_request(self, request, admission):
        return self.RequestHandlerClass(request, admission, self)

    def process_request_thread(self, request, admission):
        handler = None
        try:
            handler = self.finish_request(request, admission)
        except Exception:
            self.handle_error(request, admission)
        finally:
            admission.slot.release()
            if handler is None or handler.rejected_body is None:
                self.shutdown_request(request)
            else:
                self._discard_rejected_body(request, *handler.rejected_body)

    def _discard_rejected_body(self, request, connection, length, deadline):
        if not self.discard_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.shutdown(socket.SHUT_WR)
            connection.discard(length, deadline)
        except OSError:
            pass
        finally:
            try:
                self.close_request(request)
            finally:
                self.discard_slots.release()

    def chat(self, body, expires_at, *, responses_api=False, client=None):
        if monotonic() >= expires_at:
            return error_response(ErrorCode.REQUEST_TIMEOUT)
        client_poll = None
        if client is not None:
            client_poll = poll()
            client_poll.register(client, POLLIN)
            # A request is the last inbound message on this connection.
            if client_poll.poll(0):
                raise ConnectionClosed()
        deadline = Deadline(expires_at, retain_background=self._retain_background)
        result = Queue(maxsize=1)
        with self.worker_lock:
            if self.chat_paused:
                return error_response(ErrorCode.BUSY)
            self.running.add(deadline)
        try:
            Thread(target=self._evaluate_chat, args=(body, deadline, result, responses_api), daemon=True).start()
        except RuntimeError:
            self._worker_finished(deadline)
            return error_response(ErrorCode.UPSTREAM_FAILURE)
        while True:
            remaining = max(0, expires_at - monotonic())
            wait = min(remaining, DISCONNECT_CHECK_SECONDS) if client_poll is not None else remaining
            try:
                answer = result.get(timeout=wait)
            except Empty:
                answer = None
            if client_poll is not None and client_poll.poll(0):
                self._cancel_chat(deadline)
                raise ConnectionClosed()
            if monotonic() >= expires_at:
                self._cancel_chat(deadline)
                return error_response(ErrorCode.REQUEST_TIMEOUT)
            if answer is not None:
                return self.service.publish_chat(*answer)

    def _evaluate_chat(self, body, deadline, result, responses_api):
        try:
            if responses_api:
                parse = partial(responses.request_input, allow_tools=self.service.allow_tools)
                answer = self.service.evaluate_request(body, deadline, parse=parse, render=responses.completion)
            else:
                answer = self.service.evaluate_chat(body, deadline)
        except Exception:
            answer = error_response(ErrorCode.UPSTREAM_FAILURE), None
        finally:
            self._worker_finished(deadline)
        # Only the owning handler can publish a result or its usage event.
        if monotonic() < deadline.expires_at:
            result.put_nowait(answer)

    def _cancel_chat(self, deadline):
        with self.worker_lock:
            if deadline in self.running:
                self._mark_lingering(deadline)
        deadline.cancel()

    def _worker_finished(self, deadline):
        with self.worker_lock:
            self.running.remove(deadline)
            if deadline in self.background:
                self._mark_lingering(deadline)
            else:
                self._clear_lingering(deadline)

    def _retain_background(self, deadline):
        with self.worker_lock:
            self.background[deadline] = self.background.get(deadline, 0) + 1

        def release():
            with self.worker_lock:
                if self.background[deadline] > 1:
                    self.background[deadline] -= 1
                else:
                    del self.background[deadline]
                    if deadline not in self.running:
                        self._clear_lingering(deadline)

        return release

    def _mark_lingering(self, deadline):
        self.lingering.add(deadline)
        if len(self.lingering) >= LINGERING_LIMIT:
            self.chat_paused = True

    def _clear_lingering(self, deadline):
        self.lingering.discard(deadline)
        if self.chat_paused and len(self.lingering) < LINGERING_RECOVERY:
            self.chat_paused = False

    def handle_error(self, request, client_address):
        # socketserver's default includes raw exception text and a traceback.
        pass


class _Handler(socketserver.BaseRequestHandler):
    rejected_body = None

    def _record_disconnect(self):
        sink = self.server.evidence_sink
        if sink:
            sink({"id": "chatcmpl-" + uuid4().hex, "http": None, "pid": os.getpid(),
                  "provider_result": "client_disconnected"})

    def _discard_after_response(self, connection, start, headers, deadline):
        # A client waiting for 100 Continue may never send a body after a final response.
        if start.endswith(b" HTTP/1.1") and b"expect" in headers and not select([self.request], [], [], 0)[0]:
            return
        values = headers.get(b"content-length", ())
        if len(values) != 1 or not values[0].isdigit():
            return
        digits = values[0].lstrip(b"0")
        # Passthrough permits longer decimal fields. Bound the integer conversion.
        length = MAX_DISCARD_BYTES if len(digits) > 10 else int(digits or b"0")
        if length:
            self.rejected_body = (connection, length, min(deadline, monotonic() + REJECTED_BODY_SECONDS))

    def handle(self):
        config = self.server.config
        admission = self.client_address
        started = admission.started
        auth_deadline = started + AUTH_SECONDS
        deadline = started + config.total_timeout
        read_deadline = min(deadline, started + config.connect_timeout)
        connection = SocketIO(self.request)
        local_auth_rejected = False
        head_route = None
        head_error = None
        chat_started = False
        try:
            routes = getattr(self.server.service, "passthrough_routes", ())

            def matching_route(start):
                return next((route for route in routes
                             if passthrough.is_target(start, route.contract)), None)
            route_deadline = None
            if routes:
                from . import passthrough

                def route_deadline(buffer, legacy_deadline):
                    nonlocal head_route
                    head_route = matching_route(buffer.partition(b"\r\n")[0])
                    if head_route is not None:
                        return min(auth_deadline, started + passthrough.REQUEST_SECONDS)
                    return legacy_deadline

            start, headers = connection.head(min(auth_deadline, read_deadline),
                                             route_deadline=route_deadline, peek_body=True)
            if (route := matching_route(start)) is not None:
                self._passthrough(route, start, headers, connection, started)
                return
            target, length = _request_head(start, headers, config)
            if length is None:
                local_auth_rejected = True
                response = error_response(ErrorCode.UNAUTHORIZED)
            elif not admission.admit(self.server.slots):
                response = error_response(ErrorCode.BUSY)
            elif length > config.body_limit:
                response = replace(error_response(
                    ErrorCode.INVALID_REQUEST,
                    message=f"Request body is {length} bytes and exceeds the {config.body_limit}-byte limit",
                    reason="body_limit_exceeded"), status=413)
            else:
                if _expects_continue(start, headers):
                    connection.send(b"HTTP/1.1 100 Continue\r\n\r\n", read_deadline)
                body = connection.body(length, read_deadline)
                if target == MODELS_PATH.encode():
                    response = self.server.service.models()
                else:
                    chat_started = True
                    response = self.server.chat(body, deadline, client=self.request,
                                                responses_api=target == responses.RESPONSES_PATH.encode())
        except (TimeoutError, socket.timeout):
            head_error = ErrorCode.REQUEST_TIMEOUT
            response = error_response(head_error)
        except (ConnectionClosed, ConnectionError):
            if chat_started:
                self._record_disconnect()
            return
        except OSError:
            return
        except _UnsupportedExpectation:
            response = error_response(ErrorCode.EXPECTATION_FAILED, message=EXPECT_UNSUPPORTED_MESSAGE,
                                      reason="expect_unsupported")
        except (WireError, ValueError):
            head_error = ErrorCode.INVALID_REQUEST
            response = error_response(head_error)

        try:
            before_admission = admission.slot is self.server.auth_slots
            send_deadline = min(deadline, auth_deadline) if before_admission else deadline
            expired = monotonic() >= send_deadline
            if expired:
                head_error = ErrorCode.REQUEST_TIMEOUT
                response = error_response(head_error)
            if head_error is not None and head_route is not None and head_route.contract.error_body is not None:
                response = replace(response, body=head_route.contract.error_body(
                    response.status, head_error.value))
            sink = self.server.evidence_sink
            evidence = response.completion or {}
            correlation = (evidence.get("id") or "chatcmpl-" + uuid4().hex) if sink else None
            data = _wire_response(response, correlation)
            if expired:
                # At the deadline a tiny fixed error may be sent only if the socket is writable now.
                self.request.setblocking(False)
                self.request.sendall(data)
            else:
                connection.send(data, send_deadline)
                if response.status in (413, 417) or (before_admission and response.status in (401, 503)):
                    self._discard_after_response(connection, start, headers, deadline)
            if sink:
                record = {**evidence, "id": correlation, "http": response.status, "pid": os.getpid(),
                          "provider_result": "accepted" if evidence else "no_completion"}
                if response.reason is not None:
                    record["reason"] = response.reason
                if local_auth_rejected and response.status == 401:
                    record["local_auth_rejected"] = True
                sink(record)
        except OSError as failure:
            if chat_started and (isinstance(failure, ConnectionError) or failure.errno in (ENOTCONN, ESHUTDOWN)):
                self._record_disconnect()

    def _passthrough(self, route, start, headers, connection, started):
        from . import passthrough

        contract = route.contract
        protocol = "HTTP/1.0" if start.endswith(b" HTTP/1.0") else "HTTP/1.1"
        sink = None
        code = ErrorCode.INVALID_REQUEST
        status = message = reason = None
        unread_body = True
        read_deadline = started + passthrough.REQUEST_SECONDS
        try:
            protocol, version, length, forwarded = passthrough.request_head(start, headers, self.server.config, contract)
            if not self.client_address.admit(self.server.slots):
                raise ProviderFailure(ErrorCode.BUSY)
            expect_continue = _expects_continue(start, headers)
            seconds = passthrough.TOTAL_SECONDS if not contract.models_path or version is None else passthrough.MODELS_SECONDS
            deadline = Deadline(monotonic() + seconds)
            with route.admit():
                if expect_continue:
                    connection.send(b"HTTP/1.1 100 Continue\r\n\r\n", read_deadline)
                unread_body = False
                body = connection.body(length, read_deadline)
                if select([self.request], [], [], 0)[0]:
                    if self.request.recv(1, socket.MSG_PEEK):
                        raise WireError()
                    self._record_disconnect()
                    return
                request = passthrough.Request(version, forwarded, body, contract)
                request.validate()
                sink = passthrough.HttpSink(connection, protocol, deadline)
                with passthrough.watch_disconnect(self.request, sink.disconnect):
                    route.call(request, deadline, sink)
                    sink.finish()
            return
        except _UnsupportedExpectation:
            code = ErrorCode.EXPECTATION_FAILED
            message = EXPECT_UNSUPPORTED_MESSAGE
            reason = "expect_unsupported"
        except passthrough.RequestTooLarge:
            status = 413
            if protocol == "HTTP/1.1" and b"expect" in headers:
                message = f"Request body exceeds the {contract.body_limit}-byte limit"
                reason = "body_limit_exceeded"
        except ProviderFailure as failure:
            code = failure.code
            if code not in (ErrorCode.UNAUTHORIZED, ErrorCode.BUSY, ErrorCode.REQUEST_TIMEOUT):
                code = ErrorCode.UPSTREAM_FAILURE
        except (TimeoutError, socket.timeout):
            code = ErrorCode.REQUEST_TIMEOUT
        except (ConnectionClosed, BrokenPipeError, ConnectionResetError):
            if sink is None:
                return
            code = ErrorCode.UPSTREAM_FAILURE
        except (EOFError, OSError, ValueError, TypeError, RecursionError):
            if sink is not None:
                code = ErrorCode.UPSTREAM_FAILURE
        finally:
            if sink is not None and sink.disconnected:
                self._record_disconnect()
        if sink is not None and (sink.started or sink.disconnected):
            return
        response = error_response(code, message=message, reason=reason)
        if status is not None:
            response = replace(response, status=status)
        if contract.error_body is not None:
            response = replace(response, body=contract.error_body(response.status, message or code.value))
        evidence_sink = self.server.evidence_sink
        correlation = "chatcmpl-" + uuid4().hex if evidence_sink and reason is not None else None
        try:
            self.request.setblocking(False)
            self.request.sendall(_wire_response(response, correlation, protocol=protocol,
                                                retry_after=1 if code == ErrorCode.BUSY else None))
            if unread_body and (response.status in (413, 417) or code in (ErrorCode.UNAUTHORIZED, ErrorCode.BUSY)):
                self._discard_after_response(connection, start, headers, read_deadline)
            if correlation is not None:
                evidence_sink({"id": correlation, "http": response.status, "pid": os.getpid(),
                               "provider_result": "no_completion", "reason": reason})
        except OSError:
            pass


def main(argv=None, *, service_factory, config_factory=Config.from_env, on_ready=None,
         evidence_sink=None, retiring=None, ready_prefix=READY_PREFIX, retirement_timeout=30,
         listener_factory=None):
    args = sys.argv[1:] if argv is None else argv
    if args:
        print(ErrorCode.INVALID_REQUEST.value, file=sys.stderr)
        return 2
    try:
        config = config_factory(os.environ)
        service = service_factory(config)
    except (OSError, ValueError, OverflowError, RecursionError):
        print(ErrorCode.INVALID_REQUEST.value, file=sys.stderr)
        return 2
    try:
        options = {"evidence_sink": evidence_sink} if evidence_sink is not None else {}
        if retiring is not None:
            options["retiring"] = retiring
        if listener_factory is not None:
            options["bind_and_activate"] = False
        with Broker(config, service, **options) as broker:
            if listener_factory is not None:
                broker.socket.close()
                broker.socket = listener_factory(config.address)
            prefix = ready_prefix(config) if callable(ready_prefix) else ready_prefix
            sys.stderr.write(prefix + config.authority + "\n")
            sys.stderr.flush()
            if on_ready is not None:
                on_ready()
            if retiring is not None:
                def close_on_retirement():
                    retiring.wait()
                    broker.shutdown()

                Thread(target=close_on_retirement, daemon=True).start()
                broker.serve_forever(poll_interval=0.05)
            else:
                broker.serve_forever()
        if retiring is not None and retiring.is_set():
            broker.wait_for_requests(retirement_timeout)
            return 75
    except KeyboardInterrupt:
        return 0
    except OSError:
        print("listen_failed", file=sys.stderr)
        return 1
    return 0
