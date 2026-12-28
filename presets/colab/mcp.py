"""Bounded MCP requests over the assignment's approved OAuth binding."""

from email.utils import parsedate_to_datetime
import json
import re
from threading import Event
from time import time
from urllib.parse import urlsplit

from lanes.api.worker_http import ResponseFailure
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import SESSION_VALUE
from portico.operation import OperationResult, object_bytes
from portico.public import read_json

LIMIT = 128 * 1024
VERSIONS = ("2025-03-26", "2025-06-18", "2025-11-25")
INITIALIZE = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": VERSIONS[0], "capabilities": {},
               "clientInfo": {"name": "portico-colab", "version": "1"}},
}
GRPC = (
    "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND",
    "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION",
    "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE", "DATA_LOSS",
    "UNAUTHENTICATED",
)
STATUS = re.compile(r"\b(?:" + "|".join(GRPC) + r")\b")
CAPACITY = re.compile(
    r"\b(?:no (?:available )?(?:gpus?|accelerators?|capacity)|"
    r"(?:insufficient|out of) (?:gpu |accelerator )?capacity|"
    r"capacity(?:_unavailable|[_ ]exhausted| is unavailable)|"
    r"(?:gpus?|accelerators?) (?:is |are )?(?:currently )?(?:unavailable|out of stock))\b", re.I,
)
ERROR_HINTS = (
    "capacity", "quota", "exhaust", "limit", "too many", "concurrent", "unavailable",
    "not available", "eligib", "permission", "precondition", "deadline", "already exists",
    "invalid", "not found", "billing", "compute unit", "subscription",
)
ERROR_SHAPE_KEYS = frozenset({
    "isError", "content", "structuredContent", "type", "text", "error", "code", "status",
    "message", "details", "reason", "metadata", "runtime", "runtimes", "runtimeSpec",
    "variant", "accelerator", "shape", "name", "connectionInfo", "url", "token",
})
USE_SHAPE_KEYS = ERROR_SHAPE_KEYS | {
    "result", "jsonrpc", "protocolVersion", "sessions", "session", "nextPageToken",
    "stdout", "stderr", "outputTruncated", "executionError", "truncated", "state",
    "job_id", "exit_code", "log_base64", "log_truncated", "next_offset", "eof",
    "next_index", "bytes_received", "complete", "data_base64", "total_bytes",
}
RESULT_ERRORS = (AttributeError, KeyError, TypeError, ValueError)
TOOLS = frozenset(("create_runtime", "get_runtime", "list_runtimes", "delete_runtime",
                   "list_runtime_specs", "list_sessions", "create_session", "delete_session",
                   "execute_code"))


PUBLIC_STAGES = {
    "initialize": "mcp_initialize", "initialized_notice": "mcp_initialize",
    "session_header": "mcp_initialize", "get_runtime": "connection",
    "list_sessions": "kernel_session_list", "create_session": "kernel_session_create",
    "execute_code": "execute_code", "exec_result": "execute_code",
    "kernel_helper": "kernel_helper", "proxy_upload": "proxy_put",
    "result_validation": "result_validation",
    **{name: "runtime_management" for name in
       ("create_runtime", "delete_runtime", "list_runtimes", "list_runtime_specs",
        "resource_rows", "page_token")},
}
DETAIL_SCHEMA = {
    "stage": frozenset(PUBLIC_STAGES.values()) | {"proxy_get", "worker_exchange", "kernel_warmup"},
    "kind": ("http_error", "tool_failure", "unexpected_result", "timeout", "rate_limited",
             "runtime_unavailable", "transport_error", "reflection", "limit"),
    "http_status": range(100, 600),
    "retryable": bool,
    "runtime": ("present", "absent", "unknown"),
}
ERROR_DETAILS = dict.fromkeys((ErrorCode.UPSTREAM_FAILURE, ErrorCode.OUTCOME_UNKNOWN,
                               ErrorCode.REQUEST_TIMEOUT, ErrorCode.RATE_LIMITED, ErrorCode.UNAUTHORIZED), DETAIL_SCHEMA)
EXCHANGE_DETAILS = {
    code: {"stage": "worker_exchange", "runtime": "unknown",
           "kind": "timeout" if code == ErrorCode.REQUEST_TIMEOUT else "transport_error",
           "retryable": code == ErrorCode.REQUEST_TIMEOUT}
    for code in (ErrorCode.REQUEST_TIMEOUT, ErrorCode.OUTCOME_UNKNOWN, ErrorCode.UPSTREAM_FAILURE)
}


def runtime_absent(failure):
    return (failure.status == 404
            or isinstance(failure, ToolFailure) and failure.not_found)



RETRY_TEXT = re.compile(r"\b(?:please )?retry (?:after |in )([0-9]{1,10}(?:\.[0-9]{1,9})?)\s*(?:seconds?\b|s\b)", re.I)
RETRY_DURATION = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,9})?s")


def retry_delay(value, depth=0):
    if depth > 8:
        return None
    if type(value) is dict:
        duration = value.get("retryDelay")
        if (value.get("@type") == "type.googleapis.com/google.rpc.RetryInfo"
                and isinstance(duration, str) and RETRY_DURATION.fullmatch(duration)):
            return float(duration[:-1])
        children = value.values()
    elif type(value) is list:
        children = value
    elif type(value) is str:
        match = RETRY_TEXT.search(value)
        if match:
            return float(match[1])
        if value.startswith("{"):
            try:
                return retry_delay(read_json(value.encode()), depth + 1)
            except (ValueError, RecursionError):
                pass
        return None
    else:
        return None
    for child in children:
        delay = retry_delay(child, depth + 1)
        if delay is not None:
            return delay
    return None


class ToolFailure(ProviderFailure):
    def __init__(self, details, http_status):
        text = json.dumps(details, ensure_ascii=False)
        self.grpc = grpc_status(details)
        # Free-form error text can mention NOT_FOUND after code has run.
        structured = details.get("structuredContent", details) if type(details) is dict else None
        if type(structured) is dict:
            structured = structured.get("error", structured)
        self.not_found = (http_status in (200, 404) and type(structured) is dict
                          and (structured.get("status") == "NOT_FOUND"
                               or type(structured.get("code")) is int and structured["code"] == 5))
        self.hints = result_hints(details)
        self.retry_delay = retry_delay(details)
        self.capacity = self.grpc == "FAILED_PRECONDITION" and CAPACITY.search(text) is not None
        code = ErrorCode.UPSTREAM_FAILURE
        if self.grpc == "RESOURCE_EXHAUSTED" or http_status == 429:
            code = ErrorCode.RATE_LIMITED
        elif self.grpc == "DEADLINE_EXCEEDED" or http_status == 504:
            code = ErrorCode.REQUEST_TIMEOUT
        elif self.grpc in {"UNAUTHENTICATED", "PERMISSION_DENIED"} or http_status in {401, 403}:
            code = ErrorCode.UNAUTHORIZED
        super().__init__(code, http_status)


def error_hints(text):
    return tuple(hint.replace(" ", "_") for hint in ERROR_HINTS if hint in text)


def result_hints(value):
    hints = set()
    pending = [value]
    while pending:
        value = pending.pop()
        if type(value) is str:
            hints.update(error_hints(value.lower()))
        elif type(value) is dict:
            pending.extend(value.values())
        elif type(value) is list:
            pending.extend(value)
    return sorted(hints)


def grpc_status(value, depth=0):
    if depth > 5:
        return None
    if type(value) is dict:
        status = value.get("status")
        if type(status) is str and status in GRPC:
            return status
        code = value.get("code")
        if type(code) is int and 1 <= code <= len(GRPC):
            return GRPC[code - 1]
        for key in ("error", "structuredContent", "result", "content", "message", "text"):
            candidate = grpc_status(value.get(key), depth + 1)
            if candidate is not None:
                return candidate
    elif type(value) is list:
        for item in value[:64]:
            candidate = grpc_status(item, depth + 1)
            if candidate is not None:
                return candidate
    elif type(value) is str:
        match = STATUS.search(value)
        if match:
            return match[0]
        if value.startswith("{"):
            try:
                return grpc_status(read_json(value.encode()), depth + 1)
            except (ValueError, RecursionError):
                pass
    return None


class Receipt:
    def __init__(self, identifier=None):
        self.identifier = identifier
        self.stage = None
        self.reset()

    def reset(self):
        self.lines = []
        self.events = 0
        self.status = 0
        self.result = None
        self.kind = None
        self.headers = None

    def __call__(self, status, headers):
        self.status, self.headers = status, headers

    def header(self, name):
        if self.headers is None:
            return None
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise ValueError("duplicate response header")
        return values[0] if values else None

    def retry_after(self):
        try:
            header = self.header("Retry-After")
            if header is None:
                return None
            header = header.strip()
            if re.fullmatch(r"[0-9]+", header):
                return float(header)
            return max(0, parsedate_to_datetime(header).timestamp() - time())
        except (ValueError, OverflowError, OSError):
            return None

    @property
    def event_line(self):
        return self._event_line if self.identifier is not None else None

    def _event_line(self, line):
        if line.startswith(b"data:"):
            self.lines.append(line[5:].strip(b" \r\n"))
        elif not line.strip() and self.lines:
            self.events += 1
            if self.events > 64:
                raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
            try:
                value = read_json(b"\n".join(self.lines))
            except (ValueError, RecursionError):
                self.kind = "unexpected_result"
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None
            self.lines.clear()
            return (type(value) is dict and type(value.get("id")) is int
                    and value["id"] == self.identifier)
        return False

    def envelope(self, body, identifier):
        media = (self.header("Content-Type") or "application/json").split(";", 1)[0].strip().lower()
        if media == "text/event-stream":
            values = event_objects(body)
        elif media == "application/json" or self.status not in range(200, 300):
            try:
                values = [read_json(body)]
            except ValueError:
                if self.status not in range(200, 300):
                    raise ToolFailure(body.decode("utf-8", errors="replace"), self.status) from None
                raise
        else:
            raise ValueError("invalid MCP media type")
        matches = [value for value in values if type(value) is dict and value.get("id") == identifier
                   and type(value.get("id")) is int]
        if self.status not in range(200, 300):
            root = matches[0] if len(matches) == 1 else values[0] if len(values) == 1 else {}
            details = root.get("error", root) if type(root) is dict else root
            raise ToolFailure(details, self.status)
        if len(matches) != 1:
            self.result = values[0] if len(values) == 1 else None
            raise ValueError("invalid MCP response ID")
        root = matches[0]
        self.result = root
        if root.get("jsonrpc") != "2.0" or ("error" in root) == ("result" in root):
            raise ValueError("invalid MCP envelope")
        if "error" in root:
            raise ToolFailure(root["error"], self.status)
        self.result = root["result"]
        if type(self.result) is not dict:
            raise ValueError("invalid MCP result")
        return values, root["result"]


def event_objects(body):
    events, lines = [], []
    for line in body.splitlines() + [b""]:
        if line.startswith(b"data:"):
            lines.append(line[5:].removeprefix(b" "))
        elif not line and lines:
            if len(events) == 64:
                raise ValueError("too many MCP events")
            events.append(read_json(b"\n".join(lines)))
            lines.clear()
    return events


def payload(result, status):
    if type(result.get("isError", False)) is not bool:
        raise ValueError("invalid tool error flag")
    if result.get("isError"):
        raise ToolFailure(result, status)
    value = result.get("structuredContent")
    if value is None:
        content = result.get("content")
        if content == []:
            value = {}
        elif type(content) is list and content and content[0].get("type") == "text":
            value = read_json(content[0]["text"].encode())
    if type(value) is not dict:
        raise ValueError("invalid tool payload")
    if "error" in value:
        raise ToolFailure(value["error"], status)
    return value


class UseDiagnostics:
    def __init__(self, auth, operation):
        self.auth, self.operation = auth, operation
        self.receipt = None
        self.runtime = "unknown"
        self.kernel_executed = False
        self.kernel_missing = False
        self.warmup_attempts = 0

    def worker_details(self):
        return {key: True for key in ("kernel_executed", "kernel_missing") if getattr(self, key)}

    def record(self, failure):
        receipt = self.receipt
        stage = receipt.stage if receipt is not None else "none"
        status = receipt.status if receipt is not None else None
        result = receipt.result if receipt is not None else None
        grpc, hints, shape = None, (), ""
        # Some mutating exchanges translate a rejection to outcome_unknown.
        reason = failure
        while isinstance(reason.__cause__, ProviderFailure):
            reason = reason.__cause__
        if isinstance(reason, ToolFailure):
            kind, grpc, status, hints = "tool_failure", reason.grpc, reason.status, reason.hints
        elif isinstance(reason, ResponseFailure):
            kind = reason.kind
        elif receipt is not None and receipt.kind is not None:
            kind = receipt.kind
        elif isinstance(reason, RESULT_ERRORS + (IndexError, RecursionError)):
            kind = "unexpected_result"
        elif reason.code == ErrorCode.RESPONSE_TOO_LARGE:
            kind = "limit"
        elif reason.code in (ErrorCode.UPSTREAM_FAILURE, ErrorCode.OUTCOME_UNKNOWN,
                             ErrorCode.REQUEST_TIMEOUT, ErrorCode.PROTOCOL_UNSUPPORTED, ErrorCode.RATE_LIMITED,
                             ErrorCode.UNAUTHORIZED):
            kind = reason.code.value
        else:
            return
        if kind == "unexpected_result":
            grpc, hints = grpc_status(result), result_hints(result)
            keys = sorted(USE_SHAPE_KEYS.intersection(result)) if type(result) is dict else []
            shape = " keys=" + (",".join(keys) or "none")
        if not status and isinstance(reason, ProviderFailure):
            status = reason.status
        if type(status) is not int or not 100 <= status <= 599:
            status = "none"
        self.auth.observe(
            "colab_use_failure",
            details=f"operation={self.operation} kind={kind} grpc={grpc or 'none'} "
                    f"http_status={status} stage={stage} hints={','.join(hints) or 'none'}{shape}",
        )
        public_code = failure.code if isinstance(failure, ProviderFailure) else ErrorCode.UPSTREAM_FAILURE
        if (public_code not in ERROR_DETAILS
                or public_code == ErrorCode.UNAUTHORIZED and self.runtime != "absent"):
            return None
        public_stage = PUBLIC_STAGES.get(stage)
        if public_stage is None:
            public_stage = "proxy_get" if stage.startswith(("proxy_", "upload_", "job_")) else "worker_exchange"
        runtime = self.runtime
        if public_stage == "connection" and isinstance(reason, ProviderFailure) and runtime_absent(reason):
            runtime = "absent"
        if public_code == ErrorCode.RATE_LIMITED:
            public_kind = "rate_limited"
        elif runtime == "absent" or kind == "runtime_unavailable":
            public_kind = "runtime_unavailable"
        elif public_code == ErrorCode.REQUEST_TIMEOUT or (
                isinstance(reason, ProviderFailure) and reason.code == ErrorCode.REQUEST_TIMEOUT):
            public_kind = "timeout"
        elif kind == "tool_failure" and type(status) is int and status >= 400 and grpc is None:
            public_kind = "http_error"
        elif kind in DETAIL_SCHEMA["kind"]:
            public_kind = kind
        else:
            public_kind = "http_error" if type(status) is int and status >= 400 else "transport_error"
        retryable = runtime != "absent" and (
            public_stage in ("kernel_session_list", "kernel_session_create")
            or public_code != ErrorCode.OUTCOME_UNKNOWN and (
                public_code in (ErrorCode.RATE_LIMITED, ErrorCode.REQUEST_TIMEOUT)
                or public_kind == "runtime_unavailable"
                or public_stage in ("mcp_initialize", "connection", "proxy_get")
                and (public_kind == "transport_error" or type(status) is int and status >= 500)
                or self.operation in ("download", "job.status", "status")
                and (public_kind == "transport_error" or grpc in ("UNAVAILABLE", "ABORTED")
                     or type(status) is int and status >= 500)
            )
        )
        return {"stage": public_stage, "kind": public_kind, "runtime": runtime,
                "retryable": retryable, **({"http_status": status} if type(status) is int else {})}



class Mcp:
    def __init__(self, auth, parent, deadline, diagnostics=None, *, rate_limit_attempts=4):
        self.auth, self.parent, self.deadline = auth, parent, deadline
        self.number = 1
        self.headers = []
        self.last_status = None
        self.diagnostics = diagnostics
        self.rate_limit_attempts = rate_limit_attempts
        receipt = self.new_receipt("initialize", 1)

        def initialized(body):
            _, result = receipt.envelope(body, 1)
            return OperationResult({"version": result["protocolVersion"]}, {})

        version = self.exchange(parent, initialized, receipt).result["version"]
        if version not in VERSIONS:
            raise ProviderFailure(ErrorCode.PROTOCOL_UNSUPPORTED)
        self.headers.append(("mcp-protocol-version", version))
        try:
            session = receipt.header("Mcp-Session-Id")
            if session is not None:
                auth.check_operation_result(OperationResult({"session": session}, {}))
                if not SESSION_VALUE.fullmatch(session):
                    raise ValueError()
                auth.add_response_secret(session)
                self.headers.append(("mcp-session-id", session))
        except ValueError:
            receipt.stage = "session_header"
            raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "unexpected_result") from None
        notice = self.request("notifications/initialized")
        receipt = self.new_receipt("initialized_notice")

        def notified(body):
            if receipt.status not in (200, 202, 204):
                raise ToolFailure(body.decode("utf-8", errors="replace"), receipt.status)
            return OperationResult({}, {})

        self.exchange(notice, notified, receipt)

    def new_receipt(self, stage, identifier=None):
        receipt = Receipt(identifier)
        receipt.stage = stage
        if self.diagnostics is not None:
            self.diagnostics.receipt = receipt
        return receipt

    def use_stage(self, stage):
        if self.diagnostics is not None:
            self.diagnostics.receipt.stage = stage

    def exchange(self, request, decode, receipt, mutation=False, *, attempts=4):
        return self.retry(receipt, lambda: self.auth.exchange_mcp(
            request, decode, receipt=receipt, deadline=self.deadline, mutation=mutation), attempts=attempts)

    def retry(self, receipt, exchange, *, attempts=4):
        attempts = min(attempts, self.rate_limit_attempts)
        for attempt in range(attempts):
            receipt.reset()
            try:
                return exchange()
            except ProviderFailure as failure:
                if failure.code == ErrorCode.RATE_LIMITED:
                    rejection = failure
                elif receipt.status == 429 or failure.status == 429:
                    rejection = ToolFailure({}, 429)
                else:
                    raise
                delay = receipt.retry_after()
                if delay is None:
                    delay = getattr(rejection, "retry_delay", None)
                if delay is None:
                    delay = 2 ** (attempt + 1)
                if attempt + 1 == attempts or not self.wait_for_retry(delay, rate_limit_attempt=attempt + 1):
                    raise rejection from None

    def wait_for_retry(self, delay, *, rate_limit_attempt=None):
        wake = Event()
        try:
            with self.deadline.interrupt_with(wake.set):
                if delay >= self.deadline.remaining():
                    return False
                if rate_limit_attempt is not None:
                    self.auth.observe("colab_rate_limited_retry",
                                      details=f"attempt={rate_limit_attempt} wait_ms={round(delay * 1000)}")
                wake.wait(delay)
            self.deadline.remaining()
        except ProviderFailure:
            return False
        return True

    def request(self, method, params=None):
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            self.number += 1
            body.update(id=self.number, params=params)
        return self.auth.mcp_request(self.parent, object_bytes(body), self.headers)

    def tool_request(self, name, arguments):
        if name not in TOOLS:
            raise ValueError("unregistered Colab tool")
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def record_create_failure(self, *, failure=None, result=None, capacity=False):
        if failure is not None:
            kind, grpc, status = "tool_failure", failure.grpc, failure.status
            hints = failure.hints
            shape = ""
        else:
            kind, grpc = "unexpected_result", grpc_status(result)
            status = self.last_status
            hints = result_hints(result)
            keys = sorted(ERROR_SHAPE_KEYS.intersection(result)) if type(result) is dict else []
            shape = " keys=" + (",".join(keys) or "none")
        details = (f"kind={kind} grpc={grpc or 'none'} http_status={status or 'none'} "
                   f"capacity={str(capacity).lower()} "
                   f"hints={','.join(hints) or 'none'}{shape}")
        self.auth.observe("colab_create_failure", details=details)

    def call(self, tool, *, mutation=False, attempts=4, **arguments):
        self.last_status = None
        request = self.tool_request(tool, arguments)
        identifier = self.number
        receipt = self.new_receipt(tool, identifier)

        def decode(body):
            self.last_status = receipt.status or None
            try:
                _, result = receipt.envelope(body, identifier)
                value = payload(result, receipt.status)
                receipt.result = value
                return OperationResult(value, {})
            except RESULT_ERRORS + (IndexError, RecursionError):
                if tool == "create_runtime":
                    unexpected = receipt.result
                    if unexpected is None:
                        unexpected = body.decode("utf-8", errors="replace")
                    self.record_create_failure(result=unexpected)
                raise

        result = self.exchange(request, decode, receipt, mutation, attempts=attempts).result
        if tool == "execute_code" and self.diagnostics is not None:
            self.diagnostics.kernel_executed = True
        return result

    def connection(self, name, *, optional=False):
        request = self.tool_request("get_runtime", {"name": name})
        identifier = self.number
        receipt = self.new_receipt("get_runtime", identifier)

        def parse(body):
            envelopes, result = receipt.envelope(body, identifier)
            value = payload(result, receipt.status)
            receipt.result = value
            runtime = value.get("runtime", value)
            if runtime["name"] != name:
                raise ValueError("unexpected runtime name")
            if self.diagnostics is not None:
                self.diagnostics.runtime = "present"
            if "connectionInfo" not in runtime:
                self.auth.check_operation_result(OperationResult({"wire": envelopes}, {}))
                if optional:
                    raise NoConnection()
                raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "runtime_unavailable")
            info = runtime["connectionInfo"]
            if urlsplit(info["url"]).path not in ("", "/"):
                raise ValueError("invalid Colab proxy base")
            # Structured content is authoritative. Some servers also encode it
            # as a text item. Remove only identical connection token fields.
            for item in result.get("content", []):
                if type(item) is not dict or item.get("type") != "text":
                    continue
                try:
                    duplicate = read_json(item["text"].encode())
                except (KeyError, TypeError, ValueError):
                    continue
                if duplicate == value and duplicate is not value:
                    copy = duplicate.get("runtime", duplicate)["connectionInfo"]
                    copy.pop("token")
                    item["text"] = object_bytes(duplicate).decode()
            if result.get("structuredContent") is None:
                # The text payload was parsed independently of the envelope.
                result["content"][0]["text"] = object_bytes(value).decode()
                copied = json.loads(result["content"][0]["text"])
                copied.get("runtime", copied)["connectionInfo"].pop("token")
                result["content"][0]["text"] = object_bytes(copied).decode()
            return {"connection": info, "wire": envelopes}

        # The selected connection object aliases the structured payload, so
        # removing its token also removes it from the reflection check there.
        return self.retry(receipt, lambda: self.auth.acquire_origin(
            request, object_path=("connection",), url_key="url",
            header_fields={"x-colab-runtime-proxy-token": "token"},
            parse=parse, receipt=receipt, response_limit=LIMIT, deadline=self.deadline,
            error_statuses=(400, 401, 403, 404, 429, 503, 504),
        ))

    def resources(self, tool, field, *, max_pages=8, **arguments):
        seen = set()
        for _ in range(max_pages):
            value = self.call(tool, **arguments)
            rows = value.get(field, [] if value.keys() <= {"nextPageToken"} else None)
            if type(rows) is not list or any(type(row) is not dict for row in rows):
                self.use_stage(tool if tool == "list_sessions" else "resource_rows")
                raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "unexpected_result")
            yield from rows
            token = value.get("nextPageToken", "")
            if token == "":
                return
            if type(token) is not str or not 0 < len(token) <= 2048 or token in seen:
                self.use_stage(tool if tool == "list_sessions" else "page_token")
                raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "unexpected_result")
            seen.add(token)
            arguments = {**arguments, "pageToken": token}
        raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)


class NoConnection(Exception):
    """A runtime can be present before it has connection metadata."""
