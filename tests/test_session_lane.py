from contextlib import closing, contextmanager
import json
import os
from dataclasses import asdict
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from portico.broker import Config
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.managed_worker import send
from portico.operation import CREATE, DELETE, LIST, STATUS
from portico.worker_exchange import WorkerAssignment
from runtime.common import cli_entry
from runtime.common.lane_daemon import LaneDaemon, SWEEP, exchange_with_lane
from runtime.common.sessions.store import MAX_CLOCK_ROLLBACK_SECONDS, RETENTION_SECONDS
from runtime.common.sessions.sweep import sweep
from runtime.common.limits import DEFAULT_CAPACITY_WAIT_S
from runtime.common.worker_process import WorkerProcess

from tests.session_lane import LANE, OTHER_SEAT, ROLES, SEAT, USE, snapshot


class SessionLaneTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.upstream = self.root / "upstream.json"
        self.write({"resources": {}, "calls": [], "deletions": []})
        self.ledger = self.root / "state" / "sessions" / LANE / "ledger.sqlite3"
        self.path = str(self.root / "s")
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        self.now = 1_800_000_000
        self.caller = os.geteuid()
        self.uid = self.caller + 100
        self.states = {}
        self.snapshot = snapshot()
        self.runtime = dict(uid=self.uid, callers={str(uid): {"seats": [SEAT, OTHER_SEAT]}
                                                        for uid in (self.caller, self.caller + 1)}, maximum_seconds=12,
                            response_limit=65536, output_limit=65536, sessions={
                                "deployment_id": str(uuid4()), "subject_id": str(uuid4()),
                                "seats": {seat: {"scope_id": str(uuid4()), "max_age_s": 21600,
                                                 "idle_timeout_s": 1800, "compute_units_per_hour": 2}
                                          for seat in (SEAT, OTHER_SEAT)},
                            })
        self.peer_uids = {}
        self.records = []
        self.reserved = []
        self.create_budgets = []
        self.spawned = Event()
        self.resume = None
        self.daemon = self.make_daemon()

    def make_daemon(self):
        def validate(job):
            seat = self.snapshot.operation_seat(job.operation, job.seat)
            if seat is not None and not seat.preset.accepts(job.operation):
                raise ValueError("invalid fixture operation")

        def spawn(job, _uid, channel, _scratch):
            if job.operation == ROLES["create"]:
                self.create_budgets.append(job.expires_at - monotonic())
                with closing(sqlite3.connect(self.ledger)) as db:
                    self.reserved.append(db.execute(
                        "SELECT session_id, client_request_id, state, lease FROM sessions WHERE lease=?",
                        (job.lease,),
                    ).fetchone())
                self.spawned.set()
                if self.resume is not None and not self.resume.wait(5):
                    raise RuntimeError("fixture admission timed out")
            return subprocess.Popen(
                [sys.executable, "-B", "-m", "tests.session_lane", str(channel.fileno()),
                 json.dumps(asdict(job)), str(self.upstream), json.dumps(self.states)], pass_fds=(channel.fileno(),),
            )

        return self._daemon(validate, spawn)

    def _daemon(self, validate, spawn):
        def observe(event, **details):
            self.records.append((event, details))

        process = WorkerProcess(self.jobs, spawn, lambda _: None, observe=observe)
        daemon = LaneDaemon(LANE, self.uid, self.runtime["callers"],
                            launch=process.launch, validate=validate, maximum_seconds=12,
                            peer_uid=lambda channel: self.peer_uids[id(channel)],
                            snapshot=self.snapshot, observe=observe, base=self.root, runtime=self.runtime)
        daemon._sessions.clock = lambda: self.now
        return daemon

    def read(self):
        return json.loads(self.upstream.read_text())

    def write(self, value):
        self.upstream.write_text(json.dumps(value))

    def flags(self, **updates):
        self.write({**self.read(), **updates})

    @contextmanager
    def accept(self, uid, daemon=None):
        daemon = self.daemon if daemon is None else daemon
        entry, peer = socket.socketpair()

        def serve():
            descriptor = id(peer)
            self.peer_uids[descriptor] = uid
            try:
                daemon.serve_peer(peer)
            finally:
                self.peer_uids.pop(descriptor, None)

        thread = Thread(target=serve, daemon=True)
        thread.start()
        try:
            with entry:
                yield entry
        finally:
            thread.join(9)
            self.assertFalse(thread.is_alive())

    @contextmanager
    def connect(self, entry, module):
        @contextmanager
        def channel(*_):
            connected = Mock(wraps=entry)
            connected.connect = Mock()
            yield connected

        with patch(module + ".socket", side_effect=channel):
            yield

    def job(self, operation, seat=SEAT, seconds=8):
        return WorkerAssignment(self.snapshot.generation, uuid4().hex, LANE, LANE, operation, seat,
                                monotonic() + seconds, 65536, 65536, uuid4().hex)

    def call(self, operation, inputs=None, *, seat=SEAT, uid=None, daemon=None):
        job = self.job(operation, seat)
        payload = {"operation": operation, "model": seat, "input": inputs or {}}
        with self.accept(self.caller if uid is None else uid, daemon) as entry:
            with self.connect(entry, "runtime.common.lane_daemon"):
                return exchange_with_lane(self.path, self.uid, job, payload, Deadline(job.expires_at),
                                          peer_uid=lambda _: self.uid, snapshot=self.snapshot).result

    def create(self, request=None, **options):
        return self.call(CREATE, {"client_request_id": request or str(uuid4()), **options})

    def check_error(self, code, callback, *args, **kwargs):
        with self.assertRaises(ProviderFailure) as error:
            callback(*args, **kwargs)
        self.assertEqual(error.exception.code, code)

    def sweep(self, uid=None):
        with self.accept(self.uid if uid is None else uid) as entry:
            with self.connect(entry, "runtime.common.sessions.sweep"):
                sweep(self.path, self.job(SWEEP), peer_uid=lambda _: self.uid, owners={self.uid})

    def test_cli_entry_and_private_worker_roles(self):
        (self.root / "lane-runtime.json").write_text(json.dumps({LANE: self.runtime}))

        def exchange(*args, **kwargs):
            # The daemon accepts the connection after the CLI issues the assignment.
            with self.accept(self.caller) as entry, self.connect(entry, "runtime.common.lane_daemon"):
                return exchange_with_lane(*args, peer_uid=lambda _: self.uid, **kwargs)

        def invoke(operation, inputs):
            return cli_entry.invoke(
                str(self.root), {"operation": operation, "model": SEAT, "input": inputs},
                Config("session-fixture-local-token"),
                socket_path=lambda *_: self.path, lane_owners=lambda _: self.uid,
                exchange=exchange,
            )

        with patch.object(cli_entry, "source_snapshot", return_value=self.snapshot):
            result = invoke(CREATE, {"client_request_id": str(uuid4())})
            self.assertEqual(result.result["state"], "ready")
            self.assertEqual(result.usage, {})
            for operation in (ROLES["create"], SWEEP):
                self.check_error(ErrorCode.INVALID_REQUEST, invoke, operation, {})
        self.check_error(ErrorCode.INVALID_REQUEST, self.call, ROLES["create"], {})

    def test_two_callers_on_one_daemon_cannot_list_read_or_delete_each_others_session(self):
        self.runtime["sessions"]["max_active"] = 2
        self.daemon = self.make_daemon()
        other = self.caller + 1
        key = str(uuid4())
        first = self.create(key)
        self.assertEqual(self.call(LIST, {}, uid=other)["items"], [])
        second = self.call(CREATE, {"client_request_id": key}, uid=other)
        self.assertNotEqual(first["session_id"], second["session_id"])
        for uid, own, hidden in ((self.caller, first, second), (other, second, first)):
            for action in (STATUS, DELETE):
                self.check_error(ErrorCode.NOT_FOUND_OR_FORBIDDEN, self.call, action,
                                 {"session_id": hidden["session_id"]}, uid=uid)
            self.assertEqual(self.call(LIST, {}, uid=uid)["items"], [own])

    def test_caller_and_global_limits_across_seats_and_released_slots(self):
        other = self.caller + 1
        self.runtime["sessions"]["max_active"] = 3
        self.runtime["callers"][str(other)]["sessions"] = {"max_active": 3}
        self.daemon = self.make_daemon()
        first = self.create()
        self.call(CREATE, {"client_request_id": str(uuid4())}, seat=OTHER_SEAT)
        self.check_error(ErrorCode.BUSY, self.create)
        self.call(CREATE, {"client_request_id": str(uuid4())}, uid=other)
        self.check_error(ErrorCode.BUSY, self.call, CREATE, {"client_request_id": str(uuid4())}, uid=other)
        self.call(DELETE, {"session_id": first["session_id"]})
        self.flags(mode="absent")
        key = str(uuid4())
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, key)
        self.sweep()
        self.check_error(ErrorCode.BUSY, self.create)
        self.now += 60
        self.sweep()
        self.assertEqual(self.create(key)["state"], "failed")
        self.flags(mode=None)
        self.assertEqual(self.create()["state"], "ready")

    def test_explicit_caller_limit_is_enforced_below_global_limit(self):
        self.runtime["sessions"]["max_active"] = 8
        self.runtime["callers"][str(self.caller)]["sessions"] = {"max_active": 1}
        self.daemon = self.make_daemon()
        key = str(uuid4())
        first = self.create(key)
        self.check_error(ErrorCode.BUSY, self.create)
        self.assertEqual(self.create(key), first)

    def test_owner_uid_subject_seat_and_cursor_are_bound(self):
        first = self.create()
        args = {"session_id": first["session_id"]}
        for operation, inputs in ((STATUS, args), (DELETE, args), (USE, {**args, "text": "x"})):
            self.check_error(ErrorCode.NOT_FOUND_OR_FORBIDDEN, self.call, operation, inputs, seat=OTHER_SEAT)
            self.check_error(ErrorCode.NOT_FOUND_OR_FORBIDDEN, self.call, operation, inputs,
                             uid=self.caller + 1)
        self.check_error(ErrorCode.NOT_FOUND_OR_FORBIDDEN, self.call, DELETE, {"session_id": "unknown"})
        self.call(DELETE, args)
        latest = self.create()
        page = self.call(LIST, {"limit": 1})
        self.assertEqual(page["items"][0]["session_id"], first["session_id"])
        cursor = {"cursor": page["next_cursor"]}
        self.assertEqual(self.call(LIST, cursor)["items"], [latest])
        self.check_error(ErrorCode.NOT_FOUND_OR_FORBIDDEN, self.call, LIST, cursor, seat=OTHER_SEAT)
        self.runtime["sessions"]["subject_id"] = str(uuid4())
        other = self.make_daemon()
        self.check_error(ErrorCode.NOT_FOUND_OR_FORBIDDEN, self.call, STATUS, args, daemon=other)
        self.assertEqual(self.call(LIST, daemon=other)["items"], [])

    def test_reservation_idempotency_and_lane_wide_concurrency(self):
        request = str(uuid4())
        self.resume = Event()
        replies = []
        worker = Thread(target=lambda: replies.append(self.create(request)), daemon=True)
        worker.start()
        try:
            self.assertTrue(self.spawned.wait(5))
            self.check_error(ErrorCode.BUSY, self.call, CREATE, {"client_request_id": str(uuid4())},
                             seat=OTHER_SEAT, daemon=self.make_daemon())
        finally:
            self.resume.set()
            worker.join(9)
        self.assertEqual(len(replies), 1)
        session_id, key, state, lease = self.reserved[0]
        self.assertEqual((session_id, key, state), (replies[0]["session_id"], request, "creating"))
        self.assertTrue(lease)
        self.assertEqual(self.create(request.upper(), max_age_s=21600, idle_timeout_s=1800), replies[0])
        self.check_error(ErrorCode.INVALID_STATE, self.create, request, idle_timeout_s=1)
        self.assertEqual(len(self.read()["calls"]), 1)
        self.assertEqual(self.ledger.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.ledger.parent.stat().st_mode & 0o777, 0o700)

    def test_concurrent_creates_cannot_claim_the_same_last_slot(self):
        self.runtime["sessions"]["max_active"] = 2
        self.daemon = self.make_daemon()
        request = str(uuid4())
        first = self.create(request)
        self.spawned.clear()
        self.resume = Event()
        replies = []
        worker = Thread(target=lambda: replies.append(self.create()), daemon=True)
        worker.start()
        try:
            self.assertTrue(self.spawned.wait(5))
            self.check_error(ErrorCode.BUSY, self.call, CREATE, {"client_request_id": str(uuid4())},
                             seat=OTHER_SEAT, daemon=self.make_daemon())
        finally:
            self.resume.set()
            worker.join(9)
        self.assertEqual(len(replies), 1)
        self.check_error(ErrorCode.BUSY, self.call, CREATE, {"client_request_id": str(uuid4())},
                         seat=OTHER_SEAT)
        self.assertEqual(self.create(request), first)
        self.assertEqual(self.call(LIST)["items"], [first, replies[0]])
        self.call(DELETE, {"session_id": first["session_id"]})
        second_seat = self.call(CREATE, {"client_request_id": str(uuid4())}, seat=OTHER_SEAT)
        self.assertEqual(second_seat["state"], "ready")

    def test_legacy_ledger_migration_keeps_active_rows_and_allows_more(self):
        request = str(uuid4())
        original = self.create(request)
        with sqlite3.connect(self.ledger) as db:
            db.execute("ALTER TABLE sessions DROP COLUMN last_kernel_execution_at")
            for column in ("capacity_wait_s", "capacity_wait_started_at", "create_attempt", "create_attempt_started_at"):
                db.execute(f"ALTER TABLE sessions DROP COLUMN {column}")
            db.execute("ALTER TABLE sessions DROP COLUMN reconcile_timeout_s")
            db.execute("ALTER TABLE sessions DROP COLUMN auxiliary_reference")
            db.execute("DROP INDEX active_sessions")
            db.execute("""CREATE UNIQUE INDEX one_active_session ON sessions ((1))
                          WHERE state NOT IN ('deleted', 'failed')""")
            db.execute("PRAGMA user_version = 2")
        self.runtime["sessions"]["max_active"] = 2
        self.daemon = self.make_daemon()
        self.assertEqual(self.create(request), original)
        self.assertEqual(self.create()["state"], "ready")
        with sqlite3.connect(self.ledger) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (8,))
            self.assertEqual(db.execute("SELECT reconcile_timeout_s FROM sessions").fetchall(), [(300,), (300,)])

    def test_v4_migration_defaults_reconcile_timeout_and_preserves_pending_row(self):
        request = str(uuid4())
        self.flags(mode="absent")
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, request)
        pending = self.create(request)
        with sqlite3.connect(self.ledger) as db:
            db.execute("ALTER TABLE sessions DROP COLUMN last_kernel_execution_at")
            for column in ("capacity_wait_s", "capacity_wait_started_at", "create_attempt", "create_attempt_started_at"):
                db.execute(f"ALTER TABLE sessions DROP COLUMN {column}")
            db.execute("ALTER TABLE sessions DROP COLUMN reconcile_timeout_s")
            db.execute("PRAGMA user_version = 4")
        self.assertEqual(self.create(request), pending)
        with sqlite3.connect(self.ledger) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (8,))
            self.assertEqual(db.execute("SELECT state, reason, reconcile_timeout_s FROM sessions").fetchone(),
                             ("reconciling", "outcome_unknown", 300))

    def test_v5_ledger_migration_preserves_pending_attempt(self):
        request = str(uuid4())
        self.flags(mode="absent")
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, request)
        pending = self.create(request)
        with sqlite3.connect(self.ledger) as db:
            db.execute("ALTER TABLE sessions DROP COLUMN last_kernel_execution_at")
            for column in ("capacity_wait_s", "capacity_wait_started_at", "create_attempt", "create_attempt_started_at"):
                db.execute(f"ALTER TABLE sessions DROP COLUMN {column}")
            db.execute("PRAGMA user_version = 5")
        self.assertEqual(self.create(request), pending)
        with sqlite3.connect(self.ledger) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (8,))
            self.assertEqual(db.execute(
                """SELECT reason, capacity_wait_s, capacity_wait_started_at,
                          create_attempt, create_attempt_started_at FROM sessions""").fetchone(),
                ("outcome_unknown", DEFAULT_CAPACITY_WAIT_S, None, 1, None))

    def test_one_sweep_cleans_up_expired_and_idle_rows_and_reconciles(self):
        self.runtime["sessions"]["max_active"] = 4
        self.runtime["callers"][str(self.caller)]["sessions"] = {"max_active": 4}
        self.daemon = self.make_daemon()
        live = self.create()
        self.create(max_age_s=5)
        self.create(idle_timeout_s=5)
        request = str(uuid4())
        self.flags(mode="lost")
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, request)
        self.check_error(ErrorCode.BUSY, self.create)
        self.now += 5
        self.sweep()
        self.assertEqual([row["state"] for row in self.call(LIST)["items"]],
                         ["ready", "deleted", "deleted", "ready"])
        self.assertEqual(set(self.read()["resources"]), {live["session_id"], self.create(request)["session_id"]})

    def test_use_extends_idle_but_status_list_sweep_and_failed_use_do_not(self):
        row = self.create(max_age_s=100, idle_timeout_s=8)
        args = {"session_id": row["session_id"]}
        self.now += 5
        self.assertEqual(self.call(STATUS, args)["idle_expires_at"], row["idle_expires_at"])
        self.assertEqual(self.call(USE, {**args, "text": "test"}), {"echo": "test"})
        status = self.call(STATUS, args)
        self.assertGreater(status["idle_expires_at"], row["idle_expires_at"])
        self.assertAlmostEqual(status["estimated_compute_units"], 10 / 3600)
        self.now += 7
        self.check_error(ErrorCode.UPSTREAM_FAILURE, self.call, USE, {**args, "text": "fail"})
        self.call(LIST)
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["idle_expires_at"], status["idle_expires_at"])
        self.now += 1
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["state"], "deleted")

    def test_absolute_limit_wins_over_recent_use(self):
        row = self.create(max_age_s=10, idle_timeout_s=9)
        args = {"session_id": row["session_id"]}
        self.now += 8
        self.call(USE, {**args, "text": "last"})
        self.now += 2
        self.check_error(ErrorCode.INVALID_STATE, self.call, USE, {**args, "text": "expired"})
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["state"], "deleted")

    def test_worker_kill_lost_response_and_invalid_reference_reconcile_after_restart(self):
        for mode in ("kill", "lost", "bad-reference"):
            with self.subTest(mode=mode):
                self.flags(mode=mode)
                key = str(uuid4())
                self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, key)
                pending = self.create(key)
                self.assertEqual(pending["state"], "reconciling")
                self.daemon = self.make_daemon()
                self.sweep()
                ready = self.create(key)
                self.assertEqual(ready["state"], "ready")
                operation, session_id, request, allowed = self.read()["calls"][-1]
                self.assertEqual((operation, session_id, request, allowed),
                                 (ROLES["reconcile"], pending["session_id"], key, True))
                self.call(DELETE, {"session_id": session_id})
        self.assertTrue(any(event == "worker_exited" and detail.get("signal") == 9
                            for event, detail in self.records))

    def test_client_disconnect_cancels_worker_and_retains_reservation(self):
        self.flags(mode="disconnect")
        assignment = self.job(CREATE)
        key = str(uuid4())
        with self.accept(self.caller) as client:
            send(client, {"assignment": asdict(assignment), "payload": {
                "operation": CREATE, "model": SEAT, "input": {"client_request_id": key},
            }}, assignment.expires_at)
            until = monotonic() + 5
            while not self.read()["resources"] and monotonic() < until:
                sleep(.02)
            self.assertTrue(self.read()["resources"])
        self.assertFalse(list(self.jobs.iterdir()))
        self.assertEqual(self.create(key)["state"], "reconciling")
        self.sweep()
        self.assertEqual(self.create(key)["state"], "ready")

    def test_delayed_create_after_expiry_requires_parent_cleanup(self):
        self.flags(mode="delayed")
        key = str(uuid4())
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, key, max_age_s=5)
        args = {"session_id": self.create(key, max_age_s=5)["session_id"]}
        self.now += 5
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["state"], "deleting")
        self.check_error(ErrorCode.BUSY, self.create)
        self.assertFalse(self.read()["calls"][-1][-1])
        upstream = self.read()
        session_id, key = upstream.pop("pending")
        upstream["resources"][session_id] = key
        self.write(upstream)
        self.now += 60
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["state"], "deleted")
        self.assertFalse(self.read()["resources"])

    def test_one_authoritative_absence_does_not_release_uncertain_create(self):
        self.flags(mode="absent")
        request = str(uuid4())
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, request)
        self.sweep()
        self.assertEqual(self.create(request)["state"], "reconciling")
        self.check_error(ErrorCode.BUSY, self.create)
        self.now += 60
        self.sweep()
        failed = self.create(request)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(self.call(STATUS, {"session_id": failed["session_id"]})["reason"],
                         "create_unconfirmed")
        reconciliations = [call for call in self.read()["calls"] if call[0] == ROLES["reconcile"]]
        self.assertEqual([call[3] for call in reconciliations], [True, False])
        calls = self.read()["calls"]
        self.now += 120
        self.sweep()
        self.assertEqual(self.read()["calls"], calls)

    def test_child_failure_still_deletes_parent_and_repeat_returns_current_state(self):
        args = {"session_id": self.create()["session_id"]}
        self.flags(fail_child=True)
        self.assertEqual(self.call(DELETE, args)["state"], "deleted")
        self.assertEqual(self.read()["deletions"], ["child", "parent"])
        count = len(self.read()["calls"])
        self.assertEqual(self.call(DELETE, args)["state"], "deleted")
        self.assertEqual(len(self.read()["calls"]), count)

    def test_unconfirmed_deletion_keeps_slot_and_sweep_retries(self):
        args = {"session_id": self.create()["session_id"]}
        self.flags(fail_parent=True)
        self.check_error(ErrorCode.CLEANUP_UNCONFIRMED, self.call, DELETE, args)
        self.assertEqual(self.call(DELETE, args)["state"], "deleting")
        self.check_error(ErrorCode.BUSY, self.create)
        self.flags(fail_parent=False)
        self.now += 60
        self.sweep()
        self.assertEqual(self.call(DELETE, args)["state"], "deleted")

    def test_sweep_leaves_collisions_and_unregistered_resources_untouched(self):
        key = str(uuid4())
        self.flags(mode="collision")
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, key, max_age_s=1)
        own = self.create(key, max_age_s=1)["session_id"]
        orphan = own[:17] + uuid4().hex
        self.flags(resources={**self.read()["resources"], orphan: "manual"})
        self.now += 1
        self.sweep()
        self.assertEqual(self.read()["deletions"], [])
        self.assertEqual(set(self.read()["resources"]), {own, orphan})
        self.assertIn(("session_unregistered_resource", {"lane": LANE, "session_id": orphan}), self.records)
        self.assertEqual(self.call(STATUS, {"session_id": own})["state"], "deleting")

    def test_sweep_waits_for_socket_and_sends_once(self):
        with patch("runtime.common.sessions.sweep.socket") as opened, \
                patch("runtime.common.sessions.sweep.sleep") as pause, \
                patch("runtime.common.sessions.sweep.send") as send_request, \
                patch("runtime.common.sessions.sweep.receive", return_value={"error": None}):
            channel = opened.return_value.__enter__.return_value
            channel.connect.side_effect = [FileNotFoundError, ConnectionRefusedError, None]
            sweep(self.path, self.job(SWEEP), peer_uid=lambda _: self.uid, owners={self.uid})
            self.assertEqual(channel.connect.call_count, 3)
            self.assertEqual(pause.call_count, 2)
            send_request.assert_called_once()

    def test_sweep_stops_waiting_for_missing_socket(self):
        with patch("runtime.common.sessions.sweep.socket") as opened, \
                patch("runtime.common.sessions.sweep.monotonic", side_effect=[0, 0, 10]), \
                patch("runtime.common.sessions.sweep.sleep") as pause, \
                patch("runtime.common.sessions.sweep.send") as send_request:
            channel = opened.return_value.__enter__.return_value
            channel.connect.side_effect = FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                sweep(self.path, self.job(SWEEP), peer_uid=lambda _: self.uid, owners={self.uid})
            self.assertEqual(channel.connect.call_count, 2)
            pause.assert_called_once_with(0.5)
            send_request.assert_not_called()

    def test_sweep_rejects_public_and_unrelated_uids(self):
        args = {"session_id": self.create(max_age_s=1)["session_id"]}
        self.now += 1
        for uid in (self.caller, self.uid + 1):
            with self.assertRaises((EOFError, OSError)):
                self.sweep(uid=uid)
        self.assertEqual(self.call(STATUS, args)["state"], "ready")
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["state"], "deleted")

    def test_ledger_missing_or_damaged_fails_closed(self):
        self.create(max_age_s=1)
        self.now += 1
        before = self.read()
        self.ledger.write_bytes(b"broken")
        self.check_error(ErrorCode.SESSION_LEDGER_UNAVAILABLE, self.create)
        self.check_error(ErrorCode.SESSION_LEDGER_UNAVAILABLE, self.sweep)
        self.ledger.unlink()
        self.daemon = self.make_daemon()
        self.check_error(ErrorCode.SESSION_LEDGER_UNAVAILABLE, self.create)
        self.check_error(ErrorCode.SESSION_LEDGER_UNAVAILABLE, self.sweep)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.read(), before)

    def test_deleted_retention(self):
        key = str(uuid4())
        session_id = self.create(key)["session_id"]
        self.call(DELETE, {"session_id": session_id})
        self.now += RETENTION_SECONDS - 1
        self.sweep()
        self.assertEqual(self.create(key)["state"], "deleted")
        self.now += 1
        self.sweep()
        self.assertEqual(self.call(LIST)["items"], [])
        self.assertNotEqual(self.create(key)["session_id"], session_id)

    def test_small_clock_rollback_clamps_creation_worker_deadline_and_sweep(self):
        self.call(LIST)
        high_water = self.now
        self.now -= 10
        row = self.create(max_age_s=3)
        self.assertLessEqual(self.create_budgets[-1], 3)
        args = {"session_id": row["session_id"]}
        with sqlite3.connect(self.ledger) as db:
            self.assertEqual(db.execute("SELECT clock FROM metadata").fetchone(), (high_water,))
            self.assertEqual(db.execute("SELECT created_at, last_active_at FROM sessions").fetchone(),
                             (high_water, high_water))
        self.now = high_water + 3
        self.call(LIST)
        self.now -= 1
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["state"], "deleted")
        self.assertFalse(self.read()["resources"])
        self.assertIn(("session_clock_rollback", {"lane": LANE, "seconds": 10}), self.records)

    def test_large_clock_rollback_stops_creation_and_sweep(self):
        self.create(max_age_s=1)
        before = self.read()
        self.now -= MAX_CLOCK_ROLLBACK_SECONDS + 1
        self.check_error(ErrorCode.SESSION_LEDGER_UNAVAILABLE, self.create)
        self.check_error(ErrorCode.SESSION_LEDGER_UNAVAILABLE, self.sweep)
        self.assertEqual(self.read(), before)

    def test_scope_replacement_fails_closed(self):
        args = {"session_id": self.create(max_age_s=1)["session_id"]}
        self.now += 1
        self.runtime["sessions"]["seats"][SEAT]["scope_id"] = str(uuid4())
        self.daemon = self.make_daemon()
        self.sweep()
        self.assertEqual(self.call(STATUS, args)["reason"], "cleanup_unconfirmed")
        self.assertEqual(self.read()["deletions"], [])
        self.check_error(ErrorCode.BUSY, self.create)

    def test_disable_create_keeps_existing_sessions_routable(self):
        request = str(uuid4())
        row = self.create(request)
        args = {"session_id": row["session_id"]}
        self.runtime["sessions"]["seats"][SEAT]["create_enabled"] = False
        self.daemon = self.make_daemon()
        self.assertEqual(self.create(request), row)
        self.check_error(ErrorCode.INVALID_STATE, self.create)
        self.check_error(ErrorCode.INVALID_STATE, self.call, USE, {**args, "text": "x"})
        self.assertEqual(self.call(STATUS, args)["state"], "ready")
        self.assertEqual(self.call(DELETE, args)["state"], "deleted")

    def change_seat_state(self, state):
        self.states[SEAT] = state
        self.snapshot = snapshot(self.states)
        self.daemon = self.make_daemon()

    def check_inactive_seat_cleanup(self, state):
        for sweep_expired in (False, True):
            with self.subTest(state=state, sweep_expired=sweep_expired):
                self.change_seat_state("enabled")
                row = self.create(max_age_s=10)
                args = {"session_id": row["session_id"]}
                self.change_seat_state(state)
                self.assertEqual(self.call(STATUS, args)["state"], "ready")
                self.assertEqual(self.call(LIST)["items"][-1], row)
                self.assertEqual(self.read()["calls"][-1][0], ROLES["status"])
                self.check_error(ErrorCode.UNKNOWN_MODEL, self.create)
                self.check_error(ErrorCode.UNKNOWN_MODEL, self.call, USE, {**args, "text": "x"})
                if sweep_expired:
                    self.now += 10
                    self.sweep()
                else:
                    self.assertEqual(self.call(DELETE, args)["state"], "deleted")
                self.assertEqual(self.call(STATUS, args)["state"], "deleted")
                self.assertFalse(self.read()["resources"])

    def test_disabled_seat_retains_lifecycle_operations(self):
        self.check_inactive_seat_cleanup("disabled")

    def test_pending_seat_retains_lifecycle_operations(self):
        self.check_inactive_seat_cleanup("pending-verification")

    def test_inactive_seat_reconciliation_cannot_replay_creation(self):
        self.flags(mode="absent")
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create)
        self.change_seat_state("disabled")
        self.sweep()
        operation, _, _, allow_create = self.read()["calls"][-1]
        self.assertEqual(operation, ROLES["reconcile"])
        self.assertFalse(allow_create)

    def test_missing_seat_retains_row_and_reports_cleanup_failure(self):
        row = self.create(max_age_s=1)
        session_id = row["session_id"]
        before = self.read()
        self.change_seat_state(None)
        self.now += 1
        self.sweep()
        self.assertEqual(self.read(), before)
        with sqlite3.connect(self.ledger) as db:
            self.assertEqual(db.execute("SELECT state, reason, retry_at FROM sessions").fetchone(),
                             ("ready", "cleanup_unconfirmed", self.now + 60))
        self.assertIn(("session_cleanup_seat_missing", {"lane": LANE, "seat": SEAT,
                                                       "session_id": session_id}), self.records)
        self.change_seat_state("enabled")
        self.now += 60
        self.sweep()
        self.assertEqual(self.call(STATUS, {"session_id": session_id})["state"], "deleted")

    def test_failed_retention_starts_at_finished_at(self):
        self.flags(mode="absent")
        key = str(uuid4())
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.create, key)
        self.sweep()
        self.now += 60
        self.sweep()
        row = self.create(key)
        self.assertEqual(row["state"], "failed")
        self.now += RETENTION_SECONDS - 1
        self.sweep()
        self.assertEqual(self.create(key), row)
        self.now += 1
        self.sweep()
        self.assertEqual(self.call(LIST)["items"], [])
        self.flags(mode=None)
        self.assertNotEqual(self.create(key)["session_id"], row["session_id"])

    def test_lost_delete_reply_reports_unknown_until_parent_absence(self):
        args = {"session_id": self.create()["session_id"]}
        self.flags(fail_parent=True, lose_delete_reply=True)
        self.check_error(ErrorCode.OUTCOME_UNKNOWN, self.call, DELETE, args)
        self.assertEqual(self.call(DELETE, args)["state"], "deleting")
        self.flags(fail_parent=False)
        self.now += 60
        self.sweep()
        self.assertEqual(self.call(DELETE, args)["state"], "deleted")
