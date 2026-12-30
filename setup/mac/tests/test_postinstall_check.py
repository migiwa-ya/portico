from tests import require_presets
import errno
import json
import os
import plistlib
from pathlib import Path
from stat import S_IFSOCK
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes.registration import source_snapshot
from portico.contracts import ErrorCode, ProviderFailure
from portico.operation import resolve
from setup.mac import postinstall_check as check

from . import test_lane_deployment
from setup.mac.lane_deployment import render


class PostinstallTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        settings = test_lane_deployment.LaneDeploymentTests().arguments()
        settings["caller_uid"] = 501
        files, _ = render(**settings)
        for name, (mode, data) in files.items():
            if not name.endswith(".plist"):
                path = self.root / name
                path.write_bytes(data)
                path.chmod(mode)
        for name in ("secrets", "jobs", "run", "run/keys", "python"):
            (self.root / name).mkdir()
        for lane, account in settings["accounts"].items():
            (self.root / "jobs" / lane).mkdir()
            (self.root / "secrets" / account["binding"]["name"]).touch()
        for name in ("review.json", "accounts.json", "worker-bridge", "python/worker.py"):
            (self.root / name).touch()
        self.agent = self.enterContext(patch.object(check, "GatewayAgent")).return_value
        self.agent.ready.return_value = True
        self.report = Mock()
        self.access = Mock(side_effect=lambda path, mode: path.name in ("portico", "portico-gateway") and mode == os.X_OK)
        self.key = Mock(return_value="denied")
        self.processes = Mock(return_value=b"/usr/bin/python3 some-process")
        self.http = Mock(return_value=(400, b"Content-Type: application/json",
                                       b'{"error":{"code":"invalid_request"}}'))
        self.cli = Mock(return_value=(1, b'{"status":"error","error_code":"invalid_request"}', b""))

    def run_check(self, uid=501, environment=None):
        if environment is None:
            environment = {"PORTICO_PORT": "18765", "PORTICO_LOCAL_TOKEN": "synthetic-local-token"}
        with patch.object(check.os, "getuid", return_value=uid), patch.object(check, "verify_directory"), \
                patch.object(check.pwd, "getpwuid"), patch.object(check, "_user_groups", return_value=[502]), \
                patch.object(check, "request_socket_ok", return_value=True):
            return check.check(
                self.root, environment,
                self.report, access=self.access, caller=lambda: uid, probe_key=self.key,
                processes=self.processes, http=self.http, cli=self.cli, loaded=lambda _: True,
            )

    def test_admin_membership_requires_privilege_on_every_grant(self):
        runtime = {"first": {"callers": {"501": {"privileged": True}}},
                   "second": {"callers": {"501": {}}}, "other": {"callers": {}}}
        user = SimpleNamespace(pw_name="bob", pw_gid=20)
        with patch.object(check.pwd, "getpwuid", return_value=user), \
                patch.object(os, "getgrouplist", return_value=[20, 80, 507]) as groups, \
                patch.object(check, "check_requests", return_value=0):
            def run():
                return check.check_caller(self.root, runtime, {"label": "test"}, self.report, uid=501, loaded=Mock())

            self.assertEqual(run(), 1)
            groups.assert_called_once_with("bob", 20)
            self.report.assert_called_once_with("admin-group FAIL")
            groups.return_value = [20, 0]
            self.assertEqual(run(), 1)
            groups.return_value = [20, 80, 507]
            runtime["second"]["callers"]["501"]["privileged"] = True
            self.assertEqual(run(), 0)
            self.report.assert_any_call("caller-privileged ACK")
            self.report.assert_any_call("admin-group ACK (privileged)")

    def test_caller_specific_key_must_be_unreadable(self):
        require_presets("gemini")
        args = test_lane_deployment.LaneDeploymentTests().arguments()
        args["callers"] = {"entry": dict(uid=args.pop("caller_uid"), gid=args.pop("caller_gid"),
                                         credentials={"gemini-api": {"item": "alternate"}})}
        files, _ = render(**args)
        path = self.root / "gateway-settings.json"
        path.chmod(0o644)
        path.write_bytes(files[path.name][1])
        path.chmod(0o444)
        extra = self.root / "secrets/alternate"
        extra.touch()
        self.assertEqual(self.run_check(), 0)
        self.report.assert_any_call("bootstrap/alternate PASS")
        original = self.access.side_effect
        self.access.side_effect = lambda path, mode: path == extra or original(path, mode)
        self.assertEqual(self.run_check(), 1)
        self.report.assert_any_call("bootstrap/alternate FAIL")

    def test_request_socket_metadata_and_group(self):
        job = Mock()
        job.read_bytes.return_value = plistlib.dumps({"Sockets": {"Requests": {"SockPathGroup": 507}}})
        path = Mock()
        info = SimpleNamespace(st_mode=S_IFSOCK | 0o660, st_uid=431, st_gid=507)
        path.lstat.return_value = info
        self.assertTrue(check.request_socket_ok(path, job, 431, [507]))
        self.assertFalse(check.request_socket_ok(path, job, 0, [507]))
        self.assertFalse(check.request_socket_ok(path, job, 431, [20]))
        for field, value in (("st_gid", 20), ("st_mode", 0o660), ("st_mode", S_IFSOCK | 0o666)):
            with patch.object(info, field, value):
                self.assertFalse(check.request_socket_ok(path, job, 431, [507, 20]))

    def test_ungranted_lanes_require_early_close_except_pending_non_session(self):
        pending = {"seats": {"seat": {"state": "pending-verification"}}, "callers": {}}
        runtime = {"store": pending, "session": dict(pending, sessions={}, uid=431)}
        with patch.object(check, "request_socket_ok", return_value=True) as metadata, \
                patch.object(check, "_key_channel_result") as probe:
            for value, status in (("closed", 0), ("denied", 1), ("unexpected", 1)):
                probe.return_value = value
                self.assertEqual(check.check_requests(self.root, runtime, self.report, uid=506,
                                                      label="test", groups=[507]), status)
                probe.assert_called_once_with(self.root / "run/session.sock", timeout=0.75 * check.ADMISSION_SECONDS)
                probe.reset_mock()
                self.report.assert_any_call("request-denied/store SKIP")
                self.report.assert_any_call("request-denied/session " + ("FAIL" if status else "PASS"))
            self.assertEqual(metadata.call_args_list[0].args[1:], (check.JOBS / "test.session.plist", 431, [507]))
            metadata.return_value = False
            self.assertEqual(check.check_requests(self.root, runtime, self.report, uid=506,
                                                  label="test", groups=[507]), 1)
            self.report.assert_any_call("request-socket/store FAIL")
            probe.assert_not_called()

    def test_caller_probes_each_lane_and_public_entry(self):
        require_presets("openai_compatible", "gemini")
        self.assertEqual(self.run_check(), 0)
        self.key.assert_called_once_with(self.root / "run/keys/worker-key.sock")
        self.assertEqual([call.args[2] for call in self.http.call_args_list], [b"{", b"[]"])
        self.assertEqual(self.cli.call_count, len(check.INVALID_CLI))
        self.report.assert_any_call("protected-writes PASS")
        runtime = json.loads((self.root / "lane-runtime.json").read_bytes())
        checks = [call.args[0] for call in self.report.call_args_list if call.args[0].startswith("bootstrap/")]
        self.assertCountEqual(checks, {f"bootstrap/{Path(row['bootstrap']).name} PASS" for row in runtime.values()})
        self.report.assert_any_call("admin-group PASS")
        for lane in runtime:
            self.report.assert_any_call(f"request-socket/{lane} PASS")
            self.report.assert_any_call(f"scratch/{lane} PASS")
        self.assertTrue(all(call.args[0].endswith(" PASS") for call in self.report.call_args_list))

    def test_checks_image_scratch_ledger_and_read_only_budget(self):
        require_presets("openai_compatible", "openai_image")
        settings = test_lane_deployment.image_settings()
        account = settings["accounts"]["openai-image"]
        account["seats"]["openai-image"]["state"] = "enabled"
        files, _ = render(**settings, snapshot=source_snapshot())
        runtime = self.root / "lane-runtime.json"
        runtime.chmod(0o644)
        runtime.write_bytes(files["lane-runtime.json"][1])
        budget_payload = {"operation": "image.budget", "model": "openai-image", "input": {}}
        output = {"operation": "image.budget", "model": "openai-image", "result": {"budget": {}}}
        cli = Mock(return_value=(0, json.dumps(output).encode(), b""))
        with patch.object(check, "verify_directory") as verify:
            self.assertEqual(check.check_sessions(self.root, self.report, cli=cli, loaded=Mock(), uid=501), 0)
            policy = {"uid": 440, "gid": 440, "mode": 0o700}
            verify.assert_any_call(self.root / "jobs/openai-image", policy)
            verify.assert_any_call(self.root / "state/sessions/openai-image", policy)
        cli.assert_called_once()
        self.assertEqual(json.loads(cli.call_args.args[1]), budget_payload)
        self.report.assert_any_call("image.budget/openai-image PASS")

    def test_invalid_cli_probes_are_rejected_by_operation_resolver(self):
        snapshot = source_snapshot()
        self.assertEqual(len(check.INVALID_CLI), 3)
        for body in check.INVALID_CLI:
            with self.subTest(body=body):
                with self.assertRaises(ProviderFailure) as failure:
                    resolve(snapshot, json.loads(body))
                self.assertEqual(failure.exception.code, ErrorCode.INVALID_REQUEST)

    def test_no_http_token_probe_without_running_gateway(self):
        self.agent.ready.return_value = False
        self.assertEqual(self.run_check(), 1)
        self.agent.ready.assert_called_once_with(18765)
        self.report.assert_any_call("gateway-process FAIL")
        self.http.assert_not_called()

    def test_checks_gateway_with_token_file(self):
        require_presets("openai_compatible", "gemini")
        token = "synthetic-local-token-for-postinstall"
        path = self.root / "local-token"
        path.write_text(token + "\n")
        path.chmod(0o600)
        environment = {"PORTICO_PORT": "18765", "PORTICO_LOCAL_TOKEN_FILE": str(path)}
        for command in (b"python -I -B gateway.py", b"python -IB portico-gateway"):
            self.http.reset_mock()
            self.processes.return_value = command + b" PORTICO_LOCAL_TOKEN_FILE=" + os.fsencode(path)
            self.assertEqual(self.run_check(environment=environment), 0)
            self.report.assert_any_call("process-arguments-environment PASS")
            self.assertEqual([call.args[1] for call in self.http.call_args_list], [token, token])

    def test_gateway_command_must_be_protected(self):
        path = self.root / "portico-gateway"
        self.assertTrue(check.protected_tree(self.root, self.access))
        path.chmod(0o755)
        self.assertFalse(check.protected_tree(self.root, self.access))
        path.unlink()
        self.assertFalse(check.protected_tree(self.root, self.access))

    def test_access_and_leak_failures_do_not_print_evidence(self):
        require_presets("openai_compatible", "gemini")
        key = b"fixture-" + b"a" * 20
        setup_token = b"fixture-" + b"A" * 36
        self.access.side_effect = lambda path, mode: (
            (path.name == "lane-bindings.json" and mode == os.R_OK)
            or (path.name == "worker.py" and mode == os.W_OK)
            or (path.name == "opencode-go-api" and mode == os.X_OK)
            or (path.parent.name == "secrets" and mode == os.R_OK)
        )
        self.key.return_value = "unexpected"
        self.processes.return_value = b"/usr/bin/python3 ENV=" + setup_token
        self.http.return_value = (400, b"X-Diagnostic: " + key, b'{"error":{"code":"invalid_request"}}')
        self.cli.return_value = (1, b'{"status":"error","error_code":"invalid_request"}', setup_token)
        self.assertEqual(self.run_check(), 1)
        for label in ("scratch/opencode-go-api", "bindings-and-review", "protected-writes", "bridge-key-channel",
                      "process-arguments-environment", "gateway-invalid-1", "cli-invalid-1"):
            self.report.assert_any_call(label + " FAIL")
        self.assertTrue(any(call.args[0].startswith("bootstrap/") and call.args[0].endswith(" FAIL")
                            for call in self.report.call_args_list))
        for marker in (key, setup_token):
            self.assertNotIn(marker.decode(), str(self.report.call_args_list))

    def test_claude_code_session_token_is_not_a_lane_credential(self):
        require_presets("openai_compatible", "gemini")
        path = self.root / "lane-runtime.json"
        runtime = json.loads(path.read_bytes())
        next(row for row in runtime.values() if row["credential_prefix"])["credential_prefix"] = "sk-"
        path.chmod(0o644)
        path.write_text(json.dumps(runtime))
        path.chmod(0o444)
        body = b"x" * 40
        session = b"CLAUDE_CODE_SESSION_ACCESS_TOKEN=sk-ant-si-" + body
        for listing, expected in (
                (b"/bin/zsh " + session + b" HOME=/x", "PASS"),
                (b"/bin/zsh " + session + b" KEY=sk-" + body, "FAIL"),
                (b"/bin/zsh OTHER=sk-ant-si-" + body, "FAIL"),
                (b"/bin/zsh CLAUDE_CODE_SESSION_ACCESS_TOKEN=sk-ant-oat01-" + body, "FAIL")):
            with self.subTest(expected=expected, listing=listing[:60]):
                self.report.reset_mock()
                self.processes.return_value = listing
                self.run_check()
                self.report.assert_any_call("process-arguments-environment " + expected)

    def test_socket_reachable_but_empty_still_fails_connect_check(self):
        require_presets("openai_compatible", "gemini")
        self.key.return_value = "closed"
        self.assertEqual(self.run_check(), 1)
        self.report.assert_any_call("bridge-key-connect FAIL")
        self.report.assert_any_call("bridge-key-channel PASS")

    def test_wrong_uid_stops_before_any_connection(self):
        require_presets("openai_compatible", "gemini")
        for uid in (0, 502):
            with self.subTest(uid=uid):
                self.assertEqual(self.run_check(uid), 1)
                self.report.assert_any_call("caller-uid FAIL")
        self.key.assert_not_called()
        self.http.assert_not_called()
        self.cli.assert_not_called()

    def test_missing_inputs_and_failed_observations_fail(self):
        require_presets("openai_compatible", "gemini")
        self.processes.side_effect = OSError("process listing unavailable")
        self.http.side_effect = ConnectionRefusedError()
        self.cli.return_value = (1, b'[]', b"")
        self.assertEqual(self.run_check(), 1)
        for label in ("process-arguments-environment", "gateway-invalid-1", "cli-invalid-1"):
            self.report.assert_any_call(label + " FAIL")
        self.report.reset_mock()
        (self.root / "lane-runtime.json").unlink()
        self.assertEqual(self.run_check(), 1)
        self.report.assert_called_once_with("deployment-settings FAIL")

    def test_key_socket_requires_denial_or_empty_close(self):
        path = Mock()
        path.lstat.return_value = SimpleNamespace(st_mode=S_IFSOCK)
        with patch("setup.common.postinstall_check.socket.socket") as socket_factory:
            peer = socket_factory.return_value.__enter__.return_value
            peer.connect.side_effect = PermissionError(errno.EACCES, "denied")
            self.assertEqual(check.key_channel_result(path), "denied")
            peer.recv.assert_not_called()
            path.lstat.side_effect = PermissionError()
            self.assertEqual(check.key_channel_result(path), "denied")
            path.lstat.side_effect = None
            peer.connect.side_effect = ConnectionRefusedError(errno.ECONNREFUSED, "no listener")
            with self.assertRaises(ConnectionRefusedError):
                check.key_channel_result(path)
            peer.connect.side_effect = None
            peer.recv.return_value = b""
            self.assertEqual(check.key_channel_result(path), "closed")
            peer.recv.return_value = b"x"
            self.assertEqual(check.key_channel_result(path), "unexpected")
            peer.send.assert_not_called()
            peer.sendall.assert_not_called()
