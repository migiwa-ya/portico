"""Run the generated scripts through their shebangs with an untrusted cwd."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from setup.common import entries
from setup.mac import verify_review
from . import test_lane_deployment


class EntryFixture:
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cwd = Path(folder.name).resolve()
        self.root = self.cwd / "stage/release"
        for module in ("setup", "runtime", "presets", "json", "pathlib", "sitecustomize"):
            (self.cwd / (module + ".py")).write_text("raise SystemExit(99)\n")

    def command(self, name, pair):
        mode, data = pair
        self.assertEqual(mode, 0o555)
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
        link = self.cwd / name
        link.symlink_to(path)
        return link

    def invoke(self, *args):
        return subprocess.run(args, cwd=self.cwd, capture_output=True, timeout=10,
                              env={"PYTHONPATH": str(self.cwd), "PYTHONHOME": str(self.cwd)},
                              input=b'{"operation":"session.list"}')


class EntryTests(EntryFixture, TestCase):
    def test_cli(self):
        settings = test_lane_deployment.LaneDeploymentTests().arguments()
        del settings["snapshot"]
        binary = self.cwd / "bridge"
        binary.write_bytes(b"synthetic bridge")
        verify_review.build(settings, binary, self.root.parent)
        self.assertEqual({p.name for p in self.root.glob("portico-*")}, {"portico-gateway"})
        for platform in ("mac", "linux"):
            command = self.command("test-" + platform, entries.gateway_entries(sys.executable, platform)["portico"])
            for arg in ("--cli", "--help", "serve"):
                self.assertEqual(self.invoke(command, arg).returncode, 2)
            if platform == "mac":
                result = self.invoke(command)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(json.loads(result.stdout)["error_code"], "invalid_request")
                self.assertEqual(result.stderr, b"")

    def test_gateway_matches_direct_start(self):
        for platform in ("mac", "linux"):
            target = self.root / "python/runtime" / platform / "gateway.py"
            target.parent.mkdir(parents=True)
            target.write_text("""import json, os, signal, sys
if sys.platform == "linux":
    assert os.path.samefile("/proc/self/exe", sys.executable)
print(json.dumps([sys.argv, sys.executable, sys.flags.isolated, sys.dont_write_bytecode,
                  os.getcwd(), os.getenv("PYTHONPATH"), signal.getsignal(signal.SIGTERM)]))
print("diagnostic", file=sys.stderr)
raise SystemExit(17)
""")
            pair = entries.gateway_entries(sys.executable, platform)["portico-gateway"]
            command = self.command("gateway-" + platform, pair)
            direct = self.invoke(sys.executable, "-I", "-B", target)
            result = self.invoke(command)
            self.assertEqual(result.returncode, 17, result.stderr)
            self.assertEqual(result.stdout, direct.stdout)
            self.assertEqual(result.stderr, direct.stderr)
            for arg in ("--cli", "--help", "serve"):
                self.assertEqual(self.invoke(command, arg).returncode, 2)
