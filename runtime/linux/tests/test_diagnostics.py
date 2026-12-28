from contextlib import redirect_stderr
from dataclasses import asdict
import errno
from io import StringIO
import json
import os
from pathlib import Path
import socket
from struct import pack
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from setup.linux.tests import require_linux

require_linux()

from portico.contracts import Deadline, ErrorCode
from runtime.linux.bridge import Bridge, KEY_SOCKET
from runtime.linux.diagnostics import record
from runtime.linux.identity import PeerIdentity
from runtime.linux.lane_entry import work
from setup.linux.tests.support import KEY, job, lane_peer, row


class DiagnosticsTests(TestCase):
    def test_silence_keeps_stderr_empty_for_the_cli(self):
        import runtime.linux.diagnostics as diagnostics
        output = StringIO()
        with patch.object(diagnostics, "_enabled", True), redirect_stderr(output):
            diagnostics.silence()
            record("gateway_connected", lane="gemini-api")
            record("gateway_response_received", lane="gemini-api", elapsed_ms=1)
        self.assertEqual(output.getvalue(), "")
        self.assertTrue(diagnostics._enabled)

    def test_only_allowed_fields_are_written(self):
        output = StringIO()
        private = "synthetic-private-value"
        with redirect_stderr(output):
            record("worker_exception", lane="fixture", code=ErrorCode.UPSTREAM_FAILURE,
                   error=OSError(errno.EACCES, private, f"/{private}"), elapsed_ms=11, exit_code=1,
                   host=private, status=401, trace=True, request=private, response=private)
            record("worker_exited", lane="fixture", signal=9)
        self.assertEqual(output.getvalue().splitlines(), [
            f"worker_exception lane=fixture code=upstream_failure errno={errno.EACCES} elapsed_ms=11 exit_code=1",
            "worker_exited lane=fixture code=signalled",
        ])
        self.assertNotIn(private, output.getvalue())

    @lane_peer()
    def test_bridge_peer_uid_and_cgroup_rejections_are_distinct(self):
        lane = row()
        for cgroups, code in (({lane["uid"] + 1: lane["cgroup"]}, "peer_uid_mismatch"),
                              ({lane["uid"]: "/synthetic-private-cgroup"}, "peer_cgroup_mismatch")):
            output = StringIO()
            bridge = Bridge([lane], PeerIdentity(cgroups), None)
            caller, peer = socket.socketpair()
            with self.subTest(code=code), caller, peer, redirect_stderr(output):
                bridge.handle(peer, "key")
                self.assertEqual(caller.recv(1), b"")
                self.assertEqual(output.getvalue(), f"bridge_peer_failed code={code}\n")

    def test_worker_logs_connection_sandbox_claim_and_receipt(self):
        output = StringIO()
        assignment = job()
        opts = {"image_limit": 1024}
        caller, request = socket.socketpair()
        with TemporaryDirectory() as folder, caller, request, \
             socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            base = Path(folder)
            path = base / KEY_SOCKET
            path.parent.mkdir(parents=True)
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(1)

            def exchange(requests, credentials, job, snapshot, *, claim, **options):
                sandbox.assert_called_once()
                with listener.accept()[0] as key:
                    key.sendall(pack("!I", len(KEY)) + KEY.encode())
                    key.shutdown(socket.SHUT_WR)
                    self.assertEqual(claim(Deadline(job.expires_at).remaining), KEY)
                    with key.makefile("rb") as frame:
                        self.assertIn(assignment.request_id.encode(), frame.read())

            with patch("runtime.linux.identity.peer_uid", return_value=0), \
                 patch("runtime.linux.worker_sandbox.apply_worker_sandbox") as sandbox, \
                 patch("runtime.common.inference_worker.run_worker", side_effect=exchange), redirect_stderr(output):
                work(base, "fixture", opts, None, os.dup(request.fileno()), base, json.dumps(asdict(assignment)))
        self.assertEqual(output.getvalue().splitlines(), [
            "worker_key_connected lane=fixture", "worker_sandbox_applied lane=fixture",
            "worker_key_claim_sent lane=fixture", "worker_key_received lane=fixture",
        ])
        self.assertNotIn(KEY, output.getvalue())
