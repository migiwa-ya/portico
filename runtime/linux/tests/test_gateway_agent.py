from contextlib import redirect_stderr, redirect_stdout
import errno
from io import StringIO
import json
import os
from pathlib import Path
import socket
import stat
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from lanes.registration import source_snapshot
from portico.broker import read_local_token
from runtime.linux import gateway_agent, lane_gateway

PYTHON = {
    "executable": "/usr/local/lib/portico-python/3.13.18/bin/python3.13",
    "version": "3.13.18", "device": 1, "inode": 2, "sha256": "a" * 64,
}
LOADED = "LoadState=loaded\nUnitFileState=enabled\nActiveState=active\nMainPID=1234\n"
SUCCESS = (True, "")
FAILURE = (False, "suppressed command output")


class GatewayAgentTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "portico-fixture"
        self.root.mkdir()
        self.home = self.root.parent / "home"
        self.uid = os.geteuid()
        self.runtime = self.root / "lane-runtime.json"
        self.runtime.write_text(json.dumps({
            "chat": {"callers": {str(self.uid): {"seats": ["chat"]}}}, "cli": {"callers": {}}}))
        (self.root / "python-release.json").write_text(json.dumps(PYTHON))
        self.control = Mock(side_effect=self.successful_control)
        self.probe = Mock(return_value=True)
        self.linger = Mock(return_value="yes")
        self.agent = self.make_agent()
        factory = self.enterContext(patch.object(gateway_agent.socket, "socket"))
        self.bind = factory.return_value.__enter__.return_value.bind
        self.unit = "portico-fixture-gateway.service"
        self.socket = "portico-fixture-gateway.socket"
        properties = "--property=LoadState,UnitFileState,ActiveState,MainPID"
        self.show = call("show", properties, self.unit)
        self.show_socket = call("show", properties, self.socket)

    def make_agent(self):
        return gateway_agent.GatewayAgent(self.root, home=self.home, control=self.control,
                                          probe=self.probe, query_linger=self.linger)

    @staticmethod
    def successful_control(command, *args):
        return (True, LOADED) if command == "show" else SUCCESS

    def test_listener_requires_named_systemd_socket(self):
        address = ("127.0.0.1", 18765)
        with patch.object(lane_gateway, "listeners") as activate:
            self.assertIs(lane_gateway.gateway_listener(address), activate.return_value["gateway"])
            activate.assert_called_once_with({"gateway": address})
            activate.side_effect = OSError()
            with self.assertRaises(OSError):
                lane_gateway.gateway_listener(address)

    def test_gateway_rejects_mismatched_systemd_descriptors(self):
        address = ("127.0.0.1", 18765)
        env = dict(LISTEN_PID=str(os.getpid()), LISTEN_FDS="1", LISTEN_FDNAMES="gateway")
        for bound, protocol, listening, valid in (
                (address, socket.IPPROTO_TCP, 1, True),
                (("127.0.0.1", 18766), socket.IPPROTO_TCP, 1, False),
                (("0.0.0.0", 18765), socket.IPPROTO_TCP, 1, False),
                (address, socket.IPPROTO_UDP, 1, False),
                (address, socket.IPPROTO_TCP, 0, False)):
            channel = Mock(family=socket.AF_INET, type=socket.SOCK_STREAM)
            channel.getsockname.return_value = bound
            channel.getsockopt.side_effect = [protocol, listening]
            with patch.dict(os.environ, env), patch.object(os, "set_inheritable"), \
                    patch.object(socket, "SO_PROTOCOL", 38, create=True), \
                    patch.object(socket, "socket", return_value=channel):
                if valid:
                    self.assertIs(lane_gateway.gateway_listener(address), channel)
                else:
                    with self.assertRaises(OSError):
                        lane_gateway.gateway_listener(address)
                    channel.close.assert_called_once()

    def test_install_generates_unit_and_private_token(self):
        self.agent.install(18888)
        self.assertEqual(self.agent.unit, self.home / ".config/systemd/user" / self.unit)
        self.assertEqual(self.agent.token, self.home / ".config/portico/local-token")
        self.assertEqual(self.control.call_args_list, [call("daemon-reload"), call("enable", self.socket, self.unit),
                                                       call("start", self.socket),
                                                       call("restart", self.unit), call("is-active", self.unit)])
        token = read_local_token(self.agent.token)
        self.assertGreaterEqual(len(token), 43)
        self.assertNotIn(token, repr(self.control.call_args_list))
        for path, mode in ((self.agent.token, 0o600), (self.agent.token.parent, 0o700)):
            info = path.stat()
            self.assertEqual(stat.S_IMODE(info.st_mode), mode)
            self.assertEqual(info.st_uid, self.uid)
        self.assertEqual(self.agent.socket_unit.name, self.socket)
        listener = self.agent.socket_unit.read_text()
        for setting in ("ListenStream=127.0.0.1:18888", "FileDescriptorName=gateway", "WantedBy=sockets.target"):
            self.assertIn(setting, listener.splitlines())
        raw = self.agent.unit.read_text()
        self.assertIn(f"Requires={self.socket}", raw.splitlines())
        self.assertNotIn(token, raw)
        self.assertEqual([line for line in raw.splitlines() if line.startswith("Environment=")], [
            "Environment=PORTICO_PORT=18888", "Environment=PORTICO_GATEWAY_SOCKET=1",
            f'Environment="PORTICO_LOCAL_TOKEN_FILE={self.agent.token}"',
        ])
        for setting in (
            f"ExecStart={self.root}/portico-gateway",
            "UnsetEnvironment=PORTICO_LOCAL_TOKEN", "Restart=on-failure", "UMask=0077", "WantedBy=default.target",
            "NoNewPrivileges=yes", "RestrictAddressFamilies=AF_UNIX AF_INET",
        ):
            self.assertIn(setting, raw.splitlines())

    def test_install_without_port_uses_default(self):
        with patch.object(gateway_agent.sys, "platform", "linux"), \
                patch.object(gateway_agent, "GatewayAgent", return_value=self.agent), \
                patch.object(gateway_agent.sys, "argv", ["gateway_agent.py", "install"]):
            gateway_agent.main()
        self.assertIn(f"Environment=PORTICO_PORT={gateway_agent.TCP_PORT}\n", self.agent.unit.read_text())

    def test_busy_port_is_rejected_before_writes_except_own_active_reinstall(self):
        self.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
        with self.assertRaisesRegex(gateway_agent.AgentError, "already in use"):
            self.agent.install(18765)
        self.assertFalse(self.home.exists())
        self.control.assert_not_called()
        self.bind.assert_called_once_with(("127.0.0.1", 18765))
        self.bind.side_effect = None
        self.agent.install(18765)
        self.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
        self.agent.install(18765)
        with self.assertRaisesRegex(gateway_agent.AgentError, "already in use"):
            self.agent.install(18766)
        self.control.side_effect = [(True, LOADED.replace("=active", "=inactive"))]
        with self.assertRaisesRegex(gateway_agent.AgentError, "already in use"):
            self.agent.install(18765)

    def test_reinstall_keeps_token_and_refuses_unknown_registration(self):
        self.agent.install(18888)
        token = self.agent.token.read_bytes()
        path = self.agent.unit
        expected = path.read_bytes()
        unknown = expected.replace(b"[Service]", b"[Service]\nEnvironment=EXTRA=unexpected")
        self.control.reset_mock()
        self.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
        path.write_bytes(unknown)
        with self.assertRaises(gateway_agent.AgentError):
            self.agent.install(18888)
        self.control.assert_not_called()
        self.assertEqual(path.read_bytes(), unknown)
        path.write_bytes(expected)
        self.agent.install(18888)
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(self.agent.token.read_bytes(), token)

    def test_reinstall_preserves_token_and_updates_port(self):
        self.agent.install(18765)
        token = self.agent.token.read_bytes()
        inode = self.agent.token.stat().st_ino
        self.agent.install(18888)
        self.assertEqual(self.agent.token.read_bytes(), token)
        self.assertEqual(self.agent.token.stat().st_ino, inode)
        self.assertIn(call("stop", self.socket, self.unit), self.control.call_args_list)
        self.assertIn("ListenStream=127.0.0.1:18888", self.agent.socket_unit.read_text())
        self.assertIn("Environment=PORTICO_PORT=18888\n", self.agent.unit.read_text())

    def test_install_refuses_bad_token_modes_and_leaves_old_unit(self):
        self.agent.install(18765)
        data = self.agent.unit.read_bytes()
        self.control.reset_mock()
        self.agent.token.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "mode 0600"):
            self.agent.install(18888)
        self.agent.token.parent.chmod(0o750)
        with self.assertRaisesRegex(ValueError, "mode 0700"):
            self.agent.install(18888)
        self.assertEqual(self.agent.unit.read_bytes(), data)
        self.control.assert_not_called()

    def test_uninstall_preserves_token_unless_requested(self):
        self.agent.install(18765)
        self.control.reset_mock()
        self.agent.uninstall()
        self.assertFalse(self.agent.unit.exists())
        self.assertTrue(self.agent.token.exists())
        self.assertFalse(self.agent.socket_unit.exists())
        self.assertEqual(self.control.call_args_list, [call("stop", self.socket, self.unit),
                                                       call("disable", self.socket, self.unit), call("daemon-reload")])
        self.agent.uninstall(remove_token=True)
        self.assertFalse(self.agent.token.exists())

    def test_uninstall_stop_failure_preserves_unit_and_token(self):
        self.agent.install(18765)
        self.control.side_effect = None
        self.control.return_value = FAILURE
        with self.assertRaisesRegex(ValueError, "stop failed"):
            self.agent.uninstall(remove_token=True)
        self.assertTrue(self.agent.unit.exists())
        self.assertTrue(self.agent.token.exists())

    def test_status_uses_configured_port_and_reports_only_token_metadata(self):
        self.agent.install(18888)
        token = read_local_token(self.agent.token)
        output = StringIO()
        with patch.object(gateway_agent.sys, "platform", "linux"), \
                patch.object(gateway_agent, "GatewayAgent", return_value=self.agent), \
                patch.object(gateway_agent.sys, "argv", ["gateway_agent.py", "status"]), \
                patch.object(gateway_agent, "read_local_token", side_effect=AssertionError), redirect_stdout(output):
            gateway_agent.main()
        report = output.getvalue()
        self.assertIn("User service registered enabled active", report)
        self.assertIn("User socket registered enabled active", report)
        self.assertIn("Gateway process running", report)
        self.assertIn("Loopback 127.0.0.1:18888 listening", report)
        self.assertIn("Linger yes", report)
        self.assertIn(f"mode=0600 uid={self.uid}", report)
        self.assertNotIn(token, report)
        self.probe.assert_called_once_with(18888)
        self.linger.assert_called_once_with(self.uid)

    def test_active_socket_without_gateway_pid_is_not_ready(self):
        self.agent.install(18888)
        self.assertTrue(self.agent.ready(18888))
        self.assertFalse(self.agent.ready(18889))
        self.control.side_effect = None
        self.control.return_value = (True, LOADED.replace("MainPID=1234", "MainPID=0"))
        status = self.agent.status()
        self.assertTrue(status.listening and status.socket.active)
        self.assertFalse(status.service.running)
        self.assertFalse(self.agent.ready(18888))

    def test_install_refuses_unexpected_socket_unit(self):
        self.agent.install(18888)
        self.agent.socket_unit.write_text("unexpected")
        self.control.reset_mock()
        with self.assertRaisesRegex(ValueError, "unexpected gateway unit"):
            self.agent.install(18888)
        self.control.assert_not_called()

    def test_status_with_no_unit_or_token(self):
        self.control.side_effect = None
        self.control.return_value = (False, "LoadState=not-found\nActiveState=inactive\n")
        self.probe.return_value = False
        self.linger.return_value = "no"
        missing = gateway_agent.UnitStatus(False, False, False, False)
        self.assertEqual(self.agent.status(), gateway_agent.Status(missing, missing, 18765, False, "no", None))
        self.assertEqual(self.control.call_args_list, [self.show, self.show_socket])

    def test_rotate_replaces_token_before_restart(self):
        self.agent.install(18765)
        self.control.reset_mock()
        old = read_local_token(self.agent.token)
        with self.agent.token.open("rb") as previous:
            def control(command, *args):
                if command == "restart":
                    self.assertNotEqual(read_local_token(self.agent.token), old)
                    self.assertNotEqual(self.agent.token.stat().st_ino, os.fstat(previous.fileno()).st_ino)
                    self.assertEqual(previous.read().decode().strip(), old)
                return self.successful_control(command, *args)

            self.control.side_effect = control
            self.agent.rotate_token()
        self.assertEqual(self.control.call_args_list, [self.show, self.show_socket, call("restart", self.unit),
                                                       call("is-active", self.unit)])
        self.assertEqual(stat.S_IMODE(self.agent.token.stat().st_mode), 0o600)

    def test_rotate_stops_service_after_restart_or_active_check_failure(self):
        self.agent.install(18765)
        for failed, commands in (("restart", ["restart", "stop"]),
                                 ("is-active", ["restart", "is-active", "stop"])):
            with self.subTest(failed=failed):
                old = read_local_token(self.agent.token)
                self.control.reset_mock()
                self.control.side_effect = (FAILURE if command == failed else self.successful_control(command)
                                            for command in ["show", "show", *commands])
                with self.assertRaisesRegex(ValueError, "gateway stopped"):
                    self.agent.rotate_token()
                self.assertEqual(self.control.call_args_list, [self.show, self.show_socket, *(call(c, self.unit) for c in commands)])
                self.assertNotEqual(read_local_token(self.agent.token), old)

    def test_rotate_reports_stop_failure_without_command_output(self):
        self.agent.install(18765)
        old = read_local_token(self.agent.token)
        self.control.side_effect = [(True, LOADED), (True, LOADED), (False, old), (False, old)]
        output = StringIO()
        with patch.object(gateway_agent.sys, "platform", "linux"), \
                patch.object(gateway_agent, "GatewayAgent", return_value=self.agent), \
                patch.object(gateway_agent.sys, "argv", ["gateway_agent.py", "rotate-token"]), \
                redirect_stderr(output), self.assertRaises(SystemExit) as error:
            gateway_agent.main()
        self.assertEqual(error.exception.code, 1)
        self.assertIn("previous process may still be running", output.getvalue())
        self.assertNotIn(old, output.getvalue())

    def test_rejects_root_wrong_uid_and_malformed_callers(self):
        for real, effective in ((0, 0), (self.uid + 1, self.uid + 1), (self.uid + 1, self.uid)):
            with self.subTest(real=real, effective=effective), \
                    patch.object(gateway_agent.os, "getuid", return_value=real), \
                    patch.object(gateway_agent.os, "geteuid", return_value=effective):
                with self.assertRaisesRegex(ValueError, "deployment caller"):
                    self.make_agent()
        invalid_runtimes = [{"one": {"callers": {str(self.uid): {"seats": []}}}}]
        if source_snapshot().seats:
            invalid_runtimes.append({})
        for invalid in invalid_runtimes:
            self.runtime.write_text(json.dumps(invalid))
            with self.assertRaisesRegex(ValueError, "deployment caller"):
                self.make_agent()
        self.control.assert_not_called()
        self.assertFalse(self.home.exists())

    def test_system_commands_use_user_manager_and_read_linger(self):
        with patch.object(gateway_agent, "_command", side_effect=[SUCCESS, (True, "yes\n"), FAILURE]) as command:
            self.assertEqual(gateway_agent.systemctl("restart", self.unit), SUCCESS)
            self.assertEqual(gateway_agent.linger(self.uid), "yes")
            self.assertEqual(gateway_agent.linger(self.uid), "unknown")
        self.assertEqual(command.call_args_list, [
            call("/usr/bin/systemctl", "--user", "restart", self.unit),
            call("/usr/bin/loginctl", "show-user", str(self.uid), "--property=Linger", "--value"),
            call("/usr/bin/loginctl", "show-user", str(self.uid), "--property=Linger", "--value"),
        ])
