import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase


class KeyLogStartupTests(TestCase):
    def assert_import(self, module, platform, removed):
        code = """
# Load native platform bindings before simulating another OS.
import importlib, os, ssl, subprocess, sys, urllib.request
platform, module = sys.argv[1:]
sys.platform = platform
assert "SSLKEYLOGFILE" in os.environ
importlib.import_module(module)
print("SSLKEYLOGFILE" in os.environ)
"""
        with TemporaryDirectory() as directory:
            keylog = Path(directory) / "tls.keys"
            result = subprocess.run([sys.executable, "-BS", "-c", code, platform, module],
                                    cwd=Path(__file__).resolve().parents[1],
                                    env={**os.environ, "SSLKEYLOGFILE": str(keylog)},
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(not removed))
            self.assertFalse(keylog.exists())

    def test_transport(self):
        for platform in ("linux", "darwin", "win32"):
            with self.subTest(platform=platform):
                self.assert_import("lanes.api.http_transport", platform, platform != "win32")
