from tests import require_presets
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from runtime.mac.worker_seatbelt import PROFILE, apply_worker_seatbelt


class WorkerSeatbeltTests(TestCase):
    def test_profile_limits_process_creation_writes_and_network(self):
        self.assertEqual(PROFILE, """(version 1)
(allow default)
(deny process-fork)
(deny process-exec*)
(deny file-write*)
(allow file-write* (subpath (param "WORKER_SCRATCH")))
(deny file-read* file-write* (subpath (param "SESSION_STATE")))
(deny file-write-flags)
(deny network*)
(allow network-outbound
    (remote tcp "*:443")
    (remote unix-socket (path-literal "/private/var/run/mDNSResponder"))
    (remote unix-socket (path-literal (param "BRIDGE_SOCKET"))))
""")

    def test_relative_parameters_are_refused_before_sandbox_initialization(self):
        for scratch, bridge in ((Path("relative"), Path("/bridge")), (Path("/scratch"), Path("relative"))):
            with self.subTest(scratch=scratch, bridge=bridge), self.assertRaises(ValueError):
                apply_worker_seatbelt(scratch, bridge, Path("/state/sessions"))


    def test_worker_state_does_not_restore_flags(self):
        with patch("runtime.mac.worker_seatbelt._apply") as apply:
            apply_worker_seatbelt(Path("/scratch"), Path("/bridge"), Path("/state"), worker_state=Path("/state/own"))
        profile = apply.call_args.args[0]
        self.assertGreater(profile.rfind("(deny file-write-flags)"), profile.rfind("(allow file-read* file-write*"))

    def test_session_state_is_passed_to_profile(self):

        with patch("ctypes.CDLL") as library:
            initialize = library.return_value.sandbox_init_with_parameters
            initialize.return_value = 0
            apply_worker_seatbelt(Path("/scratch"), Path("/bridge"), Path("/state/sessions"))
            applied, _, parameters, _ = initialize.call_args.args
            self.assertEqual(applied, PROFILE.encode("ascii"))
            self.assertEqual(list(parameters)[-3:], [b"SESSION_STATE", b"/state/sessions", None])

    @skipUnless(sys.platform == "darwin", "requires macOS Seatbelt")
    def test_workers_cannot_access_private_state_as_its_owner(self):
        paths = (
            "colab-gpu/ledger.sqlite3",
            "openai-image/ledger.sqlite3", "openai-image/initialized", "openai-image/admission.lock",
            "openai-image/ledger.sqlite3-journal", "openai-image/ledger.sqlite3-wal", "openai-image/ledger.sqlite3-shm",
        )
        script = """
from pathlib import Path
import sys
from runtime.mac.worker_seatbelt import apply_worker_seatbelt

root = Path(sys.argv[1])
paths = [root / "state/sessions" / name for name in sys.argv[2:]]
for path in paths:
    assert path.read_bytes() == b"synthetic"
    path.write_bytes(b"synthetic")
apply_worker_seatbelt(root / "scratch", root / "bridge", root / "state/sessions")
for path in paths:
    for access in (path.read_bytes, lambda: path.write_bytes(b"changed")):
        try:
            access()
        except PermissionError:
            pass
        else:
            raise AssertionError(f"sandbox allowed access to {path}")
import os, stat
probe = root / "scratch/probe"
probe.write_bytes(b"ok")
probe.chmod(0o600)
for flag in (stat.UF_IMMUTABLE, stat.UF_APPEND):
    try:
        os.chflags(probe, flag)
    except PermissionError:
        pass
    else:
        os.chflags(probe, 0)
        raise AssertionError("worker changed file flags")
probe.unlink()
"""
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name in paths:
                path = root / "state/sessions" / name
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                path.write_bytes(b"synthetic")
                path.chmod(0o600)
            (root / "scratch").mkdir()
            # An independent unrestricted profile distinguishes a host that
            # blocks sandbox initialization from a worker policy regression.
            probe = """
from pathlib import Path
import runtime.mac.worker_seatbelt as seatbelt

seatbelt.PROFILE = "(version 1) (allow default)"
seatbelt.apply_worker_seatbelt(Path("/scratch"), Path("/bridge"), Path("/state/sessions"))
"""
            result = subprocess.run([sys.executable, "-B", "-c", probe], capture_output=True, timeout=5)
            if result.returncode and b"sandbox initialization failed: Operation not permitted" in result.stderr:
                self.skipTest("environment prevents starting a nested Seatbelt sandbox")
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([sys.executable, "-B", "-c", script, str(root), *paths],
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)


class WorkerBridgeSourceTests(TestCase):
    def test_bridge_has_one_credential_alphabet(self):
        # A second hand-written byte list rejected '.' in Gemini keys after the first was fixed.
        mac = Path(__file__).resolve().parents[1]
        for name in ("WorkerBridge.swift", "WorkerBridgeService.swift"):
            source = (mac / name).read_text()
            with self.subTest(name=name):
                self.assertNotIn("$0 == 95", source)
                self.assertNotIn("$0 == 45", source)
        self.assertIn("shape.validate(secret", (mac / "WorkerBridge.swift").read_text())

    def test_bridge_prefix_pattern_matches_the_deployment_pattern(self):
        # The bridge re-validates the protected bindings; a narrower pattern there stops the daemon.
        source = (Path(__file__).resolve().parents[1] / "WorkerBridgeService.swift").read_text()
        self.assertIn('prefix?.range(of: #"^[a-zA-Z0-9._-]{3,32}\\z"#', source)

    def test_bridge_only_calls_the_fixed_credential_resolver(self):
        sources = Path(__file__).resolve().parents[1]
        for name in ("WorkerBridge.swift", "WorkerBridgeService.swift"):
            source = (sources / name).read_text()
            for old_path in ("upstreamRequest", "checkedGoReply", "URLSession", "URLRequest"):
                with self.subTest(name=name, old_path=old_path):
                    self.assertNotIn(old_path, source)
        self.assertIn("item.source.resolve(", (sources / "BridgeMain.swift").read_text())

    @skipUnless(sys.platform == "darwin", "requires Darwin Swift")
    def test_swift_worker_grants_and_caller_batches(self):
        require_presets("colab")
        with TemporaryDirectory() as tmp:
            executable = Path(tmp, "worker-grants")
            from runtime.mac.tests.swift import compile_test
            compile_test(executable, "WorkerGrantChecks")
            subprocess.run([str(executable)], check=True, timeout=10, capture_output=True)
