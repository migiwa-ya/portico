"""Session admission, public projection and recovery in the lane daemon."""

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from secrets import token_hex
from time import monotonic, time
from uuid import uuid4

from portico.callers import DEFAULT_CALLER_MAX_ACTIVE
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.operation import (
    CREATE, DELETE, ID, LIST, RECONCILE_REJECTIONS, STATUS, OperationResult, matching, reconcile_cause,
    filter_error_details, resolve, uuid_text,
)

from ..limits import (
    DEFAULT_CAPACITY_WAIT_S, DEFAULT_KEEPALIVE_INTERVAL_S, DEFAULT_LIMITS, DEFAULT_RECONCILE_TIMEOUT_S,
    operation_limits, session_settings,
)
from .store import RETENTION_SECONDS, SessionStore

RETRY_SECONDS = 60
CAPACITY_RETRY_BUDGET_SECONDS = 45
KEEPALIVE_BUDGET_SECONDS = 15
KEEPALIVE_CALL_SECONDS = 10
MAX_KEEPALIVES_PER_SWEEP = 4
UPSTREAM_RECLAIMED = "upstream_reclaimed"
WAITING_FOR_CAPACITY = "waiting_for_capacity"
CAPACITY_UNAVAILABLE = ErrorCode.CAPACITY_UNAVAILABLE.value


def _utc(timestamp):
    return None if timestamp is None else datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _expiry(row):
    return row["created_at"] + row["max_age_s"]


def _reconcile_expiry(row):
    started = row["create_attempt_started_at"]
    return (row["created_at"] if started is None else started) + row["reconcile_timeout_s"]


def _capacity_expiry(row):
    return min(row["capacity_wait_started_at"] + row["capacity_wait_s"], _expiry(row))


def _idle(row):
    return None if row["last_active_at"] is None else row["last_active_at"] + row["idle_timeout_s"]


def _expired(row, now):
    return now >= _expiry(row) or (_idle(row) is not None and now >= _idle(row))


def _summary(row):
    return {"session_id": row["session_id"], "state": row["state"],
            "created_at": _utc(row["created_at"]), "expires_at": _utc(_expiry(row)),
            "idle_expires_at": _utc(_idle(row))}


class SessionService:
    def __init__(self, base, lane, snapshot, runtime, *, clock=time, observe=None):
        self.snapshot = snapshot
        self.runtime = runtime
        self.clock = clock
        self.observe = observe if observe is not None else lambda *_args, **_details: None
        self.seats = {seat.id: seat for seat in snapshot.seats.values()
                      if seat.preset.id == lane and seat.preset.sessions is not None}
        required = {seat.id for seat in self.seats.values() if seat.state != "disabled"}
        settings = session_settings(runtime["sessions"], required, retain_missing=True)
        self.max_active = settings.get("max_active", 1)
        self.subject = settings["subject_id"]
        self.deployment = settings["deployment_id"]
        self.prefix = "ptc-" + sha256(self.deployment.encode("ascii")).hexdigest()[:12] + "-"
        self.policies = settings["seats"]
        self.store = SessionStore(base, lane)

    def public(self, uid, assignment, payload, deadline, exchange):
        seat, inputs = resolve(self.snapshot.for_caller(uid), payload)
        if (seat.id, seat.preset.id, seat.preset.driver, payload["operation"], self.snapshot.generation) != (
                assignment.seat, assignment.lane_id, assignment.driver, assignment.operation, assignment.generation):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        operation = assignment.operation
        use_timeout = getattr(seat.preset.codec, "use_timeout", None)
        requested = use_timeout(operation, inputs) if use_timeout is not None else None
        if requested is not None:
            issued_at = assignment.issued_at if assignment.issued_at is not None else monotonic()
            budget = min(self.runtime.get("maximum_seconds", DEFAULT_LIMITS["maximum_seconds"]),
                         assignment.expires_at - issued_at)
            if requested > budget:
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        owner = (uid, self.subject, seat.id)
        with self.store.admission(self.clock(), self.observe) as (db, now):
            deadline.remaining()
            if operation == CREATE:
                return OperationResult(self._create(db, owner, seat, inputs, assignment, deadline, exchange, now), {})
            if operation == LIST:
                return OperationResult(self._list(db, owner, inputs), {})
            row = db.execute(
                "SELECT * FROM sessions WHERE caller_uid=? AND subject=? AND seat=? AND session_id=?",
                (*owner, inputs["session_id"]),
            ).fetchone()
            if row is None:
                raise ProviderFailure(ErrorCode.NOT_FOUND_OR_FORBIDDEN)
            try:
                self.store.require_idle(row["ordinal"])
            except ProviderFailure as failure:
                if operation == STATUS and failure.code == ErrorCode.BUSY:
                    return OperationResult(self._status_from_row(row, now), {})
                raise
            if operation == STATUS:
                return OperationResult(self._status(db, row, seat, assignment, deadline, exchange, now), {})
            if operation == DELETE:
                return OperationResult(self._delete(db, row, seat, assignment, deadline, exchange, now), {})
            return self._use(db, row, seat, inputs, assignment, deadline, exchange, now, requested)

    def _creation_enabled(self, seat):
        return seat.state == "enabled" and self.policies[seat.id].get("create_enabled", True)

    def _scope(self, seat):
        # A reviewed scope ID represents the upstream account and authorization.
        # Also bind to the upstream model and reviewed driver parameters.
        value = [self.deployment, self.policies[seat.id]["scope_id"], seat.preset.revision,
                 self.snapshot.settings[seat.id].upstream_model, seat.parameters]
        return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()

    def _require_scope(self, row, seat):
        if seat.id not in self.policies or row["scope"] != self._scope(seat):
            raise ProviderFailure(ErrorCode.CLEANUP_UNCONFIRMED)

    @staticmethod
    def _update(db, row, **values):
        # Every transition is committed under lane admission.
        fields = ", ".join(f"{name}=?" for name in values)
        with db:
            db.execute(f"UPDATE sessions SET {fields} WHERE ordinal=?", (*values.values(), row["ordinal"]))
        return db.execute("SELECT * FROM sessions WHERE ordinal=?", (row["ordinal"],)).fetchone()

    def _work(self, db, row, seat, role, assignment, deadline, exchange, now, *,
              use=None, allow_create=False, warmup=None, warmed=False):
        deadline.remaining()
        self._require_scope(row, seat)
        if not matching(ID, row["session_id"]) or not row["session_id"].startswith(self.prefix):
            raise ProviderFailure(ErrorCode.CLEANUP_UNCONFIRMED)
        if row["reference"] is not None:
            self._reference(seat, row, row["reference"])
        operation = role if use is not None else getattr(seat.preset.sessions, role)
        context = {"session_id": row["session_id"], "client_request_id": row["client_request_id"],
                   "max_age_s": row["max_age_s"], "idle_timeout_s": row["idle_timeout_s"],
                   "reference": row["reference"], "allow_create": allow_create}
        if row["create_attempt"] > 1:
            context["create_attempt"] = row["create_attempt"]
        if (use is not None or role == "keepalive") and seat.preset.sessions.validate_auxiliary_reference is not None:
            context["auxiliary_reference"] = row["auxiliary_reference"]
        if warmup is not None:
            context["kernel_warmup"] = warmup
        if warmed:
            context["kernel_warmed"] = True
        inputs = context if use is None else {"session": context, "input": use}
        payload = {"operation": operation, "model": seat.id, "input": inputs}
        limits = operation_limits(self.runtime, seat.preset, operation)
        if use is not None:
            limits = (min(limits[0], assignment.response_limit_bytes), min(limits[1], assignment.output_limit_bytes))
        expiry = deadline.expires_at
        if role in ("create", "status") or use is not None or allow_create:
            expiry = min(expiry, monotonic() + max(0, _expiry(row) - max(now, self.clock())))
        if role == "keepalive":
            expiry = min(expiry, monotonic() + max(0, min(_expiry(row), _idle(row)) - max(now, self.clock())))
        if allow_create and row["capacity_wait_started_at"] is not None:
            expiry = min(expiry, monotonic() + max(0, _capacity_expiry(row) - max(now, self.clock())))
        if role == "reconcile" and allow_create:
            expiry = min(expiry, monotonic() + max(0, _reconcile_expiry(row) - max(now, self.clock())))
        child = Deadline(expiry)
        job = replace(assignment, operation=operation, expires_at=expiry, seat=seat.id, caller_uid=row["caller_uid"],
                      response_limit_bytes=limits[0], output_limit_bytes=limits[1],
                      driver=seat.preset.driver, request_id=uuid4().hex, lease=uuid4().hex)
        resolve(self.snapshot.for_caller(row["caller_uid"]), payload, internal=True)
        self._update(db, row, lease=job.lease)
        with deadline.interrupt_with(child.cancel):
            return exchange(job, payload, child)

    def _reference(self, seat, row, reference):
        if (type(reference) is not str or not 0 < len(reference) <= 512
                or not reference.isascii() or any(not 33 <= ord(c) <= 126 for c in reference)):
            raise ValueError("invalid upstream reference")
        seat.preset.sessions.validate_reference(row["session_id"], reference, seat.parameters)
        if row["reference"] is not None and row["reference"] != reference:
            raise ValueError("changed upstream reference")
        return reference

    def _create(self, db, owner, seat, inputs, job, deadline, exchange, now):
        request = uuid_text(inputs["client_request_id"])
        policy = self.policies[seat.id]
        maximum = inputs.get("max_age_s", policy["max_age_s"])
        idle = inputs.get("idle_timeout_s", min(policy["idle_timeout_s"], maximum))
        existing = db.execute(
            "SELECT * FROM sessions WHERE caller_uid=? AND subject=? AND seat=? AND client_request_id=?",
            (*owner, request),
        ).fetchone()
        if existing is not None:
            if (maximum, idle) != (existing["max_age_s"], existing["idle_timeout_s"]):
                raise ProviderFailure(ErrorCode.INVALID_STATE)
            return _summary(existing)
        if not self._creation_enabled(seat):
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        if maximum > policy["max_age_s"] or idle > min(maximum, policy["idle_timeout_s"]):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        uid = owner[0]
        grant = self.runtime.get("callers", {}).get(str(uid), {})
        caller_limit = grant.get("sessions", {}).get("max_active", DEFAULT_CALLER_MAX_ACTIVE)
        with db:
            db.execute("BEGIN IMMEDIATE")
            active, owned = db.execute(
                """SELECT COUNT(*), COUNT(CASE WHEN caller_uid=? THEN 1 END)
                   FROM sessions WHERE state NOT IN ('deleted', 'failed')""", (uid,),
            ).fetchone()
            if active >= self.max_active or owned >= caller_limit:
                raise ProviderFailure(ErrorCode.BUSY)
            ordinal = db.execute(
                """INSERT INTO sessions (session_id, cursor, caller_uid, subject, seat, scope,
                   client_request_id, max_age_s, idle_timeout_s, reconcile_timeout_s,
                   capacity_wait_s, compute_units_per_hour, created_at, state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'creating')""",
                (self.prefix + token_hex(16), token_hex(16), *owner, self._scope(seat), request, maximum,
                 idle, policy.get("reconcile_timeout_s", DEFAULT_RECONCILE_TIMEOUT_S),
                 policy.get("capacity_wait_s", DEFAULT_CAPACITY_WAIT_S), policy.get("compute_units_per_hour"), now),
            ).lastrowid
        row = db.execute("SELECT * FROM sessions WHERE ordinal=?", (ordinal,)).fetchone()
        return _summary(self._attempt_create(db, row, seat, job, deadline, exchange, now))

    def _record_capacity_retry(self, row, result):
        self.observe("session_capacity_retry", lane=self.store.directory.name,
                     details=f'seat={row["seat"]} session_id={row["session_id"]} '
                             f'attempt={row["create_attempt"]} result={result}')

    def _capacity_rejected(self, db, row, now):
        self._record_capacity_retry(row, CAPACITY_UNAVAILABLE)
        if row["capacity_wait_s"] == 0:
            reason = "create_unconfirmed" if row["state"] == "creating" else CAPACITY_UNAVAILABLE
            return self._update(db, row, state="failed", reason=reason,
                                finished_at=max(now, self.clock()), lease=None, retry_at=None)
        started = row["capacity_wait_started_at"]
        if started is None:
            started = max(now, self.clock())
        return self._update(db, row, state="reconciling", reason=WAITING_FOR_CAPACITY,
                            capacity_wait_started_at=started, create_attempt=row["create_attempt"] + 1,
                            create_attempt_started_at=None, absence_count=0, retry_at=now + RETRY_SECONDS, lease=None)

    def _attempt_create(self, db, row, seat, job, deadline, exchange, now, *, retry=False):
        if retry:
            # Commit before dispatch so a restart reconciles this same request ID.
            row = self._update(db, row, reason="outcome_unknown", create_attempt_started_at=now)
        try:
            reply = self._work(db, row, seat, "create", job, deadline, exchange, now, allow_create=True)
            if reply.usage or reply.result.keys() != {"reference"}:
                raise ValueError("invalid creation result")
            reference = self._reference(seat, row, reply.result["reference"])
        except (ProviderFailure, ValueError, TypeError, OSError, RecursionError) as failure:
            rejections = getattr(seat.preset.codec, "create_rejections", ())
            if isinstance(failure, ProviderFailure) and failure.code in rejections:
                if failure.code == ErrorCode.CAPACITY_UNAVAILABLE:
                    row = self._capacity_rejected(db, row, now)
                    if retry or row["state"] == "reconciling":
                        return row
                    raise
                if retry:
                    self._record_capacity_retry(row, failure.code.value)
                    if failure.code == ErrorCode.RATE_LIMITED:
                        return self._update(db, row, reason=WAITING_FOR_CAPACITY,
                                            retry_at=now + RETRY_SECONDS, lease=None)
                    return self._update(db, row, state="failed", reason="create_rejected",
                                        finished_at=max(now, self.clock()), lease=None, retry_at=None)
                if failure.code == ErrorCode.RATE_LIMITED:
                    # The upstream rejected creation. Release the unused key so
                    # the caller can retry with the same idempotency token.
                    with db:
                        db.execute("DELETE FROM sessions WHERE ordinal=?", (row["ordinal"],))
                    raise
                self._update(db, row, state="failed", reason="create_unconfirmed",
                             finished_at=max(now, self.clock()), lease=None)
                raise
            row = self._update(db, row, state="reconciling", reason="outcome_unknown",
                               retry_at=now + RETRY_SECONDS if retry else None)
            if retry:
                self._record_capacity_retry(row, "outcome_unknown")
                return row
            details = failure.details if isinstance(failure, ProviderFailure) else None
            if details is not None and "retryable" in details:
                details = {**details, "retryable": False}
            raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN, details=details) from None
        if retry:
            self._record_capacity_retry(row, "ready")
        return self._ready(db, row, reference, now)

    def _ready(self, db, row, reference, now):
        ready_at = max(now, self.clock())
        return self._update(db, row, state="ready", reference=reference, last_active_at=ready_at,
                            last_kernel_execution_at=None, lease=None, reason=None, retry_at=None)

    @staticmethod
    def _list(db, owner, inputs):
        after = 0
        if "cursor" in inputs:
            row = db.execute(
                "SELECT ordinal FROM sessions WHERE caller_uid=? AND subject=? AND seat=? AND cursor=?",
                (*owner, inputs["cursor"]),
            ).fetchone()
            if row is None:
                raise ProviderFailure(ErrorCode.NOT_FOUND_OR_FORBIDDEN)
            after = row["ordinal"]
        limit = inputs.get("limit", 20)
        rows = db.execute(
            """SELECT * FROM sessions WHERE caller_uid=? AND subject=? AND seat=? AND ordinal>?
               ORDER BY ordinal LIMIT ?""", (*owner, after, limit + 1),
        ).fetchall()
        return {"items": [_summary(row) for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["cursor"] if len(rows) > limit else None}

    def _status(self, db, row, seat, job, deadline, exchange, now):
        if row["state"] == "ready" and not _expired(row, now):
            # Read upstream state only for a live resource. An uncertain observation
            # does not discard the recorded ownership or extend the lifetime.
            try:
                presence, _, _ = self._observe_upstream(db, row, seat, "status", job, deadline, exchange, now)
            except ProviderFailure as failure:
                if failure.code == ErrorCode.RATE_LIMITED:
                    raise
                presence = "unknown"
            except (ValueError, TypeError):
                presence = "unknown"
            if presence == "absent":
                row = self._reclaimed(db, row)
        return self._status_from_row(row, now)

    @staticmethod
    def _status_from_row(row, now):
        elapsed = max(0, (row["finished_at"] if row["finished_at"] is not None else now) - row["created_at"])
        rate = row["compute_units_per_hour"]
        reason = row["reason"]
        if row["state"] == "deleting" and reason == UPSTREAM_RECLAIMED:
            reason = "cleanup_unconfirmed"
        result = {**_summary(row), "last_active_at": _utc(row["last_active_at"]), "reason": reason,
                  "runtime_seconds": elapsed, "estimated_compute_units": None if rate is None else rate * elapsed / 3600}
        if row["reason"] == WAITING_FOR_CAPACITY:
            expiry = _capacity_expiry(row)
            attempts = row["create_attempt"] - int(row["create_attempt_started_at"] is None)
            result.update(capacity_wait_expires_at=_utc(expiry),
                          next_check_at=_utc(min(row["retry_at"], expiry)), create_attempts=attempts)
        elif row["state"] == "reconciling" or (row["state"], row["reason"]) == ("deleting", "reconcile_timeout"):
            expiry = _reconcile_expiry(row)
            next_check = row["retry_at"]
            if row["state"] == "reconciling" and next_check is not None:
                next_check = min(next_check, expiry, _expiry(row))
                if row["capacity_wait_started_at"] is not None:
                    next_check = min(next_check, _capacity_expiry(row))
            result.update(reconcile_expires_at=_utc(expiry), next_check_at=_utc(next_check))
        return result

    def _reclaimed(self, db, row, **updates):
        return self._update(db, row, state="deleting", reason=UPSTREAM_RECLAIMED, lease=None, **updates)

    @staticmethod
    def _worker_updates(row, seat, value, now):
        updates = {}
        if value.get("kernel_executed") is True:
            updates["last_kernel_execution_at"] = now
        if "auxiliary_reference" in value:
            reference = value["auxiliary_reference"]
            validator = seat.preset.sessions.validate_auxiliary_reference
            if (validator is None or type(reference) is not str or not 0 < len(reference) <= 512
                    or not reference.isascii() or any(not 33 <= ord(c) <= 126 for c in reference)):
                raise ValueError("invalid auxiliary reference")
            validator(row["reference"], reference)
            updates["auxiliary_reference"] = reference
        elif value.get("kernel_missing") is True:
            updates["auxiliary_reference"] = None
            updates["last_kernel_execution_at"] = None
        return updates

    def _use(self, db, row, seat, inputs, job, deadline, exchange, now, requested):
        if not self._creation_enabled(seat):
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        contract = seat.preset.operations[job.operation]
        if row["reason"] == UPSTREAM_RECLAIMED:
            reclaimed_result = getattr(seat.preset.codec, "reclaimed_result", None)
            result = reclaimed_result(job.operation, inputs) if reclaimed_result is not None else None
            if result is not None:
                self._require_scope(row, seat)
                contract.validate_result(inputs, result)
                return result
        if row["state"] != "ready" or _expired(row, now):
            raise ProviderFailure(ErrorCode.INVALID_STATE)
        role = dict(seat.preset.sessions.uses)[job.operation]
        if requested is not None:
            if requested > _expiry(row) - max(now, self.clock()):
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
            if requested > deadline.remaining():
                raise ProviderFailure(ErrorCode.BUSY)
        warmed = False
        if (contract.mutation and seat.preset.sessions.keepalive is not None
                and row["last_kernel_execution_at"] is None):
            self._require_scope(row, seat)
            cutoff = min(deadline.expires_at, monotonic() + _expiry(row) - max(now, self.clock()))
            remaining = cutoff - monotonic()
            if remaining <= 0:
                raise ProviderFailure(ErrorCode.INVALID_STATE)
            if requested is not None and requested > remaining:
                raise ProviderFailure(ErrorCode.BUSY)
            # Leave room for the user worker and the reply on the original assignment.
            warmup_deadline = Deadline(cutoff - min(2, remaining / 10))
            try:
                with deadline.interrupt_with(warmup_deadline.cancel):
                    row, _ = self._keepalive(db, row, seat, job, warmup_deadline, exchange, now, warmup="use")
            except ProviderFailure as failure:
                failure.details = filter_error_details(contract, failure.code, failure.details)
                raise
            warmed = requested is not None
        try:
            result = self._work(db, row, seat, role, job, deadline, exchange, now, use=inputs, warmed=warmed)
        except ProviderFailure as failure:
            details = failure.details or {}
            updates = self._worker_updates(row, seat, details, max(now, self.clock()))
            if details.get("runtime") == "absent":
                self._reclaimed(db, row, **updates)
            elif updates:
                self._update(db, row, lease=None, **updates)
            failure.details = filter_error_details(contract, failure.code, details)
            raise
        try:
            value = result.result
            updates = self._worker_updates(row, seat, value, max(now, self.clock()))
            result = OperationResult({key: item for key, item in value.items()
                                      if key not in ("auxiliary_reference", "kernel_executed", "runtime_reclaimed")},
                                     result.usage)
            contract.validate_result(inputs, result)
        except (ValueError, TypeError, KeyError):
            code = ErrorCode.OUTCOME_UNKNOWN if contract.mutation else ErrorCode.UPSTREAM_FAILURE
            raise ProviderFailure(code) from None
        if value.get("runtime_reclaimed") is True:
            self._reclaimed(db, row, **updates)
        else:
            self._update(db, row, last_active_at=max(row["last_active_at"], now), lease=None, **updates)
        return result

    def _delete(self, db, row, seat, job, deadline, exchange, now):
        if row["state"] == "failed":
            row = self._update(db, row, state="deleted", reason="deleted", finished_at=now)
        elif (row["state"] not in ("deleted", "deleting")
              or row["state"] == "deleting" and row["reason"] in (ErrorCode.RATE_LIMITED.value, CAPACITY_UNAVAILABLE)):
            absence_count = (row["absence_count"] if row["reason"] == CAPACITY_UNAVAILABLE
                             else int(row["reason"] == WAITING_FOR_CAPACITY))
            row = self._update(db, row, state="deleting", reason=None, retry_at=None, absence_count=absence_count)
            row = self._recover(db, row, seat, job, deadline, exchange, now, explicit=True)
        return {"session_id": row["session_id"], "state": row["state"]}

    def _observe_upstream(self, db, row, seat, role, job, deadline, exchange, now, *, allow_create=False):
        result = self._work(db, row, seat, role, job, deadline, exchange, now, allow_create=allow_create)
        value = result.result
        presence = value.get("presence")
        if (result.usage or presence not in ("present", "absent", "unknown")
                or value.keys() - {"presence", "reference", "observed_ids", "cause"}
                or ("reference" in value) != (presence == "present")):
            raise ValueError("invalid reconciliation result")
        cause = reconcile_cause(value, allow_create)
        observed = value.get("observed_ids", [])
        if (type(observed) is not list or len(observed) > 100
                or any(not matching(ID, item) for item in observed)):
            raise ValueError("invalid upstream inventory")
        for item in set(observed):
            if item.startswith(self.prefix) and db.execute(
                    "SELECT 1 FROM sessions WHERE session_id=?", (item,)).fetchone() is None:
                self.observe("session_unregistered_resource", lane=seat.preset.id, session_id=item)
        reference = self._reference(seat, row, value["reference"]) if presence == "present" else None
        return presence, reference, cause

    def _record_reconcile(self, event, row, result, now):
        elapsed = int(max(now, self.clock()) - row["created_at"])
        self.observe(event, lane=self.store.directory.name,
                     details=f'seat={row["seat"]} session_id={row["session_id"]} result={result} elapsed_s={elapsed}')

    def _reconcile(self, db, row, seat, job, deadline, exchange, now, *, allow_create=False):
        try:
            presence, reference, cause = self._observe_upstream(
                db, row, seat, "reconcile", job, deadline, exchange, now, allow_create=allow_create)
        except (ProviderFailure, ValueError, TypeError, OSError, RecursionError):
            self._record_reconcile("session_reconcile", row, "reconcile_failed", now)
            raise
        result = cause or ("reconcile_failed" if presence == "unknown" else presence)
        self._record_reconcile("session_reconcile", row, result, now)
        return presence, reference, cause

    def _recover(self, db, row, seat, job, deadline, exchange, now, *, explicit=False):
        deleting = row["state"] == "deleting" or _expired(row, now)
        if deleting and row["state"] != "deleting":
            row = self._update(db, row, state="deleting", reason="expired", absence_count=0)
        timed_out = row["reason"] == "reconcile_timeout"
        capacity_timed_out = deleting and row["reason"] == CAPACITY_UNAVAILABLE
        reason = "reconcile_failed"
        if deleting:
            reason = "reconcile_timeout" if timed_out else "cleanup_unconfirmed"
        if capacity_timed_out:
            reason = CAPACITY_UNAVAILABLE
        if row["reason"] == UPSTREAM_RECLAIMED:
            reason = UPSTREAM_RECLAIMED
        deletion_outcome_unknown = False
        deletion_details = None
        try:
            reference = row["reference"]
            presence = "unknown"
            if not deleting or reference is None or (timed_out and row["absence_count"]):
                # The first observation of absence cannot settle a lost create.
                # Once deletion starts the driver may only observe, never replay it.
                presence, candidate, cause = self._reconcile(
                    db, row, seat, job, deadline, exchange, now,
                    allow_create=not deleting and row["absence_count"] == 0 and self._creation_enabled(seat))
                if not deleting:
                    if cause == CAPACITY_UNAVAILABLE:
                        return self._capacity_rejected(db, row, now)
                    if cause in RECONCILE_REJECTIONS.values():
                        return self._update(db, row, state="failed", reason=cause,
                                            finished_at=max(now, self.clock()), lease=None, retry_at=None)
                    if presence == "absent" or cause == "upstream_pending":
                        reason = "upstream_pending"
                if presence == "present":
                    reference = candidate
                    row = self._update(db, row, reference=reference, absence_count=0)
            if not deleting and presence == "present":
                return self._ready(db, row, reference, now)
            if deleting and reference is not None and presence != "absent":
                try:
                    reply = self._work(db, row, seat, "delete", job, deadline, exchange, now)
                    deletion_outcome_unknown = bool(reply.result or reply.usage)
                except ProviderFailure as failure:
                    if explicit and failure.code == ErrorCode.RATE_LIMITED:
                        raise
                    # A failed reply can still mean the parent was removed.
                    deletion_outcome_unknown = failure.code in (ErrorCode.OUTCOME_UNKNOWN, ErrorCode.REQUEST_TIMEOUT)
                    if deletion_outcome_unknown and failure.details is not None:
                        deletion_details = failure.details
                        if "retryable" in deletion_details:
                            deletion_details = {**deletion_details, "retryable": False}
                presence, _, _ = self._reconcile(db, row, seat, job, deadline, exchange, now)
            if presence == "absent":
                if row["absence_count"] >= 1 or (reference is not None and not timed_out):
                    final_reason = reason if timed_out or capacity_timed_out or reason == UPSTREAM_RECLAIMED else (
                        "deleted" if deleting else "create_unconfirmed")
                    return self._update(db, row,
                                        state="deleted" if deleting and not (timed_out or capacity_timed_out) else "failed",
                                        reason=final_reason,
                                        finished_at=max(now, self.clock()), lease=None, retry_at=None)
                row = self._update(db, row, absence_count=1)
            else:
                row = self._update(db, row, absence_count=0)
        except (ProviderFailure, ValueError, TypeError, OSError, RecursionError) as failure:
            if explicit and isinstance(failure, ProviderFailure) and failure.code == ErrorCode.RATE_LIMITED:
                self._update(db, row, reason=ErrorCode.RATE_LIMITED.value, retry_at=now + RETRY_SECONDS, lease=None)
                raise
            row = self._update(db, row, absence_count=0)
        row = self._update(db, row, state="deleting" if deleting else "reconciling",
                           reason=reason, retry_at=max(now, self.clock()) + RETRY_SECONDS, lease=None)
        if explicit:
            code = ErrorCode.OUTCOME_UNKNOWN if deletion_outcome_unknown else ErrorCode.CLEANUP_UNCONFIRMED
            raise ProviderFailure(code, details=deletion_details)
        return row

    def _keepalive(self, db, row, seat, assignment, deadline, exchange, now, *, warmup=None):
        outcome = "ok"
        try:
            reply = self._work(db, row, seat, "keepalive", assignment, deadline, exchange, now, warmup=warmup)
            seat.preset.operations[seat.preset.sessions.keepalive].validate_result(
                {"reference": row["reference"]}, reply)
            updates = self._worker_updates(row, seat, reply.result, max(now, self.clock()))
            row = self._update(db, row, lease=None, **updates)
        except (ProviderFailure, ValueError, TypeError, OSError, RecursionError) as failure:
            outcome = failure.code.value if isinstance(failure, ProviderFailure) else "upstream_failure"
            details = (failure.details or {}) if isinstance(failure, ProviderFailure) else {}
            updates = self._worker_updates(row, seat, details, max(now, self.clock()))
            if details.get("runtime") == "absent":
                row = self._reclaimed(db, row, **updates)
                outcome = UPSTREAM_RECLAIMED
            else:
                row = self._update(db, row, lease=None, **updates)
            if warmup == "use":
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, details={
                    "stage": "kernel_warmup", "retryable": True,
                    **{key: details[key] for key in ("kind", "runtime", "http_status") if key in details},
                }) from None
        self.observe("session_keepalive", lane=seat.preset.id,
                     details=f'seat={seat.id} session_id={row["session_id"]} result={outcome}')
        return row, outcome

    def _sweep_keepalives(self, db, due, assignment, deadline, exchange, now, *, reserve):
        cutoff = min(deadline.expires_at - reserve - 0.5, monotonic() + KEEPALIVE_BUDGET_SECONDS)
        due.sort(key=lambda item: (item[0]["last_kernel_execution_at"] is not None,
                                   item[0]["last_kernel_execution_at"], item[0]["ordinal"]))
        for candidate, seat in due[:MAX_KEEPALIVES_PER_SWEEP]:
            row = self._refresh(db, candidate)
            now = max(now, self.clock())
            if row is None or row["state"] != "ready" or _expired(row, now) or (
                    row["last_kernel_execution_at"] != candidate["last_kernel_execution_at"]):
                continue
            started = monotonic()
            if cutoff - started < 1:
                break
            cold = row["last_kernel_execution_at"] is None
            call_budget = KEEPALIVE_BUDGET_SECONDS if cold else KEEPALIVE_CALL_SECONDS
            child = Deadline(min(cutoff, started + call_budget))
            with deadline.interrupt_with(child.cancel):
                _, outcome = self._keepalive(db, row, seat, assignment, child, exchange, now,
                                             warmup="sweep" if cold else None)
            if outcome == ErrorCode.RATE_LIMITED.value:
                break

    @staticmethod
    def _refresh(db, row):
        return db.execute("SELECT * FROM sessions WHERE ordinal=?", (row["ordinal"],)).fetchone()

    def sweep(self, assignment, deadline, exchange):
        with self.store.admission(self.clock(), self.observe, sweep=True) as (db, now, pause):
            def background(job, payload, child):
                # _work has committed the attempt and lease. Protect this row
                # until the worker retires and admission is held again.
                session_id = payload["input"]["session_id"]
                ordinal = db.execute("SELECT ordinal FROM sessions WHERE session_id=?", (session_id,)).fetchone()[0]
                with pause(ordinal):
                    return exchange(job, payload, child)

            deadline.remaining()
            with db:
                db.execute("DELETE FROM sessions WHERE state IN ('deleted', 'failed') AND finished_at <= ?",
                           (now - RETENTION_SECONDS,))
            rows = db.execute("""SELECT * FROM sessions WHERE state NOT IN ('deleted', 'failed')
                                 ORDER BY retry_at, ordinal""").fetchall()
            capacity_retry = None
            keepalives = []
            for candidate in rows:
                row = self._refresh(db, candidate)
                if row is None or row["state"] in ("deleted", "failed"):
                    continue
                now = max(now, self.clock())
                expired = _expired(row, now)
                seat = self.seats.get(row["seat"])
                if seat is not None:
                    seat = self.snapshot.for_caller(row["caller_uid"]).seats[seat.id]
                if row["state"] == "ready" and not expired:
                    if seat is not None and seat.preset.sessions.keepalive is not None:
                        interval = self.policies.get(seat.id, {}).get(
                            "keepalive_interval_s", DEFAULT_KEEPALIVE_INTERVAL_S)
                        last_execution = row["last_kernel_execution_at"]
                        if interval and (last_execution is None or now >= last_execution + interval):
                            keepalives.append((row, seat))
                    continue
                waiting = row["reason"] == WAITING_FOR_CAPACITY
                if row["state"] == "reconciling" and row["capacity_wait_started_at"] is not None and (
                        now >= _capacity_expiry(row)):
                    row = self._update(db, row, state="deleting", reason=CAPACITY_UNAVAILABLE,
                                       retry_at=None, absence_count=int(waiting))
                elif waiting:
                    if (capacity_retry is None and seat is not None and now >= row["retry_at"]
                            and self._creation_enabled(seat)):
                        capacity_retry = row, seat
                    continue
                elif row["state"] in ("creating", "reconciling") and now >= _reconcile_expiry(row):
                    row = self._update(db, row, state="deleting", reason="reconcile_timeout",
                                       retry_at=None, absence_count=0)
                    self._record_reconcile("session_reconcile_timeout", row, "reconcile_timeout", now)
                if assignment is not None and row["retry_at"] is not None and now < row["retry_at"] and not (
                        seat is not None and row["state"] != "deleting" and expired):
                    continue
                deadline.remaining()
                if seat is None:
                    self.observe("session_cleanup_seat_missing", lane=self.store.directory.name,
                                 seat=row["seat"], session_id=row["session_id"])
                    reason = row["reason"] if row["reason"] in ("reconcile_timeout", CAPACITY_UNAVAILABLE, UPSTREAM_RECLAIMED) else (
                        "cleanup_unconfirmed")
                    self._update(db, row, reason=reason, retry_at=now + RETRY_SECONDS)
                    continue
                self._recover(db, row, seat, assignment, deadline, background, now)
            # Reserve enough time for one capacity retry whenever it can still fit.
            sweep_limit = self.runtime.get("maximum_seconds", DEFAULT_LIMITS["maximum_seconds"])
            retry_budget = min(CAPACITY_RETRY_BUDGET_SECONDS, sweep_limit * 0.75)
            if keepalives:
                reserve = 0
                if capacity_retry is not None and deadline.remaining() >= retry_budget:
                    reserve = retry_budget
                self._sweep_keepalives(db, keepalives, assignment, deadline, background, now, reserve=reserve)
            if capacity_retry is not None:
                candidate, seat = capacity_retry
                row = self._refresh(db, candidate)
                now = max(now, self.clock())
                # A session create can take 40 seconds. After cleanup and
                # reconciliation, give at most one due row a usable budget.
                if (row is not None and row["reason"] == WAITING_FOR_CAPACITY and now >= row["retry_at"]
                        and now < _capacity_expiry(row) and deadline.remaining() >= retry_budget):
                    self._attempt_create(db, row, seat, assignment, deadline, background, now, retry=True)
