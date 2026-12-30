"""Daemon-owned daily image ledger."""

from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import math
import os
from pathlib import Path
import sqlite3
import stat
from time import sleep, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from .pricing import BUDGET, LANE, load_image_budget, money
from portico.contracts import ErrorCode, ProviderFailure
from portico.operation import OperationResult, resolve
from portico.worker_exchange import operation_result_fits

from runtime.common.sessions.store import MAX_CLOCK_ROLLBACK_SECONDS, _open_file, _private

SCHEMA = """
CREATE TABLE metadata (identity TEXT NOT NULL, zone TEXT NOT NULL, clock REAL NOT NULL,
                       stopped INTEGER NOT NULL DEFAULT 0);
CREATE TABLE charges (id TEXT PRIMARY KEY, day TEXT NOT NULL, images INTEGER NOT NULL,
                      micros INTEGER NOT NULL, version TEXT NOT NULL,
                      settled INTEGER NOT NULL DEFAULT 0);
CREATE INDEX charges_day ON charges(day);
CREATE TABLE warnings (day TEXT PRIMARY KEY);
PRAGMA user_version = 1;
"""


class Ledger:
    def __init__(self, base, zone, *, clock=time):
        self.directory = Path(base).resolve() / "state" / "sessions" / LANE
        self.path = self.directory / "ledger.sqlite3"
        self.zone = zone
        self.clock = clock

    def _initialize(self, now):
        marker = self.directory / "initialized"
        sidecars = [self.path.with_name(self.path.name + suffix) for suffix in ("-journal", "-wal", "-shm")]
        if os.path.lexists(marker):
            with os.fdopen(_open_file(marker, os.O_RDONLY), "r", encoding="ascii") as file:
                identity = file.read(33)
            _private(self.path, 0o600, stat.S_ISREG)
            for path in sidecars:
                if os.path.lexists(path):
                    _private(path, 0o600, stat.S_ISREG)
            return identity
        if any(os.path.lexists(path) for path in (self.path, *sidecars)):
            raise ValueError("image ledger exists without identity")
        identity = uuid4().hex
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(_open_file(marker, flags), "w", encoding="ascii") as file:
            file.write(identity)
            file.flush()
            os.fsync(file.fileno())
        directory_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        os.close(_open_file(self.path, flags))
        with closing(sqlite3.connect(str(self.path))) as db, db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO metadata (identity, zone, clock) VALUES (?, ?, ?)",
                       (identity, self.zone.key, now))
        return identity

    @contextmanager
    def transaction(self, deadline, *, settling=False):
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            _private(self.directory, 0o700, stat.S_ISDIR)
            with os.fdopen(_open_file(self.directory / "admission.lock", os.O_RDWR | os.O_CREAT), "rb") as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        try:
                            sleep(min(deadline.remaining(), 0.01))
                        except ProviderFailure:
                            raise ProviderFailure(ErrorCode.BUSY) from None
                now = self.clock()
                if not math.isfinite(now):
                    raise ValueError("invalid image ledger clock")
                identity = self._initialize(now)
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0)) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    if (db.execute("PRAGMA user_version").fetchone() != (1,)
                            or db.execute("PRAGMA quick_check").fetchone() != ("ok",)):
                        raise ValueError("invalid image ledger schema")
                    metadata = db.execute("SELECT identity, zone, clock, stopped FROM metadata").fetchall()
                    if len(metadata) != 1:
                        raise ValueError("invalid image ledger metadata")
                    saved_identity, zone, clock, stopped = metadata[0]
                    if (identity != saved_identity or len(identity) != 32 or zone != self.zone.key
                            or not math.isfinite(clock) or stopped not in (0, 1)):
                        raise ValueError("invalid image ledger identity")
                    if clock - now > MAX_CLOCK_ROLLBACK_SECONDS and not settling:
                        raise ValueError("image ledger clock rolled back")
                    now = max(now, clock)
                    db.execute("UPDATE metadata SET clock = ?", (now,))
                    yield db, datetime.fromtimestamp(now, self.zone).date().isoformat(), stopped
        except sqlite3.OperationalError as error:
            if "locked" in str(error):
                raise ProviderFailure(ErrorCode.BUSY) from None
            raise ProviderFailure(ErrorCode.BUDGET_LEDGER_UNAVAILABLE) from None
        except (sqlite3.Error, OSError, ValueError, OverflowError):
            raise ProviderFailure(ErrorCode.BUDGET_LEDGER_UNAVAILABLE) from None


class ImageBudgetService:
    def __init__(self, base, runtime, *, observe, clock=time):
        value = runtime.get("image_budget")
        try:
            self.policy = load_image_budget(value)
        except ValueError:
            self.policy = None
        zone = self.policy.timezone if self.policy else ZoneInfo("UTC")
        if self.policy is None and type(value) is dict and type(value.get("timezone")) is str:
            try:
                zone = ZoneInfo(value["timezone"])
            except (KeyError, ValueError):
                pass
        self.ledger = Ledger(base, zone, clock=clock)
        self.observe = observe

    def _budget(self, day, images, usd, warning):
        limit_images = self.policy.images if self.policy else None
        limit_usd = self.policy.usd if self.policy else None
        return {
            "day": day, "timezone": self.ledger.zone.key, "used_usd": money(usd),
            "limit_usd": money(limit_usd) if self.policy else None,
            "used_images": images, "limit_images": limit_images,
            "remaining_usd": money(max(0, limit_usd - usd)) if self.policy else None,
            "remaining_images": max(0, limit_images - images) if self.policy else None,
            "warning": warning,
        }

    def _snapshot(self, db, day):
        images, usd = db.execute(
            "SELECT COALESCE(SUM(images), 0), COALESCE(SUM(micros), 0) FROM charges WHERE day = ?", (day,),
        ).fetchone()
        warning = bool(self.policy and (5 * usd > 4 * self.policy.usd or 5 * images > 4 * self.policy.images))
        log = warning and db.execute("INSERT OR IGNORE INTO warnings VALUES (?)", (day,)).rowcount == 1
        return self._budget(day, images, usd, warning), log, usd

    def _warn(self, log):
        if log:
            self.observe("image_budget_warning", lane=LANE)

    def reserve(self, request_id, inputs, deadline):
        if self.policy is None:
            raise ProviderFailure(ErrorCode.BUDGET_UNCONFIGURED)
        micros = self.policy.reservation(inputs)
        images = inputs.get("n", 1)
        with self.ledger.transaction(deadline) as (db, day, stopped):
            snapshot, log, usd = self._snapshot(db, day)
            allowed = (not stopped and usd < self.policy.usd and usd + micros <= self.policy.usd
                       and snapshot["used_images"] + images <= self.policy.images)
            if allowed:
                db.execute("INSERT INTO charges (id, day, images, micros, version) VALUES (?, ?, ?, ?, ?)",
                           (request_id, day, images, micros, self.policy.version))
                _, new_log, _ = self._snapshot(db, day)
                log = log or new_log
        self._warn(log)
        if not allowed:
            raise ProviderFailure(ErrorCode.BUDGET_EXHAUSTED)

    def settle(self, request_id, reply, deadline):
        tokens = reply.usage["tokens"]
        with self.ledger.transaction(deadline, settling=True) as (db, _, _):
            row = db.execute("SELECT day, images, micros, settled FROM charges WHERE id = ?", (request_id,)).fetchone()
            if row is None:
                raise ProviderFailure(ErrorCode.BUDGET_LEDGER_UNAVAILABLE)
            day, images, micros, settled = row
            if tokens is not None and not settled:
                incoming = tokens["input_tokens_details"]
                outgoing = tokens["output_tokens_details"]
                used = incoming["text_tokens"], incoming["image_tokens"]
                if self.policy.cost(*used, outgoing["image_tokens"]) > micros:
                    db.execute("UPDATE metadata SET stopped = 1")
                # The price table has no text output rate. Charge text at the image rate without stopping the seat.
                actual = self.policy.cost(*used, outgoing["image_tokens"] + outgoing["text_tokens"])
                images = len(reply.result["images"]) if "images" in reply.result else reply.result["overflow_images"]
                db.execute("UPDATE charges SET images = ?, micros = ?, settled = 1 WHERE id = ? AND settled = 0",
                           (images, actual, request_id))
                micros, settled = actual, True
            budget, log, _ = self._snapshot(db, day)
        self._warn(log)
        return {"tokens": tokens, "estimated_cost_usd": money(micros), "accounting": "settled" if settled else "reserved",
                "price_table_version": self.policy.version, "budget": budget}

    def _release(self, request_id, deadline, *, keep_cost=False):
        try:
            with self.ledger.transaction(deadline, settling=True) as (db, _, _):
                if keep_cost:
                    db.execute("UPDATE charges SET images = 0 WHERE id = ? AND settled = 0", (request_id,))
                else:
                    db.execute("DELETE FROM charges WHERE id = ? AND settled = 0", (request_id,))
        except ProviderFailure:
            # Keep the reservation and report the original failure.
            pass

    def complete(self, snapshot, job, payload, deadline, exchange):
        if snapshot is None:
            raise ProviderFailure(ErrorCode.BUDGET_LEDGER_UNAVAILABLE)
        seat, inputs = resolve(snapshot, payload)
        if (seat.id, seat.preset.id, seat.preset.driver, payload["operation"], snapshot.generation) != (
                job.seat, job.lane_id, job.driver, job.operation, job.generation):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        if job.operation == BUDGET:
            if self.policy is None and not os.path.lexists(self.ledger.directory):
                zone = self.ledger.zone
                day = datetime.fromtimestamp(self.ledger.clock(), zone).date().isoformat()
                return OperationResult({"budget": self._budget(day, 0, 0, False)}, {})
            with self.ledger.transaction(deadline) as (db, day, _):
                budget, log, _ = self._snapshot(db, day)
            self._warn(log)
            return OperationResult({"budget": budget}, {})
        self.reserve(job.request_id, inputs, deadline)
        try:
            reply = exchange(job, payload, deadline)
        except ProviderFailure as failure:
            if failure.request_sent is False:
                self._release(job.request_id, deadline)
            raise
        if "refused_status" in reply.result:
            status = reply.result["refused_status"]
            self._release(job.request_id, deadline, keep_cost=status not in (401, 403, 404, 429))
            code = ErrorCode.UNAUTHORIZED if status in (401, 403) else ErrorCode.UPSTREAM_FAILURE
            raise ProviderFailure(code)
        usage = self.settle(job.request_id, reply, deadline)
        result = OperationResult(reply.result, usage)
        limit = seat.preset.operations[job.operation].output_limit_bytes
        if "overflow_images" in reply.result or not operation_result_fits(result, job, limit):
            raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
        return result
