import os
from socket import socketpair
import sys
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from runtime.mac import peer
from runtime.mac.lane_daemon import LaneDaemon, exchange_with_lane, peer_uid


class LaneDaemonTests(TestCase):
    def test_daemon_requires_same_connection_and_audit_uid(self):
        daemon = LaneDaemon("lane", 420, {}, launch=self.fail, validate=self.fail, maximum_seconds=5)
        channel = Mock()
        channel.getsockopt.return_value = peer.AUDIT_TOKEN.pack(0, 501, 0, 0, 0, 0, 0, 0)
        with patch.object(peer.sys, "platform", "darwin"), patch.object(peer, "peer_uid", return_value=502) as uid:
            with self.assertRaises(PermissionError):
                daemon._peer_uid(channel)
            uid.return_value = 501
            self.assertEqual(daemon._peer_uid(channel), 501)

    @skipUnless(sys.platform == "darwin", "requires Darwin audit tokens")
    def test_darwin_audit_token_reports_peer_effective_uid(self):
        first, second = socketpair()
        with first, second:
            self.assertEqual(peer_uid(first), os.geteuid())
            self.assertEqual(peer.caller_uid(first), os.geteuid())


class LaneOwnerTests(TestCase):
    """LOCAL_PEERTOKEN reports launchd before the daemon accepts and the lane UID after."""

    def test_owners_are_launchd_and_the_lane_uid(self):
        from runtime.mac.lane_daemon import lane_owners
        self.assertEqual(lane_owners({"uid": 431}), frozenset({0, 431}))
        for entry in ({}, {"uid": 0}, {"uid": "431"}, {"uid": True}, None):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                lane_owners(entry)

    def test_peer_reported_as_either_owner_is_accepted_and_others_refused(self):
        from portico.contracts import Deadline, ErrorCode, ProviderFailure
        from portico.worker_exchange import WorkerAssignment
        from time import monotonic
        assignment = WorkerAssignment("g", "r", "lane", "driver", "op", "m", monotonic() + 5, 10, 10, "n")
        for reported, accepted in ((0, True), (431, True), (432, False), (502, False)):
            with self.subTest(reported=reported), \
                    patch("runtime.common.lane_daemon.socket"), \
                    patch("runtime.mac.lane_daemon.peer_uid", return_value=reported), \
                    patch("runtime.common.lane_daemon.exchange_with_worker", return_value="ok"):
                call = lambda: exchange_with_lane("/synthetic", frozenset({0, 431}), assignment, {},
                                                  Deadline(assignment.expires_at))
                if accepted:
                    self.assertEqual(call(), "ok")
                else:
                    with self.assertRaises(ProviderFailure) as raised:
                        call()
                    self.assertEqual(raised.exception.code, ErrorCode.UNAUTHORIZED)
