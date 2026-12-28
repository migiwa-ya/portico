"""Verify GitHub Actions OIDC tokens and reserve their one-time identities."""

import base64
from contextlib import closing
from hashlib import sha256
from hmac import compare_digest
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic, time
from types import MappingProxyType

from lanes.api.http_transport import UrllibTransport
from lanes.api.worker_http import ExactHttpRequest
from portico.contracts import Deadline, ProviderFailure, SealedRequest


ISSUER = "https://token.actions.githubusercontent.com"
JWKS_URL = ISSUER + "/.well-known/jwks"
JWKS_BYTES = 64 * 1024
CACHE_TTL = 300
REFRESH_INTERVAL = 30
CLOCK_SKEW = 5
MAX_TOKEN_AGE = 300
MAX_TOKEN_LIFETIME = 3600
_TOKEN_BYTES = 16 * 1024
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_IDENTIFIER = re.compile(r"[!-~]{1,256}")
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


class OIDCRejected(ValueError):
    """A fixed rejection category suitable for reporting by a caller."""


def _decode(segment):
    if type(segment) is not str or not _BASE64URL.fullmatch(segment):
        raise ValueError()
    data = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
    if base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii") != segment:
        raise ValueError()
    return data


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def _reject_constant(_):
    raise ValueError()


def _json_object(data):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if type(obj) is not dict:
        raise ValueError()
    return obj


def _key_id(value):
    return type(value) is str and _IDENTIFIER.fullmatch(value) is not None


def _rsa_key(row):
    if (type(row) is not dict or not _key_id(row.get("kid")) or row.get("kty") != "RSA"
            or row.get("alg", "RS256") != "RS256" or row.get("use", "sig") != "sig"
            or row.get("key_ops", ["verify"]) != ["verify"]):
        raise ValueError()
    modulus, exponent = (_decode(row.get(name)) for name in ("n", "e"))
    if modulus[0] == 0 or exponent[0] == 0 or len(modulus) > 512 or len(exponent) > 4:
        raise ValueError()
    n, e = int.from_bytes(modulus, "big"), int.from_bytes(exponent, "big")
    if not 2048 <= n.bit_length() <= 4096 or n % 2 == 0 or e < 3 or e % 2 == 0:
        raise ValueError()
    return row["kid"], (n, e, len(modulus))


def _signature_valid(key, message, signature):
    n, e, size = key
    if len(signature) != size:
        return False
    encoded_signature = int.from_bytes(signature, "big")
    if encoded_signature >= n:
        return False
    digest_info = _SHA256_DIGEST_INFO + sha256(message).digest()
    expected = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    actual = pow(encoded_signature, e, n).to_bytes(size, "big")
    return compare_digest(actual, expected)


def fetch_jwks():
    """Fetch only the fixed issuer's JWKS over the shared bounded TLS transport."""
    request = SealedRequest("github-oidc", "GET", JWKS_URL, (("accept", "application/json"),), b"",
                            5, JWKS_BYTES, deadline=Deadline(monotonic() + 5))
    return UrllibTransport().send(ExactHttpRequest(request, public_only=True))


class JWKSCache:
    def __init__(self, fetch=fetch_jwks, *, clock=monotonic):
        self._fetch = fetch
        self._clock = clock
        self._lock = Lock()
        self._keys = {}
        self._expires = float("-inf")
        self._retry_at = float("-inf")
        self._refresh_at = float("-inf")

    def _refresh(self, now):
        try:
            data = self._fetch()
            if type(data) is not bytes or len(data) > JWKS_BYTES:
                raise ValueError()
            rows = _json_object(data).get("keys")
            if type(rows) is not list or not 1 <= len(rows) <= 64:
                raise ValueError()
            keys = dict(_rsa_key(row) for row in rows)
            if len(keys) != len(rows):
                raise ValueError()
        except (OSError, ValueError, ProviderFailure, RecursionError):
            self._keys = {}
            self._expires = float("-inf")
            self._retry_at = self._clock() + REFRESH_INTERVAL
            raise OIDCRejected("jwks_unavailable") from None
        self._keys = keys
        self._expires = now + CACHE_TTL
        if self._clock() >= self._expires:
            raise OIDCRejected("jwks_unavailable")

    def key(self, kid):
        with self._lock:
            now = self._clock()
            if now >= self._expires:
                if now < self._retry_at:
                    raise OIDCRejected("jwks_unavailable")
                self._refresh(now)
                # A fresh fetch already resolved this lookup.
                if kid not in self._keys:
                    self._refresh_at = self._clock() + REFRESH_INTERVAL
            elif kid not in self._keys and now >= self._refresh_at:
                self._refresh_at = now + REFRESH_INTERVAL
                self._refresh(now)
            if kid not in self._keys:
                raise OIDCRejected("unknown_kid")
            return self._keys[kid]


class ReplayStore:
    """Share one SQLite file across receivers in a trusted private directory."""

    def __init__(self, path):
        self._path = Path(path).absolute()

    def reserve(self, issuer, jti, expires, *, clock):
        try:
            with closing(sqlite3.connect(self._path, timeout=2)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                now = clock()
                if expires <= now:
                    raise OIDCRejected("invalid_time")
                db.execute("""CREATE TABLE IF NOT EXISTS oidc_replay (
                    issuer TEXT NOT NULL, jti TEXT NOT NULL, expires INTEGER NOT NULL,
                    PRIMARY KEY (issuer, jti)
                )""")
                db.execute("CREATE INDEX IF NOT EXISTS oidc_replay_expiry ON oidc_replay (expires)")
                db.execute("DELETE FROM oidc_replay WHERE expires <= ?", (now,))
                inserted = db.execute("INSERT OR IGNORE INTO oidc_replay VALUES (?, ?, ?)",
                                      (issuer, jti, expires)).rowcount
        except (sqlite3.Error, OSError):
            raise OIDCRejected("replay_store_unavailable") from None
        if inserted != 1:
            raise OIDCRejected("replay")


class GitHubOIDCVerifier:
    def __init__(self, audience, keys, replay, *, clock=time):
        if type(audience) is not str or not audience:
            raise ValueError("invalid_audience")
        self._audience = audience
        self._keys = keys
        self._replay = replay
        self._clock = clock

    def verify(self, token):
        try:
            if type(token) is not str or len(token) > _TOKEN_BYTES:
                raise ValueError()
            header_part, claims_part, signature_part = token.split(".")
            header = _json_object(_decode(header_part))
            signature = _decode(signature_part)
            payload = _decode(claims_part)
        except (ValueError, RecursionError):
            raise OIDCRejected("malformed_token") from None
        if header.get("alg") != "RS256":
            raise OIDCRejected("invalid_algorithm")
        if set(header) & {"crit", "b64"} or not _key_id(header.get("kid")):
            raise OIDCRejected("invalid_header")
        key = self._keys.key(header["kid"])
        if not _signature_valid(key, (header_part + "." + claims_part).encode("ascii"), signature):
            raise OIDCRejected("invalid_signature")
        try:
            claims = _json_object(payload)
        except (ValueError, RecursionError):
            raise OIDCRejected("malformed_token") from None
        if claims.get("iss") != ISSUER:
            raise OIDCRejected("invalid_issuer")
        if claims.get("aud") != self._audience:
            raise OIDCRejected("invalid_audience")
        exp, iat, nbf = (claims.get(name) for name in ("exp", "iat", "nbf"))
        now = self._clock()
        if (any(type(value) is not int or not 0 <= value < 2**63 - CLOCK_SKEW for value in (exp, iat, nbf))
                or not 0 < exp - iat <= MAX_TOKEN_LIFETIME or nbf >= exp
                or not now - MAX_TOKEN_AGE - CLOCK_SKEW <= iat <= now + CLOCK_SKEW
                or nbf > now + CLOCK_SKEW or exp + CLOCK_SKEW <= now):
            raise OIDCRejected("invalid_time")
        if not _key_id(claims.get("jti")):
            raise OIDCRejected("invalid_jti")
        self._replay.reserve(ISSUER, claims["jti"], exp + CLOCK_SKEW, clock=self._clock)
        return MappingProxyType(claims)
