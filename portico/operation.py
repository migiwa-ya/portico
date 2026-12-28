"""Shared validation for registered, CLI-only typed operations."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from math import isfinite
import re
from typing import Callable, Optional
from uuid import UUID

from .contracts import ErrorCode, ProviderFailure

PORTICO_SEAT = "portico"


@dataclass(frozen=True)
class Operation:
    input_limit_bytes: int
    validate_input: Callable
    validate_result: Callable
    mutation: bool = False
    staged_mutation: bool = False
    response_limit_bytes: int = None
    output_limit_bytes: int = None
    binary_response: bool = False
    input_error_details: tuple = None
    error_details: dict = None
    exchange_error_details: dict = None


@dataclass(frozen=True)
class OperationSeat:
    id: str
    state: str
    selection: str
    upstream_model: str


@dataclass(frozen=True)
class OperationResult:
    result: dict
    usage: dict


def object_bytes(value):
    if type(value) is not dict:
        raise ValueError("expected JSON object")
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


ERROR_DETAILS_LIMIT = 512


@dataclass(frozen=True)
class ErrorToken:
    pattern: re.Pattern

    def accepts(self, value):
        return type(value) is str and self.pattern.fullmatch(value) is not None


@dataclass(frozen=True)
class ErrorTokenList:
    pattern: re.Pattern
    max_items: int

    def accepts(self, value):
        return (type(value) is str and self.pattern.fullmatch(value) is not None)


def filter_error_details(contract, code, value):
    """Allow only the values declared for an operation and error code."""
    if contract is None or type(value) is not dict:
        return None
    if code == ErrorCode.INVALID_REQUEST and contract.input_error_details is not None:
        names, reasons = contract.input_error_details
        schema = {"field": names, "reason": reasons}
    else:
        schema = (contract.error_details or {}).get(code)
    if not schema:
        return None
    details = {}
    token_bytes = 0
    for field, allowed in schema.items():
        item = value.get(field)
        if ((allowed is bool and type(item) is bool)
                or (type(allowed) is range and type(item) is int and item in allowed)
                or (type(allowed) in (tuple, frozenset, set) and type(item) is str
                    and len(item) <= ERROR_DETAILS_LIMIT and item in allowed)):
            details[field] = item
        elif (isinstance(allowed, ErrorToken) and allowed.accepts(item)):
            details[field] = item
        elif (isinstance(allowed, ErrorTokenList) and type(item) is list
              and len(item) <= allowed.max_items and all(map(allowed.accepts, item))
              and len(set(item)) == len(item)):
            details[field] = item
            token_bytes += len(json.dumps(item, separators=(",", ":")))
    if code == ErrorCode.INVALID_REQUEST and contract.input_error_details is not None:
        if value.keys() != schema.keys() or details.keys() != schema.keys():
            return None
    return details if details and len(object_bytes(details)) <= ERROR_DETAILS_LIMIT + token_bytes else None


def resolve(snapshot, payload, *, internal=False):
    contract = None
    try:
        if (type(payload) is not dict or payload.keys() != {"operation", "model", "input"}
                or type(payload["model"]) is not str or type(payload["operation"]) is not str):
            raise ValueError()
        name = payload["operation"]
        operation = snapshot.operation_preset(name, payload["model"])
        if operation is None and name not in PUBLIC:
            raise ValueError()
        if (operation is not None and operation.sessions is not None
                and name in operation.sessions.internal and not internal):
            raise ValueError()
        seat = snapshot.operation_seat(name, payload["model"])
        if seat is None or seat.preset is not operation:
            raise ProviderFailure(ErrorCode.UNKNOWN_MODEL)
        value = payload["input"]
        contract = operation.operations[name]
        if len(object_bytes(value)) > contract.input_limit_bytes:
            details = {"field": "input", "reason": "input_too_large"} if contract.input_error_details else None
            raise ProviderFailure(ErrorCode.INVALID_REQUEST, details=details)
        if operation.sessions is not None and name not in PUBLIC and name not in operation.sessions.internal:
            if type(value.get("session_id")) is not str:
                raise ValueError()
        if operation.validate_parameters is None or name in PUBLIC:
            contract.validate_input(value)
        else:
            operation.validate_parameters(seat.parameters)
            contract.validate_input(value, seat.parameters)
        return seat, value
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        details = ({"field": "input", "reason": "unsupported_value"}
                   if contract is not None and contract.input_error_details else None)
        raise ProviderFailure(ErrorCode.INVALID_REQUEST, details=details) from None


def result_from_wire(value, payload, assignment, snapshot):
    seat, inputs = resolve(snapshot, payload, internal=True)
    if (seat.id, seat.preset.id, seat.preset.driver, payload["operation"], snapshot.generation) != (
            assignment.seat, assignment.lane_id, assignment.driver, assignment.operation, assignment.generation):
        raise ValueError("invalid operation assignment")
    if type(value) is not dict or value.keys() != {"result", "usage"}:
        raise ValueError("invalid operation result")
    if type(value["result"]) is not dict or type(value["usage"]) is not dict:
        raise ValueError("invalid operation result")
    contract = seat.preset.operations[assignment.operation]
    serialized = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    size = len(serialized) if serialized.isascii() else len(serialized.encode("utf-8"))
    if size > assignment.output_limit_bytes:
        if contract.output_limit_bytes is not None:
            raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
        raise ValueError("invalid operation result")
    result = OperationResult(**value)
    contract.validate_result(inputs, result)
    return result


CREATE, STATUS, LIST, DELETE = ("session." + name for name in ("create", "status", "list", "delete"))
ID = re.compile(r"ptc-[0-9a-f]{12}-[0-9a-f]{32}")
TOKEN = re.compile(r"[0-9a-f]{32}")
STATES = {"creating", "ready", "reconciling", "deleting", "deleted", "failed"}
RECONCILE_CAUSES = {
    "upstream_pending": "unknown",
    "capacity_unavailable": "absent",
    "create_rejected": "absent",
}
RECONCILE_REJECTIONS = {
    ErrorCode.CAPACITY_UNAVAILABLE: "capacity_unavailable",
    ErrorCode.INVALID_STATE: "create_rejected",
}
REASONS = {"outcome_unknown", "cleanup_unconfirmed", "expired", "deleted", "upstream_reclaimed", "create_unconfirmed",
           "upstream_pending", "reconcile_failed", "reconcile_timeout", "waiting_for_capacity",
           ErrorCode.RATE_LIMITED.value,
           *RECONCILE_REJECTIONS.values()}


def reconcile_cause(value, allow_create):
    if "cause" not in value:
        return None
    cause = value["cause"]
    if (not allow_create or type(cause) is not str
            or RECONCILE_CAUSES.get(cause) != value["presence"]):
        raise ValueError("invalid reconciliation cause")
    return cause


def uuid_text(value):
    if type(value) is not str:
        raise ValueError("expected UUID")
    return str(UUID(value))


def matching(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def input_create(value, _parameters=None):
    if "client_request_id" not in value or value.keys() - {
        "client_request_id", "max_age_s", "idle_timeout_s",
    }:
        raise ValueError("invalid create arguments")
    uuid_text(value["client_request_id"])
    for key in ("max_age_s", "idle_timeout_s"):
        if key in value and (type(value[key]) is not int or value[key] <= 0):
            raise ValueError("invalid session timeout")


def input_id(value, _parameters=None):
    if value.keys() != {"session_id"} or type(value["session_id"]) is not str:
        raise ValueError("expected session ID")


def input_list(value, _parameters=None):
    limit = value.get("limit", 20)
    if (value.keys() - {"cursor", "limit"} or type(limit) is not int or not 1 <= limit <= 50
            or "cursor" in value and not matching(TOKEN, value["cursor"])):
        raise ValueError("invalid page arguments")


def _date(value):
    if type(value) is not str or datetime.fromisoformat(value).tzinfo != timezone.utc:
        raise ValueError("expected UTC timestamp")


def _summary(item, *, detailed=False):
    keys = {"session_id", "state", "created_at", "expires_at", "idle_expires_at"}
    if detailed:
        keys |= {"last_active_at", "reason", "runtime_seconds", "estimated_compute_units"}
    if (detailed and type(item) is dict and (item.get("state") == "reconciling"
            or (item.get("state"), item.get("reason")) == ("deleting", "reconcile_timeout"))):
        keys.add("next_check_at")
        if item.get("reason") == "waiting_for_capacity":
            keys |= {"capacity_wait_expires_at", "create_attempts"}
        else:
            keys.add("reconcile_expires_at")
    if type(item) is not dict or item.keys() != keys or not matching(ID, item["session_id"]):
        raise ValueError("invalid session summary")
    if item["state"] not in STATES:
        raise ValueError("invalid session state")
    for key in ("created_at", "expires_at"):
        _date(item[key])
    if "reconcile_expires_at" in item:
        _date(item["reconcile_expires_at"])
    if "capacity_wait_expires_at" in item:
        _date(item["capacity_wait_expires_at"])
        if type(item["create_attempts"]) is not int or item["create_attempts"] < 1:
            raise ValueError("invalid create attempt count")
    for key in ("idle_expires_at", "last_active_at", "next_check_at"):
        if item.get(key) is not None:
            _date(item[key])
    if detailed:
        if item["reason"] is not None and item["reason"] not in REASONS:
            raise ValueError("invalid session reason")
        for key in ("runtime_seconds", "estimated_compute_units"):
            number = item[key]
            if key == "estimated_compute_units" and number is None:
                continue
            if type(number) not in (float, int) or not isfinite(number) or number < 0:
                raise ValueError("invalid runtime estimate")


def _result(name, inputs, reply):
    item = reply.result
    if reply.usage:
        raise ValueError("unexpected session usage")
    if name == LIST:
        if (item.keys() != {"items", "next_cursor"} or type(item["items"]) is not list
                or len(item["items"]) > inputs.get("limit", 20)
                or item["next_cursor"] is not None and not matching(TOKEN, item["next_cursor"])):
            raise ValueError("invalid session page")
        for row in item["items"]:
            _summary(row)
        return
    if name == DELETE:
        if item.keys() != {"session_id", "state"} or item["state"] not in {"deleting", "deleted"}:
            raise ValueError("invalid deletion state")
    else:
        _summary(item, detailed=name == STATUS)
    if name != CREATE and item["session_id"] != inputs["session_id"]:
        raise ValueError("unexpected session ID")


def _operation(name, validator):
    def check(inputs, reply):
        _result(name, inputs, reply)

    return Operation(1024, validator, check, mutation=name in (CREATE, DELETE),
                     output_limit_bytes=32768)


PUBLIC = {
    CREATE: _operation(CREATE, input_create),
    STATUS: _operation(STATUS, input_id),
    LIST: _operation(LIST, input_list),
    DELETE: _operation(DELETE, input_id),
}


@dataclass(frozen=True)
class SessionOperations:
    create: str
    status: str
    delete: str
    reconcile: str
    uses: tuple
    validate_reference: object
    validate_auxiliary_reference: object = None
    keepalive: Optional[str] = None

    @property
    def lifecycle(self):
        roles = (self.create, self.status, self.delete, self.reconcile)
        return frozenset(roles if self.keepalive is None else (*roles, self.keepalive))

    @property
    def internal(self):
        return self.lifecycle | {worker for _, worker in self.uses}

    def validate(self, contracts):
        public_uses = {public for public, _ in self.uses}
        role_count = 4 + int(self.keepalive is not None)
        if (len(self.lifecycle) != role_count or len(self.internal) != role_count + len(self.uses)
                or len(public_uses) != len(self.uses) or public_uses & self.internal
                or set(contracts) != self.internal | public_uses
                or not callable(self.validate_reference)
                or (self.validate_auxiliary_reference is not None
                    and not callable(self.validate_auxiliary_reference))
                or not contracts[self.create].mutation or not contracts[self.delete].mutation
                or any(contracts[name].staged_mutation for name in self.lifecycle)
                or any((contracts[public].mutation, contracts[public].staged_mutation) !=
                       (contracts[worker].mutation, contracts[worker].staged_mutation)
                       for public, worker in self.uses)):
            raise ValueError("invalid session operation roles")
