"""Daemon-owned session ledger and process locks."""

from contextlib import closing, contextmanager
import fcntl
import math
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4

from portico.contracts import ErrorCode, ProviderFailure

from ..limits import DEFAULT_CAPACITY_WAIT_S, DEFAULT_RECONCILE_TIMEOUT_S

RETENTION_SECONDS = 30 * 24 * 3600
MAX_CLOCK_ROLLBACK_SECONDS = 24 * 3600

_ACTIVE_INDEX = """CREATE INDEX active_sessions ON sessions (ordinal)
    WHERE state NOT IN ('deleted', 'failed')"""

_SCHEMA = f"""
CREATE TABLE metadata (identity TEXT PRIMARY KEY, clock REAL NOT NULL);
CREATE TABLE sessions (
    ordinal INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL UNIQUE,
    cursor TEXT NOT NULL UNIQUE,
    caller_uid INTEGER NOT NULL,
    subject TEXT NOT NULL,
    seat TEXT NOT NULL,
    scope TEXT NOT NULL,
    client_request_id TEXT NOT NULL,
    max_age_s INTEGER NOT NULL,
    idle_timeout_s INTEGER NOT NULL,
    reconcile_timeout_s INTEGER NOT NULL DEFAULT {DEFAULT_RECONCILE_TIMEOUT_S},
    capacity_wait_s INTEGER NOT NULL DEFAULT {DEFAULT_CAPACITY_WAIT_S},
    capacity_wait_started_at REAL,
    create_attempt INTEGER NOT NULL DEFAULT 1,
    create_attempt_started_at REAL,
    compute_units_per_hour REAL,
    created_at REAL NOT NULL,
    last_active_at REAL,
    last_kernel_execution_at REAL,
    finished_at REAL,
    state TEXT NOT NULL CHECK (state IN
        ('creating', 'ready', 'reconciling', 'deleting', 'deleted', 'failed')),
    reason TEXT,
    reference TEXT,
    auxiliary_reference TEXT,
    lease TEXT,
    retry_at REAL,
    absence_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE (caller_uid, subject, seat, client_request_id)
);
{_ACTIVE_INDEX};
CREATE INDEX session_owner ON sessions (caller_uid, subject, seat, ordinal);
PRAGMA user_version = 8;
"""


def _private(path, permissions, kind):
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != permissions:
        raise ValueError("invalid session ledger permissions")


def _open_file(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        _private(path, 0o600, stat.S_ISREG)
    except BaseException:
        os.close(fd)
        raise
    return fd


class _AdmissionLost(Exception):
    """Abort the sweep before it can write without lane admission."""


class SessionStore:
    def __init__(self, base, lane):
        self.directory = Path(base) / "state" / "sessions" / lane
        self.path = self.directory / "ledger.sqlite3"

    @contextmanager
    def admission(self, now, observe, *, sweep=False):
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            _private(self.directory, 0o700, stat.S_ISDIR)
            with self._lock("admission.lock") as lock:
                identity = self._initialize(now)
                with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True)) as db:
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA foreign_keys = ON")
                    if tuple(db.execute("PRAGMA quick_check").fetchone()) != ("ok",):
                        raise ValueError("damaged session ledger")
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    # Existing session ledgers can have version 2 and extra unused columns.
                    if version not in (1, 2, 3, 4, 5, 6, 7, 8):
                        raise ValueError("unknown ledger version")
                    rows = db.execute("SELECT identity, clock FROM metadata").fetchall()
                    if len(rows) != 1 or rows[0]["identity"] != identity or not math.isfinite(rows[0]["clock"]):
                        raise ValueError("invalid ledger identity or clock")
                    saved = rows[0]["clock"]
                    if now < saved:
                        rollback = saved - now
                        observe("session_clock_rollback", lane=self.directory.name, seconds=rollback)
                        if rollback > MAX_CLOCK_ROLLBACK_SECONDS:
                            raise ValueError("session clock rolled back too far")
                    elif now > saved:
                        with db:
                            db.execute("UPDATE metadata SET clock = ?", (now,))
                    if version < 8:
                        with db:
                            db.execute("BEGIN IMMEDIATE")
                            if version < 3:
                                db.execute("DROP INDEX IF EXISTS one_active_session")
                                db.execute(_ACTIVE_INDEX)
                            if version < 4:
                                db.execute("ALTER TABLE sessions ADD COLUMN auxiliary_reference TEXT")
                            if version < 5:
                                db.execute("ALTER TABLE sessions ADD COLUMN reconcile_timeout_s "
                                           f"INTEGER NOT NULL DEFAULT {DEFAULT_RECONCILE_TIMEOUT_S}")
                            if version < 6:
                                db.execute("ALTER TABLE sessions ADD COLUMN capacity_wait_s "
                                           f"INTEGER NOT NULL DEFAULT {DEFAULT_CAPACITY_WAIT_S}")
                                db.execute("ALTER TABLE sessions ADD COLUMN capacity_wait_started_at REAL")
                                db.execute("ALTER TABLE sessions ADD COLUMN create_attempt INTEGER NOT NULL DEFAULT 1")
                                db.execute("ALTER TABLE sessions ADD COLUMN create_attempt_started_at REAL")
                            if version < 7:
                                db.execute("ALTER TABLE sessions ADD COLUMN last_kernel_execution_at REAL")
                            else:
                                # Version 7 recorded readiness and ambiguous executions as well.
                                db.execute("UPDATE sessions SET last_kernel_execution_at = NULL")
                            db.execute("PRAGMA user_version = 8")
                    if sweep:
                        with self._lock("sweep.lock"):
                            yield db, max(now, saved), lambda ordinal: self._pause(lock, ordinal)
                    else:
                        yield db, max(now, saved)
        except (sqlite3.Error, OSError, ValueError, _AdmissionLost) as error:
            raise ProviderFailure(ErrorCode.SESSION_LEDGER_UNAVAILABLE) from error

    @contextmanager
    def _lock(self, name):
        fd = _open_file(self.directory / name, os.O_RDWR | os.O_CREAT)
        with os.fdopen(fd, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ProviderFailure(ErrorCode.BUSY) from None
            yield lock

    @contextmanager
    def _pause(self, admission, ordinal):
        # Obtain and remove the row lock under admission so no caller can race
        # opening the lock file across an unlink.
        name = f"sweep-{ordinal}.lock"
        with self._lock(name):
            fcntl.flock(admission, fcntl.LOCK_UN)
            try:
                yield
            finally:
                try:
                    fcntl.flock(admission, fcntl.LOCK_EX)
                except OSError as error:
                    raise _AdmissionLost from error
                (self.directory / name).unlink()

    def require_idle(self, ordinal):
        name = f"sweep-{ordinal}.lock"
        if (self.directory / name).exists():
            with self._lock(name):
                # A previous daemon can leave an unlocked file after a crash.
                (self.directory / name).unlink()

    def _initialize(self, now):
        if not math.isfinite(now):
            raise ValueError("invalid session clock")
        marker = self.directory / "initialized"
        if os.path.lexists(marker):
            with os.fdopen(_open_file(marker, os.O_RDONLY), "r", encoding="ascii") as stream:
                identity = stream.read(33)
            _private(self.path, 0o600, stat.S_ISREG)
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = self.path.with_name(self.path.name + suffix)
                if os.path.lexists(sidecar):
                    _private(sidecar, 0o600, stat.S_ISREG)
            return identity
        if any(os.path.lexists(self.path.with_name(self.path.name + suffix))
               for suffix in ("", "-journal", "-wal", "-shm")):
            raise ValueError("ledger exists without its marker")
        identity = uuid4().hex
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        with os.fdopen(_open_file(marker, flags), "w", encoding="ascii") as stream:
            stream.write(identity)
            stream.flush()
            os.fsync(stream.fileno())
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.close(_open_file(self.path, flags))
        with closing(sqlite3.connect(str(self.path))) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO metadata VALUES (?, ?)", (identity, now))
        return identity
