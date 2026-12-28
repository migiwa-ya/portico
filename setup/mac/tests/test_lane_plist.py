from pathlib import PurePosixPath
import plistlib
from unittest import TestCase

from setup.mac.lane_plist import lane_plist, valid_script
from runtime.mac.launcher import launcher
from .test_lane_deployment import PYTHON


class LanePlistTests(TestCase):
    root = PurePosixPath("/Library/Portico")
    lane_users = {"opencode-go-api": "_portico_opencode_go_api", "gemini-api": "_portico_gemini_api"}
    entry = "runtime/mac/lane_entry.py"

    def test_minimum_framework_version(self):
        for minor in (10, 11, 12, 13, 14):
            series = f"3.{minor}"
            release = dict(PYTHON, version=series + ".0", executable=PYTHON["executable"].replace("3.13", series))
            if minor < 13:
                with self.assertRaises(ValueError):
                    launcher(release)
            else:
                self.assertEqual(launcher(release).name, "python" + series)

    def test_each_lane_has_a_distinct_uid_and_socket(self):
        for lane, user in self.lane_users.items():
            with self.subTest(lane=lane):
                data = lane_plist(self.root, lane, "local.portico", 502, self.entry, lane_users=self.lane_users, python=launcher(PYTHON))
                config = plistlib.loads(data)
                self.assertEqual(config["Label"], "local.portico." + lane)
                self.assertEqual(config["UserName"], user)
                self.assertEqual(config["ProgramArguments"],
                                 [str(launcher(PYTHON)), "-I", "-B", str(self.root / "python" / self.entry), lane])
                self.assertEqual(config["Umask"], 0o077)
                self.assertEqual(config["Sockets"]["Requests"], {
                    "SockType": "stream",
                    "SockPathName": str(self.root / "run" / (lane + ".sock")),
                    "SockPathOwner": 0,
                    "SockPathGroup": 502,
                    "SockPathMode": 0o660,
                })
                self.assertEqual(data, lane_plist(self.root, lane, "local.portico", 502, self.entry, lane_users=self.lane_users, python=launcher(PYTHON)))

    def test_bridge_script_paths(self):
        for path in ("runtime/mac/lane_entry.py", "presets/colab/relay.py", "runtime/a1_b.py"):
            self.assertTrue(valid_script(path))
        for path in ("job.py", "setup/job.py", "/runtime/job.py", "other/job.py", "runtime/../job.py", "runtime/./job.py",
                     "runtime//job.py", "runtime/a-b.py", "runtime/1job.py", "runtime/_job.py", "runtime/Job.py",
                     "runtime/job.py/", "runtime/job.py.py", "runtime/job.py\n", "presets/a\0b.py", "runtime/job", None):
            with self.subTest(path=path):
                self.assertFalse(valid_script(path))

    def test_refuses_entry_point_outside_release(self):
        for entry in ("/tmp/daemon.py", "/Library/Portico/../daemon.py", "daemon.py"):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                lane_plist(self.root, "gemini-api", "local.portico", 502, entry, lane_users=self.lane_users, python=launcher(PYTHON))
