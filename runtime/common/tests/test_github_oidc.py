import base64
from hashlib import sha256
import json
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from runtime.common import github_oidc as oidc

# OpenSSL-generated test-only RSA key and independently signed RS256 vector.
MODULUS = int(
    "a66c50fbbfad7ffcd3c807c6398ce8f2d8a09dd991fbe3f5a404c7b0a40fdb27f1a412993239c3bf"
    "6086503116cac2c99339d56cbcc22cfbecaa7456abe7f6c608a3a6d952dbec05ccead310dc1e2130"
    "a1519cdf957f3f0331a52c5bf8ec83fb887008d20084aa1c8932cd43e7d61479c9a0ef49a760ceed"
    "66e7139697a5414d07af08c753e89494bd767dd8ac7bb2f6df719323b439c3732bd49e027f50b227"
    "f5fc75acc4d4456bec7f2510e7ee6cdae96ed3f6cb8ca92c1c37956af26608588c5ec76a0b2b3476"
    "44984203c81a2f33b5c16559489777b24b721ffc090e35d5038459a859862e189d7b46a7704a8039"
    "dd1eb3bc1362cd564b6fd7ca15a38953", 16,
)
PRIVATE_EXPONENT = int(
    "39b759f49d1aa6470009a0cc99bbe9340375dc988e7cdda79c9cfdc62077d1490e9018d5216a901d"
    "08743c4e71f99ac93eb271769715fe74d6349d494bb01450c4c140c5a0eb5d74fb86baf15f6d6194"
    "547611e2269e2d33c5dd633f785a4a418b2553a1c5053d5bcd271db1fdaeac863a2b82a13817a65c"
    "05f280c41ace7891179593ea40058761fe3e816892baa8d2ea3c99c37da9f776a7f40b24fd15d4f6"
    "870e96af3dc2c6ed97d0d8d5c5a7e681fb7147e0924a1b75ab6c34740b0d2bfc2417b62cfba13f6f"
    "f5db7b5e63af578aee33f292ac80dc4e1e0a7dc7955dde02aee4c0ef00f65eb3f1d6b85c71294cd6"
    "5493cdbab049321fc9828021486f7c25", 16,
)
VECTOR = (
    "eyJhbGciOiJSUzI1NiIsImtpZCI6ImZpcnN0In0.eyJpc3MiOiJodHRwczovL3Rva2VuLmFjdGlvbnMu"
    "Z2l0aHVidXNlcmNvbnRlbnQuY29tIiwiYXVkIjoidXJuOnRlc3Q6ZGlzdHJpYnV0aW9uIiwiZXhwIjox"
    "MTIwLCJpYXQiOjEwMDAsIm5iZiI6MTAwMCwianRpIjoidmVjdG9yIn0.cibCsNfmVDAjfXbcD3tM7YC8"
    "Tqef1GX8mKoUb2y6QpfsHTwLnU26cT9K4by0OE2aUIK8LBm7qqESI9tnFZ_X3dZ6r5FBMvzMT4i6YK7r"
    "Msksu1hn5VVtRSPIdn1C1PV61icLwe0uT22_MTpCh9gbKNMLMWbWm5DR55TCpNI1OJ7eqAz_sSROMsXU"
    "9Ighx0pLfQerV76ZwuvNFhJPdxXMVtY6CSa9DOYqS0orDrwK-LESPxPWYB3d4FSADkkSBGoPBFcKrGOi"
    "ouZpT9V_4hNhZZUUl1NkvLHEj1lf_2bHu8dfISMlGAg7Y4YhlGQoHO0djK4fX2LGl6RLxtUEXuyj7A"
)

AUDIENCE = "urn:test:distribution"
CLAIMS = dict(iss=oidc.ISSUER, aud=AUDIENCE, exp=1120, iat=1000, nbf=1000, jti="vector")


def encode(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def jwk(kid="first", **changes):
    return dict({"kid": kid, "kty": "RSA", "use": "sig", "alg": "RS256",
                 "e": "AQAB", "n": encode(MODULUS.to_bytes(256, "big"))}, **changes)


def document(*keys):
    return json.dumps({"keys": keys}).encode()


def token(*, header=None, payload=None, encoded_message=None, **changes):
    if header is None:
        header = b'{"alg":"RS256","kid":"first"}'
    if payload is None:
        payload = json.dumps(dict(CLAIMS, **changes)).encode()
    signed = encode(header) + "." + encode(payload)
    if encoded_message is None:
        # Construct signatures for claim tests independent of verifier helpers.
        encoded_message = (bytes.fromhex("0001") + b"\xff" * 202
                           + bytes.fromhex("003031300d060960864801650304020105000420")
                           + sha256(signed.encode()).digest())
    sig = pow(int.from_bytes(encoded_message, "big"), PRIVATE_EXPONENT, MODULUS)
    return signed + "." + encode(sig.to_bytes(256, "big"))


def reserve_in_process(path):
    verifier = oidc.GitHubOIDCVerifier(AUDIENCE, oidc.JWKSCache(lambda: document(jwk())),
                                       oidc.ReplayStore(path), clock=lambda: 1000)
    try:
        verifier.verify(VECTOR)
    except oidc.OIDCRejected as error:
        return str(error)
    return "accepted"


def reserve_at_barrier(path, barrier, results):
    barrier.wait(timeout=10)
    results.put(reserve_in_process(path))


class GitHubOIDCTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "replays.sqlite3"
        self.now = 1000
        self.elapsed = 0
        self.fetch_calls = 0
        self.response = document(jwk())
        self.keys = oidc.JWKSCache(self.fetch, clock=lambda: self.elapsed)
        self.verifier = oidc.GitHubOIDCVerifier(AUDIENCE, self.keys, oidc.ReplayStore(self.path),
                                                clock=lambda: self.now)

    def fetch(self):
        self.fetch_calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        return self.response

    def reject(self, value, reason):
        with self.assertRaises(oidc.OIDCRejected) as caught:
            self.verifier.verify(value)
        self.assertEqual(str(caught.exception), reason)

    def test_openssl_vector_and_restart_replay(self):
        self.assertEqual(self.verifier.verify(VECTOR), CLAIMS)
        self.assertEqual(reserve_in_process(self.path), "replay")

    def test_tampered_signature_payload_signature_length_and_integer_range(self):
        head, body, sig = VECTOR.split(".")
        for candidate in (
            head + "." + body + "." + ("B" if sig[0] == "A" else "A") + sig[1:],
            head + "." + encode(json.dumps(dict(CLAIMS, jti="altered")).encode()) + "." + sig,
            head + "." + body + ".AA",
            head + "." + body + "." + encode(MODULUS.to_bytes(256, "big")),
            token(encoded_message=b"\x00\x01" + b"\xff" * 253 + b"\x00"),
        ):
            with self.subTest(case=candidate[:30]):
                self.reject(candidate, "invalid_signature")

    def test_rejects_algorithms_and_malformed_headers_before_fetch(self):
        for alg in (b"none", b"HS256"):
            self.reject(token(header=b'{"alg":"' + alg + b'","kid":"first"}'), "invalid_algorithm")
        self.reject(token(header=b'{"alg":"RS256","alg":"RS256","kid":"first"}'), "malformed_token")
        self.reject(token(header=b'{"alg":"RS256","kid":"first","crit":["x"]}'), "invalid_header")
        self.reject(token(header=b'{"alg":"RS256"}'), "invalid_header")
        self.reject(VECTOR + ".AA", "malformed_token")
        self.reject(VECTOR + "=", "malformed_token")
        self.assertEqual(self.fetch_calls, 0)

    def test_rejects_duplicate_payload_claim(self):
        self.reject(token(payload=b'{"iss":"x","iss":"y"}'), "malformed_token")

    def test_rejects_issuer_audience_and_missing_jti(self):
        self.reject(token(iss="https://issuer.invalid"), "invalid_issuer")
        self.reject(token(aud="other"), "invalid_audience")
        self.reject(token(aud=[AUDIENCE]), "invalid_audience")
        self.reject(token(payload=json.dumps({k: v for k, v in CLAIMS.items() if k != "jti"}).encode()),
                    "invalid_jti")
        self.assertEqual(self.verifier.verify(VECTOR), CLAIMS)

    def test_rejects_invalid_times_and_limits_clock_skew(self):
        for overrides in ({"exp": 995, "iat": 900, "nbf": 900}, {"iat": 1006}, {"nbf": 1006},
                          {"exp": 4601}, {"iat": 1000.0}, {"nbf": True}, {"exp": None},
                          {"iat": 694, "exp": 1120}):
            with self.subTest(overrides=overrides):
                self.reject(token(**overrides), "invalid_time")
        self.assertEqual(self.verifier.verify(token(iat=1005, nbf=1005))["iat"], 1005)

    def test_accepts_one_hour_lifetime_with_fresh_issuance(self):
        self.assertEqual(self.verifier.verify(token(exp=4600))["exp"], 4600)

    def test_rotation_refreshes_once_and_limits_unknown_kids(self):
        self.keys.key("first")
        missing = token(header=b'{"alg":"RS256","kid":"rotated","jku":"https://ignored.invalid"}')
        self.reject(missing, "unknown_kid")
        self.assertEqual(self.fetch_calls, 2)
        self.response = document(jwk("rotated"))
        self.reject(missing, "unknown_kid")
        self.assertEqual(self.fetch_calls, 2)
        self.elapsed += oidc.REFRESH_INTERVAL
        self.assertEqual(self.verifier.verify(missing), CLAIMS)
        self.reject(VECTOR, "unknown_kid")
        self.assertEqual(self.fetch_calls, 3)

    def test_expired_keys_and_failed_refresh_are_rejected(self):
        self.keys.key("first")
        self.elapsed = oidc.CACHE_TTL
        self.response = OSError("fetch error")
        self.reject(VECTOR, "jwks_unavailable")
        self.reject(VECTOR, "jwks_unavailable")
        self.assertEqual(self.fetch_calls, 2)
        self.response = document(jwk())
        self.elapsed += oidc.REFRESH_INTERVAL
        self.assertEqual(self.verifier.verify(VECTOR), CLAIMS)

    def test_rejects_invalid_and_ambiguous_jwks(self):
        for value in (document(jwk(), jwk()), document(jwk(kty="EC")), document(jwk(use="enc")),
                      document(jwk(alg="PS256")), document(jwk(key_ops=["sign"])),
                      document(jwk(e="Ag")), document(jwk(n="AQ")), b'{"keys":[],"keys":[]}',
                      b" " * (oidc.JWKS_BYTES + 1)):
            with self.subTest(value=value[:35]), self.assertRaisesRegex(oidc.OIDCRejected, "^jwks_unavailable$"):
                oidc.JWKSCache(lambda: value).key("first")

    def test_replay_window_covers_skew_and_expires(self):
        self.verifier.verify(VECTOR)
        self.now = CLAIMS["exp"] + oidc.CLOCK_SKEW - 1
        self.reject(VECTOR, "replay")
        self.now += 1
        self.reject(VECTOR, "invalid_time")
        renewed = token(iat=self.now, nbf=self.now, exp=self.now + 120)
        self.assertEqual(self.verifier.verify(renewed)["jti"], "vector")

    def test_concurrent_processes_admit_one_reservation(self):
        context = get_context("spawn")
        barrier = context.Barrier(3)
        results = context.Queue()
        self.addCleanup(results.close)
        peers = [context.Process(target=reserve_at_barrier, args=(self.path, barrier, results))
                 for _ in range(3)]
        for process in peers:
            process.start()
        try:
            self.assertCountEqual([results.get(timeout=15) for _ in peers], ["accepted", "replay", "replay"])
        finally:
            for process in peers:
                process.join(timeout=2)
                if process.is_alive():
                    process.kill()
                    process.join()

    def test_database_failure_rejects(self):
        self.path.mkdir()
        self.reject(VECTOR, "replay_store_unavailable")

    def test_https_fetch_uses_fixed_bounded_transport(self):
        def receipt(_transport, exact):
            self.assertEqual(exact.request.url, oidc.JWKS_URL)
            self.assertEqual(exact.request.method, "GET")
            self.assertEqual(exact.request.body, b"")
            self.assertLessEqual(exact.request.timeout(), 5)
            self.assertEqual(exact.request.response_limit_bytes, oidc.JWKS_BYTES)
            self.assertTrue(exact.public_only)
            self.assertFalse(_transport.ambient_proxy)
            return self.response

        with patch.object(oidc.UrllibTransport, "send", autospec=True, side_effect=receipt):
            self.assertEqual(oidc.fetch_jwks(), self.response)
