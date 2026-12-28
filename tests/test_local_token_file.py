import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from portico.broker import Config


class LocalTokenFileTests(TestCase):
    token = "synthetic-local-token-for-file-testing"

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "token"
        self.path.write_bytes(b"\r\n" + self.token.encode() + b"\r\n")
        self.path.chmod(0o600)
        self.env = {"PORTICO_LOCAL_TOKEN_FILE": str(self.path)}

    def test_private_modes_and_line_endings(self):
        for mode in (0o400, 0o600):
            with self.subTest(mode=mode):
                self.path.chmod(mode)
                self.assertEqual(Config.from_env(self.env).token, self.token)
                self.assertEqual(self.env, {"PORTICO_LOCAL_TOKEN_FILE": str(self.path)})

    def test_rejects_wrong_owner(self):
        with patch("portico.broker.os.geteuid", return_value=self.path.stat().st_uid + 1):
            with self.assertRaises(ValueError):
                Config.from_env(self.env)

    def test_rejects_wrong_modes(self):
        for mode in (0o640, 0o604, 0o620, 0o602, 0o700):
            with self.subTest(mode=mode):
                self.path.chmod(mode)
                with self.assertRaises(ValueError):
                    Config.from_env(self.env)

        # Some filesystems clear special bits during chmod by an unprivileged user.
        self.path.chmod(0o600)
        info = self.path.stat()
        special_mode = SimpleNamespace(st_mode=info.st_mode | 0o6000, st_uid=info.st_uid)
        with patch("portico.broker.os.fstat", return_value=special_mode), self.assertRaises(ValueError):
            Config.from_env(self.env)

    def test_rejects_link_and_non_regular_files(self):
        link = self.path.with_name("link")
        link.symlink_to(self.path)
        fifo = link.with_name("fifo")
        os.mkfifo(fifo, 0o600)
        for path in (link, fifo, self.path.parent):
            with self.subTest(path=path.name), self.assertRaises(ValueError):
                Config.from_env({"PORTICO_LOCAL_TOKEN_FILE": str(path)})

    def test_rejects_invalid_contents_without_echoing_values(self):
        bad_values = (b"", b"\r\n", b"a" * 31, b"a" * 257, b"a" * 4097,
                      *(self.token.encode() + byte for byte in (b"\xff", b"\x00", b"\t", b" ", b":")),
                      self.token.encode() + b"\nfragment")
        for raw in bad_values:
            with self.subTest(length=len(raw)):
                self.path.write_bytes(raw)
                with self.assertRaises(ValueError) as caught:
                    Config.from_env(self.env)
                self.assertNotIn(self.token, str(caught.exception))

    def test_rejects_relative_or_missing_path(self):
        with self.assertRaises(ValueError):
            Config.from_env({"PORTICO_LOCAL_TOKEN_FILE": "token"})
        self.path.unlink()
        with self.assertRaises(OSError):
            Config.from_env(self.env)

    def test_rejects_both_variables_even_when_inline_value_is_empty(self):
        for token in (self.token, ""):
            with self.subTest(present=bool(token)), self.assertRaises(ValueError):
                Config.from_env(dict(self.env, PORTICO_LOCAL_TOKEN=token))
