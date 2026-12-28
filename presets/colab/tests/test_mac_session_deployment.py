import json
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.mac import postinstall_check, session_deployment, verify_review
from setup.mac.settings import template
from setup.mac.tests import test_lane_deployment


SEATS = ("colab-cpu", "colab-t4", "colab-l4", "colab-a100")
IDENTITY = "08000000-0000-4000-8000-000000000001"


def settings():
    result = test_lane_deployment.LaneDeploymentTests().arguments()
    del result["snapshot"]
    result["accounts"]["colab-gpu"] = {
        "uid": 448, "user": "_portico_colab_gpu", "credential_format": "oauth-refresh",
        "binding": {"kind": "file", "name": "fixture-test-session-deployment"},
        "credential_headers": {"x-goog-user-project": "example-project"},
        "seats": {seat: {"state": "enabled" if index == 0 else "pending-verification", "parameters": {}}
                  for index, seat in enumerate(SEATS)},
        "sessions": {"deployment_id": IDENTITY, "subject_id": IDENTITY,
                     "seats": {seat: {"scope_id": IDENTITY,
                                      "max_age_s": 7200 if seat == "colab-a100" else 21600,
                                      "idle_timeout_s": 900 if seat == "colab-a100" else 1800,
                                      "create_enabled": index == 0}
                               for index, seat in enumerate(SEATS)}},
    }
    return result


class SessionDeploymentTests(TestCase):
    def test_review_and_isolated_sweep_entry(self):
        config = settings()
        account = config["accounts"]["colab-gpu"]
        account["sessions"]["max_active"] = 2
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bridge"
            binary.write_bytes(b"synthetic bridge")
            stage = root / "stage"
            approval = verify_review.build(config, binary, stage)
            manifest, files = verify_review.bundle(stage, approval)
            self.assertEqual(manifest["directories"], {
                "state": {"uid": 0, "gid": 0, "mode": 0o755},
                "state/sessions": {"uid": 0, "gid": 0, "mode": 0o755},
                "state/sessions/colab-gpu": {"uid": 448, "gid": 448, "mode": 0o700},
            })
            job = config["label"] + ".colab-gpu"
            lane = plistlib.loads(files[f"jobs/{job}.plist"][1])
            self.assertEqual(lane["Sockets"]["Requests"]["SockPathOwner"], 448)
            self.assertEqual(lane["Sockets"]["Requests"]["SockPathGroup"], config["caller_gid"])
            mode, data = files[f"jobs/{job}.sweep.plist"]
            self.assertEqual(mode, 0o644)
            sweep = plistlib.loads(data)
            self.assertEqual((sweep["UserName"], sweep["GroupName"]), (account["user"], account["user"]))
            self.assertEqual(sweep["StartInterval"], 60)
            self.assertIs(sweep["RunAtLoad"], True)
            self.assertEqual(sweep["ProgramArguments"][-3:], [config["root"], "colab-gpu", "runtime.mac.lane_daemon"])
            runtime = json.loads(files["release/lane-runtime.json"][1])["colab-gpu"]
            self.assertEqual(runtime["seats"], account["seats"])
            self.assertEqual(runtime["sessions"], account["sessions"])
            self.assertEqual(manifest["settings"]["accounts"]["colab-gpu"]["sessions"], runtime["sessions"])
            self.assertIn("release/python/lanes/api/oauth.py", files)
            self.assertIn("release/python/presets/colab/definition.json", files)
            help_path = "release/python/presets/colab/help.json"
            self.assertEqual(files[help_path][0], 0o444)
            self.assertEqual(manifest["files"][help_path]["sha256"], verify_review.digest(files[help_path][1]))
            script = stage / "release/python/runtime/mac/session_sweep.py"
            result = subprocess.run([sys.executable, "-I", "-B", str(script)], cwd=root,
                                    capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(result.stderr, b"")

    def test_colab_template_is_opt_in_and_uses_distinct_uid(self):
        self.assertNotIn("colab-gpu", template({})["accounts"])
        example = template({}, extra_lanes=("colab-gpu",))
        accounts = example["accounts"]
        self.assertEqual(example["callers"]["default"]["sessions"], {"max_active": 2})
        self.assertEqual(accounts["colab-gpu"]["sessions"]["max_active"], 6)
        self.assertEqual(len({row["uid"] for row in accounts.values()}), len(accounts))

    def test_review_rejects_invalid_active_limit(self):
        config = settings()
        for value in (0, 9, -1, True, 2.0, "2", None):
            with self.subTest(value=value):
                config["accounts"]["colab-gpu"]["sessions"]["max_active"] = value
                with self.assertRaisesRegex(ValueError, "invalid session max_active"):
                    verify_review.approved_files(config)

    def test_release_cleanup_retains_ledger_for_redeployment(self):
        with TemporaryDirectory() as directory:
            root = Path(directory) / "release"
            ledger = root / "state/sessions/colab-gpu/ledger.sqlite3"
            ledger.parent.mkdir(parents=True)
            ledger.write_bytes(b"synthetic ledger")
            (root / "review.json").touch()
            (root / "python").mkdir()
            session_deployment.remove_release(root)
            self.assertEqual(set(root.iterdir()), {root / "state"})
            self.assertEqual(ledger.read_bytes(), b"synthetic ledger")

    def test_postinstall_checks_each_seat_through_only_session_list(self):
        config = settings()

        def cli(_root, raw):
            body = json.loads(raw)
            self.assertEqual(body["operation"], "session.list")
            self.assertEqual(body["input"], {"limit": 1})
            return 0, json.dumps({"operation": "session.list", "model": body["model"],
                                  "result": {"items": [], "next_cursor": None}}).encode(), b""

        with TemporaryDirectory() as directory:
            root = Path(directory)
            files = verify_review.approved_files(config)
            (root / "lane-runtime.json").write_bytes(files["release/lane-runtime.json"][1])
            (root / "gateway-settings.json").write_text(json.dumps({"label": config["label"]}))
            reports = []
            loaded = Mock(return_value=True)
            with patch.object(postinstall_check, "verify_directory") as verify:
                status = postinstall_check.check_sessions(root, reports.append, cli=cli, loaded=loaded,
                                                           uid=config["caller_uid"])
                self.assertEqual(status, 0)
                self.assertEqual(verify.call_count, 3)
            self.assertEqual({call.args[0] for call in loaded.call_args_list},
                             {config["label"] + ".colab-gpu.sweep"})
            self.assertEqual({label for label in reports if label.startswith("session.list/")},
                             {f"session.list/{seat} PASS" for seat in SEATS})
