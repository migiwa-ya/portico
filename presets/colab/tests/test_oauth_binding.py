from unittest import TestCase

from lanes.api.google_oauth import parse_oauth_credential
from setup.common.shapes import permits_credential
from tests.test_oauth_egress import VALUE, credential_cases


class OAuthBindingTests(TestCase):
    def test_python_bridge_validates_oauth_and_api_key_rows(self):
        oauth = {"shape": "op", "credential_format": "oauth-refresh"}
        for case in credential_cases():
            with self.subTest(case=case):
                self.assertEqual(permits_credential(case["value"], oauth, case.get("bootstrap")), case["expected"])
        self.assertEqual(parse_oauth_credential(" " + VALUE + "\r\n")[0], VALUE)
        self.assertTrue(permits_credential("prefix-" + "A" * 16, {"shape": "chat", "prefix": "prefix-"}))
        self.assertFalse(permits_credential(VALUE, {"shape": "op", "prefix": "prefix-"}))
