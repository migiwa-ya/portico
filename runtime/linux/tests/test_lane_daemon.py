from tests import require_presets

require_presets("colab", "openai_compatible")

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
from queue import Queue
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep, time
from unittest import TestCase
from unittest.mock import MagicMock, patch
from uuid import uuid4

from setup.linux.tests import require_linux

require_linux()

from lanes.registration import configured_snapshot, source_snapshot
from presets.colab.lifecycle import reference
from portico.contracts import ErrorCode, ProviderFailure, ProviderResult, Usage
from portico.managed_worker import receive, send
from portico.operation import OperationResult
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from runtime.common.lane_daemon import SWEEP
from runtime.common.sessions.service import SessionService
from runtime.common.worker_supervisor import WorkerSupervisor
from runtime.linux import lane_entry
from runtime.linux.bridge import Bridge
from runtime.linux.lane_daemon import LaneDaemon
from runtime.linux.worker_process import WorkerProcess
from setup.linux.tests.install_support import session_settings
from setup.linux.tests.support import LANE_UID, ROOT, job, row


class SessionSocketTests(TestCase):
    def test_distinct_socket_roles_allow_inactive_seat_list_and_private_sweep(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            config = session_settings(root)["accounts"]["colab-gpu"]
            owner, other = LANE_UID + 1, LANE_UID + 2
            callers = {str(owner): {"seats": list(config["seats"])}, str(other): {"seats": ["colab-cpu"]}}
            config.update(uid=LANE_UID, callers=callers, maximum_seconds=10,
                          response_limit=65536, output_limit=65536)
            snapshot = configured_snapshot(source_snapshot(), {"colab-gpu": config})
            sessions = SessionService(root, "colab-gpu", snapshot, config)
            listeners = {role: MagicMock() for role in ("Requests", "Sweep")}
            ready = Queue()
            uids = {listeners["Sweep"]: 0}
            operations = []

            def select_ready(*_):
                listener = ready.get(timeout=5)
                if listener is None:
                    raise StopIteration
                return [listener], [], []

            def peer(role, uid):
                client, server = socket.socketpair()
                client.settimeout(2)
                listener = listeners[role]
                listener.accept.return_value = server, None
                uids[server] = uid
                ready.put(listener)
                return client

            def request(operation, seat="colab-cpu"):
                return WorkerAssignment(snapshot.generation, "request", "colab-gpu", "colab", operation, seat,
                                        monotonic() + 2, 1024, 1024, "lease")

            def rejected(role, uid, assignment):
                with peer(role, uid) as client:
                    try:
                        send(client, {"assignment": asdict(assignment), "payload": {}}, assignment.expires_at)
                        self.assertEqual(client.recv(1024), b"")
                    except (BrokenPipeError, ConnectionResetError):
                        pass

            def seed_expired(seat):
                created = time() - 121
                session_id = sessions.prefix + uuid4().hex
                with sessions.store.admission(time(), lambda *_args, **_details: None) as (db, _), db:
                    db.execute(
                        """INSERT INTO sessions
                           (session_id, cursor, caller_uid, subject, seat, scope, client_request_id,
                            max_age_s, idle_timeout_s, created_at, last_active_at, state, reference)
                           VALUES (?, ?, ?, ?, ?, ?, ?, 120, 60, ?, ?, 'ready', ?)""",
                        (session_id, uuid4().hex, owner, sessions.subject, seat,
                         sessions._scope(snapshot.seats[seat]), str(uuid4()), created, created, reference(session_id)),
                    )
                return session_id

            def exchange(_supervisor, assignment, payload, _deadline, **_options):
                operations.append((assignment.seat, assignment.operation))
                self.assertFalse(payload["input"]["allow_create"])
                result = {} if assignment.operation == "colab.worker-delete" else {"presence": "absent"}
                return OperationResult(result, {})

            def list_items(seat, uid=owner):
                with peer("Requests", uid) as client:
                    payload = {"operation": "session.list", "model": seat, "input": {"limit": 1}}
                    return exchange_with_worker(client, request("session.list", seat), payload,
                                                keep_request_open=True, snapshot=snapshot).result["items"]

            with (patch.object(lane_entry, "_disable_dumps"),
                  patch.object(lane_entry, "select", side_effect=select_ready),
                  patch.object(WorkerSupervisor, "exchange", exchange),
                  patch("runtime.linux.activation.listeners", return_value=listeners) as activation,
                  patch("runtime.linux.sockets.reviewed_request_gid", return_value=62997),
                  patch("runtime.linux.sockets.socket_metadata") as metadata,
                  patch("runtime.linux.identity.peer_uid", side_effect=uids.__getitem__),
                  patch("runtime.linux.lane_daemon.peer_uid", side_effect=uids.__getitem__),
                  ThreadPoolExecutor(max_workers=1) as pool):
                daemon = pool.submit(lane_entry.serve, root, "colab-gpu", config, snapshot)
                try:
                    for seat in ("colab-cpu", "colab-l4"):
                        session_id = seed_expired(seat)
                        before, = list_items(seat)
                        self.assertEqual((before["session_id"], before["state"]), (session_id, "ready"))
                        with peer("Sweep", config["uid"]) as client:
                            assignment = request(SWEEP, seat)
                            send(client, {"assignment": asdict(assignment), "payload": {}}, assignment.expires_at)
                            self.assertEqual(receive(client, assignment.expires_at), {"error": None})
                        after, = list_items(seat)
                        self.assertEqual((after["session_id"], after["state"]), (session_id, "deleted"))
                    self.assertEqual(list_items("colab-cpu", other), [])
                    rejected("Requests", other + 1, request("session.list"))
                    with self.assertRaises(ProviderFailure) as denied:
                        list_items("colab-l4", other)
                    self.assertEqual(denied.exception.code, ErrorCode.UNAUTHORIZED)
                    rejected("Requests", config["uid"], request(SWEEP))
                    rejected("Requests", owner, request(SWEEP))
                    rejected("Sweep", owner, request(SWEEP))
                    rejected("Sweep", config["uid"], request("session.list"))
                    rejected("Requests", owner, request("colab.worker-delete"))
                finally:
                    ready.put(None)
                    with self.assertRaises(StopIteration):
                        daemon.result(timeout=5)
                activation.assert_called_once_with({"Requests": str(root / "run/colab-gpu.sock"),
                                                    "Sweep": root / "run/colab-gpu.sweep.sock"})
                metadata.assert_any_call(root / "run/colab-gpu.sock", 62997)
                metadata.assert_any_call(root / "run/colab-gpu.sweep.sock", os.getegid())
                self.assertEqual(operations, [(seat, operation) for seat in ("colab-cpu", "colab-l4")
                                              for operation in ("colab.worker-delete", "colab.worker-reconcile")])

    def test_worker_exec_inherits_only_the_request_fd(self):
        script = """
import os, socket, sys
fd = int(sys.argv[3])
opened = set()
for number in os.listdir('/proc/self/fd'):
    try:
        os.fstat(int(number))
    except OSError:
        continue
    opened.add(int(number))
assert opened == {0, 1, 2, fd}, opened
with socket.socket(fileno=fd) as peer:
    peer.sendall(b'request FD only')
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            entry = root / "child.py"
            entry.write_text(script)
            ledger = root / "ledger"
            ledger.touch()
            listener, sweep, control = (socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) for _ in range(3))
            client, worker = socket.socketpair()
            with listener, sweep, control, client, worker, ledger.open("rb") as db:
                for fd in (listener.fileno(), sweep.fileno(), control.fileno(), db.fileno()):
                    os.set_inheritable(fd, True)
                with patch.object(lane_entry, "__file__", str(entry)):
                    with lane_entry._spawn_worker(sys.executable, "fixture", job(), worker, root) as child:
                        client.settimeout(3)
                        self.assertEqual(client.recv(64), b"request FD only")
                        self.assertEqual(child.wait(timeout=3), 0)

    def test_daemon_turns_off_dumpability(self):
        script = (
            "import ctypes; from runtime.linux.lane_entry import _disable_dumps; "
            "_disable_dumps(); assert ctypes.CDLL(None).prctl(3, 0, 0, 0, 0) == 0"
        )
        subprocess.run([sys.executable, "-B", "-c", script], cwd=ROOT, check=True, timeout=5)

WORKER = r'''
import json, socket, sys, time
from pathlib import Path
from portico.contracts import ErrorCode, ProviderFailure, ProviderResult, Usage
from portico.worker_exchange import WorkerAssignment, serve_worker_exchange
from runtime.linux.worker_sandbox import apply_worker_sandbox
channel = socket.socket(fileno=int(sys.argv[1]))
channel.set_inheritable(False)
scratch = Path(sys.argv[2])
assignment = WorkerAssignment(**json.loads(sys.argv[3]))
apply_worker_sandbox(scratch)
(scratch/'running').write_text(str(__import__('os').getpid()))
def complete(assignment, payload):
    if payload.get('wait'): time.sleep(30)
    return ProviderResult('next', 'stop', 0, Usage())
with channel:
    serve_worker_exchange(channel, assignment, complete)
'''

class LaneDaemonTests(TestCase):
    def check_retirement(self, disconnect):
        # Actual W processes, confinement, common deadline/disconnect watcher,
        # real Unix endpoints. Synthetic bridge state, no SDK/network calls.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bridge = Bridge([row()], None, None)
            retired, processes, events = [], [], []

            def spawn(assignment, uid, channel, scratch):
                bridge.transition(uid, "control", b"G", assignment)
                command = [sys.executable, "-B", "-c", WORKER,
                           str(channel.fileno()), str(scratch), json.dumps(asdict(assignment))]
                process = subprocess.Popen(command, cwd=ROOT,
                                            pass_fds=(channel.fileno(),), start_new_session=True,
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(process)
                return process

            def revoke(assignment):
                bridge.transition(LANE_UID, "control", b"R", assignment)
                retired.append(assignment)

            process = WorkerProcess(root, spawn, revoke)
            daemon = LaneDaemon("fixture", LANE_UID, {str(os.geteuid()): {"seats": ["seat"]}}, launch=process.launch,
                                validate=lambda _: None, maximum_seconds=6,
                                observe=lambda event, **_: events.append(event))
            entry, peer = socket.socketpair()
            thread = Thread(target=daemon.serve_peer, args=(peer,))
            thread.start()
            try:
                first = job(seconds=5 if disconnect else 0.5)
                payload = {"wait": True}
                with entry:
                    send(entry, {"assignment": asdict(first), "payload": payload}, first.expires_at)
                    expires = monotonic() + 2
                    markers = list(root.glob("job-*/running"))
                    while not markers:
                        self.assertLess(monotonic(), expires, "W did not start")
                        sleep(0.01)
                        markers = list(root.glob("job-*/running"))
                    group = processes[0].pid  # start_new_session makes W the group leader.
                    self.assertEqual(os.getpgid(group), group)
                    if disconnect:
                        entry.close()
                    thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(retired, [first])
                self.assertFalse(bridge.grants)
                self.assertFalse(list(root.iterdir()))
                self.assertIsNotNone(processes[0].poll())
                with self.assertRaises(ProcessLookupError):
                    os.kill(group, 0)
                with self.assertRaises(ProcessLookupError):
                    os.killpg(group, 0)
                entry, peer = socket.socketpair()
                thread = Thread(target=daemon.serve_peer, args=(peer,))
                thread.start()
                second = job("next")
                payload, expected = {}, ProviderResult("next", "stop", 0, Usage())
                with entry:
                    self.assertEqual(exchange_with_worker(entry, second, payload, keep_request_open=True), expected)
                thread.join(3)
                self.assertFalse(thread.is_alive())
                self.assertEqual(retired, [first, second])
                self.assertFalse(bridge.grants)
                self.assertFalse(list(root.iterdir()))
                self.assertNotIn("supervisor_slot_failed", events)
            finally:
                entry.close()
                thread.join(6)

    def test_deadline_retires_confined_process_and_next_job_passes(self):
        self.check_retirement(False)

    def test_disconnect_retires_confined_process_and_next_job_passes(self):
        self.check_retirement(True)
