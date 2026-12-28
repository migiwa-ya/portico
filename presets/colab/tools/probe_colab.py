#!/usr/bin/env python3
"""Probe Colab with a desktop OAuth client and print redacted JSON lines."""

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from ipaddress import ip_address
import json
import math
import os
from queue import Empty, Queue
import re
import secrets
import signal
import ssl
import stat
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


# This standalone probe uses urllib's own TLS contexts.
if sys.platform in ("linux", "darwin"):
    os.environ.pop("SSLKEYLOGFILE", None)


AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
MCP_URL = "https://colaboratory.googleapis.com/mcp"
SCOPE = "https://www.googleapis.com/auth/colaboratory"
PROTOCOL = "2025-03-26"
OAUTH_TIMEOUT = 300
CREATE_ATTEMPTS = 3
MAX_RUNTIME_LIST_PAGES = 10
HTTP_TIMEOUT = 120
MAX_ERROR_BODY = 4 * 1024
MAX_BODY = 4 * 1024 * 1024
MAX_SCHEMA_BYTES = 32 * 1024
MAX_SHAPE_BYTES = 16 * 1024
MAX_SHAPE_DEPTH = 8
MAX_SHAPE_KEYS = 24
MAX_SHAPE_KEY_LENGTH = 128
TOOL_ARGS = {
    "get_subscription": (),
    "list_runtime_specs": (),
    "create_runtime": ("runtime", "requestId"),
    "get_runtime": ("name",),
    "delete_runtime": ("name",),
    "list_runtimes": (),
    "create_session": ("parent",),
    "execute_code": ("session", "code", "executionId"),
    "list_sessions": ("parent",),
    "delete_session": ("name",),
}
ARG_NAMES = {key for args in TOOL_ARGS.values() for key in args} | {"allowMissing", "runtimeId", "sessionId"}
VARIANTS = {"VARIANT_UNSPECIFIED", "VARIANT_CPU", "VARIANT_GPU", "VARIANT_TPU"}
SHAPES = {"SHAPE_UNSPECIFIED", "SHAPE_STANDARD", "SHAPE_HIGHMEM", "SHAPE_HIGH_MEMORY"}
ACCELERATORS = {
    "ACCELERATOR_UNSPECIFIED", "CPU", "NONE", "T4", "L4", "A100", "A100_40GB",
    "A100_80GB", "V100", "P100", "H100", "H200", "TPU_V2", "TPU_V5E", "TPU_V6E",
}
ENUM_PATTERN = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
ALPHABETIC_HOST_LABEL = re.compile(r"[a-z]{1,63}")
# gRPC status codes 1–16, in numeric order.
GRPC_CODES = (
    "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND",
    "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION",
    "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE",
    "DATA_LOSS", "UNAUTHENTICATED",
)
STATUS_PATTERN = re.compile(r"\b(?:" + "|".join(GRPC_CODES) + r")\b")
ERROR_HINTS = (
    "capacity", "quota", "exhaust", "limit", "too many", "concurrent", "unavailable",
    "not available", "eligib", "permission", "precondition", "deadline", "already exists",
    "invalid", "not found", "billing", "compute unit", "subscription",
)
ERROR_SHAPE_KEYS = {
    "isError", "content", "structuredContent", "type", "text", "error", "code", "status",
    "message", "details", "reason", "metadata", "runtime", "runtimes", "runtimeSpec",
    "variant", "accelerator", "shape", "name", "connectionInfo", "url", "token",
}
ERROR_SHAPE_VALUES = VARIANTS | ACCELERATORS | SHAPES | set(GRPC_CODES)
RUNTIME_NAME = re.compile(r"runtimes/[^/\s?#]+")
SESSION_NAME = re.compile(r"runtimes/[^/\s?#]+/sessions/[^/\s?#]+")

PORTICO_RUNTIME = r"runtimes/ptc-[0-9a-f]{12}-[0-9a-f]{32}"
REDACTED = "[redacted]"
SENSITIVE_TEXT = re.compile(
    r"(?P<runtime>" + PORTICO_RUNTIME + r")(?![a-zA-Z0-9_/-])"
    r"""|runtimes/[^\s/"'?#,;}\]]+"""
    r"|(?<![\w.!#$%&'*+/=?^_`{|}~-])[\w.!#$%&'*+/=?^_`{|}~-]+@[\w-]+(?:\.[\w-]+)*"
    r"|(?i:\bBearer)[ \t]+[a-zA-Z0-9._~+/-]+"
    r"|(?:ya29\.|1//|GOCSPX-)[a-zA-Z0-9._~+/-]+"
    r"|[a-zA-Z0-9]{24,}={0,2}"
)
SENSITIVE_FIELD = re.compile(
    r"(?:^|[_-])(?:tokens?|secrets?|password|authorization|credentials?|api[_-]?key|"
    r"private[_-]?key|email(?:[_-]?address)?|client[_-]?id)$", re.IGNORECASE
)
SENSITIVE_ASSIGNMENT = re.compile(
    r"""(?i)(?<![\w-])(["']?(?:[\w-]*(?:token|secret|password|credential|authorization)|"""
    r"""api[_-]?key|private[_-]?key|client[_-]?id)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|(?:Bearer\s+)?[^\s,;}\]]+)"""
)


class ProbeError(Exception):
    """A failure with a locally generated classification."""


class UpstreamError(ProbeError):
    def __init__(self, status, body):
        super().__init__(status)
        self.body = body


class ToolError(UpstreamError):
    def __init__(self, result):
        content = result.get("content")
        pending = [result.get("structuredContent")]
        if isinstance(content, list):
            pending.extend(item.get("text") for item in content if isinstance(item, dict))
        status = None
        hints = set()
        while pending:
            value = pending.pop()
            if isinstance(value, str):
                if status is None:
                    match = STATUS_PATTERN.search(value)
                    if match:
                        status = match.group()
                lower = value.lower()
                hints.update(hint for hint in ERROR_HINTS if hint in lower)
            elif isinstance(value, dict):
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
        super().__init__(status or "tool_error", result)
        self.diagnostics = {
            "shape": response_shape(result, redact=True),
            "error_hints": [hint for hint in ERROR_HINTS if hint in hints],
        }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def classify(error):
    if isinstance(error, ProbeError):
        return error.args[0]
    if isinstance(error, HTTPError):
        return "http_" + str(error.code) if 300 <= error.code <= 599 else "http_error"
    if isinstance(error, URLError) and isinstance(error.reason, ssl.SSLCertVerificationError):
        return "tls_verify_failed"
    if isinstance(error, (TimeoutError, URLError, OSError)):
        return "io_error"
    if isinstance(error, (KeyboardInterrupt, SystemExit)):
        return "interrupted"
    return "unexpected_error"


def failure_fields(error, **diagnostics):
    if isinstance(error, ToolError):
        diagnostics.update(error.diagnostics)
    return dict(error_type=classify(error), **diagnostics)


def redact_diagnostic(value, credentials):
    def redact_text(value):
        value = SENSITIVE_ASSIGNMENT.sub(lambda match: match[1] + REDACTED, value)
        value = SENSITIVE_TEXT.sub(lambda match: match["runtime"] or REDACTED, value)
        for secret in credentials:
            value = value.replace(secret, REDACTED)
        return value

    if isinstance(value, dict):
        fields = {}
        for key, child in value.items():
            field = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
            safe_key = redact_text(key)
            # Preserve fields even when multiple sensitive keys redact to the same label.
            while safe_key in fields:
                safe_key += "#"
            fields[safe_key] = (REDACTED if SENSITIVE_FIELD.search(field) and child is not None
                                else redact_diagnostic(child, credentials))
        return fields
    if isinstance(value, list):
        return [redact_diagnostic(item, credentials) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def diagnostic_text(text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return text


def diagnostic_error_fields(error, credentials):
    fields = failure_fields(error)
    if isinstance(error, UpstreamError):
        body = error.body
        if isinstance(error, ToolError):
            # Decode JSON embedded in MCP text so credential fields are redacted recursively.
            content = body.get("content")
            if isinstance(content, list):
                body = {**body, "content": [
                    {**item, "text": diagnostic_text(item["text"])}
                    if isinstance(item, dict) and isinstance(item.get("text"), str) else item
                    for item in content
                ]}
        safe_body = redact_diagnostic(body, credentials)
        text = safe_body if isinstance(safe_body, str) else json.dumps(safe_body, ensure_ascii=False)
        encoded = text.encode("utf-8", errors="backslashreplace")
        fields.update(error_body=encoded[:MAX_ERROR_BODY].decode("utf-8", errors="ignore"),
                      error_body_truncated=len(encoded) > MAX_ERROR_BODY)
    return fields


def emit(stage, result, **fields):
    print(json.dumps(dict(stage=stage, result=result, **fields)), flush=True)


def read_private_file(path, error_type):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
                raise ProbeError(error_type)
            data = source.read(MAX_BODY + 1)
        if len(data) > MAX_BODY:
            raise ProbeError(error_type)
        return data
    except OSError:
        raise ProbeError(error_type) from None


def read_client(path):
    try:
        client = json.loads(read_private_file(path, "client_file_invalid"))["installed"]
        if client["token_uri"] != TOKEN_URL:
            raise ProbeError("token_endpoint_invalid")
        credentials = {key: client[key] for key in ("client_id", "client_secret")}
        if any(not isinstance(value, str) or not value for value in credentials.values()):
            raise ProbeError("client_file_invalid")
        return credentials
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProbeError("client_file_invalid") from None


def read_refresh_token(path):
    error_type = "refresh_token_file_invalid"
    try:
        token = read_private_file(path, error_type).decode("utf-8").rstrip("\r\n")
    except UnicodeError:
        raise ProbeError(error_type) from None
    if not token or any(char.isspace() or not char.isprintable() for char in token):
        raise ProbeError(error_type)
    return token


def save_refresh_token(path, token):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as target:
        os.fchmod(target.fileno(), 0o600)
        target.write(token + "\n")


def required_text(obj, key):
    value = obj.get(key)
    if not isinstance(value, str) or not value:
        raise ProbeError("response_invalid")
    return value


def parse_callback(url, redirect, state, pasted=False):
    try:
        callback = urlsplit(url)
        target = urlsplit(redirect)
        expected = (target.scheme, target.netloc, "/") if pasted else ("", "", "/")
        if (callback.scheme, callback.netloc, callback.path) != expected:
            raise ProbeError("callback_invalid")
        query = parse_qs(callback.query, keep_blank_values=True)
    except ValueError:
        raise ProbeError("callback_invalid") from None
    states = query.get("state", [])
    if len(states) != 1 or not secrets.compare_digest(states[0].encode(), state.encode()):
        raise ProbeError("state_mismatch")
    if "error" in query:
        raise ProbeError("oauth_denied")
    codes = query.get("code", [])
    if len(codes) != 1 or not codes[0]:
        raise ProbeError("callback_invalid")
    return codes[0]


class CallbackHandler(BaseHTTPRequestHandler):
    def handle(self):
        self.connection.settimeout(3)
        super().handle()

    def do_GET(self):
        body = b"<html><body>Return to the terminal to see the probe result.</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        finally:
            self.server.callbacks.put((self.path, False))

    def send_error(self, code, message=None, explain=None):
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.end_headers()
        self.close_connection = True

    def log_message(self, *_args):
        pass


class CallbackServer(HTTPServer):
    def handle_request(self):
        try:
            super().handle_request()
        except OSError:
            # The paste path can close the listener while it is waiting.
            pass

    def handle_error(self, *_args):
        pass


PASTE_PROGRAM = """
from getpass import GetPassWarning, getpass
import json
import warnings

warnings.simplefilter("error", GetPassWarning)
try:
    print(json.dumps(getpass("Paste the redirect URL here if using another browser: ")))
except (Exception, KeyboardInterrupt):
    pass
"""


def read_paste(process, callbacks):
    try:
        line = process.stdout.readline()
        if line:
            callbacks.put((json.loads(line), True))
    except (ValueError, OSError):
        pass


def authorize(client, port, check_stop):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(32)
    with CallbackServer(("127.0.0.1", port), CallbackHandler) as server:
        server.callbacks = Queue()
        server.timeout = OAUTH_TIMEOUT
        redirect = "http://127.0.0.1:{}/".format(server.server_port)
        query = urlencode({
            "client_id": client["client_id"], "redirect_uri": redirect,
            "response_type": "code", "scope": SCOPE, "access_type": "offline",
            "prompt": "consent", "state": state, "code_challenge_method": "S256",
            "code_challenge": challenge.decode().rstrip("="),
        })
        print(AUTH_URL + "?" + query, file=sys.stderr, flush=True)
        Thread(target=server.handle_request, daemon=True).start()
        with paste_reader(server.callbacks):
            deadline = monotonic() + OAUTH_TIMEOUT
            while monotonic() < deadline:
                check_stop()
                try:
                    url, pasted = server.callbacks.get(timeout=0.2)
                except Empty:
                    continue
                return parse_callback(url, redirect, state, pasted), redirect, verifier
    raise ProbeError("oauth_timeout")


@contextmanager
def paste_reader(callbacks):
    # Reap the getpass process before restoring echo when the browser wins.
    import termios

    try:
        tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        yield
        return
    try:
        attributes = termios.tcgetattr(tty)
        with subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", PASTE_PROGRAM],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=False,
        ) as process:
            reader = Thread(target=read_paste, args=(process, callbacks), daemon=True)
            reader.start()
            try:
                yield
            finally:
                process.kill()
                process.wait()
                reader.join()
                termios.tcsetattr(tty, termios.TCSANOW, attributes)
    finally:
        os.close(tty)


def read_json(response):
    body = response.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ProbeError("response_invalid")
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ProbeError("response_invalid")
    return value


def token_request(opener, client, **form):
    request = Request(TOKEN_URL, data=urlencode({**client, **form}).encode(),
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    with opener.open(request, timeout=HTTP_TIMEOUT) as response:
        return read_json(response)


def matching_response(response, request_id):
    if response.headers.get_content_type() != "text/event-stream":
        value = read_json(response)
        if value.get("id") == request_id:
            return value
        raise ProbeError("response_invalid")

    size = 0
    data = []
    while True:
        line = response.readline(MAX_BODY + 1)
        size += len(line)
        if size > MAX_BODY:
            break
        if line.startswith(b"data:"):
            data.append(line[5:].strip())
        elif not line.strip() and data:
            value = json.loads(b"\n".join(data))
            if isinstance(value, dict) and value.get("id") == request_id:
                return value
            data.clear()
        if not line:
            break
    raise ProbeError("response_invalid")


def upstream_status(value, default):
    # Only emit enumerated codes, including when a tool puts the status in text.
    code = value.get("code") if isinstance(value, dict) else None
    if type(code) is int and 1 <= code <= len(GRPC_CODES):
        return GRPC_CODES[code - 1]
    match = STATUS_PATTERN.search(json.dumps(value))
    return match.group() if match else default


def is_enum(value):
    return isinstance(value, str) and ENUM_PATTERN.fullmatch(value) is not None


def bounded_schema(schema):
    try:
        if len(json.dumps(schema)) <= MAX_SCHEMA_BYTES:
            return schema
    except RecursionError:
        pass
    return {"truncated": True}


def response_shape(result, *, redact=False):
    remaining = MAX_SHAPE_BYTES

    def describe(value, depth, *, content=False, text_item=False):
        nonlocal remaining
        if depth >= MAX_SHAPE_DEPTH or remaining <= 0:
            return {"truncated": True}
        remaining -= 32
        if isinstance(value, dict):
            fields = {}
            for index, (key, child) in enumerate(value.items()):
                if index == MAX_SHAPE_KEYS or remaining <= 0:
                    break
                if len(key) > MAX_SHAPE_KEY_LENGTH or (redact and key not in ERROR_SHAPE_KEYS):
                    continue
                remaining -= len(json.dumps(key))
                if text_item and value.get("type") == "text" and key == "text" and isinstance(child, str):
                    try:
                        parsed = json.loads(child)
                    except (ValueError, RecursionError):
                        fields[key] = "str"
                    else:
                        fields[key] = describe(parsed, depth + 1)
                else:
                    fields[key] = describe(child, depth + 1, content=depth == 0 and key == "content")
            if len(fields) < len(value) and "truncated" not in fields:
                fields["truncated"] = True
            return fields
        if isinstance(value, list):
            shape = {"length": len(value), "items": [
                describe(item, depth + 1, text_item=content) for item in value[:3]
            ]}
            key_sets = {frozenset(item) for item in value if isinstance(item, dict)}
            keys = set().union(*key_sets)
            shape["key_sets"] = len(key_sets)
            names = []
            for key in sorted(keys):
                if len(key) > MAX_SHAPE_KEY_LENGTH or (redact and key not in ERROR_SHAPE_KEYS):
                    continue
                cost = len(json.dumps(key)) + 2
                if len(names) == MAX_SHAPE_KEYS or remaining < cost:
                    break
                names.append(key)
                remaining -= cost
            shape["keys_union"] = names
            if len(names) < len(keys):
                shape["truncated"] = True
            return shape
        if isinstance(value, str):
            if is_enum(value) and (not redact or value in ERROR_SHAPE_VALUES):
                remaining -= len(value)
                return value
            return "str"
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "bool"
        return "num"

    shape = describe(result, 0)
    return shape if len(json.dumps(shape)) <= MAX_SHAPE_BYTES else {"truncated": True}


def tool_payload(result, allow_empty=False):
    if result.get("isError"):
        raise ToolError(result)
    payload = result.get("structuredContent")
    if payload is None:
        content = result.get("content", [])
        if content and content[0].get("type") == "text":
            payload = json.loads(content[0]["text"])
        elif content == [] and "content" in result and allow_empty:
            payload = {}
    if not isinstance(payload, dict):
        raise ProbeError("response_invalid")
    if "error" in payload:
        raise UpstreamError(upstream_status(payload["error"], "tool_error"), payload["error"])
    return payload


class McpClient:
    def __init__(self, opener, token, project):
        self.opener = opener
        self.headers = {
            "Authorization": "Bearer " + token,
            "x-goog-user-project": project,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self.sequence = 0
        self.schemas = {}

    def rpc(self, method, params=None, notification=False):
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notification:
            self.sequence += 1
            body["id"] = self.sequence
        request = Request(MCP_URL, data=json.dumps(body).encode(), headers=self.headers)
        try:
            with self.opener.open(request, timeout=HTTP_TIMEOUT) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    self.headers["Mcp-Session-Id"] = session
                if notification:
                    return None
                value = matching_response(response, body["id"])
        except HTTPError as error:
            with error:
                try:
                    payload = read_json(error).get("error", {})
                except (ValueError, ProbeError, OSError):
                    payload = {}
            raise UpstreamError(upstream_status(payload, classify(error)), payload) from None
        if "error" in value:
            raise UpstreamError(upstream_status(value["error"], "rpc_error"), value["error"])
        result = value.get("result")
        if not isinstance(result, dict):
            raise ProbeError("response_invalid")
        return result

    def initialize(self):
        result = self.rpc("initialize", {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "portico-colab-probe", "version": "1"},
        })
        version = result.get("protocolVersion")
        if version not in ("2025-03-26", "2025-06-18", "2025-11-25"):
            raise ProbeError("protocol_unsupported")
        self.headers["MCP-Protocol-Version"] = version
        self.rpc("notifications/initialized", notification=True)

    def list_tools(self):
        params = {}
        names = set()
        visited = set()
        while True:
            result = self.rpc("tools/list", params)
            for tool in result["tools"]:
                name = tool["name"]
                if name in TOOL_ARGS:
                    names.add(name)
                    self.schemas[name] = tool.get("inputSchema")
            cursor = result.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in visited:
                raise ProbeError("response_invalid")
            visited.add(cursor)
            params = {"cursor": cursor}
        return sorted(names), {
            name: sorted(set(schema.get("properties", {})) & ARG_NAMES)
            for name, schema in self.schemas.items()
            if isinstance(schema, dict) and isinstance(schema.get("properties", {}), dict)
        }

    def check_args(self, tool, keys):
        schema = self.schemas.get(tool)
        if not isinstance(schema, dict):
            raise ProbeError("schema_mismatch")
        self.check_schema_keys(schema, keys)
        if tool == "execute_code" and len({"session", "runtime"} & set(keys)) != 1:
            raise ProbeError("schema_mismatch")

    @staticmethod
    def check_schema_keys(schema, keys):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise ProbeError("schema_mismatch")
        if not all(isinstance(key, str) for key in required):
            raise ProbeError("schema_mismatch")
        if not set(required) <= set(keys) <= properties.keys():
            raise ProbeError("schema_mismatch")
        return properties

    def check_runtime_spec(self, spec):
        root = self.schemas["create_runtime"]
        runtime = self.resolve_schema(root, root["properties"]["runtime"])
        properties = self.check_schema_keys(runtime, {"runtimeSpec"})
        key = self.resolve_schema(root, properties["runtimeSpec"])
        self.check_schema_keys(key, spec)
        if set(key.get("required", [])) != {"variant", "accelerator", "shape"}:
            raise ProbeError("schema_mismatch")

    @staticmethod
    def resolve_schema(root, schema):
        visited = set()
        while isinstance(schema, dict) and "$ref" in schema:
            ref = schema["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/") or ref in visited:
                raise ProbeError("schema_mismatch")
            visited.add(ref)
            schema = root
            for part in ref[2:].split("/"):
                if not isinstance(schema, dict):
                    raise ProbeError("schema_mismatch")
                schema = schema.get(part.replace("~1", "/").replace("~0", "~"))
        if not isinstance(schema, dict):
            raise ProbeError("schema_mismatch")
        return schema

    def call_raw(self, tool, **arguments):
        self.check_args(tool, arguments)
        return self.rpc("tools/call", {"name": tool, "arguments": arguments})

    def call(self, tool, **arguments):
        result = self.call_raw(tool, **arguments)
        return tool_payload(result)


def resources_from(result, field):
    if field not in result and result.keys() <= {"nextPageToken"}:
        return []
    resources = result.get(field)
    if not isinstance(resources, list) or any(not isinstance(item, dict) for item in resources):
        raise ProbeError("response_invalid")
    return resources


def resource_list_contains(result, field, name):
    return name in [required_text(item, "name") for item in resources_from(result, field)]


def enum_value(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def spec_label(spec):
    return "/".join(enum_value(spec.get(key), allowed) for key, allowed in (
        ("variant", VARIANTS), ("accelerator", ACCELERATORS), ("shape", SHAPES),
    ))


def specs_from(result):
    specs = []
    entries = result.get("runtimeSpecs", [] if not result else None)
    if not isinstance(entries, list):
        raise ProbeError("response_invalid")
    for entry in entries:
        if not isinstance(entry, dict):
            raise ProbeError("response_invalid")
        eligible = entry.get("eligible", False)
        if not isinstance(eligible, bool):
            raise ProbeError("response_invalid")
        if eligible:
            spec = entry.get("key")
            if not isinstance(spec, dict):
                raise ProbeError("response_invalid")
            specs.append({key: required_text(spec, key)
                          for key in ("variant", "accelerator", "shape")})
    return specs, len(entries)


def resource_name(result, field, pattern):
    name = required_text(result.get(field, result), "name")
    if not pattern.fullmatch(name):
        raise ProbeError("response_invalid")
    return name


def host_pattern(url):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
    except ValueError:
        raise ProbeError("connection_info_invalid") from None
    if parsed.scheme not in {"https", "http"} or not host:
        raise ProbeError("connection_info_invalid")
    host = host.rstrip(".")
    try:
        ip_address(host)
    except ValueError:
        pass
    else:
        return "ip"
    labels = host.split(".")
    if any(not label for label in labels):
        raise ProbeError("connection_info_invalid")
    return ".".join(label if ALPHABETIC_HOST_LABEL.fullmatch(label) else "*" for label in labels)

MIB = 1024 * 1024
DOWNLOAD_BYTES = 64 * MIB
RANGE_BYTES = 8 * MIB
BACKGROUND_LINES = 10
BACKGROUND_TIMEOUT = 60
BACKGROUND_MAX_POLLS = 30
DRIVE_TIMEOUT = 60
SMALL_FILE = "portico_probe_small.bin"
CHUNKED_FILE = "portico_probe_chunked.bin"
DOWNLOAD_FILE = "portico_probe_download.bin"
BACKGROUND_LOG = "/content/portico_probe_background.log"
BACKGROUND_PID = "/content/portico_probe_background.pid"
BACKGROUND_ERR = "/content/portico_probe_background.err"
PROXY_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
PROXY_HOST = re.compile(rf"{PROXY_LABEL}\.{PROXY_LABEL}\.prod\.r\.colab\.dev")
ERROR_CLASS = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,80}")
SHA256 = re.compile(r"[0-9a-f]{64}")
EXPIRY_TIME = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:[0-9]{2})"
)
TOKEN_SAMPLE_OFFSETS = (150, 300)
TOKEN_REQUEST_TIMEOUT = 15
EXTENDED_STAGES = ("background", "drive", "files", "token")
FILE_STAGES = ("upload_small", "upload_chunked", "verify_uploads", "locate_uploads",
               "verify_uploads_located", "download_range")
UPLOAD_NAMES = (SMALL_FILE, CHUNKED_FILE)
MATCH_FIELDS = ("small_match", "chunked_match")
PRESENCE_FIELDS = ("small_present", "chunked_present")
SAFE_PATH = re.compile(r"/[A-Za-z0-9_./-]{0,200}")
ENV_NAME = re.compile(r"[A-Z0-9_]{1,64}")
FRAME_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.<>]{0,80}")


def safe_label(value, pattern, private=()):
    if isinstance(value, str) and pattern.fullmatch(value) and not any(
            part in value for part in private if part):
        return value
    return "other"

BACKGROUND_WORKER = f"""import time
started = time.monotonic()
with open({BACKGROUND_LOG!r}, "w", buffering=1) as log:
    for number in range({BACKGROUND_LINES}):
        time.sleep(0.5)
        print(number, format(time.monotonic() - started, ".3f"), file=log)
"""
BACKGROUND_START = f"""import subprocess, sys
from pathlib import Path
Path({BACKGROUND_LOG!r}).write_text("")
with open({BACKGROUND_ERR!r}, "wb") as errors:
    portico_probe_worker = subprocess.Popen(
        [sys.executable, "-c", {BACKGROUND_WORKER!r}],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=errors, start_new_session=True)
Path({BACKGROUND_PID!r}).write_text(str(portico_probe_worker.pid))
print("started")
"""
BACKGROUND_POLL = f"""def portico_probe_poll():
    import json, math, os
    from pathlib import Path

    lines, last_elapsed = 0, None
    with open({BACKGROUND_LOG!r}, "rb") as log:
        for line in log:
            if line.endswith(b"\\n"):
                lines += 1
                try:
                    elapsed = float(line.split()[1])
                    last_elapsed = elapsed if math.isfinite(elapsed) else None
                except (ValueError, IndexError):
                    last_elapsed = None
    pid = int(Path({BACKGROUND_PID!r}).read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        alive = False
    except PermissionError:
        alive = True
    else:
        alive = True

    state, cpu_ticks = None, None
    if alive:
        try:
            # The command name can contain spaces and closing parentheses.
            stat = Path("/proc/%d/stat" % pid).read_bytes().rsplit(b")", 1)[1].split()
            state = stat[0].decode("ascii")
            cpu_ticks = int(stat[11]) + int(stat[12])
        except (OSError, ValueError, IndexError):
            pass
    print(json.dumps(dict(lines=lines, last_elapsed=last_elapsed, alive=alive,
                          state=state, cpu_ticks=cpu_ticks,
                          loadavg=round(os.getloadavg()[0], 2), cpu_count=os.cpu_count(),
                          err_bytes=os.path.getsize({BACKGROUND_ERR!r}))))
portico_probe_poll()
"""
BACKGROUND_CLEANUP = f"""def portico_probe_cleanup(worker):
    import subprocess
    from pathlib import Path

    success = True
    if worker is not None:
        try:
            worker.terminate()
            worker.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            success = False
    for path in ({BACKGROUND_LOG!r}, {BACKGROUND_PID!r}, {BACKGROUND_ERR!r}):
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            success = False
    print("cleaned" if success else "failed")
portico_probe_cleanup(globals().pop("portico_probe_worker", None))
"""
DRIVE_MOUNT = f"""def portico_probe_mount():
    import contextlib, json, os, signal

    waiting_frames = []

    class Sink:
        auth_prompt_seen = False
        tail = ""

        def write(self, text):
            combined = self.tail + text
            self.auth_prompt_seen |= "accounts.google.com" in combined or "https://" in combined
            self.tail = combined.rsplit("\\n", 1)[-1][-18:]
            return len(text)

        def flush(self):
            pass

    def timed_out(_signal, frame):
        while frame is not None and len(waiting_frames) < 8:
            code = frame.f_code
            module = os.path.splitext(os.path.basename(code.co_filename))[0]
            waiting_frames.append([module, code.co_name])
            frame = frame.f_back
        waiting_frames.reverse()
        raise TimeoutError()

    mounted, error_type = False, None
    sink = Sink()
    previous = signal.signal(signal.SIGALRM, timed_out)
    try:
        signal.alarm({DRIVE_TIMEOUT})
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            from google.colab import drive
            drive.mount("/content/drive")
            mounted = os.path.ismount("/content/drive")
    except Exception as error:
        error_type = type(error).__name__
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(dict(mounted=mounted, error_type=error_type,
                          waiting_frames=waiting_frames, auth_prompt_seen=sink.auth_prompt_seen)))

portico_probe_mount()
"""
DRIVE_UNMOUNT = """from google.colab import drive
drive.flush_and_unmount()
"""
UPLOAD_HASHES = """import hashlib, json
from pathlib import Path
print(json.dumps([hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file()
                  else None for path in map(Path, paths)]))
"""
LOCATE_UPLOADS = """def portico_probe_locate(expected):
    import hashlib, json, os, signal, stat

    cwd, home = os.getcwd(), os.path.expanduser("~")
    locations = {name: [] for name in expected}
    visited = 0
    truncated = False

    class SearchTimeout(Exception):
        pass

    def inspect(directory, name):
        path = os.path.join(directory, name)
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode):
                return
            # Probe uploads are at most 3 MiB. Avoid reading unrelated large files.
            match = False
            if expected[name] is not None and info.st_size <= 3 * 1024 * 1024:
                with open(path, "rb") as source:
                    match = hashlib.sha256(source.read(3 * 1024 * 1024 + 1)).hexdigest() == expected[name]
            locations[name].append(dict(directory=directory, size=info.st_size, match=match))
        except OSError:
            pass

    candidates = dict.fromkeys(map(os.path.normpath, ("/content", cwd, home, "/", "/root", "/tmp", "/datalab")))
    for directory in candidates:
        for name in expected:
            inspect(directory, name)
    missing = {name for name in expected if not locations[name]}
    if missing:
        excluded = {"/proc", "/sys", "/dev", "/content/drive", "/usr"}
        def timed_out(_signal, _frame):
            raise SearchTimeout()

        previous = signal.signal(signal.SIGALRM, timed_out)
        try:
            signal.alarm(10)
            for directory, dirs, files in os.walk("/"):
                visited += 1 + len(dirs) + len(files)
                if visited > 200000:
                    truncated = True
                    break
                dirs[:] = [child for child in dirs if os.path.join(directory, child) not in excluded
                           and not (directory == "/" and child.startswith("lib"))]
                if directory not in candidates:
                    for name in missing.intersection(files):
                        inspect(directory, name)
                    missing = {name for name in missing if not locations[name]}
                    if not missing:
                        break
        except SearchTimeout:
            truncated = True
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)
    print(json.dumps(dict(cwd=cwd, home=home, content_exists=os.path.exists("/content"),
                          env_names=sorted(key for key in os.environ if key.startswith(("JPY_", "JUPYTER_"))),
                          uploads=locations, search_truncated=truncated)))

portico_probe_locate(expected)
"""
CREATE_DOWNLOAD = f"""import hashlib, os
digest = hashlib.sha256()
with open(os.path.join(directory, {DOWNLOAD_FILE!r}), "wb") as target:
    for _ in range({DOWNLOAD_BYTES // MIB}):
        block = os.urandom({MIB})
        target.write(block)
        digest.update(block)
print(digest.hexdigest())
"""


@contextmanager
def execution_deadline(seconds):
    def timed_out(*_args):
        raise ProbeError("DEADLINE_EXCEEDED")

    previous = signal.signal(signal.SIGALRM, timed_out)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def proxy_base(connection):
    try:
        url = required_text(connection, "url")
        parsed = urlsplit(url)
        if (parsed.scheme == "https" and PROXY_HOST.fullmatch(parsed.hostname or "")
                and parsed.username is None and parsed.password is None
                and not parsed.query and not parsed.fragment
                and (parsed.port is None or parsed.port > 0)
                and not any(char.isspace() or ord(char) < 32 for char in url)
                and "\\" not in url):
            return parsed.geturl().rstrip("/")
    except (ProbeError, ValueError):
        pass
    raise ProbeError("host_unexpected")


def runtime_connection(mcp, name):
    result = mcp.call("get_runtime", name=name)
    runtime = result.get("runtime", result)
    info = runtime.get("connectionInfo") if isinstance(runtime, dict) else None
    if not isinstance(info, dict):
        raise ProbeError("connection_info_missing")
    return info


def connection_expiry(connection):
    value = connection.get("expireTime")
    match = EXPIRY_TIME.fullmatch(value) if isinstance(value, str) else None
    if match is not None:
        timestamp, fraction, offset = match.groups()
        microseconds = (fraction or "").ljust(6, "0")[:6]
        offset = "+00:00" if offset == "Z" else offset
        try:
            return datetime.fromisoformat(f"{timestamp}.{microseconds}{offset}")
        except ValueError:
            pass
    return None


class ExtendedProbe:
    def __init__(self, probe, mcp, session, connection):
        self.probe = probe
        self.mcp = mcp
        self.session = session
        self.connection = connection
        token = connection.get("token")
        resource_names = session.split("/")[1::2]
        self.private_labels = [token if isinstance(token, str) else None, *resource_names]

    def execute(self, code, *, allow_stderr=False, cleanup=False):
        if not cleanup:
            self.probe.check_stop()
        result = self.mcp.call("execute_code", session=self.session, code=code,
                               executionId=str(uuid4()))
        error = result.get("executionError")
        if error:
            raise ProbeError(upstream_status(error, "execution_failed"))
        stdout = result.get("stdout", "")
        if (not isinstance(stdout, str) or result.get("outputTruncated")
                or (result.get("stderr") and not allow_stderr)):
            raise ProbeError("execution_mismatch")
        return stdout.strip()

    def background_poll(self, fields, started):
        called = monotonic()
        poll = dict.fromkeys(("lines", "last_elapsed", "alive", "state", "cpu_ticks",
                              "loadavg", "cpu_count", "err_bytes"))
        try:
            stdout = self.execute(BACKGROUND_POLL)
        finally:
            finished = monotonic()
            poll.update(t=round(finished - started, 1), exec_seconds=round(finished - called, 3))
            polls = fields["polls"]
            polls.append(poll)
            if len(polls) > BACKGROUND_MAX_POLLS:
                del polls[0]

        try:
            data = json.loads(stdout)
        except ValueError:
            raise ProbeError("execution_mismatch") from None
        if not isinstance(data, dict):
            raise ProbeError("execution_mismatch")
        for key in ("lines", "cpu_ticks", "cpu_count", "err_bytes"):
            value = data.get(key)
            if type(value) is int and value >= 0:
                poll[key] = value
        for key in ("last_elapsed", "loadavg"):
            value = data.get(key)
            if (type(value) is int and value >= 0
                    or type(value) is float and math.isfinite(value) and value >= 0):
                poll[key] = value
        if type(data.get("alive")) is bool:
            poll["alive"] = data["alive"]
        state = data.get("state")
        if isinstance(state, str) and re.fullmatch(r"[A-Za-z]", state):
            poll["state"] = state
        if poll["lines"] is None or poll["lines"] > BACKGROUND_LINES:
            poll["lines"] = None
            raise ProbeError("execution_mismatch")
        fields["lines_seen"] = poll["lines"]

    def background(self, fields):
        started = monotonic()
        deadline = started + BACKGROUND_TIMEOUT
        try:
            with execution_deadline(BACKGROUND_TIMEOUT):
                if self.execute(BACKGROUND_START) != "started":
                    raise ProbeError("execution_mismatch")
                fields["started"] = True
                while monotonic() < deadline:
                    self.background_poll(fields, started)
                    if fields["lines_seen"] == BACKGROUND_LINES and monotonic() < deadline:
                        return
                    sleep(min(2, max(0, deadline - monotonic())))
                raise ProbeError("DEADLINE_EXCEEDED")
        finally:
            fields["cleanup"] = "fail"
            try:
                with execution_deadline(10):
                    if self.execute(BACKGROUND_CLEANUP, cleanup=True) == "cleaned":
                        fields["cleanup"] = "pass"
            except Exception:
                pass

    def drive(self, fields):
        try:
            with execution_deadline(DRIVE_TIMEOUT + 5):
                stdout = self.execute(DRIVE_MOUNT, allow_stderr=True)
        except (TimeoutError, URLError) as error:
            if isinstance(error, TimeoutError) or isinstance(error.reason, TimeoutError):
                raise ProbeError("DEADLINE_EXCEEDED") from None
            raise
        try:
            result = json.loads(stdout)
        except (ValueError, RecursionError):
            raise ProbeError("response_invalid") from None
        if not isinstance(result, dict) or type(result.get("mounted")) is not bool:
            raise ProbeError("response_invalid")
        fields["auth_prompt_seen"] = result.get("auth_prompt_seen") is True
        frames = result.get("waiting_frames")
        if isinstance(frames, list):
            fields["waiting_frames"] = [
                [safe_label(name, FRAME_NAME, self.private_labels) for name in frame]
                for frame in frames[-8:] if isinstance(frame, list) and len(frame) == 2
            ]
        fields["mounted"] = result["mounted"]
        if fields["mounted"]:
            self.execute(DRIVE_UNMOUNT, allow_stderr=True)
        else:
            error_type = result.get("error_type")
            if safe_label(error_type, ERROR_CLASS, self.private_labels) != "other":
                raise ProbeError(error_type)
            raise ProbeError("mount_failed")

    def request(self, base, token, endpoint, *, data=None, byte_range=None):
        self.probe.check_stop()
        headers = {"X-Colab-Runtime-Proxy-Token": token}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if byte_range is not None:
            headers["Range"] = byte_range
            headers["Accept-Encoding"] = "identity"
        request = Request(base + endpoint, data=data, headers=headers,
                          method="PUT" if data is not None else "GET")
        return self.probe.opener.open(request, timeout=HTTP_TIMEOUT)

    def upload(self, path, chunks, fields):
        base = proxy_base(self.connection)
        token = required_text(self.connection, "token")
        digest = hashlib.sha256()
        for index in range(1, chunks + 1):
            block = os.urandom(MIB)
            data = {"type": "file", "format": "base64", "content": base64.b64encode(block).decode()}
            if chunks > 1:
                data["chunk"] = -1 if index == chunks else index
            with self.request(base, token, "/api/contents/" + path, data=json.dumps(data).encode()) as response:
                if not 200 <= response.status < 300:
                    raise ProbeError(f"http_{response.status}")
            fields["bytes"] += len(block)
            digest.update(block)
        return digest.hexdigest()

    def verify_uploads(self, hashes, directories, fields):
        paths = [os.path.join(directory, name) for directory, name in zip(directories, UPLOAD_NAMES)]
        try:
            actual = json.loads(self.execute(f"paths = {paths!r}\n" + UPLOAD_HASHES))
        except (ValueError, RecursionError):
            raise ProbeError("response_invalid") from None
        if not isinstance(actual, list) or len(actual) != len(hashes):
            raise ProbeError("response_invalid")
        for name, expected, received in zip(MATCH_FIELDS, hashes, actual):
            fields[name] = expected is not None and expected == received
        if not all(fields.values()):
            raise ProbeError("hash_mismatch")

    def proxy_json(self, base, token, endpoint, fields, limit=MAX_BODY):
        try:
            with self.request(base, token, endpoint) as response:
                fields["http_status"] = response.status
                if not 200 <= response.status < 300:
                    raise ProbeError(f"http_{response.status}")
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise ProbeError("response_invalid")
                result = json.loads(body)
                if not isinstance(result, dict):
                    raise ProbeError("response_invalid")
                return result
        except HTTPError as error:
            fields["http_status"] = error.code
            error.close()
            raise ProbeError(f"http_{error.code}") from None
        except (ValueError, RecursionError):
            raise ProbeError("response_invalid") from None

    def locate_uploads(self, hashes, fields):
        expected = dict(zip(UPLOAD_NAMES, hashes))
        private = [*self.private_labels, *hashes]
        try:
            result = json.loads(self.execute(f"expected = {expected!r}\n" + LOCATE_UPLOADS))
        except (ValueError, RecursionError):
            raise ProbeError("response_invalid") from None
        if not isinstance(result, dict) or not isinstance(result.get("uploads"), dict):
            raise ProbeError("response_invalid")
        fields.update(cwd=safe_label(result.get("cwd"), SAFE_PATH, private),
                      home=safe_label(result.get("home"), SAFE_PATH, private),
                      content_exists=result.get("content_exists") is True,
                      search_truncated=result.get("search_truncated") is True)
        env = result.get("env_names")
        fields["env_names"] = sorted({
            key for key in env if safe_label(key, ENV_NAME, private) != "other"
            and key.startswith(("JPY_", "JUPYTER_"))
        }) if isinstance(env, list) else []
        fields["uploads"] = {}
        directories = {}
        for name in UPLOAD_NAMES:
            entries = result["uploads"].get(name)
            locations = []
            for entry in entries if isinstance(entries, list) else []:
                if not isinstance(entry, dict):
                    continue
                directory = safe_label(entry.get("directory"), SAFE_PATH, private)
                size = entry.get("size")
                locations.append(dict(directory=directory, size=size if type(size) is int and size >= 0 else None,
                                      match=entry.get("match") is True))
            fields["uploads"][name] = locations
            usable = [location for location in locations if location["directory"] != "other"
                      and os.path.normpath(location["directory"]) == location["directory"]]
            if usable:
                directories[name] = max(usable, key=lambda location: location["match"])["directory"]

        proxy = fields["proxy"] = {}
        base = proxy_base(self.connection)
        token = required_text(self.connection, "token")
        for label, endpoint in [("root", "/api/contents?content=1"), *(
                (name, f"/api/contents/{name}?content=0") for name in UPLOAD_NAMES)]:
            metadata = proxy[label] = {"http_status": None}
            try:
                model = self.proxy_json(base, token, endpoint, metadata)
            except (ProbeError, URLError, TimeoutError) as error:
                metadata.update(failure_fields(error))
                continue
            size = model.get("size")
            metadata.update(path=safe_label(model.get("path"), SAFE_PATH, private),
                            size=size if type(size) is int and size >= 0 else None)
            listing = model.get("content")
            if label == "root" and isinstance(listing, list):
                names = {entry["name"] for entry in listing if isinstance(entry, dict)
                         and isinstance(entry.get("name"), str)}
                metadata.update(count=len(listing), **dict(zip(PRESENCE_FIELDS, (name in names for name in UPLOAD_NAMES))))
        return directories

    def download(self, directory, fields):
        base = proxy_base(self.connection)
        token = required_text(self.connection, "token")
        expected = self.execute(f"directory = {directory!r}\n" + CREATE_DOWNLOAD)
        if SHA256.fullmatch(expected) is None:
            raise ProbeError("response_invalid")
        routes = fields["routes"] = {}
        for route, endpoint in (
                ("files", f"/files/{DOWNLOAD_FILE}"),
                ("files_content", f"/files/content/{DOWNLOAD_FILE}"),
                ("contents_api", f"/api/contents/{DOWNLOAD_FILE}?type=file&format=base64&content=1")):
            attempt = routes[route] = dict(http_status=None, range_supported=False, match=False, bytes=0)
            try:
                if route == "contents_api":
                    limit = 4 * ((DOWNLOAD_BYTES + 2) // 3) + MAX_BODY
                    model = self.proxy_json(base, token, endpoint, attempt, limit=limit)
                    try:
                        data = base64.b64decode(model.get("content"), validate=True)
                    except (TypeError, ValueError):
                        raise ProbeError("response_invalid") from None
                    attempt["bytes"] = len(data)
                    if len(data) != DOWNLOAD_BYTES:
                        raise ProbeError("size_mismatch")
                    if hashlib.sha256(data).hexdigest() != expected:
                        raise ProbeError("hash_mismatch")
                else:
                    self.download_files(base, token, endpoint, expected, attempt)
            except HTTPError as error:
                attempt["http_status"] = error.code
                error.close()
                attempt.update(failure_fields(error))
            except (ProbeError, URLError, TimeoutError, OSError) as error:
                self.probe.check_stop()
                attempt.update(failure_fields(error))
            else:
                attempt["match"] = True
                if fields["working_route"] is None:
                    fields.update(working_route=route, bytes=attempt["bytes"],
                                  range_supported=attempt["range_supported"])
        if fields["working_route"] is None:
            raise ProbeError(routes["files"]["error_type"])

    def download_files(self, base, token, endpoint, expected, fields):
        digest = hashlib.sha256()
        for start in range(0, DOWNLOAD_BYTES, RANGE_BYTES):
            end = min(start + RANGE_BYTES, DOWNLOAD_BYTES) - 1
            with self.request(base, token, endpoint,
                              byte_range=f"bytes={start}-{end}") as response:
                fields["http_status"] = response.status
                if response.status == 200:
                    fields.update(bytes=0, range_supported=False)
                    digest = hashlib.sha256()
                    length = DOWNLOAD_BYTES
                elif response.status == 206:
                    if response.headers.get("Content-Range") != f"bytes {start}-{end}/{DOWNLOAD_BYTES}":
                        raise ProbeError("range_invalid")
                    fields["range_supported"] = True
                    length = end - start + 1
                else:
                    raise ProbeError(f"http_{response.status}")
                remaining = length
                while remaining:
                    self.probe.check_stop()
                    block = response.read(min(remaining, MIB))
                    if not block:
                        break
                    remaining -= len(block)
                    fields["bytes"] += len(block)
                    digest.update(block)
                if remaining or response.read(1):
                    raise ProbeError("size_mismatch")
                if not fields["range_supported"]:
                    break
        if digest.hexdigest() != expected:
            raise ProbeError("hash_mismatch")

    def stage(self, name, action, fields, *, transfer=False):
        started = monotonic()
        result, value = "fail", None
        try:
            self.probe.check_stop()
            value = action(fields)
            result = "pass"
        except HTTPError as error:
            error.close()
            fields.update(failure_fields(error))
        except Exception as error:
            fields.update(failure_fields(error))
        elapsed = monotonic() - started
        if name != "token":
            fields["seconds"] = round(elapsed, 3)
        if transfer:
            fields["mib_per_second"] = round(fields["bytes"] / MIB / elapsed, 3) if elapsed else 0
        emit(name, result, **fields)
        return result, value

    def files(self):
        small, small_hash = self.stage(
            "upload_small", partial(self.upload, SMALL_FILE, 1), {"bytes": 0}, transfer=True)
        chunked, chunked_hash = self.stage(
            "upload_chunked", partial(self.upload, CHUNKED_FILE, 3), {"bytes": 0}, transfer=True)
        hashes = (small_hash, chunked_hash)
        defaults = ("/content",) * len(UPLOAD_NAMES)
        verified, _ = self.stage(
            "verify_uploads", partial(self.verify_uploads, hashes, defaults), dict.fromkeys(MATCH_FIELDS, False))
        location_fields = {}
        located, directories = self.stage("locate_uploads", partial(self.locate_uploads, hashes), location_fields)
        directories = directories or {}
        reverified, _ = self.stage(
            "verify_uploads_located", partial(self.verify_uploads, hashes,
                                              tuple(directories.get(name, "/content") for name in UPLOAD_NAMES)),
            dict.fromkeys(MATCH_FIELDS, False))
        root = location_fields.get("proxy", {}).get("root", {})
        directory = next((directories[name] for name, flag in zip(UPLOAD_NAMES, PRESENCE_FIELDS)
                          if root.get(flag) and name in directories), "/content")
        downloaded, _ = self.stage(
            "download_range", partial(self.download, directory),
            {"bytes": 0, "range_supported": False, "working_route": None}, transfer=True)
        return dict(zip(FILE_STAGES, (small, chunked, verified, located, reverified, downloaded)))

    def token_status(self, base, token):
        try:
            with execution_deadline(TOKEN_REQUEST_TIMEOUT):
                with self.request(base, token, "/api/contents?content=0") as response:
                    return response.status
        except HTTPError as error:
            with error:
                return error.code

    def token(self, baseline_at, fields):
        baseline = self.connection
        old_base = proxy_base(baseline)
        old_token = required_text(baseline, "token")
        old_expiry = connection_expiry(baseline)
        runtime = self.session.rsplit("/sessions/", 1)[0]
        changed = False
        for offset in TOKEN_SAMPLE_OFFSETS:
            while True:
                self.probe.check_stop()
                delay = baseline_at + offset - monotonic()
                if delay <= 0:
                    break
                sleep(min(1, delay))
            sampled_at = monotonic()
            with execution_deadline(TOKEN_REQUEST_TIMEOUT):
                connection = runtime_connection(self.mcp, runtime)
            token = required_text(connection, "token")
            base = proxy_base(connection)
            expiry = connection_expiry(connection)
            sample = dict(
                t=round(sampled_at - baseline_at),
                token_changed=token != old_token,
                url_changed=connection["url"] != baseline["url"],
                expire_shift_seconds=round((expiry - old_expiry).total_seconds())
                if expiry is not None and old_expiry is not None else None,
                seconds_to_expiry=round((expiry - datetime.now(timezone.utc)).total_seconds())
                if expiry is not None else None,
            )
            fields["samples"].append(sample)
            self.connection = connection
            self.private_labels.append(token)
            if sample["token_changed"] and not changed:
                changed = True
                try:
                    fields["old_token_status"] = self.token_status(old_base, old_token)
                finally:
                    fields["new_token_status"] = self.token_status(base, token)
        return "changed" if changed else "unchanged"

    def run(self, created_at, baseline_at):
        results = self.probe.extended_results
        selected = self.probe.args.extended_only or EXTENDED_STAGES
        baseline_expiry = connection_expiry(self.connection)
        if "token" in selected:
            _, refresh = self.stage("token", partial(self.token, baseline_at), {"samples": []})
            self.probe.token_refresh = refresh or "error"
        else:
            emit("token", "skip")
        if "background" in selected:
            results["background"], _ = self.stage(
                "background", self.background, {"started": False, "lines_seen": 0, "polls": []})
        else:
            emit("background", "skip")
        if "drive" in selected:
            results["drive_mount"], _ = self.stage(
                "drive_mount", self.drive, {"mounted": False, "error_type": None,
                                            "auth_prompt_seen": False, "waiting_frames": []})
        else:
            emit("drive_mount", "skip")
        if "files" in selected:
            results["files"] = self.files()
        else:
            for name in FILE_STAGES:
                emit(name, "skip")
        if baseline_expiry is None:
            emit("connection_token", "fail", error_type="expiry_invalid")
        else:
            remaining = round((baseline_expiry - created_at).total_seconds())
            emit("connection_token", "pass", seconds=remaining)
            self.probe.expiry_checked = True


class Probe:
    def __init__(self, args, opener):
        self.args = args
        self.opener = opener
        self.stopped = False
        self.results = dict(oauth="fail", lifecycle="fail", connection="fail", refresh="fail")
        self.dry_run_complete = False
        self.list_complete = False
        if args.dry_run or args.list_only:
            self.results.update(lifecycle="skip", connection="skip", refresh="skip")
        elif args.diagnose_create:
            self.results.update(connection="skip", refresh="skip")
        self.compute_seconds = None
        self.extended_results = None
        self.expiry_checked = False
        if args.extended:
            self.token_refresh = "error" if "token" in (args.extended_only or EXTENDED_STAGES) else None
            self.extended_results = dict(background="skip", drive_mount="skip",
                                         files=dict.fromkeys(FILE_STAGES, "skip"))

    def stop(self, *_args):
        self.stopped = True

    def check_stop(self):
        if self.stopped:
            raise ProbeError("interrupted")

    def run(self):
        scope_ok = False
        try:
            self.check_stop()
            client = read_client(self.args.client_file)
            if self.args.refresh_token_file is not None:
                refresh = read_refresh_token(self.args.refresh_token_file)
                tokens = token_request(self.opener, client, grant_type="refresh_token",
                                       refresh_token=refresh, scope=SCOPE)
                scope = tokens.get("scope", SCOPE)
            else:
                code, redirect, verifier = authorize(client, self.args.port, self.check_stop)
                self.check_stop()
                tokens = token_request(self.opener, client, grant_type="authorization_code",
                                       code=code, redirect_uri=redirect, code_verifier=verifier)
                scope = tokens.get("scope", "")
            scope_ok = isinstance(scope, str) and SCOPE in scope.split()
            if not scope_ok:
                raise ProbeError("scope_missing")
            access = required_text(tokens, "access_token")
            if self.args.refresh_token_file is None or "refresh_token" in tokens:
                refresh = required_text(tokens, "refresh_token")
            self.results["oauth"] = "pass"
            emit("oauth", "pass", scope_ok=True)
        except Exception as error:
            emit("oauth", "fail", error_type=classify(error), scope_ok=scope_ok)
            return

        mcp = McpClient(self.opener, access, self.args.quota_project)
        if self.args.list_only:
            try:
                self.check_stop()
                mcp.initialize()
                emit("initialize", "pass")
            except Exception as error:
                emit("initialize", "fail", **failure_fields(error))
                return
            self.list_complete = self.list_runtimes(mcp)
            return
        if self.args.diagnose_create:
            credentials = {access, refresh, *client.values()}
            self.diagnose_create(mcp, sorted(filter(None, credentials), key=len, reverse=True))
            return
        self.lifecycle(mcp)
        if not self.args.dry_run:
            refresh = self.check_refresh(client, refresh)
        if self.args.save_refresh_token:
            try:
                self.check_stop()
                save_refresh_token(self.args.save_refresh_token, refresh)
                emit("save_refresh_token", "pass")
            except Exception as error:
                self.results["oauth"] = "fail"
                emit("save_refresh_token", "fail", error_type=classify(error))

    def check_refresh(self, client, refresh):
        stage = "refresh_1"
        try:
            for index in (1, 2):
                stage = f"refresh_{index}"
                self.check_stop()
                response = token_request(self.opener, client, grant_type="refresh_token",
                                         refresh_token=refresh)
                required_text(response, "access_token")
                returned = "refresh_token" in response
                replacement = required_text(response, "refresh_token") if returned else None
                emit(stage, "pass", refresh_token_returned=returned,
                     refresh_token_changed=replacement != refresh if returned else None)
                if returned:
                    refresh = replacement
            self.results["refresh"] = "pass"
        except Exception as error:
            emit(stage, "fail", **failure_fields(error))
        return refresh

    def list_runtimes(self, mcp, *, after_failure=False):
        try:
            # This call has no arguments and list-only does not discover schemas.
            raw = mcp.rpc("tools/call", {"name": "list_runtimes", "arguments": {}})
            result = tool_payload(raw, allow_empty=True)
            runtimes = resources_from(result, "runtimes")
            if result.get("nextPageToken"):
                raise ProbeError("listing_incomplete")
            specs = []
            for runtime in runtimes:
                spec = runtime.get("runtimeSpec")
                specs.append(spec_label(spec if isinstance(spec, dict) else {}))
            count_field = "runtime_count_after_failure" if after_failure else "runtime_count"
            emit("list_runtimes", "pass", runtime_specs=specs, **{count_field: len(runtimes)})
            return True
        except Exception as error:
            emit("list_runtimes", "fail", **failure_fields(error))
            return False

    def create_runtime(self, mcp, arguments, attempts):
        for attempt in range(attempts):
            try:
                result = mcp.call("create_runtime", **arguments)
                operation = result.get("operation", result)
                if isinstance(operation, dict) and operation.get("done") is True:
                    if "error" in operation:
                        raise UpstreamError(upstream_status(operation["error"], "tool_error"), operation["error"])
                    if isinstance(operation.get("response"), dict):
                        return operation["response"]
                return result
            except ProbeError as error:
                # Reconcile an in-flight create even when interrupted.
                if classify(error) != "DEADLINE_EXCEEDED" or attempt == attempts - 1:
                    raise

    def repeat_create(self, mcp, stage, arguments, runtime, runtimes):
        try:
            self.check_stop()
            result = self.create_runtime(mcp, arguments, 1)
            candidate = resource_name(result, "runtime", RUNTIME_NAME)
            runtimes[candidate] = None
            emit(stage, "pass", same_runtime=candidate == runtime)
        except Exception as error:
            emit(stage, "fail", error_type=classify(error))

    def resource_pages(self, mcp, tool, *, max_pages=None, **arguments):
        seen_tokens = set()
        while max_pages is None or len(seen_tokens) < max_pages:
            result = tool_payload(mcp.call_raw(tool, **arguments), allow_empty=True)
            yield result
            token = result.get("nextPageToken", "")
            if token == "":
                return
            if not isinstance(token, str):
                raise ProbeError("response_invalid")
            if token in seen_tokens:
                break
            seen_tokens.add(token)
            arguments = {**arguments, "pageToken": token}
        raise ProbeError("listing_incomplete")

    def runtime_exists(self, mcp, name):
        max_pages = None if self.args.diagnose_create else MAX_RUNTIME_LIST_PAGES
        return any(resource_list_contains(page, "runtimes", name)
                   for page in self.resource_pages(mcp, "list_runtimes", max_pages=max_pages))

    def diagnose_kernel_sessions(self, mcp, runtime, credentials, created_at):
        created = False
        for attempt, delay in enumerate((0, 2, 4, 8), 1):
            if delay and not self.stopped:
                sleep(delay)
            listed = False
            existing = False
            try:
                self.check_stop()
                for page in self.resource_pages(mcp, "list_sessions", max_pages=8, parent=runtime):
                    for session in resources_from(page, "sessions"):
                        name = resource_name(session, "session", SESSION_NAME)
                        if name.rsplit("/sessions/", 1)[0] != runtime:
                            raise ProbeError("response_invalid")
                        existing = True
                    if existing:
                        break
                listed = True
                emit("list_sessions", "pass", attempt=attempt, elapsed_s=round(monotonic() - created_at, 3))
            except Exception as error:
                emit("list_sessions", "fail", attempt=attempt, **diagnostic_error_fields(error, credentials))

            # A fresh runtime gets one create attempt even if listing failed.
            # After a create failure, only a successful empty list permits another create.
            if not created and not self.stopped and (attempt == 1 or listed):
                recovered = attempt > 1 and existing
                try:
                    if not recovered:
                        result = mcp.call("create_session", parent=runtime)
                        name = resource_name(result, "session", SESSION_NAME)
                        if name.rsplit("/sessions/", 1)[0] != runtime:
                            raise ProbeError("response_invalid")
                    created = True
                    emit("create_session", "pass", attempt=attempt,
                         elapsed_s=round(monotonic() - created_at, 3), recovered_from_list=recovered)
                except Exception as error:
                    emit("create_session", "fail", attempt=attempt, **diagnostic_error_fields(error, credentials))

            if listed and created:
                return True
            if self.stopped:
                break
        return False

    def diagnose_create(self, mcp, credentials):
        stage = "initialize"
        try:
            self.check_stop()
            mcp.initialize()
            emit(stage, "pass")
            stage = "tools_list"
            mcp.list_tools()
            if mcp.headers.get("Mcp-Session-Id"):
                credentials = [mcp.headers["Mcp-Session-Id"], *credentials]
            emit(stage, "pass")
        except Exception as error:
            emit(stage, "fail", **failure_fields(error))
            return

        collected = True
        for stage in ("get_subscription", "list_runtimes", "list_runtime_specs"):
            try:
                self.check_stop()
                pages = (mcp.call(stage),) if stage == "get_subscription" else self.resource_pages(mcp, stage)
                for page_number, page in enumerate(pages, 1):
                    emit(stage, "pass", page=page_number, response=redact_diagnostic(page, credentials))
            except Exception as error:
                collected = False
                emit(stage, "fail", **failure_fields(error))

        accelerator = self.args.spec_accelerator
        spec = dict(variant="VARIANT_CPU" if accelerator == "NONE" else "VARIANT_GPU",
                    accelerator=accelerator, shape="SHAPE_STANDARD")
        runtime_id = f"ptc-{secrets.token_hex(6)}-{uuid4().hex}"
        requested = "runtimes/" + runtime_id
        try:
            self.check_stop()
            mcp.check_args("create_runtime", ("runtime", "runtimeId", "requestId"))
            mcp.check_args("delete_runtime", ("name",))
            mcp.check_args("list_runtimes", ())
            mcp.check_runtime_spec(spec)
        except Exception as error:
            emit("schema_check", "fail", **failure_fields(error))
            return

        started = monotonic()
        runtime = None
        sessions_ok = False
        try:
            result = self.create_runtime(mcp, dict(runtime={"runtimeSpec": spec},
                                                   runtimeId=runtime_id, requestId=str(uuid4())), 1)
            runtime = resource_name(result, "runtime", RUNTIME_NAME)
            created_at = monotonic()
            emit("create_runtime", "pass", runtime=redact_diagnostic(runtime, credentials),
                 requested_runtime=requested, spec_label=spec_label(spec))
        except Exception as error:
            emit("create_runtime", "fail", requested_runtime=requested, spec_label=spec_label(spec),
                 **diagnostic_error_fields(error, credentials))
        else:
            sessions_ok = self.diagnose_kernel_sessions(mcp, runtime, credentials, created_at)
        finally:
            if runtime is None:
                try:
                    if self.runtime_exists(mcp, requested):
                        runtime = requested
                    else:
                        emit("verify_runtime_deleted", "pass")
                except Exception:
                    runtime = requested
            if runtime is not None:
                deleted, verified = self.delete_and_verify(mcp, "runtime", runtime)
                if verified:
                    self.compute_seconds = round(monotonic() - started, 3)
                else:
                    emit("cleanup", "fail", cleanup="unverified", requested_runtime=requested)
                if collected and sessions_ok and deleted and verified:
                    self.results["lifecycle"] = "pass"

    def runtime_listed(self, mcp, runtime):
        try:
            self.check_stop()
            result = tool_payload(mcp.call_raw("list_runtimes"), allow_empty=True)
            listed = resource_list_contains(result, "runtimes", runtime)
            if not listed and result.get("nextPageToken"):
                raise ProbeError("listing_incomplete")
            return {"listed": listed}
        except Exception as error:
            return {"listed": False, "list_error_type": classify(error)}

    def lifecycle(self, mcp):
        runtime = session = possible_orphan = None
        orphan_needs_delete = False
        runtimes = {}
        started = baseline_at = None
        create_attempted = False
        verified = False
        session_deleted = session_verified = runtime_deleted = False
        exercised = False
        stage = "initialize"
        diagnostics = {}
        try:
            self.check_stop()
            mcp.initialize()
            emit(stage, "pass")
            stage = "tools_list"
            names, args = mcp.list_tools()
            emit(stage, "pass", tools=names, tool_arguments=args, tool_schemas={
                name: bounded_schema(mcp.schemas[name]) for name in names
            })
            stage = "get_subscription"
            raw = mcp.call_raw(stage)
            if not raw.get("isError"):
                diagnostics["shape"] = response_shape(raw)
            tier = tool_payload(raw).get("tier")
            emit(stage, "pass", tier=tier if is_enum(tier) else "other", **diagnostics)
            diagnostics.clear()
            stage = "list_runtime_specs"
            raw = mcp.call_raw(stage)
            if not raw.get("isError"):
                diagnostics["shape"] = response_shape(raw)
            specs, total = specs_from(tool_payload(raw))
            emit(stage, "pass", eligible_specs=[spec_label(spec) for spec in specs],
                 total_spec_count=total, eligible_spec_count=len(specs), **diagnostics)
            diagnostics.clear()
            if self.args.dry_run:
                self.dry_run_complete = True
                return
            accelerator = self.args.spec_accelerator
            spec = next((spec for spec in specs if spec == {
                "variant": "VARIANT_CPU" if accelerator == "NONE" else "VARIANT_GPU",
                "accelerator": accelerator,
                "shape": "SHAPE_STANDARD",
            }), None)
            stage = "create_runtime"
            if spec is None:
                emit(stage, "skip", error_type="no_eligible_spec")
                return

            stage = "schema_check"
            # Check cleanup arguments before allocating anything.
            for tool, keys in TOOL_ARGS.items():
                mcp.check_args(tool, keys)
            mcp.check_runtime_spec(spec)
            emit(stage, "pass")
            stage = "create_runtime"
            diagnostics["spec_label"] = spec_label(spec)
            self.check_stop()
            started = monotonic()
            created_at = datetime.now(timezone.utc) if self.args.extended else None
            arguments = dict(runtime={"runtimeSpec": spec}, requestId=str(uuid4()))
            runtime_id = "portico-probe-" + secrets.token_hex(8) if self.args.runtime_id else None
            create_attempted = True
            if runtime_id is not None:
                diagnostics.update(runtime_id_requested=True, runtime_id_honored=False)
                arguments["runtimeId"] = runtime_id
                try:
                    result = self.create_runtime(mcp, arguments, CREATE_ATTEMPTS)
                except Exception as error:
                    possible_orphan = "runtimes/" + runtime_id
                    try:
                        orphan_needs_delete = self.runtime_exists(mcp, possible_orphan)
                    except Exception as list_error:
                        orphan_needs_delete = True
                        emit(stage, "fail", error_type=classify(error), orphan_check="fail",
                             orphan_check_error_type=classify(list_error), **diagnostics)
                        return
                    emit(stage, "fail", error_type=classify(error),
                         orphan_found=orphan_needs_delete, **diagnostics)
                    self.check_stop()
                    diagnostics["runtime_id_fallback"] = True
                    del arguments["runtimeId"]
                    arguments["requestId"] = str(uuid4())
                    result = self.create_runtime(mcp, arguments, 1)
            else:
                result = self.create_runtime(mcp, arguments, CREATE_ATTEMPTS)
            runtime = resource_name(result, "runtime", RUNTIME_NAME)
            runtimes[runtime] = None
            if runtime_id is not None:
                diagnostics["runtime_id_honored"] = (
                    "runtimeId" in arguments and runtime == "runtimes/" + runtime_id)
            emit(stage, "pass", seconds=round(monotonic() - started, 3),
                 **self.runtime_listed(mcp, runtime), **diagnostics)
            diagnostics.clear()

            connection = {}
            stage = "get_runtime"
            self.check_stop()
            try:
                connection = runtime_connection(mcp, runtime)
                baseline_at = monotonic()
                if self.args.extended:
                    proxy_base(connection)
                    pattern = "*.*.prod.r.colab.dev"
                else:
                    pattern = host_pattern(required_text(connection, "url"))
                self.results["connection"] = "pass"
                emit(stage, "pass", host_pattern=pattern)
            except Exception as error:
                emit(stage, "fail", **failure_fields(error))

            if "runtimeId" in arguments:
                self.repeat_create(mcp, "create_replay", arguments, runtime, runtimes)
                self.repeat_create(mcp, "create_collision", dict(arguments, requestId=str(uuid4())),
                                   runtime, runtimes)

            raw = None
            stage = "create_session"
            self.check_stop()
            raw = mcp.call_raw(stage, parent=runtime)
            result = tool_payload(raw)
            candidate = resource_name(result, "session", SESSION_NAME)
            if candidate.rsplit("/sessions/", 1)[0] != runtime:
                raise ProbeError("response_invalid")
            session = candidate
            emit(stage, "pass")
            raw = None
            stage = "execute_code"
            self.check_stop()
            raw = mcp.call_raw(stage, session=session, code="print(6*7)", executionId=str(uuid4()))
            result = tool_payload(raw)
            if (str(result.get("stdout", "")).strip() != "42" or result.get("stderr")
                    or result.get("executionError") or result.get("outputTruncated")):
                raise ProbeError("execution_mismatch")
            emit(stage, "pass")
            raw = None
            stage = "list_sessions"
            self.check_stop()
            raw = mcp.call_raw(stage, parent=runtime)
            result = tool_payload(raw, allow_empty=True)
            if not resource_list_contains(result, "sessions", session):
                raise ProbeError("listing_incomplete" if result.get("nextPageToken") else "session_missing")
            emit(stage, "pass")
            exercised = True
            if self.args.extended:
                stage = "extended"
                ExtendedProbe(self, mcp, session, connection).run(created_at, baseline_at)
        except Exception as error:
            if (stage in {"create_session", "execute_code", "list_sessions"}
                    and raw is not None and not isinstance(error, ToolError)):
                diagnostics["shape"] = response_shape(raw, redact=self.args.runtime_id)
            emit(stage, "fail", **failure_fields(error, **diagnostics))
            if stage == "create_runtime" and create_attempted and runtime is None:
                self.list_runtimes(mcp, after_failure=True)
        finally:
            try:
                if session:
                    session_deleted, session_verified = self.delete_and_verify(
                        mcp, "session", session, parent=runtime)
            finally:
                cleanup = [self.delete_and_verify(mcp, "runtime", name)
                           for name in runtimes if name != possible_orphan]
                if possible_orphan is not None:
                    if not orphan_needs_delete:
                        try:
                            orphan_needs_delete = self.runtime_exists(mcp, possible_orphan)
                        except Exception:
                            orphan_needs_delete = True
                    if orphan_needs_delete:
                        cleanup.append(self.delete_and_verify(
                            mcp, "runtime", possible_orphan, allow_missing=True))
                    else:
                        emit("verify_runtime_deleted", "pass")
                        cleanup.append((True, True))
                if cleanup:
                    runtime_deleted = all(deleted for deleted, _ in cleanup)
                    verified = all(confirmed for _, confirmed in cleanup)
                if verified:
                    self.compute_seconds = round(monotonic() - started, 3)
                elif started is not None:
                    emit("cleanup", "fail", cleanup="unverified")
                    print("Check Colab and stop the runtime from this probe.",
                          file=sys.stderr, flush=True)
        if exercised and session_deleted and session_verified and runtime_deleted and verified:
            self.results["lifecycle"] = "pass"

    def delete_and_verify(self, mcp, resource, name, *, allow_missing=False, **list_arguments):
        stage = "delete_" + resource
        deleted = False
        raw = None
        try:
            arguments = {"allowMissing": True} if allow_missing else {}
            raw = mcp.call_raw(stage, name=name, **arguments)
            tool_payload(raw, allow_empty=True)
            deleted = True
            emit(stage, "pass")
        except Exception as error:
            diagnostics = {}
            if raw is not None and not isinstance(error, ToolError):
                diagnostics["shape"] = response_shape(raw, redact=self.args.runtime_id)
            emit(stage, "fail", **failure_fields(error, **diagnostics))
        stage = "verify_" + resource + "_deleted"
        raw = None
        try:
            if resource == "runtime" and (self.args.runtime_id or self.args.diagnose_create):
                still_present = self.runtime_exists(mcp, name)
            else:
                field = resource + "s"
                raw = mcp.call_raw("list_" + field, **list_arguments)
                result = tool_payload(raw, allow_empty=True)
                still_present = resource_list_contains(result, field, name)
                if result.get("nextPageToken"):
                    raise ProbeError("listing_incomplete")
            if still_present:
                raise ProbeError("resource_still_present")
            emit(stage, "pass")
            return deleted, True
        except Exception as error:
            diagnostics = {}
            if raw is not None and not isinstance(error, ToolError):
                diagnostics["shape"] = response_shape(raw, redact=self.args.runtime_id)
            emit(stage, "fail", **failure_fields(error, **diagnostics))
            return deleted, False


class ArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        raise ProbeError("arguments_invalid")


def main(argv=None):
    parser = ArgumentParser(allow_abbrev=False)
    parser.add_argument("--client-file", required=True)
    parser.add_argument("--quota-project", required=True)
    parser.add_argument("--spec-accelerator", help="Defaults to L4 for diagnosis, T4 otherwise.")
    refresh_files = parser.add_mutually_exclusive_group()
    refresh_files.add_argument("--save-refresh-token")
    refresh_files.add_argument("--refresh-token-file")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--extended", action="store_true")
    mode.add_argument("--list-only", action="store_true")
    mode.add_argument("--diagnose-create", action="store_true",
                      help="Show redacted Colab responses and diagnose runtime and kernel session creation.")
    parser.add_argument("--runtime-id", action="store_true",
                        help="With --extended, probe a caller-supplied runtime ID.")
    parser.add_argument("--extended-only", action="append", choices=EXTENDED_STAGES,
                        help="With --extended, run only this stage (repeat to select several).")
    parser.add_argument("--port", type=int, default=0)
    try:
        args = parser.parse_args(argv)
        if args.spec_accelerator is None:
            args.spec_accelerator = "L4" if args.diagnose_create else "T4"
        if (not 0 <= args.port <= 65535
                or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.quota_project)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,31}", args.spec_accelerator)
                or ((args.extended_only or args.runtime_id) and not args.extended)
                or ((args.list_only or args.diagnose_create) and args.save_refresh_token)):
            raise ProbeError("arguments_invalid")
    except ProbeError as error:
        emit("arguments", "fail", error_type=classify(error))
        return 2

    probe = Probe(args, build_opener(NoRedirect()))
    signals = (signal.SIGINT, signal.SIGTERM)
    handlers = {sig: signal.signal(sig, probe.stop) for sig in signals}
    try:
        probe.run()
    except Exception as error:
        emit("probe", "fail", **failure_fields(error))
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    passed = all(value == "pass" for value in probe.results.values())
    summary_fields = {}
    if args.diagnose_create:
        passed = probe.results["oauth"] == probe.results["lifecycle"] == "pass"
        summary_fields["diagnose_create"] = True
    if args.dry_run:
        passed = probe.results["oauth"] == "pass" and probe.dry_run_complete
        summary_fields["dry_run"] = True
    if args.list_only:
        passed = probe.list_complete
        summary_fields["list_only"] = True
    if args.extended:
        extended = probe.extended_results
        summary_fields["extended"] = extended
        selected = args.extended_only or EXTENDED_STAGES
        if "token" in selected:
            summary_fields["token_refresh"] = probe.token_refresh
        passed = (passed and (probe.expiry_checked or set(selected) == {"token"})
                  and ("token" not in selected or probe.token_refresh != "error")
                  and ("background" not in selected or extended["background"] == "pass")
                  and ("drive" not in selected or extended["drive_mount"] == "pass")
                  and ("files" not in selected
                       or all(value == "pass" for name, value in extended["files"].items()
                              if name != "verify_uploads")))
    passed = passed and not probe.stopped
    emit("summary", "pass" if passed else "fail", **probe.results,
         compute_estimate_seconds=probe.compute_seconds, **summary_fields)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
