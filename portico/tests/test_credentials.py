from base64 import b64encode, urlsafe_b64encode
import json
from random import Random
from string import ascii_letters, digits
from unittest import TestCase
from urllib.parse import quote, quote_plus

from portico.credentials import contains_credential


def escapes(value):
    yield "URL", quote(value, safe="")
    yield "form", quote_plus(value, safe="")
    yield "JSON Unicode", "".join(f"\\u{ord(char):04x}" for char in value)


def representations(secret):
    yield "plain", secret
    yield "JSON", json.dumps(secret)[1:-1]
    yield from escapes(secret)
    # The detector matches Base64 of the original bytes at each decoding step.
    for encoding in ("utf-8", "utf-16-le"):
        for encode in (b64encode, urlsafe_b64encode):
            label = f"{encoding} {encode.__name__}"
            value = encode(secret.encode(encoding)).decode("ascii")
            yield label, value
            yield label + " unpadded", value.rstrip("=")


class CredentialTests(TestCase):
    def test_embedded_encodings(self):
        rng = Random(1230)
        alphabet = ascii_letters + digits + ' +/=?%_"\\é猫'
        for sample in range(64):
            secret = "demo-" + "".join(rng.choices(alphabet, k=rng.randrange(16, 48)))
            for inner, value in representations(secret):
                for outer, shown in (("none", value), *escapes(value)):
                    with self.subTest(sample=sample, inner=inner, outer=outer):
                        self.assertTrue(contains_credential(f"before[{shown}]after", secret))
