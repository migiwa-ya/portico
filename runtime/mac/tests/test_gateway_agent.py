import errno
import json
import os
from pathlib import Path
import plistlib
import signal
import socket
import stat
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from portico.broker import read_local_token
from runtime.mac import gateway_agent, lane_gateway
from setup.mac.tests.test_lane_deployment import PYTHON


class GatewayAgentTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.home = self.root / "home"
        self.settings = self.root / "gateway-settings.json"
        self.settings.write_text(json.dumps({"label": "local.portico.fixture"}))
        (self.root / "lane-runtime.json").write_text(json.dumps({
            "chat": {"callers": {str(os.geteuid()): {"seats": ["chat"]}}}, "cli": {"callers": {}}}))
        (self.root / "python-release.json").write_text(json.dumps(PYTHON))
        sockets = patch.object(gateway_agent.socket, "socket")
        self.bind = sockets.start().return_value.__enter__.return_value.bind
        self.addCleanup(sockets.stop)
        self.control = Mock(return_value=True)
        self.probe = Mock(return_value=True)
        self.agent = self.make_agent()
        self.target = f"gui/{os.geteuid()}/local.portico.fixture.gateway"
        self.domain = f"gui/{os.geteuid()}"

    def make_agent(self):
        return gateway_agent.GatewayAgent(self.root, home=self.home, control=self.control, probe=self.probe)

    def test_launchd_requires_configured_listening_tcp_socket(self):
        address = ("127.0.0.1", 18888)
        for family, kind, bound, listening, tcp in (
                (socket.AF_UNIX, socket.SOCK_STREAM, address, 1, True),
                (socket.AF_INET, socket.SOCK_DGRAM, address, 1, True),
                (socket.AF_INET, socket.SOCK_STREAM, ("0.0.0.0", 18888), 1, True),
                (socket.AF_INET, socket.SOCK_STREAM, ("127.0.0.1", 18887), 1, True),
                (socket.AF_INET, socket.SOCK_STREAM, address, 0, True),
                (socket.AF_INET, socket.SOCK_STREAM, address, 1, False),
                (socket.AF_INET, socket.SOCK_STREAM, address, 1, True)):
            channel = Mock(family=family, type=kind)
            channel.getsockname.return_value = bound
            channel.getsockopt.side_effect = [listening, 0 if tcp else OSError()]
            with patch("runtime.mac.lane_entry._listener", return_value=channel) as activate:
                if family == socket.AF_INET and kind == socket.SOCK_STREAM and bound == address and listening and tcp:
                    self.assertIs(lane_gateway.gateway_listener(address), channel)
                    activate.assert_called_once_with(b"Gateway")
                    channel.getsockopt.assert_called_with(socket.IPPROTO_TCP, socket.TCP_NODELAY)
                    channel.set_inheritable.assert_called_once_with(False)
                else:
                    with self.assertRaises(OSError):
                        lane_gateway.gateway_listener(address)
                    channel.close.assert_called_once()

    def test_busy_port_requires_running_own_agent_on_same_port(self):
        self.agent.install(18765)
        self.control.reset_mock()
        self.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
        with patch.object(gateway_agent, "service_pid", return_value=42) as pid:
            with self.assertRaisesRegex(ValueError, "gateway port already in use"):
                self.agent.install(18766)
            pid.assert_not_called()
            pid.return_value = None
            with self.assertRaisesRegex(ValueError, "gateway port already in use"):
                self.agent.install(18765)
            self.assertNotIn(call("bootout", self.target), self.control.call_args_list)
            pid.return_value = 42
            self.agent.install(18765)
            pid.assert_called_with(self.target)
            self.assertIn(call("kickstart", "-k", self.target), self.control.call_args_list)
            self.assertNotIn(call("bootout", self.target), self.control.call_args_list)
        self.bind.assert_called_with(("127.0.0.1", 18765))

    def daemon_agent(self, token=None):
        spec = {"label": "local.portico.fixture.gateway.guest", "port": 18767,
                "token": str(token or self.home / "private/token")}
        self.settings.write_text(json.dumps({"label": "local.portico.fixture",
                                             "daemon_gateways": {str(os.geteuid()): spec}}))
        return self.make_agent()

    def test_daemon_is_managed_by_deployment(self):
        agent = self.daemon_agent()
        with self.assertRaisesRegex(ValueError, "gateway is managed by the deployment"):
            agent.install(18765)
        with self.assertRaisesRegex(ValueError, "gateway is managed by the deployment"):
            agent.uninstall(remove_token=True)
        self.control.assert_not_called()
        self.assertFalse(self.home.exists())

    @patch.object(gateway_agent, "service_pid", return_value=42)
    def test_daemon_token_and_status(self, pid):
        agent = self.daemon_agent()
        agent.ensure_token()
        token = read_local_token(self.home / "private/token")
        agent.ensure_token()
        self.assertEqual(read_local_token(agent.token), token)
        self.assertEqual(stat.S_IMODE(agent.token.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(agent.token.parent.stat().st_mode), 0o700)
        self.control.assert_not_called()
        self.control.side_effect = [True, False]
        self.assertEqual(agent.status(), (True, True, True))
        self.assertEqual(agent.status(), (False, False, True))
        self.control.assert_called_with("print", "system/local.portico.fixture.gateway.guest")
        self.probe.assert_called_with(18767)

    def test_daemon_token_must_stay_in_home(self):
        self.home.mkdir()
        (self.home / "other").symlink_to(self.root)
        for path in (self.root / "token", self.home / "../token", self.home / "other/token"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "home"):
                self.daemon_agent(path)

    def test_daemon_rotation_checks_pid_owner_before_replacement_and_signal(self):
        agent = self.daemon_agent()
        agent.ensure_token()
        old = read_local_token(agent.token)
        job = Mock(stdout=b"system/job = {\n\tpid = 1234\n}\n")
        with patch.object(gateway_agent.subprocess, "run") as run, patch.object(os, "kill") as kill:
            run.side_effect = [job, Mock(stdout=b"0\n"), job, Mock(stdout=str(os.getuid()).encode())]
            with self.assertRaisesRegex(ValueError, "does not belong"):
                agent.rotate_token()
            kill.assert_not_called()
            self.assertEqual(read_local_token(agent.token), old)
            agent.rotate_token()
            self.assertEqual(run.call_args_list[0].args[0], ["/bin/launchctl", "print", agent.service])
            self.assertEqual(run.call_args.args[0], ["/bin/ps", "-o", "uid=", "-p", "1234"])
            kill.assert_called_once_with(1234, signal.SIGTERM)
            self.assertNotEqual(read_local_token(agent.token), old)

    def test_daemon_rotation_without_pid(self):
        agent = self.daemon_agent()
        agent.ensure_token()
        old = read_local_token(agent.token)
        with patch.object(gateway_agent.subprocess, "run", return_value=Mock(stdout=b"private output")), \
                patch.object(os, "kill") as kill, patch("builtins.print") as output:
            agent.rotate_token()
            kill.assert_not_called()
            output.assert_called_once_with("Token rotated. No running gateway pid found")
        self.assertNotEqual(read_local_token(agent.token), old)

    def test_install_generates_token_and_plist(self):
        self.control.side_effect = (False, True, True)
        self.agent.install(18888)
        self.assertEqual(self.control.call_args_list, [
            call("print", self.target), call("print", self.domain),
            call("bootstrap", self.domain, str(self.agent.plist)),
        ])
        token = read_local_token(self.agent.token)
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual(stat.S_IMODE(self.agent.token.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.agent.token.parent.stat().st_mode), 0o700)
        raw = self.agent.plist.read_bytes()
        self.assertNotIn(token.encode(), raw)
        self.assertEqual(plistlib.loads(raw), {
            "Label": "local.portico.fixture.gateway",
            "ProgramArguments": [str(self.root / "portico-gateway")],
            "EnvironmentVariables": {
                "PORTICO_PORT": "18888", "PORTICO_LOCAL_TOKEN_FILE": str(self.agent.token),
                "PORTICO_GATEWAY_SOCKET": "1",
            },
            "Sockets": {"Gateway": {"SockFamily": "IPv4", "SockType": "stream", "SockProtocol": "TCP",
                                    "SockNodeName": "127.0.0.1", "SockServiceName": 18888}},
            "RunAtLoad": True, "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 10,
            "StandardOutPath": str(self.home / "Library/Logs/portico-gateway.log"),
            "StandardErrorPath": str(self.home / "Library/Logs/portico-gateway.log"),
            "Umask": 0o077,
        })

    def test_reinstall_keeps_token_and_refuses_unknown_registration(self):
        self.agent.install(18888)
        token = self.agent.token.read_bytes()
        path = self.agent.plist
        expected = path.read_bytes()
        job = plistlib.loads(expected)
        job["EnvironmentVariables"]["EXTRA"] = "unexpected"
        unknown = plistlib.dumps(job)
        self.control.reset_mock()
        self.bind.side_effect = OSError(errno.EADDRINUSE, "busy")
        path.write_bytes(unknown)
        with self.assertRaises(gateway_agent.AgentError):
            self.agent.install(18888)
        self.control.assert_not_called()
        self.assertEqual(path.read_bytes(), unknown)
        path.write_bytes(expected)
        with patch.object(gateway_agent, "service_pid", return_value=42):
            self.agent.install(18888)
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(self.agent.token.read_bytes(), token)

    def test_reinstall_preserves_existing_token_and_replaces_job(self):
        self.agent.install(18765)
        token = self.agent.token.read_bytes()
        self.control.reset_mock()
        self.agent.install(18888)
        self.assertEqual(self.agent.token.read_bytes(), token)
        self.assertEqual(self.control.call_args_list, [
            call("print", self.target), call("bootout", self.target),
            call("bootstrap", self.domain, str(self.agent.plist)),
        ])

    def test_install_rejects_bad_existing_token_without_replacing_job(self):
        self.agent.install(18765)
        self.agent.token.chmod(0o644)
        self.control.reset_mock()
        with self.assertRaises(ValueError):
            self.agent.install(18888)
        self.control.assert_called_once_with("print", self.target)

    def test_uninstall_preserves_token_unless_requested(self):
        self.agent.install(18765)
        self.control.reset_mock()
        self.agent.uninstall()
        self.assertFalse(self.agent.plist.exists())
        self.assertTrue(self.agent.token.exists())
        self.assertEqual(self.control.call_args_list, [call("print", self.target), call("bootout", self.target)])
        self.control.reset_mock()
        self.control.side_effect = (False, True)
        self.agent.uninstall(remove_token=True)
        self.assertFalse(self.agent.token.exists())
        self.assertEqual(self.control.call_args_list, [call("print", self.target), call("print", self.domain)])

    @patch.object(gateway_agent, "service_pid", return_value=42)
    def test_status_checks_loaded_state_and_configured_port(self, pid):
        self.agent.install(18888)
        self.control.reset_mock()
        self.assertEqual(self.agent.status(), (True, True, True))
        self.control.assert_called_once_with("print", self.target)
        self.probe.assert_called_once_with(18888)
        self.assertTrue(self.agent.ready(18888))
        self.assertFalse(self.agent.ready(18889))
        pid.return_value = None
        self.assertEqual(self.agent.status(), (True, False, True))
        self.assertFalse(self.agent.ready(18888))
        self.control.reset_mock()
        self.control.side_effect = (False, True)
        self.probe.return_value = False
        self.agent.plist.unlink()
        self.assertEqual(self.agent.status(), (False, False, False))
        self.assertEqual(self.control.call_args_list, [call("print", self.target), call("print", self.domain)])
        self.probe.assert_called_with(18765)

    def test_rotation_replaces_inode_before_restarting(self):
        self.agent.install(18765)
        self.control.reset_mock()
        old = read_local_token(self.agent.token)
        with self.agent.token.open("rb") as previous:
            def control(*args):
                if args[0] == "kickstart":
                    self.assertNotEqual(read_local_token(self.agent.token), old)
                    self.assertNotEqual(self.agent.token.stat().st_ino, os.fstat(previous.fileno()).st_ino)
                    self.assertEqual(previous.read().decode().strip(), old)
                return True

            self.control.side_effect = control
            self.agent.rotate_token()
        self.assertEqual(self.control.call_args_list, [call("print", self.target), call("kickstart", "-k", self.target)])
        self.assertEqual(stat.S_IMODE(self.agent.token.stat().st_mode), 0o600)

    def test_restart_failure_stops_old_job(self):
        self.agent.install(18765)
        self.control.reset_mock()
        self.control.side_effect = (True, False, True)
        with self.assertRaisesRegex(ValueError, "gateway stopped"):
            self.agent.rotate_token()
        self.assertEqual(self.control.call_args_list, [
            call("print", self.target), call("kickstart", "-k", self.target), call("bootout", self.target),
        ])

    def test_wrong_uid_and_root_are_denied_before_launchctl(self):
        for uid in (0, os.geteuid() + 1):
            with self.subTest(uid=uid), patch.object(gateway_agent.os, "getuid", return_value=uid), \
                    patch.object(gateway_agent.os, "geteuid", return_value=uid):
                with self.assertRaisesRegex(ValueError, "deployment caller"):
                    self.make_agent()
        self.control.assert_not_called()
        self.assertFalse(self.home.exists())
