from base64 import b64decode, b64encode, urlsafe_b64decode
from hashlib import sha256
import json
from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless

from lanes.api.jwt_signing import G, _ECKey, _multiply, _nonces, compact_jwt, parse_pkcs8
from tests.signing_fixtures import (
    TEST_EC_PEM, TEST_EC_PUBLIC, TEST_ENCRYPTED_PEM, TEST_RSA_PEM, TEST_RSA_SIGNATURE,
    TEST_WRONG_CURVE_PEM,
)


def decode_segment(segment):
    return urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def unpack_jwt(token):
    header, payload, signature = token.split(".")
    return json.loads(decode_segment(header)), json.loads(decode_segment(payload)), decode_segment(signature)


def _asn1_integer(raw):
    raw = raw.lstrip(b"\0") or b"\0"
    if raw[0] & 128:
        raw = b"\0" + raw
    return bytes((2, len(raw))) + raw


class JWTSigningTests(TestCase):
    def test_rfc6979_p256_sha256(self):
        private = int("C9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721", 16)
        key = _ECKey(private, _multiply(private, G))
        for message, nonce, r, s in (
            (b"sample", "a6e3c57dd01abe90086538398355dd4c3b17aa873382b0f24d6129493d8aad60",
             "efd48b2aacb6a8fd1140dd9cd45e81d69d2c877b56aaf991c34d0ea84eaf3716",
             "f7cb1c942d657c41d436c7a1b6e29f65f3e900dbb9aff4064dc4ab2f843acda8"),
            (b"test", "d16b6ae827f17175e040871a1c7ec3500192c4c92677336ec2537acaee0008e0",
             "f1abb023518351cd71d881567b1ea663ed3efcf6c5132b354f28d3b0b7d38367",
             "019f4113742a2b14bd25926b49c649155f267e60d3814b4c0cc84250e46f0083"),
        ):
            with self.subTest(message=message):
                self.assertEqual(next(_nonces(private, sha256(message).digest())), int(nonce, 16))
                self.assertEqual(key.sign(message), bytes.fromhex(r + s))

    def test_rsa_matches_openssl_fixture(self):
        key, _ = parse_pkcs8(TEST_RSA_PEM, "RS256")
        # Captured from openssl dgst -sha256 -sign with the synthetic fixture key.
        self.assertEqual(key.sign(b"Portico signing fixture"), b64decode(TEST_RSA_SIGNATURE))

    @skipUnless(which("openssl"), "requires OpenSSL")
    def test_ecdsa_jwt_verified_by_openssl(self):
        key, _ = parse_pkcs8(TEST_EC_PEM, "ES256")
        token = compact_jwt(key, {"alg": "ES256"}, {"aud": "fixture"})
        self.assertNotRegex(token, r"[\s=]")
        message, _ = token.rsplit(".", 1)
        self.assertEqual(decode_segment(message.split(".")[0]), b'{"alg":"ES256"}')
        _, _, signature = unpack_jwt(token)
        self.assertEqual(len(signature), 64)
        pair = _asn1_integer(signature[:32]) + _asn1_integer(signature[32:])
        with TemporaryDirectory() as work:
            public, sig = Path(work, "pub.pem"), Path(work, "signature.der")
            public.write_text(TEST_EC_PUBLIC)
            sig.write_bytes(bytes((48, len(pair))) + pair)
            result = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(public),
                                     "-signature", str(sig)], input=message.encode(), capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejects_malformed_or_unsupported_private_keys(self):
        head, *body, foot = TEST_EC_PEM.splitlines()
        der = b64decode("".join(body))
        wrong_public = der[:-1] + bytes((der[-1] ^ 1,))
        for invalid in (
            TEST_WRONG_CURVE_PEM, TEST_ENCRYPTED_PEM, TEST_RSA_PEM,
            TEST_EC_PEM.replace("PRIVATE KEY", "EC PRIVATE KEY"),
            TEST_EC_PEM + "extra",
            *(f"{head}\n{b64encode(changed).decode()}\n{foot}\n" for changed in
              (der + b"\0", der[:-1], b"\x31" + der[1:], wrong_public,
               b"\x30\x81" + der[1:])),
        ):
            with self.assertRaisesRegex(ValueError, "^invalid PKCS#8 signing key$"):
                parse_pkcs8(invalid, "ES256")
