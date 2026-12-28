import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from setup.mac import verify_review
from . import test_lane_deployment


class CommonPayloadTests(TestCase):
    def test_default_payload_contains_all_unconditional_modules_and_no_tests(self):
        source = verify_review.SOURCE
        optional = {path for _, hooks in verify_review.sections.registered() if hooks.payload
                    for path in hooks.payload()}
        expected = {"release/python/" + path.relative_to(source).as_posix()
                    for package in ("setup", "runtime")
                    for path in (source / package / "common").rglob("*.py")
                    if "tests" not in path.relative_to(source).parts
                    and path.relative_to(source).as_posix() not in optional}
        settings = test_lane_deployment.LaneDeploymentTests().arguments()
        del settings["snapshot"]
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "bridge"
            binary.write_bytes(b"synthetic bridge")
            stage = folder / "stage"
            digest = verify_review.build(settings, binary, stage)
            _, files = verify_review.bundle(stage, digest)
            common = ("release/python/setup/common/", "release/python/runtime/common/")
            self.assertEqual({name for name in files if name.startswith(common)}, expected)
            self.assertEqual(files["release/python/runtime/mac/diagnostics.py"],
                             (0o444, (source / "runtime/mac/diagnostics.py").read_bytes()))
            self.assertFalse(any("/tests/" in name for name in files))
            packages = ("release/python/setup/", "release/python/runtime/")
            self.assertLessEqual({name.split("/")[3] for name in files if name.startswith(packages)
                                  and len(name.split("/")) > 4}, {"common", "mac"})
            for name in expected:
                with self.subTest(file=name):
                    self.assertEqual(files[name], (0o444, (source / name.removeprefix("release/python/")).read_bytes()))
            # Approving a manifest that omits shared code must still be rejected.
            path = stage / verify_review.MANIFEST
            manifest = json.loads(path.read_bytes())
            del manifest["files"][sorted(expected)[0]]
            raw = json.dumps(manifest).encode()
            path.chmod(0o644)
            path.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "file list"):
                verify_review.bundle(stage, verify_review.digest(raw))

    def test_installed_postinstall_entry_can_load_shared_code_under_isolated_python(self):
        settings = test_lane_deployment.LaneDeploymentTests().arguments()
        del settings["snapshot"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bridge"
            binary.write_bytes(b"synthetic bridge")
            stage = root / "stage"
            verify_review.build(settings, binary, stage)
            script = stage / "release/python/setup/mac/postinstall_check.py"
            result = subprocess.run([sys.executable, "-I", "-B", str(script), "--help"],
                                    capture_output=True, timeout=5, cwd=root, env={"PATH": "/usr/bin:/bin"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"deployment_root", result.stdout)
            self.assertEqual(result.stderr, b"")
            gateway = stage / "release/python/runtime/mac/gateway.py"
            result = subprocess.run([sys.executable, "-I", "-B", str(gateway), "--cli"],
                                    input=b'{"operation":"session.list"}', capture_output=True,
                                    timeout=5, cwd=root, env={"PATH": "/usr/bin:/bin"})
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(json.loads(result.stdout)["error_code"], "invalid_request")
            self.assertEqual(result.stderr, b"")
