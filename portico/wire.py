"""Bounded one-request HTTP/1.x framing for the loopback connection."""

import re
from socket import MSG_PEEK
from time import monotonic


MAX_HEAD_BYTES = 16384
HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
TCP_HOST = "127.0.0.1"
TCP_PORT = 18765
AUTHORITY = f"{TCP_HOST}:{TCP_PORT}"
ADDRESS = (TCP_HOST, TCP_PORT)


class WireError(ValueError):
    pass


class ConnectionClosed(EOFError):
    pass


def remaining(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError()
    return seconds


def content_length(headers, limit=None):
    values = headers.get(b"content-length")
    if not values or len(values) != 1 or re.fullmatch(rb"[0-9]{1,10}", values[0]) is None:
        raise WireError()
    length = int(values[0])
    if limit is not None and length > limit:
        raise WireError()
    return length


class SocketIO:
    def __init__(self, sock):
        self.sock = sock
        self.buffer = b""
        self._peeked_body_size = 0

    def _recv(self, size, deadline):
        self.sock.settimeout(remaining(deadline))
        chunk = self.sock.recv(size)
        if not chunk:
            raise ConnectionClosed()
        return chunk

    def head(self, deadline, *, route_deadline=None, peek_body=False):
        while True:
            current_deadline = route_deadline(self.buffer, deadline) if route_deadline else deadline
            end = self.buffer.find(b"\r\n\r\n")
            if end >= 0:
                if route_deadline:
                    remaining(current_deadline)
                head, self.buffer = self.buffer[:end], self.buffer[end + 4:]
                break
            space = MAX_HEAD_BYTES - len(self.buffer)
            if not space:
                raise WireError()
            size = min(4096, space)
            if peek_body or route_deadline:
                # Stop at the delimiter so the caller can validate headers before consuming the body.
                self.sock.settimeout(remaining(current_deadline))
                pending = self.sock.recv(size, MSG_PEEK)
                if not pending:
                    raise ConnectionClosed()
                tail = self.buffer[-3:]
                end = (tail + pending).find(b"\r\n\r\n")
                size = len(pending) if end < 0 else end + 4 - len(tail)
                if end >= 0 and route_deadline is None:
                    self._peeked_body_size = len(pending) - size
            self.buffer += self._recv(size, current_deadline)
        start, *lines = head.split(b"\r\n")
        headers = {}
        for line in lines:
            key, separator, value = line.partition(b":")
            if not separator or not HEADER_NAME.fullmatch(key) or any(
                byte != 9 and (byte < 32 or byte == 127) for byte in value
            ):
                raise WireError()
            headers.setdefault(key.lower(), []).append(value.strip(b" \t"))
        return start, headers

    def body(self, length, deadline):
        if max(self._peeked_body_size, len(self.buffer)) > length:
            raise WireError()
        body = bytearray(self.buffer)
        self.buffer = b""
        self._peeked_body_size = 0
        while len(body) < length:
            body.extend(self._recv(min(65536, length - len(body)), deadline))
        remaining(deadline)
        return bytes(body)

    def discard(self, length, deadline):
        length -= len(self.buffer)
        self.buffer = b""
        self._peeked_body_size = 0
        if length <= 0:
            return
        buffer = bytearray(min(length, 65536))
        while length:
            self.sock.settimeout(remaining(deadline))
            count = self.sock.recv_into(buffer, min(length, len(buffer)))
            if not count:
                return
            length -= count

    def send(self, data, deadline):
        self.sock.settimeout(remaining(deadline))
        self.sock.sendall(data)
