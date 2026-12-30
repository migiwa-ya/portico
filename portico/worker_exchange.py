"""One-shot IPC for an inference worker that checks credentials before release."""

from dataclasses import asdict, dataclass, field, fields
import json
from math import isfinite
import socket

from .operation import filter_error_details
from .contracts import ErrorCode, ProviderFailure, ProviderResult, ToolCall, Usage, valid_modality_tokens
from .managed import IDENTIFIER
from .managed_worker import LIMIT, MAX_RESULT_FRAME, receive, remaining, send
from .operation import OperationResult, object_bytes, result_from_wire
from .public import FINISH_REASONS, valid_cost


def _finite_time(value):
    try:
        return type(value) in (float, int) and isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True)
class WorkerAssignment:
    generation: str
    request_id: str
    lane_id: str
    driver: str
    operation: str
    seat: str
    expires_at: float
    response_limit_bytes: int
    output_limit_bytes: int
    lease: str = field(repr=False)
    issued_at: float = None
    caller_uid: int = None

    def __post_init__(self):
        values = (self.generation, self.request_id, self.lane_id, self.driver,
                  self.operation, self.seat, self.lease)
        limits = (self.response_limit_bytes, self.output_limit_bytes)
        if (any(type(value) is not str or not value or len(value) > 256 for value in values)
                or not _finite_time(self.expires_at)
                or self.issued_at is not None and (
                    not _finite_time(self.issued_at)
                    or self.issued_at >= self.expires_at)
                or self.caller_uid is not None and (type(self.caller_uid) is not int or not 0 < self.caller_uid < 2**32 - 1)
                or any(type(limit) is not int or limit <= 0 for limit in limits)):
            raise ValueError("invalid worker assignment")


def _matches(envelope, assignment, key):
    return (type(envelope) is dict and envelope.keys() == {"assignment", key}
            and envelope["assignment"] == asdict(assignment))


def operation_result_fits(result, assignment, contract_limit):
    value = asdict(result)
    limit = min(assignment.output_limit_bytes, contract_limit)
    envelope = {"assignment": asdict(assignment), "result": value}
    return (len(object_bytes(value)) <= limit
            and len(json.dumps(envelope, ensure_ascii=True, allow_nan=False)) <= min(MAX_RESULT_FRAME, limit + 4096))


def _count(value):
    return type(value) is int and 0 <= value < 2**63


def _usage(value):
    if type(value) is not dict or value.keys() != {item.name for item in fields(Usage)}:
        raise ValueError("invalid worker usage")
    if (not valid_modality_tokens(value["modality_tokens"])
            or any(item is not None and not (valid_cost(item) if name == "list_cost" else _count(item))
                   for name, item in value.items() if name != "modality_tokens")):
        raise ValueError("invalid worker usage")
    return Usage(**value)


def _result(value, assignment, payload, snapshot):
    operation, output_limit = assignment.operation, assignment.output_limit_bytes
    if operation != "chat.generate":
        if snapshot is None:
            raise ValueError("operation registration required")
        try:
            return result_from_wire(value, payload, assignment, snapshot)
        except ProviderFailure:
            raise ValueError("invalid operation result") from None
    if (type(value) is not dict or value.keys() != {item.name for item in fields(ProviderResult)}
            or value["finish_reason"] not in (*FINISH_REASONS, "tool_calls")
            or not _count(value["reasoning_chars"])):
        raise ValueError("invalid worker result")
    reply, usage, calls = value["reply"], value["usage"], value["tool_calls"]
    if (type(reply) is not str or type(calls) not in (list, tuple)
            or bool(calls) != (value["finish_reason"] == "tool_calls")):
        raise ValueError("invalid worker result")
    model = value["upstream_model"]
    if model is not None and (not isinstance(model, str) or not IDENTIFIER.fullmatch(model)):
        raise ValueError("invalid worker model")
    tools = []
    size = len(reply.encode("utf-8"))
    for call in calls:
        if (type(call) is not dict or call.keys() != {"id", "name", "arguments"}
                or any(type(item) is not str for item in call.values())):
            raise ValueError("invalid worker tool call")
        size += sum(len(item.encode("utf-8")) for item in call.values())
        tools.append(ToolCall(**call))
    if size > output_limit:
        raise ValueError("oversize worker result")
    return ProviderResult(reply, value["finish_reason"], value["reasoning_chars"], _usage(usage), tuple(tools), model)


def _end(channel, expires):
    channel.settimeout(remaining(expires))
    if channel.recv(1):
        raise ValueError("extra worker data")


def mutation_signal(channel, assignment):
    """Report that the worker is about to send a state-changing request."""
    send(channel, {"assignment": asdict(assignment), "mutation": True}, assignment.expires_at)


def _result_frame_limit(snapshot, assignment):
    preset = snapshot.operation_preset(assignment.operation, assignment.seat) if snapshot is not None else None
    contract = preset.operations[assignment.operation] if preset is not None else None
    if contract is None or contract.output_limit_bytes is None:
        return LIMIT
    return min(MAX_RESULT_FRAME, min(assignment.output_limit_bytes, contract.output_limit_bytes) + 4096)


def exchange_with_worker(channel, assignment, payload, *, keep_request_open=False, snapshot=None,
                         on_response=None, on_mutation=None, request_limit=LIMIT):
    """Send normalized input and wait for exactly one terminal frame and EOF."""
    expires = assignment.expires_at
    preset = snapshot.operation_preset(assignment.operation, assignment.seat) if snapshot is not None else None
    contract = preset.operations[assignment.operation] if preset is not None else None
    staged = contract is not None and contract.staged_mutation
    mutation_started = False
    frame_limit = _result_frame_limit(snapshot, assignment)
    try:
        send(channel, {"assignment": asdict(assignment), "payload": payload}, expires,
             limit=request_limit, compact_utf8=assignment.operation == "chat.generate")
        mutation_started = contract is not None and contract.mutation and not staged
        if not keep_request_open:
            channel.shutdown(socket.SHUT_WR)
        envelope = receive(channel, expires, limit=frame_limit)
        if staged and _matches(envelope, assignment, "mutation") and envelope["mutation"] is True:
            mutation_started = True
            if on_mutation is not None:
                on_mutation()
            envelope = receive(channel, expires, limit=frame_limit)
        _end(channel, expires)
        remaining(expires)
        if (_matches(envelope, assignment, "error")
                or type(envelope) is dict and envelope.keys() == {"assignment", "error", "error_details"}
                and envelope["assignment"] == asdict(assignment)):
            code = ErrorCode(envelope["error"])
            if on_response is not None:
                on_response(code)
            raise ProviderFailure(code, details=filter_error_details(contract, code, envelope.get("error_details")))
        if _matches(envelope, assignment, "result"):
            result = _result(envelope["result"], assignment, payload, snapshot)
            remaining(expires)
            if on_response is not None:
                on_response(None)
            return result
        raise ValueError("invalid worker response")
    except TimeoutError:
        code = ErrorCode.OUTCOME_UNKNOWN if mutation_started else ErrorCode.REQUEST_TIMEOUT
    except (EOFError, OSError, ValueError, TypeError, OverflowError, RecursionError):
        code = ErrorCode.OUTCOME_UNKNOWN if mutation_started else ErrorCode.UPSTREAM_FAILURE
        if not mutation_started:
            try:
                remaining(expires)
            except TimeoutError:
                code = ErrorCode.REQUEST_TIMEOUT
    raise exchange_failure(contract, code) from None


def exchange_failure(contract, code):
    defaults = contract.exchange_error_details if contract is not None else None
    return ProviderFailure(code, details=filter_error_details(contract, code, (defaults or {}).get(code)))


def receive_worker_request(channel, expires, *, limit=LIMIT):
    request = receive(channel, expires, limit=limit)
    if type(request) is not dict or request.keys() != {"assignment", "payload"} or type(request["payload"]) is not dict:
        raise ValueError("invalid worker request")
    return WorkerAssignment(**request["assignment"]), request["payload"]


def serve_worker_exchange(channel, assignment, complete, *, request=None, snapshot=None, on_exception=None,
                          request_limit=LIMIT):
    """Run the worker callback after checking the assignment fixed at launch.

    The callback validates the normalized input against the installed seat and
    releases a typed result after credential reflection checks.
    """
    expires = assignment.expires_at
    if request is None:
        request = receive_worker_request(channel, expires, limit=request_limit)
        _end(channel, expires)
    received, payload = request
    if received != assignment:
        raise ValueError("invalid worker request")
    try:
        remaining(expires)
        result = complete(assignment, payload)
        expected = ProviderResult if assignment.operation == "chat.generate" else OperationResult
        if not isinstance(result, expected):
            raise ValueError("invalid worker result")
        if expected is ProviderResult:
            result = ProviderResult(result.reply, result.finish_reason,
                                    result.reasoning_chars, result.usage, result.tool_calls, result.upstream_model)
        value = asdict(result)
        _result(value, assignment, payload, snapshot)
        response = {"result": value}
    except ProviderFailure as exc:
        if on_exception is not None:
            on_exception(exc)
        response = {"error": ErrorCode(exc.code).value}
        if snapshot is not None:
            preset = snapshot.operation_preset(assignment.operation, assignment.seat)
            details = filter_error_details(preset.operations[assignment.operation] if preset else None,
                                           exc.code, exc.details)
            if details is not None:
                response["error_details"] = details
    except Exception as error:
        if on_exception is not None:
            on_exception(error)
        response = {"error": ErrorCode.UPSTREAM_FAILURE.value}
    send(channel, {"assignment": asdict(assignment), **response}, expires,
         limit=_result_frame_limit(snapshot, assignment))
    channel.shutdown(socket.SHUT_WR)
