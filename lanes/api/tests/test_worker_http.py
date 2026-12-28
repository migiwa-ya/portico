from base64 import b64encode, urlsafe_b64encode
from dataclasses import replace
import json
from time import monotonic
import unittest
from urllib.parse import quote

from lanes.api.worker_http import AuthorizedHttpRequest, CredentialLease, contains_encoded_credential, exchange
from portico.contracts import Deadline, ErrorCode, ProviderFailure, ProviderResult, SealedRequest, Usage
from portico.credentials import contains_credential


class WorkerHttpTests(unittest.TestCase):
    def test_reflection_forms(self):
        secret = 'synthetic/"?~'
        unicode_escapes = "".join(f"\\u{ord(char):04x}" for char in secret)
        for shown in (secret, json.dumps(secret)[1:-1], unicode_escapes, quote(secret, safe=""),
                      b64encode(secret.encode()).decode(), urlsafe_b64encode(secret.encode()).decode().rstrip("=")):
            with self.subTest(shown=shown):
                self.assertTrue(contains_credential(shown, secret))
        self.assertFalse(contains_credential("normal text", secret))

    def test_base64_scan_recovers_alignment_at_clipped_edges(self):
        secret = "secRet"
        encoded = b64encode(b"xxxx" + secret.encode() + b"yyyyyy").decode()
        clipped = encoded[1:-2]
        self.assertFalse(contains_encoded_credential(clipped, secret))
        self.assertTrue(contains_encoded_credential(clipped, secret, clipped=True))

    def test_lease_can_only_be_claimed_once(self):
        deadline = Deadline(monotonic() + 10)
        lease = CredentialLease(deadline, "synthetic")
        self.assertEqual(lease.claim(), "synthetic")
        with self.assertRaises(ProviderFailure):
            lease.claim()
        revoked = CredentialLease(deadline, "synthetic")
        revoked.revoke()
        with self.assertRaises(ProviderFailure):
            revoked.claim()

    def test_authorized_headers_are_absent_from_repr(self):
        sealed = SealedRequest("test", "POST", "https://example.invalid/", (), b"{}", 1, 1024)
        signed = replace(sealed, headers=(("authorization", "Bearer synthetic-value"),))
        authorized = AuthorizedHttpRequest(sealed, signed, "authorization", ("synthetic-value",))
        for item in (authorized, authorized.request):
            self.assertNotIn("synthetic-value", repr(item))

    def test_rejects_modified_seal_and_cancelled_deadline_before_send(self):
        for change in ("body", "deadline"):
            with self.subTest(change=change):
                request = SealedRequest("test", "POST", "https://example.invalid/", (), b"{}", 1, 1024,
                                        Deadline(monotonic() + 10))

                class Credentials:
                    def authorize(self, seal):
                        signed = replace(seal, headers=(("authorization", "Bearer synthetic"),))
                        if change == "body":
                            signed = replace(signed, body=b"[]")
                        else:
                            seal.deadline.cancel()
                        return AuthorizedHttpRequest(seal, signed, "authorization", ("synthetic",))

                class Transport:
                    def send(self, request):
                        raise AssertionError("send must not run")

                with self.assertRaises(ProviderFailure) as failure:
                    exchange(request, lambda body: ProviderResult("ok", "stop", 0, Usage()), Credentials(), Transport())
                code = ErrorCode.CREDENTIAL_UNAVAILABLE if change == "body" else ErrorCode.REQUEST_TIMEOUT
                self.assertEqual(failure.exception.code, code)
