"""Length-prefixed JSON frames for worker communication."""

import json
from struct import Struct
from time import monotonic


SIZE = Struct("!I")
LIMIT = 48 * 1024 * 1024
MAX_RESULT_FRAME = 88 * 1024 * 1024


def _pairs(items):
    value = dict(items)
    if len(value) != len(items):
        raise ValueError("duplicate field")
    return value


def _invalid_constant(_):
    raise ValueError("invalid JSON number")


def decode(data):
    return json.loads(data, object_pairs_hook=_pairs, parse_constant=_invalid_constant)


def remaining(expires):
    value = expires - monotonic()
    if value <= 0:
        raise TimeoutError()
    return value


def _receive(sock, size, expires):
    result = bytearray()
    while len(result) < size:
        sock.settimeout(remaining(expires))
        part = sock.recv(min(size - len(result), 65536))
        if not part:
            raise EOFError()
        result.extend(part)
    return result


def receive(sock, expires, *, limit=LIMIT):
    size, = SIZE.unpack(_receive(sock, SIZE.size, expires))
    if not 0 < size <= limit:
        raise ValueError("invalid frame size")
    return decode(_receive(sock, size, expires))


def send(sock, value, expires, *, limit=LIMIT, compact_utf8=False):
    if compact_utf8:
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    else:
        data = json.dumps(value, ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(data) > limit:
        raise ValueError("oversize frame")
    sock.settimeout(remaining(expires))
    sock.sendall(SIZE.pack(len(data)))
    sock.settimeout(remaining(expires))
    sock.sendall(data)
