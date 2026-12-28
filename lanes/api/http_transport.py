"""Bounded HTTPS transport shared by API lanes."""

from contextlib import nullcontext
from contextvars import ContextVar
from functools import partial
from http.client import HTTPException, HTTPResponse
from io import BufferedReader, RawIOBase
from ipaddress import ip_address, ip_network
import os
from queue import Empty, Queue
from socket import AF_INET, AF_INET6, SHUT_RDWR, SOCK_STREAM, getaddrinfo, socket, timeout as SocketTimeout
import ssl
import sys
from threading import Thread
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

from portico.contracts import ErrorCode, ProviderFailure, SealedRequest

from .worker_http import AuthorizedHttpRequest, ExactHttpRequest


# Some Linux OpenSSL builds open SSLKEYLOGFILE in SSL_CTX_new itself.
# The current python.org macOS build does not, but create_default_context
# can still log keys without -E/-I. Drop the variable before any contexts
# or threads, including for future OpenSSL builds that read it directly.
if sys.platform in ("linux", "darwin"):
    os.environ.pop("SSLKEYLOGFILE", None)


WRITE_CHUNK_BYTES = 16 * 1024
# The python.org macOS build ships no CA bundle, so load_default_certs() trusts nothing there.
# Use the OS-maintained, root-owned bundle instead of adding certifi to the approved worker.
MACOS_ROOTS = "/etc/ssl/cert.pem"
GITHUB_LOG_PROXY = ("127.0.0.1", 14443)
_CONNECT_AUTHORIZATION = ContextVar("portico_connect_authorization")


def _urllib_request(request: SealedRequest) -> Request:
    return Request(request.url, data=request.body if request.body or request.method != "GET" else None, method=request.method, headers=dict(request.headers))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

    def http_error_302(self, req, fp, code, msg, headers):
        raise HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _interrupt_socket(sock):
    try:
        if isinstance(sock, ssl.SSLSocket):
            # Preserve the TLS layer while another thread is inside send/read.
            socket.shutdown(sock, SHUT_RDWR)
        else:
            sock.shutdown(SHUT_RDWR)
    except OSError:
        pass


class _DeadlineReader(RawIOBase):
    """Apply the request deadline even while HTTPResponse is reading framing lines."""

    def __init__(self, buffered, sock, timeout):
        self.buffered = buffered
        self.sock = sock
        self.timeout = timeout

    def readable(self):
        return True

    def readinto(self, target):
        self.sock.settimeout(self.timeout())
        chunk = self.buffered.read1(len(target))
        self.timeout()
        target[:len(chunk)] = chunk
        return len(chunk)

    def interrupt(self):
        # shutdown wakes an in-flight recv without waiting for the buffered file's lock.
        # The response context then closes the file and releases the socket.
        _interrupt_socket(self.sock)

    def close(self):
        try:
            self.buffered.close()
        finally:
            super().close()


def _read_bounded(response, limit: int, request: SealedRequest, stop=None, *, clip=False, sink=None) -> bytes:
    if request.deadline is not None and isinstance(response, HTTPResponse) and response.fp is not None:
        # Preserve bytes buffered while reading headers. The new buffer bounds each
        # refill of a chunk-size/trailer line, even within one HTTPResponse.read1().
        reader = response.fp.raw
        if not isinstance(reader, _DeadlineReader):
            reader = _DeadlineReader(response.fp, reader._sock, request.timeout)
            response.fp = BufferedReader(reader)
        with request.deadline.interrupt_with(reader.interrupt):
            return _read_body(response, limit, request, stop, clip, sink)
    return _read_body(response, limit, request, stop, clip, sink)


def _read_body(response, limit, request, stop=None, clip=False, sink=None):
    body = bytearray()
    size = 0
    read = response.read if request.deadline is None else getattr(response, "read1", response.read)
    if stop is not None:
        read = response.readline
    while size <= limit:
        timeout = request.timeout()
        if request.deadline is not None:
            # urllib returns http.client.HTTPResponse for successful HTTPS.
            raw = getattr(getattr(response, "fp", None), "raw", None)
            sock = getattr(raw, "_sock", None)
            if sock is not None:
                sock.settimeout(timeout)
        space = limit + int(not clip) - size
        if not space:
            return bytes(body)
        chunk = read(space if stop is not None else min(65536, space))
        request.timeout()
        if not chunk:
            if getattr(response, "length", None):
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
            return bytes(body)
        size += len(chunk)
        if size > limit:
            break
        if sink is None:
            body.extend(chunk)
        else:
            sink(chunk)
        if stop is not None and stop(chunk):
            return bytes(body)
    raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)


def _tls_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if sys.platform == "darwin":
        context.load_verify_locations(cafile=MACOS_ROOTS)
    else:
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    return context


# Include special-purpose ranges Python 3.9's is_global misses. Restrict IPv6
# to currently allocated global-unicast space and exclude transition ranges.
SPECIAL_NETWORKS = tuple(map(ip_network, (
    "192.0.0.0/24", "192.31.196.0/24", "192.52.193.0/24", "192.88.99.0/24", "192.175.48.0/24",
    "2001::/23", "2002::/16", "2620:4f:8000::/48", "3fff::/20",
)))
IPV6_UNICAST = ip_network("2000::/3")


def _public_address(value):
    address = ip_address(value)
    return (address.is_global and not address.is_multicast and not address.is_reserved
            and (address.version == 4 or address in IPV6_UNICAST)
            and not any(address in network for network in SPECIAL_NETWORKS))


def _connect_tcp(address, _timeout, source_address, *, remaining, deadline=None, observe=None, public_only=False):
    results = Queue(maxsize=1)
    remaining()
    release = deadline.retain_background() if deadline else lambda: None

    def resolve():
        try:
            outcome = getaddrinfo(*address, type=SOCK_STREAM)
        except OSError as error:
            outcome = error
        finally:
            release()
        results.put(outcome)

    try:
        Thread(target=resolve, daemon=True).start()
    except BaseException:
        release()
        raise
    try:
        addresses = results.get(timeout=remaining())
    except Empty:
        error = TimeoutError()
        if observe is not None:
            observe("upstream_dns_failed", error=error)
        raise error from None
    remaining()
    if isinstance(addresses, OSError):
        if observe is not None:
            observe("upstream_dns_failed", error=addresses)
        raise addresses
    # Verify the exact sockaddr used below. A second DNS lookup could return
    # a different address. Reject mixed answers before opening any socket.
    if public_only and any(not _public_address(endpoint[0]) for _, _, _, _, endpoint in addresses):
        raise OSError("upstream address disallowed")
    return _dial(addresses, source_address, remaining, observe)


def _dial(addresses, source_address, remaining, observe):
    last_error = None
    for family, kind, protocol, _, endpoint in addresses:
        sock = None
        try:
            sock = socket(family, kind, protocol)
            if source_address:
                sock.bind(source_address)
            sock.settimeout(remaining())
            sock.connect(endpoint)
            sock.settimeout(remaining())
            return sock
        except OSError as error:
            if sock is not None:
                sock.close()
            last_error = error
        except BaseException:
            sock.close()
            raise
    error = last_error or OSError("proxy address unavailable")
    if observe is not None:
        observe("upstream_connect_failed", error=error)
    remaining()
    raise error


def _connect_pinned(addresses, authority, _timeout, source_address, *, remaining, observe):
    candidates = []
    port = authority[1]
    for value in addresses:
        ip = ip_address(value)
        family = AF_INET if ip.version == 4 else AF_INET6
        endpoint = (str(ip), port) if family == AF_INET else (str(ip), port, 0, 0)
        candidates.append((family, SOCK_STREAM, 0, "", endpoint))
    return _dial(candidates, source_address, remaining, observe)


def _origin_connect(sock, token, origin_host, remaining):
    header = f"Portico-Connect-Token: {token}\r\n" if token else ""
    frame = f"CONNECT {origin_host}:443 HTTP/1.1\r\n{header}\r\n".encode("ascii")
    sock.settimeout(remaining())
    sock.sendall(frame)
    response = bytearray()
    # The tunnel starts immediately after the header. Do not buffer TLS bytes.
    while len(response) < 512:
        sock.settimeout(remaining())
        chunk = sock.recv(1)
        if not chunk:
            break
        response.extend(chunk)
        if response.endswith(b"\r\n\r\n"):
            if response == b"HTTP/1.1 200 Connection Established\r\n\r\n":
                return
            break
    raise OSError("origin proxy rejected CONNECT")


def _authenticated_connect(connection, response_class, connect_timeout, origin_host):
    sock = connection.sock
    authorization = _CONNECT_AUTHORIZATION.get()
    host = f"{origin_host}:443"
    connect = (f"CONNECT {host} HTTP/1.1\r\nHost: {host}\r\n"
               f"Proxy-Authorization: {authorization}\r\n\r\n").encode("ascii")
    sock.settimeout(connect_timeout())
    sock.sendall(connect)
    with response_class(sock, method="CONNECT") as response:
        response.begin()
        if response.status != 200:
            raise OSError("managed proxy rejected CONNECT")


class _DeadlineHTTPSHandler(HTTPSHandler):
    def __init__(self, request, *, proxy_authorization=None, connected_socket=None, observe=None,
                 mark_sent=None, public_only=False, pinned=None, origin_proxy=False, origin_token=None,
                 bound_response_headers=False, **kwargs):
        super().__init__(**kwargs)
        self.request = request
        self.proxy_authorization = proxy_authorization
        self.connected_socket = connected_socket
        self.connected_socket_used = False
        self.observe = observe
        self.mark_sent = mark_sent
        self.public_only = public_only
        self.pinned = pinned
        self.origin_proxy = origin_proxy
        self.origin_token = origin_token
        self.bound_response_headers = bound_response_headers

    def do_open(self, http_class, req, **kwargs):
        request = self.request
        authenticated = self.proxy_authorization is not None

        def connect_factory(*args, **options):
            connection = http_class(*args, **options)
            connect_expires = monotonic() + options["timeout"]

            def connect_timeout():
                left = connect_expires - monotonic()
                if left <= 0:
                    raise TimeoutError()
                return min(left, request.timeout())

            if self.pinned is not None:
                connection._create_connection = partial(_connect_pinned, self.pinned, remaining=connect_timeout,
                                                        observe=self.observe)
            elif self.connected_socket is None:
                connection._create_connection = partial(_connect_tcp, remaining=connect_timeout,
                                                        deadline=request.deadline, observe=self.observe,
                                                        public_only=self.public_only)
            else:
                def use_connected_socket(_address, _timeout, _source_address):
                    if self.connected_socket_used:
                        raise OSError("connection already consumed")
                    self.connected_socket_used = True
                    self.connected_socket.settimeout(connect_timeout())
                    return self.connected_socket

                connection._create_connection = use_connected_socket
            original_tunnel = connection._tunnel
            response_class = connection.response_class

            def bounded_response(timeout, sock, *args, **kwargs):
                response = response_class(sock, *args, **kwargs)
                response.fp = BufferedReader(_DeadlineReader(response.fp, sock, timeout))
                return response

            connect_response = partial(bounded_response, connect_timeout)
            if self.bound_response_headers:
                connection.response_class = partial(bounded_response, request.timeout)

            def tunnel():
                # Keep authentication on the raw CONNECT writer, outside audit/Request headers.
                deadline = request.deadline
                sock = connection.sock
                interrupt = deadline.interrupt_with(lambda: _interrupt_socket(sock)) if deadline else nullcontext()
                with interrupt:
                    if self.origin_proxy:
                        _origin_connect(sock, self.origin_token, urlsplit(request.url).hostname, connect_timeout)
                    elif authenticated:
                        _authenticated_connect(connection, connect_response, connect_timeout,
                                               urlsplit(request.url).hostname)
                    else:
                        prior_response = connection.response_class
                        connection.response_class = connect_response
                        try:
                            original_tunnel()
                        finally:
                            connection.response_class = prior_response
                    sock.settimeout(connect_timeout())

            connection._tunnel = tunnel
            if request.deadline is None:
                return connection
            send_connect = connection.send
            connecting = False

            def deadline_send(data):
                nonlocal connecting
                if connection.sock is None:
                    connection.timeout = connect_timeout()
                    connecting = True
                    try:
                        connection.connect()
                        connect_timeout()
                    finally:
                        connecting = False
                sock = connection.sock
                if connecting:
                    # Some Python versions send proxy CONNECT through this hook.
                    sock.settimeout(connect_timeout())
                    send_connect(data)
                    return

                # http.client supplies headers and each body chunk separately.
                # A short TLS write leaves the remaining bytes for the next send.
                pending = memoryview(data)
                with request.deadline.interrupt_with(lambda: _interrupt_socket(sock)):
                    while pending:
                        sock.settimeout(request.timeout())
                        request.timeout()
                        if self.mark_sent is not None:
                            self.mark_sent()
                        written = sock.send(pending[:WRITE_CHUNK_BYTES])
                        if written <= 0:
                            raise OSError("TLS write made no progress")
                        pending = pending[written:]
                    request.timeout()

            connection.send = deadline_send
            return connection

        if not authenticated:
            return super().do_open(connect_factory, req, **kwargs)
        token = _CONNECT_AUTHORIZATION.set(self.proxy_authorization)
        try:
            return super().do_open(connect_factory, req, **kwargs)
        finally:
            _CONNECT_AUTHORIZATION.reset(token)


class UrllibTransport:
    def __init__(self, *, direct_proxy=None, connect_timeout=None, ambient_proxy=False, observe=None,
                 fixed_addresses=None, origin_token=None, github_log_proxy=None, bound_response_headers=False,
                 direct_public_pins=False):
        if direct_public_pins and (fixed_addresses is None or origin_token is not None or github_log_proxy is not None):
            raise ValueError("direct public pins require fixed addresses without a proxy")
        self.direct_proxy = direct_proxy
        self.connect_timeout = connect_timeout
        self.ambient_proxy = ambient_proxy
        self._observe = observe
        self._fixed_addresses = fixed_addresses
        self._direct_public_pins = direct_public_pins
        self._origin_token = origin_token
        self._github_log_proxy = github_log_proxy
        self._bound_response_headers = bound_response_headers

    def send(self, authorized, *, connected_socket=None, sink=None):
        """Take ownership of a supervisor-connected stream for one exchange."""
        with connected_socket if connected_socket is not None else nullcontext():
            authorized.check(authorized.seal)
            options = {}
            if isinstance(authorized, ExactHttpRequest):
                options.update(receipt=authorized.receipt, error_statuses=authorized.error_statuses,
                               headers_only=authorized.headers_only, clip_body=authorized.clip_body,
                               signed_url=authorized.signed_url)
            if isinstance(authorized, (AuthorizedHttpRequest, ExactHttpRequest)) and authorized.project_error is not None:
                options["project_error"] = authorized.project_error
            if sink is not None:
                options["sink"] = sink
            return self._send(authorized.request, connected_socket=connected_socket,
                              on_send=authorized.on_send,
                              public_only=getattr(authorized, "public_only", False) is True, **options)

    def _send(self, request, *, connected_socket=None, on_send=None, public_only=False,
              receipt=None, error_statuses=(), project_error=None, headers_only=False,
              clip_body=False, signed_url=False, sink=None):
        try:
            origin = urlsplit(request.url)
            port = origin.port
        except ValueError:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or (origin.query and not (signed_url and public_only
                                       or getattr(request.binding, "dynamic_requests", False)))
                or origin.fragment or any(ord(char) <= 32 for char in request.url)
                or (port is not None and not 0 < port < 65536)
                or any(name.lower() in {"host", "proxy-authorization"} for name, _ in request.headers)):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        if public_only and (request.deadline is None or self.direct_proxy is not None
                            or self.ambient_proxy or connected_socket is not None):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        host = origin.netloc
        pinned = origin_token = None
        proxy_address = None
        if signed_url and self._github_log_proxy is not None:
            if not self._github_log_proxy:
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, request_sent=False)
            proxy_address = GITHUB_LOG_PROXY
            pinned = (proxy_address[0],)
        if self._fixed_addresses is not None:
            if (request.deadline is None or self.direct_proxy is not None or self.ambient_proxy
                    or connected_socket is not None or port not in (None, 443)):
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
            # Public requests normally require the origin proxy. Only explicitly
            # pinned public destinations may connect directly without its token.
            if public_only and not self._direct_public_pins:
                origin_token = self._origin_token
                if origin_token is None:
                    raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, request_sent=False)
                proxy_address = ("127.0.0.1", 443)
                pinned = (proxy_address[0],)
            else:
                pinned = self._fixed_addresses.get(origin.hostname)
                if not pinned or public_only and any(not _public_address(ip) for ip in pinned):
                    raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        limit = request.response_limit_bytes
        if (type(limit) is not int or limit < 1
                or (connected_socket is not None and request.deadline is None)):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        observed_failure = False
        rate_limited = False
        details = None
        request_sent = None if request.deadline is None else False

        def mark_sent():
            nonlocal request_sent
            if request_sent is False and on_send is not None:
                on_send()
            request_sent = True

        def observe(event, **details):
            if self._observe is not None:
                try:
                    self._observe(event, host=origin.hostname, **details)
                except Exception:
                    pass

        def observe_failure(event, **details):
            nonlocal observed_failure
            observed_failure = True
            observe(event, **details)

        observe("upstream_send")
        try:
            try:
                context = _tls_context()
            except (OSError, ValueError) as error:
                observe_failure("upstream_tls_failed", error=error)
                raise
            if self._observe is not None:
                wrap_socket = context.wrap_socket

                def observe_handshake(*args, **kwargs):
                    try:
                        return wrap_socket(*args, **kwargs)
                    except (OSError, ValueError) as error:
                        observe_failure("upstream_tls_failed", error=error)
                        raise

                context.wrap_socket = observe_handshake
            outbound = _urllib_request(request)
            if self.direct_proxy is None:
                if proxy_address is not None:
                    outbound.set_proxy(f"{proxy_address[0]}:{proxy_address[1]}", "https")
                    outbound.add_unredirected_header("Host", origin.hostname)
                # Ambient proxy lookup is opt-in for the existing broker entry point.
                handler = (HTTPSHandler(context=context) if request.deadline is None
                           else _DeadlineHTTPSHandler(request, context=context, connected_socket=connected_socket,
                                                      mark_sent=mark_sent, public_only=public_only,
                                                      bound_response_headers=self._bound_response_headers,
                                                      pinned=pinned, origin_proxy=proxy_address is not None,
                                                      origin_token=origin_token,
                                                      observe=observe_failure if self._observe is not None else None))
                handlers = () if self.ambient_proxy and connected_socket is None else (ProxyHandler({}),)
                opener = build_opener(_NoRedirect(), handler, *handlers)
            else:
                # Set CONNECT explicitly and suppress urllib's ambient proxy/bypass lookup.
                outbound.set_proxy(self.direct_proxy.authority, "https")
                # set_proxy rewrites Request.host, which urllib would otherwise use for the POST.
                outbound.add_unredirected_header("Host", host)
                handler = _DeadlineHTTPSHandler(request, context=context,
                                                proxy_authorization=self.direct_proxy.authorization,
                                                connected_socket=connected_socket, mark_sent=mark_sent,
                                                bound_response_headers=self._bound_response_headers,
                                                observe=observe_failure if self._observe is not None else None)
                opener = build_opener(_NoRedirect(), handler, ProxyHandler({}))
            timeout = request.timeout()
            if self.connect_timeout is not None:
                timeout = min(timeout, self.connect_timeout)
            with opener.open(outbound, timeout=timeout) as response:
                if self._observe is not None:
                    observe("upstream_http_status", status=getattr(response, "status", None))
                if receipt is not None:
                    receipt(response.status, response.headers)
                stop = (getattr(receipt, "event_line", None)
                        if receipt is not None and response.headers.get_content_type() == "text/event-stream" else None)
                return b"" if headers_only else _read_bounded(response, limit, request, stop, clip=clip_body, sink=sink)
        except ProviderFailure as failure:
            raise ProviderFailure(failure.code, failure.status, request_sent=request_sent) from None
        except HTTPError as error:
            status = error.code
            if status in error_statuses and receipt is not None:
                try:
                    with error:
                        receipt(status, error.headers)
                        return b"" if headers_only else _read_bounded(error.fp, limit, request)
                except ProviderFailure as failure:
                    raise ProviderFailure(failure.code, request_sent=request_sent) from None
                except (OSError, HTTPException, ValueError) as failure:
                    code = (ErrorCode.REQUEST_TIMEOUT if isinstance(failure, (TimeoutError, SocketTimeout))
                            else ErrorCode.UPSTREAM_FAILURE)
                    raise ProviderFailure(code, request_sent=request_sent) from None
            observe("upstream_http_status", status=status)
            rate_limited = status in (403, 429) and (
                error.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in error.headers
            ) if error.headers is not None else False
            code = ErrorCode.UNAUTHORIZED if status in (401, 403) else ErrorCode.UPSTREAM_FAILURE
            with error:
                if project_error is not None and error.fp is not None:
                    try:
                        body = _read_bounded(error.fp, min(limit, 64 * 1024), request)
                        override, details = project_error(status, body)
                        code = override or code
                    except (ProviderFailure, OSError, HTTPException, ValueError):
                        pass
        except (OSError, HTTPException, ValueError) as error:
            status = None
            cause = error.reason if isinstance(error, URLError) else error
            if not observed_failure:
                event = "upstream_tls_failed" if isinstance(cause, ssl.SSLError) else "upstream_io_failed"
                observe(event, error=cause)
            code = ErrorCode.UPSTREAM_FAILURE
            if request.deadline is not None and isinstance(cause, (TimeoutError, SocketTimeout)):
                code = ErrorCode.REQUEST_TIMEOUT
        if status is None:
            try:
                request.timeout()
            except ProviderFailure as failure:
                raise ProviderFailure(failure.code, request_sent=request_sent) from None
        raise ProviderFailure(code, status, rate_limited=rate_limited, request_sent=request_sent, details=details)
