from dataclasses import replace
import json
import socket
import subprocess
import sys
from time import sleep
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.linux.tests import require_linux

require_linux()

from runtime.linux.bridge import send_request
from setup.linux.tests.support import LANE_UID, KEY, ROOT, current_cgroup, job, row

BRIDGE = r'''
import json, socket, sys
from runtime.linux.bridge import Bridge
from runtime.linux.identity import PeerIdentity
from setup.linux.tests.support import KEY, lane_peer
configuration = json.loads(sys.argv[1])
calls = []
def resolve(row, expires):
    calls.append(row['uid'])
    return KEY, None
bridge=Bridge([configuration['row']], PeerIdentity({int(uid): path for uid, path in configuration['cgroups'].items()}), resolve)
with lane_peer():
    for fd, endpoint in configuration['channels']:
        bridge.handle(socket.socket(fileno=fd), endpoint)
assert len(calls) == configuration['expected_calls']
print(len(calls))
'''


def exchange(client, operation, assignment, expect_refusal):
    value = bytearray()
    try:
        send_request(client, operation, assignment, 2)
        while chunk := client.recv(4096):
            value.extend(chunk)
    except (BrokenPipeError, ConnectionResetError):
        # Only this request's explicit refusal permits a disconnect. Even then,
        # any credential bytes received before a reset must fail the test.
        if not expect_refusal or value:
            raise
    return bytes(value)


class BridgeProcessTests(TestCase):
    def run_bridge(self, requests, *, cgroups=None, expected_calls=1):
        pairs = [socket.socketpair() for _ in requests]
        configuration = dict(row=row(), cgroups=cgroups if cgroups is not None else {LANE_UID: current_cgroup()},
                             expected_calls=expected_calls,
                             channels=[(pair[1].fileno(), request[0]) for pair, request in zip(pairs, requests)])
        process = None
        results = []
        try:
            process = subprocess.Popen([sys.executable, "-B", "-c", BRIDGE, json.dumps(configuration)], cwd=ROOT,
                                       pass_fds=tuple(pair[1].fileno() for pair in pairs),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _, server in pairs:
                server.close()
            for (client, _), (_, operation, assignment, delay, expect_refusal) in zip(pairs, requests):
                if delay:
                    sleep(delay)
                with client:
                    results.append(exchange(client, operation, assignment, expect_refusal))
            stdout, stderr = process.communicate(timeout=5)
            self.assertEqual(process.returncode, 0, stderr.decode())
            self.assertEqual(stdout, str(expected_calls).encode() + b"\n")
            return results
        finally:
            for pair in pairs:
                for channel in pair:
                    channel.close()
            if process is not None and process.poll() is None:
                process.kill()
                process.communicate(timeout=3)

    def test_real_bridge_process_assignment_replay_expiry_and_single_release(self):
        from struct import pack
        assignment = job()
        # Set the short lease relative to registration, while preserving a
        # deterministic deadline for the complete test (no retry on failure).
        expired = job("expired", seconds=1)
        requests = [("control", b"G", assignment, 0, False),
                    ("key", b"K", replace(assignment, lease="wrong"), 0, True),
                    ("key", b"K", assignment, 0, False), ("key", b"K", assignment, 0, True),
                    ("control", b"R", assignment, 0, False), ("control", b"G", expired, 0, False),
                    ("key", b"K", expired, 1.05, True)]
        self.assertEqual(self.run_bridge(requests), [b"\x01", b"", pack("!I", len(KEY)) + KEY.encode(),
                                                     b"", b"\x01", b"\x01", b""])

    def test_real_bridge_process_uid_and_cgroup_mismatch_never_release(self):
        assignment = job()
        # An accepted identity would register and then claim this valid lease,
        # so a missing grant cannot conceal a broken identity check.
        requests = [("control", b"G", assignment, 0, True), ("key", b"K", assignment, 0, True)]
        self.assertEqual(self.run_bridge(requests, cgroups={LANE_UID + 1: current_cgroup()},
                                         expected_calls=0), [b"", b""])
        self.assertEqual(self.run_bridge(requests, cgroups={LANE_UID: "/system.slice/unapproved.service"},
                                         expected_calls=0), [b"", b""])

    def test_disconnect_allowed_only_for_explicit_refusal(self):
        for error in (BrokenPipeError, ConnectionResetError):
            for stage in ("send", "recv"):
                for expect_refusal in (False, True):
                    with self.subTest(error=error, stage=stage, expect_refusal=expect_refusal):
                        client = Mock()
                        with patch(__name__ + ".send_request") as send:
                            if stage == "send":
                                send.side_effect = error
                            else:
                                client.recv.side_effect = error
                            if expect_refusal:
                                self.assertEqual(exchange(client, b"K", job(), True), b"")
                            else:
                                with self.assertRaises(error):
                                    exchange(client, b"K", job(), False)

    def test_refusal_cannot_hide_bytes_received_before_reset(self):
        client = Mock()
        client.recv.side_effect = [b"credential-fragment", ConnectionResetError]
        with patch(__name__ + ".send_request"), self.assertRaises(ConnectionResetError):
            exchange(client, b"K", job(), True)
