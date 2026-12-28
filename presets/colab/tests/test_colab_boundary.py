from contextlib import nullcontext
import errno
from pathlib import Path
import socket
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.linux.tests import require_linux

require_linux()

from presets.colab.tools import colab_boundary as boundary


class ColabBoundaryTests(TestCase):
    def test_tcp_route_or_listener_failure_does_not_prove_denial(self):
        with patch.object(boundary.socket, "socket") as factory:
            peer = factory.return_value.__enter__.return_value
            for code in (errno.ENETUNREACH, errno.EADDRNOTAVAIL, errno.ECONNREFUSED, errno.EPERM):
                with self.subTest(code=code):
                    peer.connect.side_effect = OSError(code, "fixture")
                    self.assertEqual(boundary.tcp(socket.AF_INET6, "2001:db8::1", 443, allowed=False),
                                     code == errno.EPERM)
            peer.connect.side_effect = TimeoutError()
            self.assertTrue(boundary.tcp(socket.AF_INET6, "2001:db8::1", 443, allowed=False))
            self.assertFalse(boundary.tcp(socket.AF_INET6, "2001:db8::1", 443, allowed=True))

    def test_isolation_and_reachable_controls_precede_loading_reviewed_table(self):
        for reachable in (False, True):
            with self.subTest(reachable=reachable):
                events = []
                rules = Path("/synthetic/portico.nft")

                def command(*args):
                    events.append(args)

                def report(label, check):
                    events.append(label)
                    return check()

                with (patch.object(boundary.os, "unshare", create=True, side_effect=lambda _: events.append("unshare")),
                      patch.object(boundary.os, "CLONE_NEWNET", 0, create=True),
                      patch.object(boundary.admin, "run", command),
                      patch.object(boundary, "sink", return_value=nullcontext(Mock())),
                      patch.object(boundary, "as_uid", side_effect=lambda _, probe: probe()),
                      patch.object(boundary, "udp", side_effect=lambda *args, allowed: not allowed or reachable),
                      patch.object(boundary, "tcp", side_effect=lambda *args, allowed: not allowed or reachable)):
                    self.assertEqual(boundary.isolated(63003, set(), rules, report), reachable)
                self.assertEqual(events[0], "unshare")
                load = (boundary.admin.NFT, "-f", rules)
                if reachable:
                    self.assertGreater(events.index(load), events.index("dns-udp-v6-control"))
                    self.assertGreater(events.index("other-https-v6"), events.index(load))
                    self.assertEqual(events[-1], "isolated-loopback-443")
                else:
                    self.assertNotIn(load, events)
