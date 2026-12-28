import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from setup.linux.tests import require_linux

require_linux()

from portico.contracts import Deadline, ErrorCode, ProviderFailure
from runtime.linux.identity import peer_credentials
from runtime.linux.lane_daemon import exchange_with_lane, lane_owners
from setup.linux.tests.support import job


ACCEPT = r'''
import os, socket, sys
with socket.socket(fileno=int(sys.argv[1])) as listener:
    listener.settimeout(3)
    if sys.stdin.buffer.read(1) != b'A':
        raise RuntimeError('missing accept signal')
    channel, _ = listener.accept()
    with channel:
        channel.settimeout(3)
        channel.sendall(str(os.getpid()).encode('ascii') + b'\n')
        if channel.recv(1) != b'D':
            raise RuntimeError('missing completion signal')
'''


class LaneOwnerTests(TestCase):
    def test_only_systemd_root_is_allowed_for_valid_dedicated_lane_uids(self):
        for uid in (1, 430, 2**32 - 1):
            with self.subTest(uid=uid):
                owners = lane_owners({"uid": uid})
                self.assertIsInstance(owners, frozenset)
                self.assertEqual(owners, frozenset({0}))
                self.assertNotIn(uid, owners)

    def test_malformed_rows_and_invalid_lane_uids_raise_value_error(self):
        for entry in (None, False, 430, "430", [], {},
                      *({"uid": uid} for uid in (None, 0, -1, True, False, "430", 430.0, [], {}))):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                lane_owners(entry)

    def test_exchange_accepts_root_and_rejects_lane_or_unrelated_uid(self):
        assignment = job()
        for uid in (0, 430, 431):
            with self.subTest(uid=uid), patch("runtime.common.lane_daemon.socket"), \
                 patch("runtime.linux.lane_daemon.peer_uid", return_value=uid), \
                 patch("runtime.common.lane_daemon.exchange_with_worker", return_value="IPC") as exchange:
                def invoke():
                    return exchange_with_lane("/fixture.sock", lane_owners({"uid": 430}), assignment, {},
                                              Deadline(assignment.expires_at))
                if uid == 0:
                    self.assertEqual(invoke(), "IPC")
                    exchange.assert_called_once()
                else:
                    with self.assertRaises(ProviderFailure) as failure:
                        invoke()
                    self.assertEqual(failure.exception.code, ErrorCode.UNAUTHORIZED)
                    exchange.assert_not_called()

    def test_real_peer_credentials_remain_listener_credentials_after_child_accepts(self):
        # Parent listens; a separate, exec'd process inherits the listener FD.
        # Gate accept so credentials can be checked both before and after it.
        with TemporaryDirectory() as directory, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            path = str(Path(directory) / "lane.sock")
            listener.bind(path)
            listener.listen(1)
            with subprocess.Popen([sys.executable, "-B", "-c", ACCEPT, str(listener.fileno())],
                                  pass_fds=(listener.fileno(),), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child, \
                 socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(path)
                expected = (os.getpid(), os.geteuid(), os.getegid())
                self.assertEqual(peer_credentials(client), expected)
                child.stdin.write(b"A")
                child.stdin.flush()
                with client.makefile("rb") as stream:
                    accepting_pid = int(stream.readline(64))
                self.assertEqual(accepting_pid, child.pid)
                self.assertNotEqual(accepting_pid, os.getpid())
                self.assertEqual(peer_credentials(client), expected)
                self.assertNotEqual(peer_credentials(client)[0], accepting_pid)
                client.sendall(b"D")
                stdout, stderr = child.communicate(timeout=3)
                self.assertEqual(child.returncode, 0, stderr.decode())
                self.assertEqual(stdout, b"")
                self.assertEqual(stderr, b"")
