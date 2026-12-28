import json
import subprocess
from unittest import TestCase

from setup.common import verification_failure as failure


class VerificationFailureTests(TestCase):
    def test_reason(self):
        for error, expected in (
            (ValueError("known: /private\nextra"), "known"),
            (json.JSONDecodeError("private", "", 0), "invalid JSON in verification data"),
            (UnicodeError("private"), "invalid text encoding in verification data"),
            (FileNotFoundError("private"), "required verification file or command not found"),
            (NotADirectoryError("private"), "unexpected verification path type"),
            (IsADirectoryError("private"), "unexpected verification path type"),
            (PermissionError("private"), "permission denied during deployment verification"),
            (subprocess.CalledProcessError(1, ["cmd", "private"]), "query failed"),
            (subprocess.CalledProcessError(1, []), "runtime or library inspection failed"),
        ):
            with self.subTest(error=error):
                self.assertIsInstance(error, failure.VERIFICATION_ERRORS)
                self.assertEqual(failure.reason(error, {"cmd": "query failed"}, str), expected)

    def test_unexpected_errors_propagate(self):
        for error in (KeyError(), TypeError(), AttributeError(), OSError()):
            self.assertNotIsInstance(error, failure.VERIFICATION_ERRORS)
            with self.assertRaises(type(error)):
                failure.reason(error, {}, str)
