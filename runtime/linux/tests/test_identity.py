import os
import socket
import subprocess
import sys
from unittest import TestCase
from unittest.mock import patch, Mock

from setup.linux.tests import require_linux

require_linux()

from runtime.linux.identity import PeerIdentity, peer_uid, verify_python
from setup.linux.tests.support import LANE_UID, current_cgroup, lane_peer, python_approval

CGROUP = "/system.slice/portico-lane-fixture.service"


class IdentityTests(TestCase):
    def test_real_process_cgroup_match_mismatch_and_live_pidfd(self):
        expected = current_cgroup()
        identity = PeerIdentity({LANE_UID: expected})
        fd = os.pidfd_open(os.getpid())
        try:
            identity._check_process(os.getpid(), fd, expected)
            with self.assertRaises(PermissionError):
                identity._check_process(os.getpid(), fd, expected + "/other")
        finally:
            os.close(fd)

    def test_only_exact_single_unified_cgroup_line_is_accepted(self):
        identity = PeerIdentity({LANE_UID: CGROUP})
        watcher = Mock()
        watcher.poll.return_value = []
        matching = b"0::" + CGROUP.encode() + b"\n"
        with patch("runtime.linux.identity.poll", return_value=watcher), \
             patch("runtime.linux.identity.read_process_cgroup", return_value=matching) as read:
            identity._check_process(42, 123, CGROUP)
            read.assert_called_once_with(42)
            self.assertEqual(watcher.poll.call_count, 2)
        for raw in (b"0::/system.slice/other.service\n", matching[:-1] + b"/child\n",
                    matching + matching, matching + b"1:name=systemd:/other\n",
                    b"1:name=systemd:" + CGROUP.encode() + b"\n", b"", matching[:-1],
                    matching + b"\n", matching[:-1] + b" \n", matching[:-1] + b"\r\n"):
            with self.subTest(raw=raw), patch("runtime.linux.identity.poll", return_value=watcher), \
                 patch("runtime.linux.identity.read_process_cgroup", return_value=raw), \
                 self.assertRaises(PermissionError):
                identity._check_process(42, 123, CGROUP)

    def test_unreadable_proc_or_exit_never_authenticates(self):
        identity = PeerIdentity({LANE_UID: CGROUP})
        watcher = Mock()
        watcher.poll.return_value = [(123, 1)]
        with patch("runtime.linux.identity.poll", return_value=watcher), \
             patch("runtime.linux.identity.read_process_cgroup") as read, self.assertRaises(PermissionError):
            identity._check_process(42, 123, CGROUP)
        read.assert_not_called()
        watcher.poll.return_value = []
        for error in (PermissionError, FileNotFoundError, ProcessLookupError):
            with self.subTest(error=error), patch("runtime.linux.identity.poll", return_value=watcher), \
                 patch("runtime.linux.identity.read_process_cgroup", side_effect=error), \
                 self.assertRaises(OSError):
                identity._check_process(42, 123, CGROUP)

    def test_process_replaced_during_cgroup_read_is_rejected(self):
        identity = PeerIdentity({LANE_UID: CGROUP})
        watcher = Mock()
        watcher.poll.side_effect = [[], [(123, 1)]]
        with patch("runtime.linux.identity.poll", return_value=watcher), \
             patch("runtime.linux.identity.read_process_cgroup", return_value=b"0::" + CGROUP.encode() + b"\n") as read, \
             self.assertRaises(PermissionError):
            identity._check_process(42, 123, CGROUP)
        read.assert_called_once_with(42)
        self.assertEqual(watcher.poll.call_count, 2)

    def test_real_child_exit_during_cgroup_read_is_rejected(self):
        from runtime.linux.identity import read_process_cgroup
        identity = PeerIdentity({LANE_UID: current_cgroup()})
        with subprocess.Popen([sys.executable, "-B", "-c", "import sys; sys.stdin.buffer.read()"],
                              stdin=subprocess.PIPE) as child:
            fd = os.pidfd_open(child.pid)
            def read_and_exit(pid):
                raw = read_process_cgroup(pid)
                child.communicate(timeout=3)
                return raw
            try:
                with patch("runtime.linux.identity.read_process_cgroup", side_effect=read_and_exit), \
                     self.assertRaises(PermissionError):
                    identity._check_process(child.pid, fd, current_cgroup())
                self.assertEqual(child.returncode, 0)
            finally:
                os.close(fd)

    def test_pid_reuse_before_pidfd_open_is_rejected(self):
        identity = PeerIdentity({LANE_UID: CGROUP})
        channel = Mock()
        channel.getsockopt.return_value = 111
        with patch("runtime.linux.identity.peer_credentials", return_value=(42, LANE_UID, 1000)), \
             patch("runtime.linux.identity.os.pidfd_open", return_value=222), \
             patch("runtime.linux.identity.os.set_inheritable"), \
             patch("runtime.linux.identity.os.fstat", side_effect=[Mock(st_ino=1), Mock(st_ino=2)]), \
             patch("runtime.linux.identity.os.close") as close, \
             patch.object(identity, "_check_process") as check:
            with self.assertRaises(PermissionError):
                identity.authenticate(channel)
            check.assert_not_called()
            self.assertEqual({call.args[0] for call in close.call_args_list}, {111, 222})

    def test_uid_mismatch_rejected_before_proc_access(self):
        identity = PeerIdentity({LANE_UID + 1: CGROUP})
        with patch("runtime.linux.identity.peer_credentials", return_value=(42, LANE_UID, 1000)), \
             patch("runtime.linux.identity.os.pidfd_open") as opened, self.assertRaises(PermissionError):
            identity.authenticate(Mock())
        opened.assert_not_called()

    def test_each_uid_uses_its_own_cgroup_without_executable_inspection(self):
        uid = LANE_UID
        identity = PeerIdentity({uid: CGROUP, uid + 1: "/system.slice/other.service"})
        channel = Mock()
        channel.getsockopt.return_value = 111
        watcher = Mock()
        watcher.poll.return_value = []
        with patch("runtime.linux.identity.peer_credentials", return_value=(42, uid, 1000)), \
             patch("runtime.linux.identity.os.pidfd_open", return_value=222), \
             patch("runtime.linux.identity.os.set_inheritable"), \
             patch("runtime.linux.identity.os.fstat", return_value=Mock(st_ino=1)), \
             patch("runtime.linux.identity.os.close") as close, \
             patch("runtime.linux.identity.poll", return_value=watcher), \
             patch("runtime.linux.identity.os.readlink", side_effect=AssertionError("must not read exe")), \
             patch("runtime.linux.identity.fd_digest", side_effect=AssertionError("must not hash peer")), \
             patch("runtime.linux.identity.read_process_cgroup", return_value=b"0::" + CGROUP.encode() + b"\n") as read:
            self.assertEqual(identity.authenticate(channel), uid)
            read.assert_called_once_with(42)
            read.return_value = b"0::/system.slice/other.service\n"
            with self.assertRaises(PermissionError):
                identity.authenticate(channel)
        self.assertEqual([call.args[0] for call in close.call_args_list], [222, 111, 222, 111])

    def test_invalid_cgroup_configuration_is_rejected(self):
        for path in (None, "", "relative", "/a\n", "/a:b", "/a/../b", "/a/", "/a//b", "/a\0b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                PeerIdentity({LANE_UID: path})

    def test_real_socketpair_peer_credentials_and_cgroup(self):
        left, right = socket.socketpair()
        with left, right:
            self.assertEqual(peer_uid(left), os.geteuid())
            self.enterContext(lane_peer())
            self.assertEqual(PeerIdentity({LANE_UID: current_cgroup()}).authenticate(left), LANE_UID)
            with self.assertRaises(PermissionError):
                PeerIdentity({LANE_UID: current_cgroup() + "/other"}).authenticate(left)

    def test_approved_python_file_is_checked_without_execution(self):
        from contextlib import contextmanager
        @contextmanager
        def opened(path):
            with open(path, "rb") as stream:
                yield stream.fileno()
        approved = python_approval()
        with patch("runtime.linux.identity.protected_file", opened):
            self.assertEqual(verify_python(approved), approved["executable"])
            for field, value in (("sha256", "0" * 64), ("device", approved["device"] + 1),
                                 ("inode", approved["inode"] + 1), ("version", "3.12.0")):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    verify_python(dict(approved, **{field: value}))
            with patch("runtime.linux.identity.fd_digest", return_value="0" * 64), self.assertRaises(ValueError):
                verify_python(dict(approved, executable="/usr/bin/false"))
