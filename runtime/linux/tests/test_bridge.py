from dataclasses import replace
import io
import os
import socket
from struct import pack
from threading import Thread
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.linux.tests import require_linux

require_linux()

from runtime.linux.bridge import Bridge, assignment_bytes, send_request
from runtime.linux.identity import PeerIdentity
from setup.linux.tests.support import LANE_UID, KEY, current_cgroup, job, lane_peer, row


class BridgeTests(TestCase):
    def bridge(self):
        resolve = Mock(return_value=(KEY, None))
        peer = PeerIdentity({LANE_UID: current_cgroup()})
        return Bridge([row()], peer, resolve), resolve

    def test_only_matching_unused_assignment_claims_once(self):
        bridge, resolve = self.bridge()
        assignment = job()
        uid = LANE_UID
        self.assertEqual(bridge.transition(uid, "control", b"G", assignment), b"\x01")
        for mismatch in (replace(assignment, lease="other"), replace(assignment, seat="other"),
                         replace(assignment, request_id="other"), replace(assignment, lane_id="other"),
                         replace(assignment, response_limit_bytes=1)):
            with self.subTest(mismatch=mismatch), self.assertRaises(PermissionError):
                bridge.transition(uid, "key", b"K", mismatch)
        resolve.assert_not_called()
        self.assertEqual(bridge.transition(uid, "key", b"K", assignment), pack("!I", len(KEY)) + KEY.encode())
        with self.assertRaises(PermissionError):
            bridge.transition(uid, "key", b"K", assignment)
        self.assertEqual(resolve.call_count, 1)

    def test_expired_unknown_uid_wrong_endpoint_and_duplicate_grants_refuse(self):
        bridge, resolve = self.bridge()
        assignment = job()
        uid = LANE_UID
        for peer, endpoint, operation, value in (
            (uid + 1, "control", b"G", assignment), (uid, "key", b"G", assignment),
            (uid, "control", b"G", job(seconds=-1)), (uid, "control", b"G", job(seconds=601)),
        ):
            with self.subTest(endpoint=endpoint, operation=operation, peer=peer), self.assertRaises(PermissionError):
                bridge.transition(peer, endpoint, operation, value)
        bridge.transition(uid, "control", b"G", assignment)
        with self.assertRaises(PermissionError):
            bridge.transition(uid, "control", b"G", job("second"))
        expired = replace(assignment, expires_at=monotonic() - 1)
        bridge.grants[uid] = (expired, False)
        with self.assertRaises(PermissionError):
            bridge.transition(uid, "key", b"K", expired)
        resolve.assert_not_called()

    def test_source_failure_consumes_and_revoke_allows_next_job(self):
        bridge, resolve = self.bridge()
        uid, assignment = LANE_UID, job()
        bridge.transition(uid, "control", b"G", assignment)
        resolve.side_effect = OSError("synthetic source failure")
        with self.assertRaises(OSError):
            bridge.transition(uid, "key", b"K", assignment)
        with self.assertRaises(PermissionError):
            bridge.transition(uid, "key", b"K", assignment)
        self.assertEqual(resolve.call_count, 1)
        bridge.transition(uid, "control", b"R", replace(assignment, lease="other"))
        self.assertIn(uid, bridge.grants)
        bridge.transition(uid, "control", b"R", assignment)
        self.assertNotIn(uid, bridge.grants)
        bridge.transition(uid, "control", b"G", job("next"))

    def test_malformed_wire_never_calls_source(self):
        bridge, resolve = self.bridge()
        bridge.peer = Mock()
        bridge.peer.authenticate.return_value = LANE_UID
        assignment = job()
        for data in (pack("!I", 8193), pack("!I", 0), pack("!I", 10) + b"K" + b"\0" * 9,
                     pack("!I", 9 + len(assignment_bytes(assignment))) + b"K" + b"\0" * 8 + assignment_bytes(assignment)):
            channel = Mock()
            channel.__enter__ = Mock(return_value=channel)
            channel.__exit__ = Mock(return_value=False)
            stream = io.BytesIO(data)
            channel.recv.side_effect = stream.read
            bridge.handle(channel, "key")
            channel.sendall.assert_not_called()
        resolve.assert_not_called()

    def test_cgroup_authentication_refusal_never_sends_key_or_consumes_lease(self):
        bridge, resolve = self.bridge()
        assignment = job()
        bridge.transition(LANE_UID, "control", b"G", assignment)
        for error in (None, PermissionError, FileNotFoundError):
            channel = Mock()
            channel.__enter__ = Mock(return_value=channel)
            channel.__exit__ = Mock(return_value=False)
            channel.getsockopt.return_value = os.pidfd_open(os.getpid())
            with self.subTest(error=error), \
                 patch("runtime.linux.identity.peer_credentials", return_value=(os.getpid(), LANE_UID, os.getegid())), \
                 patch("runtime.linux.identity.read_process_cgroup", return_value=b"0::/other\n", side_effect=error):
                bridge.handle(channel, "key")
            channel.recv.assert_not_called()
            channel.sendall.assert_not_called()
            self.assertEqual(bridge.grants[LANE_UID], (assignment, False))
        resolve.assert_not_called()

    @lane_peer()
    def test_real_socketpair_matching_and_unmatched_peers(self):
        bridge, resolve = self.bridge()
        assignment = job()

        def request(endpoint, operation, value):
            client, server = socket.socketpair()
            worker = Thread(target=bridge.handle, args=(server, endpoint))
            worker.start()
            try:
                with client:
                    send_request(client, operation, value, 2)
                    result = bytearray()
                    while chunk := client.recv(4096):
                        result.extend(chunk)
                    return bytes(result)
            finally:
                worker.join(3)
                self.assertFalse(worker.is_alive())

        self.assertEqual(request("control", b"G", assignment), b"\x01")
        self.assertEqual(request("key", b"K", replace(assignment, lease="bad")), b"")
        resolve.assert_not_called()
        self.assertEqual(request("key", b"K", assignment), pack("!I", len(KEY)) + KEY.encode())
        self.assertEqual(request("key", b"K", assignment), b"")
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual(request("control", b"R", assignment), b"\x01")
        for cgroups in ({LANE_UID: "/system.slice/unapproved.service"},
                        {LANE_UID + 1: current_cgroup()}):
            bridge.peer = PeerIdentity(cgroups)
            # The bridge can close before reading, so refusal may be EOF or
            # reset while sending; both must transmit zero credential bytes.
            try:
                received = request("key", b"K", assignment)
            except (BrokenPipeError, ConnectionResetError):
                received = b""
            self.assertEqual(received, b"")
        self.assertEqual(resolve.call_count, 1)
