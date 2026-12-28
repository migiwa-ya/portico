"""Public Colab operations and private session worker dispatch."""

from base64 import b64decode, b64encode
from functools import partial
import re
from time import monotonic
from unicodedata import category

from lanes.api.worker_http import ResponseFailure
from portico.plugins import LanePlugin
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.managed import fields, make_binding
from portico.operation import (ID, Operation, OperationResult, OperationSeat, matching, object_bytes,
                               reconcile_cause, uuid_text)

from . import files, jobs, lifecycle
from .mcp import (ERROR_DETAILS, EXCHANGE_DETAILS, INITIALIZE, LIMIT as MCP_LIMIT,
                  Mcp, RESULT_ERRORS, ToolFailure, UseDiagnostics, runtime_absent)

PUBLIC_LIMIT = 96 * 1024
UPLOAD_LIMIT = 4 * ((files.UPLOAD_BLOCK + 2) // 3) + 4096
TRANSFER_LIMIT = 4 * ((files.DOWNLOAD_BLOCK + 2) // 3) + 4096
STREAM_LIMIT = 8 * 1024
WARMUP_ATTEMPT_SECONDS = 65
WARMUP_RETRY_DELAYS = (1, 2, 4)
ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
LIFECYCLE = ("create", "status", "delete", "reconcile", "keepalive")
WORKER_ERROR_DETAILS = {
    code: {**schema, "kernel_executed": bool, "kernel_missing": bool}
    for code, schema in ERROR_DETAILS.items()
}
USES = ("exec", "job.start", "job.status", "upload", "download")
MUTATIONS = frozenset(("exec", "job.start", "upload"))


def integer(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError("invalid integer")


def text(value, limit):
    if type(value) is not str or len(value.encode("utf-8")) > limit:
        raise ValueError("invalid text")


def path(value):
    text(value, 256)
    parts = value.split("/")
    if (len(parts) < 2 or parts[0] != "content" or parts[1] == ".portico"
            or any(part in {"", ".", ".."} for part in parts)
            or any(char in "\\%?#" or category(char) == "Cc" for char in value)):
        raise ValueError("invalid Colab path")


def binary(encoded, limit):
    if type(encoded) is not str or len(encoded) > 4 * ((limit + 2) // 3):
        raise ValueError("invalid Base64 length")
    raw = b64decode(encoded, validate=True)
    if len(raw) > limit or encoded != b64encode(raw).decode("ascii"):
        raise ValueError("invalid Base64")
    return raw


def validate_input(name, value, _parameters=None):
    required, optional = {
        "exec": (("code",), ("timeout_s",)),
        "job.start": (("client_request_id", "script_path"), ("args",)),
        "job.status": (("job_id",), ("log_offset",)),
        "upload": (("path", "transfer_id", "index", "final", "data_base64"), ()),
        "download": (("path", "offset", "length"), ()),
    }[name]
    fields(value, ("session_id", *required), optional)
    if not matching(ID, value["session_id"]):
        raise ValueError("invalid session ID")
    if name == "exec":
        text(value["code"], 16 * 1024)
        integer(value.get("timeout_s", 30), 1, 120)
    elif name == "job.start":
        uuid_text(value["client_request_id"])
        path(value["script_path"])
        args = value.get("args", [])
        if not value["script_path"].endswith(".py") or type(args) is not list or len(args) > 32:
            raise ValueError("invalid job command")
        for arg in args:
            text(arg, 4096)
            if "\0" in arg:
                raise ValueError("invalid job argument")
        if sum(len(arg.encode("utf-8")) for arg in args) > 4096:
            raise ValueError("oversize job arguments")
    elif name == "job.status":
        uuid_text(value["job_id"])
        integer(value.get("log_offset", 0), 0, 64 * files.BLOCK)
    elif name == "upload":
        path(value["path"])
        uuid_text(value["transfer_id"])
        integer(value["index"], 1, 2**31 - 1)
        if type(value["final"]) is not bool:
            raise ValueError("invalid final flag")
        binary(value["data_base64"], files.UPLOAD_BLOCK)
    else:
        path(value["path"])
        integer(value["offset"], 0, files.DOWNLOAD_MAX)
        integer(value["length"], 1, files.DOWNLOAD_BLOCK)


def context(value, _parameters=None):
    fields(value, ("session_id", "client_request_id", "max_age_s", "idle_timeout_s", "reference", "allow_create"),
           ("auxiliary_reference", "create_attempt", "kernel_warmup", "kernel_warmed"))
    if not matching(ID, value["session_id"]) or type(value["allow_create"]) is not bool:
        raise ValueError("invalid session context")
    if ("kernel_warmup" in value and value["kernel_warmup"] not in ("sweep", "use")
            or "kernel_warmed" in value and value["kernel_warmed"] is not True):
        raise ValueError("invalid kernel warm-up context")
    uuid_text(value["client_request_id"])
    integer(value.get("create_attempt", 1), 1, 2**31 - 1)
    integer(value["max_age_s"], 1, 2**31 - 1)
    integer(value["idle_timeout_s"], 1, value["max_age_s"])
    if value["reference"] is not None:
        lifecycle.validate_reference(value["session_id"], value["reference"])


def validate_worker(name, value, _parameters=None):
    fields(value, ("session", "input"))
    context(value["session"])
    validate_input(name, value["input"])
    if (value["session"]["session_id"] != value["input"]["session_id"]
            or value["session"]["reference"] is None or value["session"]["allow_create"]):
        raise ValueError("invalid use of session")


def validate_lifecycle(name, context, reply):
    fields(reply.usage, ())
    value = reply.result
    if name == "create":
        fields(value, ("reference",))
    elif name == "delete":
        fields(value, ())
    elif name == "keepalive":
        fields(value, ("auxiliary_reference", "kernel_executed"))
        lifecycle.validate_kernel_name(context["reference"], value["auxiliary_reference"])
        if value["kernel_executed"] is not True:
            raise ValueError("invalid keep-alive result")
    else:
        fields(value, ("presence",), ("reference", "observed_ids", "cause") if name == "reconcile" else ("reference",))
        state = value["presence"]
        if state not in ("present", "absent", "unknown") or ("reference" in value) != (state == "present"):
            raise ValueError("invalid runtime presence")
        reconcile_cause(value, context["allow_create"])
        ids = value.get("observed_ids", [])
        if type(ids) is not list or len(ids) > 100 or not all(matching(ID, item) for item in ids):
            raise ValueError("invalid runtime inventory")
    if "reference" in value:
        lifecycle.validate_reference(context["session_id"], value["reference"])


def validate_result(name, inputs, reply):
    fields(reply.usage, ())
    value = reply.result
    if "session" in inputs:
        if "auxiliary_reference" in value:
            lifecycle.validate_kernel_name(inputs["session"]["reference"], value["auxiliary_reference"])
        if "kernel_executed" in value and value["kernel_executed"] is not True:
            raise ValueError("invalid kernel execution marker")
        if "runtime_reclaimed" in value and (name != "job.status" or value["runtime_reclaimed"] is not True):
            raise ValueError("invalid runtime reclamation marker")
        value = {key: item for key, item in value.items()
                 if key not in ("auxiliary_reference", "kernel_executed", "runtime_reclaimed")}
    inputs = inputs.get("input", inputs)
    if name == "exec":
        fields(value, ("state", "stdout", "stderr", "truncated"))
        text(value["stdout"], STREAM_LIMIT)
        text(value["stderr"], STREAM_LIMIT)
        if value["state"] not in ("ok", "failed") or type(value["truncated"]) is not bool:
            raise ValueError("invalid execution result")
    elif name == "job.start":
        fields(value, ("job_id", "state"))
        if value != {"job_id": uuid_text(inputs["client_request_id"]), "state": "running"}:
            raise ValueError("invalid job result")
    elif name == "job.status":
        fields(value, ("state", "exit_code", "log_base64", "next_offset", "eof", "log_truncated", "lost_reason"))
        state = value["state"]
        if state not in ("running", "exited", "lost") or (value["exit_code"] is not None) != (state == "exited"):
            raise ValueError("invalid job status")
        reason = value["lost_reason"]
        if state == "lost":
            if type(reason) is not str or reason not in jobs.LOST_REASONS:
                raise ValueError("invalid lost reason")
        elif reason is not None:
            raise ValueError("unexpected lost reason")
        if state == "exited":
            integer(value["exit_code"], -255, 255)
        length = len(binary(value["log_base64"], jobs.LOG_CHUNK))
        offset = inputs.get("log_offset", 0) + length
        integer(value["next_offset"], offset, min(offset, 64 * files.BLOCK))
        if (type(value["eof"]) is not bool or type(value["log_truncated"]) is not bool
                or state == "running" and value["eof"]):
            raise ValueError("invalid log status")
    elif name == "upload":
        fields(value, ("next_index", "bytes_received", "complete"))
        integer(value["next_index"], inputs["index"] + 1, inputs["index"] + 1)
        integer(value["bytes_received"], len(binary(inputs["data_base64"], files.UPLOAD_BLOCK)), files.UPLOAD_MAX)
        if value["complete"] is not inputs["final"]:
            raise ValueError("invalid upload status")
    else:
        fields(value, ("data_base64", "next_offset", "total_bytes", "eof"))
        total = value["total_bytes"]
        integer(total, 0, files.DOWNLOAD_MAX)
        size = len(binary(value["data_base64"], inputs["length"]))
        offset = inputs["offset"]
        integer(value["next_offset"], offset + size, offset + size)
        if size != min(inputs["length"], max(0, total - offset)) or value["eof"] is not (offset + size >= total):
            raise ValueError("invalid download status")


def exception_text(error):
    if isinstance(error, str):
        return error
    if not isinstance(error, dict):
        return ""
    name = error.get("ename") or error.get("exceptionName") or error.get("name")
    message = error.get("evalue") or error.get("message")
    summary = ": ".join(part for part in (name, message) if isinstance(part, str) and part)
    traceback = error.get("traceback")
    if isinstance(traceback, list):
        traceback = "\n".join(line for line in traceback if isinstance(line, str))
    return "\n".join(part for part in (summary, traceback) if isinstance(part, str) and part)


def exec_code(kernel, inputs):
    result = kernel.execute(inputs["code"], mutation=True)
    kernel.mcp.use_stage("exec_result")
    strings = {}
    truncated = result.get("outputTruncated", False)
    if type(truncated) is not bool:
        raise ValueError("invalid truncation flag")
    error = result.get("executionError")
    stderr = result.get("stderr", "")
    if not isinstance(stderr, str):
        raise ValueError("invalid stderr")
    if error:
        detail = exception_text(error)
        stderr = "\n".join(part for part in (stderr, detail) if part)
        stderr = ANSI_ESCAPE.sub("", stderr)
    for key, value in (("stdout", result.get("stdout", "")), ("stderr", stderr)):
        raw = value.encode("utf-8")
        truncated = truncated or len(raw) > STREAM_LIMIT
        strings[key] = raw[:STREAM_LIMIT].decode("utf-8", "ignore")
    return {"state": "failed" if error else "ok",
            **strings, "truncated": truncated}


class ColabCodec:
    parameters_template = {}

    @staticmethod
    def validate_parameters(value):
        fields(value, ())

    create_rejections = (ErrorCode.INVALID_STATE, ErrorCode.CAPACITY_UNAVAILABLE, ErrorCode.RATE_LIMITED)
    validate_reference = staticmethod(lifecycle.validate_reference)
    validate_auxiliary_reference = staticmethod(lifecycle.validate_kernel_name)

    @staticmethod
    def use_timeout(operation, inputs):
        if operation == "colab.exec":
            return inputs.get("timeout_s", 30)
        return None

    @staticmethod
    def requests(_operation, _inputs):
        return (("POST", "https://colaboratory.googleapis.com/mcp", INITIALIZE),)

    @staticmethod
    def complete(auth, requests, operation, inputs, output_limit, _parameters):
        parent, = requests
        name = operation.removeprefix("colab.worker-")
        diagnostics = UseDiagnostics(auth, name)
        warmup = inputs.get("kernel_warmup") if name == "keepalive" else None
        outcome = "upstream_failure"
        try:
            now = monotonic()
            remaining = parent.deadline.remaining()
            # Keep the assignment alive long enough for W to send its failure.
            expires = parent.deadline.expires_at - min(2, remaining / 10)
            if name == "exec":
                requested = now + ColabCodec.use_timeout("colab.exec", inputs["input"])
                if requested > parent.deadline.expires_at and not inputs["session"].get("kernel_warmed"):
                    raise ProviderFailure(ErrorCode.BUSY, request_sent=False)
                expires = min(expires, requested)
            deadline = Deadline(expires, retain_background=lambda _: parent.deadline.retain_background())
            with parent.deadline.interrupt_with(deadline.cancel):
                reply = ColabCodec.run(auth, parent, deadline, name, inputs, diagnostics)
            diagnostics.receipt.stage = "result_validation"
            diagnostics.receipt.result = reply.result
            if len(object_bytes({"result": reply.result, "usage": reply.usage})) > output_limit:
                raise ResponseFailure(ErrorCode.RESPONSE_TOO_LARGE, "limit")
            if name in USES:
                auth.check_operation_result(reply)
                validate_result(name, inputs, reply)
            outcome = "ok"
            return reply
        except (ProviderFailure,) + RESULT_ERRORS + (IndexError, RecursionError) as failure:
            details = diagnostics.record(failure)
            if details is not None and (name in USES or name == "keepalive"):
                details.update(diagnostics.worker_details())
            if warmup and details is not None:
                details.pop("kernel_executed", None)
                details.update(stage="kernel_warmup", retryable=True)
            if isinstance(failure, ProviderFailure):
                outcome = failure.code.value
                failure.details = details
                raise
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, details=details) from None
        finally:
            if warmup:
                auth.observe("colab_kernel_warmup",
                             details=f'seat={parent.binding.seat} session_id={inputs["session_id"]} '
                                     f'trigger={warmup} result={outcome} attempts={diagnostics.warmup_attempts}')

    @staticmethod
    def run(auth, parent, deadline, name, inputs, diagnostics):
        sweep_probe = name == "keepalive" and inputs.get("kernel_warmup") != "use"
        mcp = Mcp(auth, parent, deadline, diagnostics, rate_limit_attempts=1 if sweep_probe else 4)
        model = parent.binding.model
        if name == "create":
            result = lifecycle.create(mcp, model, inputs)
        elif name == "reconcile":
            result = lifecycle.reconcile(mcp, model, inputs)
        elif name == "status":
            result = lifecycle.status(mcp, inputs)
        elif name == "delete":
            result = lifecycle.delete(mcp, inputs)
        elif name == "keepalive":
            result = keepalive(mcp, inputs)
        else:
            result = use(mcp, name, inputs)
        if diagnostics.kernel_executed:
            result["kernel_executed"] = True
        return OperationResult(result, {})

    @staticmethod
    def reclaimed_result(operation, inputs):
        if operation == "colab.job.status":
            return OperationResult(jobs.unavailable(inputs), {})
        return None


def confirm_absence(mcp, runtime, failure, *, kernel=False):
    diagnostics = mcp.diagnostics
    receipt = diagnostics.receipt
    stage = receipt.stage
    if stage == "get_runtime" and runtime_absent(failure):
        diagnostics.runtime = "absent"
        return True
    connection_failed = failure.code in (ErrorCode.UPSTREAM_FAILURE, ErrorCode.REQUEST_TIMEOUT,
                                         ErrorCode.UNAUTHORIZED)
    proxy_connection_failed = stage.startswith(("proxy_", "job_")) and (
        failure.code == ErrorCode.REQUEST_TIMEOUT or failure.status in (401, 403, 502, 503, 504)
        or failure.request_sent is True and failure.status is None)
    if not connection_failed or not (kernel or stage == "get_runtime" or proxy_connection_failed):
        return False
    try:
        if lifecycle.listed_presence(mcp, runtime, attempts=1) == "absent":
            diagnostics.runtime = "absent"
    finally:
        diagnostics.receipt = receipt
    return diagnostics.runtime == "absent"


def keepalive(mcp, inputs):
    runtime = inputs["reference"]
    kernel = None
    try:
        kernel = lifecycle.Kernel(mcp, runtime, inputs.get("auxiliary_reference"), announce_create=False)
        execution = probe_kernel(kernel, inputs.get("kernel_warmup"))
    except ProviderFailure as failure:
        if kernel is not None and kernel.cached and isinstance(failure, ToolFailure) and failure.not_found:
            mcp.diagnostics.kernel_missing = True
        confirm_absence(mcp, runtime, failure, kernel=True)
        raise
    if execution.get("executionError"):
        mcp.diagnostics.kernel_executed = False
        raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "unexpected_result")
    return {"auxiliary_reference": kernel.name}


def probe_kernel(kernel, warmup):
    if warmup != "use":
        if warmup == "sweep":
            kernel.mcp.diagnostics.warmup_attempts += 1
        return kernel.probe("pass")

    mcp = kernel.mcp
    for delay in (*WARMUP_RETRY_DELAYS, None):
        mcp.diagnostics.warmup_attempts += 1
        try:
            return kernel.probe("pass", timeout=WARMUP_ATTEMPT_SECONDS)
        except ProviderFailure as failure:
            transient = (failure.code == ErrorCode.REQUEST_TIMEOUT
                         or failure.status in (500, 502, 503, 504)
                         or isinstance(failure, ToolFailure) and failure.grpc in (
                             "DEADLINE_EXCEEDED", "UNAVAILABLE", "ABORTED", "INTERNAL"))
            if delay is None or not transient or not mcp.wait_for_retry(delay):
                raise


def use(mcp, name, inputs):
    runtime = inputs["session"]["reference"]
    data = inputs["input"]
    kernel = None

    def get_kernel():
        nonlocal kernel
        if kernel is None:
            kernel = lifecycle.Kernel(mcp, runtime, inputs["session"].get("auxiliary_reference"),
                                      create=name != "job.status", announce_create=name != "upload")
        return kernel

    try:
        if name == "download":
            return files.download(mcp, runtime, data)
        if name == "job.status":
            return jobs.status(mcp, runtime, data, uuid_text(data["job_id"]), get_kernel)
        if name == "exec":
            result = exec_code(get_kernel(), data)
        elif name == "job.start":
            result = jobs.start(get_kernel(), data, uuid_text(data["client_request_id"]))
        else:
            result = files.upload(mcp, get_kernel, runtime, data, uuid_text(data["transfer_id"]))
    except ProviderFailure as failure:
        kernel_missing = (mcp.diagnostics.receipt.stage in ("list_sessions", "create_session", "execute_code")
                          and runtime_absent(failure))
        absent = confirm_absence(mcp, runtime, failure, kernel=kernel_missing)
        if absent and name == "job.status":
            mcp.auth.observe("colab_job_lost", details="reason=runtime_unavailable")
            return {**jobs.unavailable(data), "runtime_reclaimed": True}
        raise
    if kernel is not None:
        result["auxiliary_reference"] = kernel.name
    return result


def register(row, definition):
    fields(definition, ("schema_version", "id", "shape", "operations", "driver",
                        "endpoint", "credential", "dynamic_origin", "seats", "sessions"))
    binding = make_binding(row, definition, {"accept": "application/json, text/event-stream"},
                           session_header="mcp-session-id", model_in_body=False, dynamic_requests=True, mcp=True)
    seats = []
    for item in definition["seats"]:
        fields(item, ("id", "state", "selection", "upstream_model"))
        if (item["id"] not in lifecycle.SPECS
                or item["upstream_model"] != ".".join(lifecycle.SPECS[item["id"]])):
            raise ValueError("invalid Colab seat")
        seats.append(OperationSeat(**item))
    if {seat.id for seat in seats} != lifecycle.SPECS.keys():
        raise ValueError("missing Colab seat")
    contracts = {
        "colab.worker-" + name: Operation(PUBLIC_LIMIT, context, partial(validate_lifecycle, name),
                                          mutation=name in ("create", "delete"),
                                          error_details=WORKER_ERROR_DETAILS if name == "keepalive" else ERROR_DETAILS,
                                          exchange_error_details=EXCHANGE_DETAILS, response_limit_bytes=MCP_LIMIT, output_limit_bytes=PUBLIC_LIMIT)
        for name in LIFECYCLE
    }
    for name in USES:
        input_limit, response_limit, output_limit = {
            "upload": (UPLOAD_LIMIT, files.UPLOAD_BLOCK + files.HEADER_BYTES, PUBLIC_LIMIT),
            "download": (PUBLIC_LIMIT, files.DOWNLOAD_RESPONSE_LIMIT, TRANSFER_LIMIT),
            "job.status": (PUBLIC_LIMIT, jobs.LOG_CHUNK + jobs.JOB_ID_BYTES + 2 * files.RANGE_OVERLAP, PUBLIC_LIMIT),
        }.get(name, (PUBLIC_LIMIT, MCP_LIMIT, PUBLIC_LIMIT))
        for prefix, validator, allowance in (("colab.", validate_input, 0),
                                             ("colab.worker-", validate_worker, 4096)):
            contracts[prefix + name] = Operation(
                input_limit + allowance, partial(validator, name), partial(validate_result, name),
                mutation=name in MUTATIONS, staged_mutation=name in MUTATIONS,
                error_details=WORKER_ERROR_DETAILS if allowance else ERROR_DETAILS,
                exchange_error_details=EXCHANGE_DETAILS,
                response_limit_bytes=response_limit, output_limit_bytes=output_limit,
                binary_response=name in ("download", "upload", "job.status"),
            )
    return binding, contracts, ColabCodec, seats


PLUGIN = LanePlugin("colab", {"colab": register})
