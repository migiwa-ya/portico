"""Strict PKCS#8 parsing and JOSE signatures for the worker's two JWT issuers."""

import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import math

from lanes.api.jwt_credentials import GOOGLE_FORMAT, PRIVATE_KEY_PEM, parse_signing_envelope


_RSA = bytes.fromhex("2a864886f70d010101")
_EC = bytes.fromhex("2a8648ce3d0201")
_P256 = bytes.fromhex("2a8648ce3d030107")
P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
     0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5, 1)
_INFINITY = (0, 1, 0)


class _DER:
    def __init__(self, data):
        self._data = data
        self._offset = 0

    def __bool__(self):
        return self._offset < len(self._data)

    def next_is(self, tag):
        return bool(self) and self._data[self._offset] == tag

    def take(self, tag):
        offset = self._offset
        if offset + 2 > len(self._data) or self._data[offset] != tag:
            raise ValueError()
        length = self._data[offset + 1]
        offset += 2
        if length >= 128:
            width = length - 128
            if not 1 <= width <= 4 or offset + width > len(self._data) or self._data[offset] == 0:
                raise ValueError()
            length = int.from_bytes(self._data[offset:offset + width], "big")
            offset += width
            if length < 128:
                raise ValueError()
        self._offset = offset + length
        if self._offset > len(self._data):
            raise ValueError()
        return self._data[offset:self._offset]

    def integer(self):
        value = self.take(2)
        if not value or value[0] >= 128 or len(value) > 1 and value[0] == 0 and value[1] < 128:
            raise ValueError()
        return int.from_bytes(value, "big")

    def end(self):
        if self:
            raise ValueError()


def _sequence(data):
    outer = _DER(data)
    inner = _DER(outer.take(48))
    outer.end()
    return inner


def _select(flag, left, right):
    mask = -int(flag)
    return tuple(a ^ ((a ^ b) & mask) for a, b in zip(left, right))


def _double(point):
    x, y, z = point
    zz = z * z % P
    yy = y * y % P
    slope = 3 * (x - zz) * (x + zz) % P
    side = 4 * x * yy % P
    xx = (slope * slope - 2 * side) % P
    return xx, (slope * (side - xx) - 8 * yy * yy) % P, 2 * y * z % P


def _add(left, right):
    x1, y1, z1 = left
    x2, y2, z2 = right
    zz1, zz2 = z1 * z1 % P, z2 * z2 % P
    u1, u2 = x1 * zz2 % P, x2 * zz1 % P
    s1, s2 = y1 * z2 * zz2 % P, y2 * z1 * zz1 % P
    h, delta = (u2 - u1) % P, (s2 - s1) % P
    hh = h * h % P
    hhh, side = h * hh % P, u1 * hh % P
    xx = (delta * delta - hhh - 2 * side) % P
    result = (xx, (delta * (side - xx) - s1 * hhh) % P, h * z1 * z2 % P)
    result = _select((h == 0) & (delta == 0), result, _double(left))
    result = _select(z1 == 0, result, right)
    return _select(z2 == 0, result, left)


def _multiply(scalar, point):
    # Fixed-width ladder with arithmetic selection. Python integers are not constant-time.
    low, high = _INFINITY, point
    for shift in range(255, -1, -1):
        bit = (scalar >> shift) & 1
        combined = _add(low, high)
        doubled = _double(_select(bit, low, high))
        low, high = _select(bit, doubled, combined), _select(bit, combined, doubled)
    return low


def _affine(point):
    x, y, z = point
    inverse = pow(z, P - 2, P)
    return x * inverse**2 % P, y * inverse**3 % P


def _octets(value):
    return value.to_bytes(32, "big")


def _nonces(private, digest):
    """RFC 6979 section 3.2, including the retry transition."""
    def mac(key, data):
        return hmac.digest(key, data, "sha256")

    seed = _octets(private) + _octets(int.from_bytes(digest, "big") % N)
    key, value = bytes(32), b"\x01" * 32
    key = mac(key, value + b"\x00" + seed)
    value = mac(key, value)
    key = mac(key, value + b"\x01" + seed)
    value = mac(key, value)
    while True:
        value = mac(key, value)
        candidate = int.from_bytes(value, "big")
        if 1 <= candidate < N:
            yield candidate
        key = mac(key, value + b"\x00")
        value = mac(key, value)


@dataclass(repr=False)
class _RSAKey:
    modulus: int
    exponent: int
    private: int

    def sign(self, message):
        digest_info = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(message).digest()
        width = (self.modulus.bit_length() + 7) // 8
        encoded = b"\x00\x01" + b"\xff" * (width - len(digest_info) - 3) + b"\x00" + digest_info
        representative = int.from_bytes(encoded, "big")
        signature = pow(representative, self.private, self.modulus)
        if pow(signature, self.exponent, self.modulus) != representative:
            raise ValueError("RSA signature self-check failed")
        return signature.to_bytes(width, "big")


@dataclass(repr=False)
class _ECKey:
    private: int
    public: tuple

    def sign(self, message):
        digest = hashlib.sha256(message).digest()
        z = int.from_bytes(digest, "big")
        for nonce in _nonces(self.private, digest):
            r = _affine(_multiply(nonce, G))[0] % N
            s = pow(nonce, N - 2, N) * (z + r * self.private) % N
            if r and s:
                reciprocal = pow(s, N - 2, N)
                point = _add(_multiply(z * reciprocal % N, G),
                             _multiply(r * reciprocal % N, self.public))
                if point[2] == 0 or _affine(point)[0] % N != r:
                    raise ValueError("ECDSA signature self-check failed")
                return _octets(r) + _octets(s)


def _rsa(data):
    inner = _sequence(data)
    version, n, e, d, p, q, dp, dq, coefficient = (inner.integer() for _ in range(9))
    inner.end()
    if (version != 0 or n.bit_length() < 2048 or not 3 <= e < min(n, 2**32) or e % 2 == 0
            or not 1 < d < n or min(p, q) <= 2 or p % 2 == 0 or q % 2 == 0 or p == q or p * q != n
            or e * d % math.lcm(p - 1, q - 1) != 1 or dp != d % (p - 1) or dq != d % (q - 1)
            or not 0 < coefficient < p or coefficient * q % p != 1):
        raise ValueError()
    return _RSAKey(n, e, d), (d, p, q, dp, dq, coefficient)


def _ec(data):
    inner = _sequence(data)
    if inner.integer() != 1:
        raise ValueError()
    scalar = inner.take(4)
    private = int.from_bytes(scalar, "big")
    if len(scalar) != 32 or not 1 <= private < N:
        raise ValueError()
    public = _multiply(private, G)
    if inner.next_is(0xa0):
        params = _DER(inner.take(0xa0))
        if params.take(6) != _P256:
            raise ValueError()
        params.end()
    if inner:
        bits = _DER(inner.take(0xa1))
        encoded = bits.take(3)
        bits.end()
        x, y = _affine(public)
        uncompressed = b"\x00\x04" + _octets(x) + _octets(y)
        compressed = bytes((0, 2 + y % 2)) + _octets(x)
        if encoded not in (uncompressed, compressed):
            raise ValueError()
    inner.end()
    return _ECKey(private, public), (private,)


def parse_pkcs8(pem, algorithm):
    """Return a signing key and the representations to check for in responses."""
    try:
        match = PRIVATE_KEY_PEM.fullmatch(pem)
        if match is None:
            raise ValueError()
        payload = match[1].replace("\r", "").replace("\n", "")
        der = base64.b64decode(payload, validate=True)
        if base64.b64encode(der).decode("ascii") != payload:
            raise ValueError()
        outer = _sequence(der)
        if outer.integer() != 0:
            raise ValueError()
        identifier = _DER(outer.take(48))
        oid = identifier.take(6)
        data = outer.take(4)
        outer.end()
        if algorithm == "RS256" and oid == _RSA:
            if identifier and identifier.take(5) != b"":
                raise ValueError()
            identifier.end()
            key, numbers = _rsa(data)
        elif algorithm == "ES256" and oid == _EC and identifier.take(6) == _P256:
            identifier.end()
            key, numbers = _ec(data)
        else:
            raise ValueError()
        secrets = {pem, match[1], payload, der, data, der.hex(), der.hex().upper()}
        secrets.update(line for line in match[1].splitlines() if len(line) >= 16)
        for number in numbers:
            hexadecimal = format(number, "x")
            if algorithm == "ES256":
                secrets.update((_octets(number), hexadecimal.zfill(64), hexadecimal.upper().zfill(64)))
            for value in (str(number), hexadecimal, hexadecimal.upper(), "0x" + hexadecimal, "0X" + hexadecimal.upper()):
                secrets.add(value)
        return key, secrets
    except (TypeError, ValueError):
        raise ValueError("invalid PKCS#8 signing key") from None


def compact_jwt(key, header, claims):
    def encode(raw):
        return base64.urlsafe_b64encode(raw).rstrip(b"=")

    components = (encode(json.dumps(part, separators=(",", ":"), allow_nan=False).encode("ascii"))
                  for part in (header, claims))
    message = b".".join(components)
    return (message + b"." + encode(key.sign(message))).decode("ascii")


@dataclass(repr=False)
class SignedCredential:
    kind: str
    key: object
    metadata: dict
    secrets: set


def parse_signed_credential(raw, kind):
    metadata = parse_signing_envelope(raw, kind)
    key, secrets = parse_pkcs8(metadata.pop("private_key"), "RS256" if kind == GOOGLE_FORMAT else "ES256")
    return SignedCredential(kind, key, metadata, secrets)
