#!/usr/bin/env python3
"""Measure OpenCode Go tool calls, effort and image support with an approved API key."""

import argparse
from base64 import b64decode
from dataclasses import replace
from getpass import GetPassWarning, getpass
import json
from pathlib import Path
import re
import sys
from time import monotonic
from unicodedata import normalize
import warnings

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from lanes.api.http_transport import UrllibTransport
from presets.openai_compatible.adapter import (
    _check_finish, _check_usage, _single_choice, _text_fields, _valid_tool_call_index,
)
from presets.openai_compatible.codec import GO_ROUTE, GO_URL, GoDecodeError
from lanes.api.worker_http import AuthorizedHttpRequest, exchange
from lanes.registration import DRIVERS, read_source
from portico.chat import ChatInput, Delivery, token_limit
from portico.contracts import Deadline, ErrorCode, Image, Message, ProviderFailure, Text
from portico.core import InvalidRequest
from portico.credentials import contains_credential
from lanes.presets import registry_bytes
from portico.managed import definition_json, load_snapshot
from portico.public import FINISH_REASONS, MAX_TOOLS, TOOL_ID, TOOL_NAME as TOOL_NAME_PATTERN, read_json
from runtime.common.limits import DEFAULT_LIMITS


DEFINITION = "presets/openai_compatible/lanes/opencode-go-api/definition.json"
TIMEOUT = 60
VALUE = "portico-probe"
TOOL_NAME = "portico_echo"
PROMPT = f'Call {TOOL_NAME} exactly once with value "{VALUE}". After the tool result, reply briefly.'
TOOL = {"type": "function", "function": {
    "name": TOOL_NAME,
    "parameters": {"type": "object", "properties": {"value": {"type": "string"}},
                   "required": ["value"], "additionalProperties": False},
}}


# 64 × 64 red squares. Keep the probe independent of image libraries.
IMAGES = {
    "image/png": b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAb0lEQVR4nO3PAQkAAAyEwO9feoshgnABdLep8QUNyPEFDcjx"
        "BQ3I8QUNyPEFDcjxBQ3I8QUNyPEFDcjxBQ3I8QUNyPEFDcjxBQ3I8QUNyPEFDcjxBQ3I8QUNyPEFDcjxBQ3I8QUNyPEFDcjx"
        "BQ3IPanc8OLDQitxAAAAAElFTkSuQmCC"
    ),
    "image/jpeg": b64decode(
        "/9j/4AAQSkZJRgABAQAASABIAAD/4QBMRXhpZgAATU0AKgAAAAgAAYdpAAQAAAABAAAAGgAAAAAAA6ABAAMAAAABAAEAAKAC"
        "AAQAAAABAAAAQKADAAQAAAABAAAAQAAAAAD/7QA4UGhvdG9zaG9wIDMuMAA4QklNBAQAAAAAAAA4QklNBCUAAAAAABDUHYzZ"
        "jwCyBOmACZjs+EJ+/8AAEQgAQABAAwEiAAIRAQMRAf/EAB8AAAEFAQEBAQEBAAAAAAAAAAABAgMEBQYHCAkKC//EALUQAAIB"
        "AwMCBAMFBQQEAAABfQECAwAEEQUSITFBBhNRYQcicRQygZGhCCNCscEVUtHwJDNicoIJChYXGBkaJSYnKCkqNDU2Nzg5OkNE"
        "RUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6g4SFhoeIiYqSk5SVlpeYmZqio6Slpqeoqaqys7S1tre4ubrCw8TFxsfI"
        "ycrS09TV1tfY2drh4uPk5ebn6Onq8fLz9PX29/j5+v/EAB8BAAMBAQEBAQEBAQEAAAAAAAABAgMEBQYHCAkKC//EALURAAIB"
        "AgQEAwQHBQQEAAECdwABAgMRBAUhMQYSQVEHYXETIjKBCBRCkaGxwQkjM1LwFWJy0QoWJDThJfEXGBkaJicoKSo1Njc4OTpD"
        "REVGR0hJSlNUVVZXWFlaY2RlZmdoaWpzdHV2d3h5eoKDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXG"
        "x8jJytLT1NXW19jZ2uLj5OXm5+jp6vLz9PX29/j5+v/bAEMAAgICAgICAwICAwUDAwMFBgUFBQUGCAYGBgYGCAoICAgICAgK"
        "CgoKCgoKCgwMDAwMDA4ODg4ODw8PDw8PDw8PD//bAEMBAgICBAQEBwQEBxALCQsQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ"
        "EBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEP/dAAQABP/aAAwDAQACEQMRAD8A+L6KKK/lM/38CiiigAooooAKKKKAP//Q+L6K"
        "KK/lM/38CiiigAooooAKKKKAP//R+L6KKK/lM/38CiiigAooooAKKKKAP//S+L6KKK/lM/38CiiigAooooAKKKKAP//Z"
    ),
}


def select_seats(requested, read=read_source):
    registry = registry_bytes()
    raw = read(DEFINITION)

    def source(name):
        return raw if name == DEFINITION else read(name)

    original = load_snapshot(registry, source, DRIVERS)
    go = {seat.id: seat for seat in original.seats.values() if seat.preset.id == GO_ROUTE}
    selected = tuple(dict.fromkeys(requested)) if requested else tuple(
        seat.id for seat in go.values() if seat.state == "enabled")
    if not selected or any(name not in go or go[name].state not in ("enabled", "pending-verification")
                           for name in selected):
        raise ValueError("invalid seat selection")
    definition = definition_json(raw)
    if definition["wire"] != "chat-completions" or definition["endpoint"] != GO_URL:
        raise ValueError("invalid Go definition")
    for seat in definition["seats"]:
        if seat["id"] in selected:
            seat["capabilities"]["tools"] = True
            # The normal binder only seals requests for enabled seats.
            seat["state"] = "enabled"
    raw = json.dumps(definition).encode("utf-8")
    snapshot = load_snapshot(registry, source, DRIVERS)
    binding = snapshot.bindings[go[selected[0]].preset.binding]
    if binding.auth_header != "authorization" or binding.auth_kind != "bearer":
        raise ValueError("invalid Go binding")
    return snapshot, selected


def finish_detail(reason):
    if reason is None:
        return "finish_reason_missing"
    if reason in (*FINISH_REASONS, "tool_calls"):
        return f"finish_reason_{reason}"
    return "finish_reason_other"


EXTRA_KEY_NAMES = frozenset((
    "index", "name", "arguments", "id", "type", "function", "content", "role",
    "refusal", "annotations", "audio", "reasoning_content", "reasoning",
    "tool_call_id", "extra_content", "thought_signature",
))
MESSAGE_KEYS = {"role", "content", "reasoning_content", "tool_calls"}
DECODER_ERROR_TYPES = {
    GoDecodeError: "GoDecodeError",
    InvalidRequest: "InvalidRequest",
    ProviderFailure: "ProviderFailure",
}


def safe_extra_keys(keys):
    return sorted(keys & EXTRA_KEY_NAMES) + ["other"] * len(keys - EXTRA_KEY_NAMES)


def tool_calls_detail(calls, diagnostics):
    if not isinstance(calls, list) or len(calls) > MAX_TOOLS:
        return "tool_calls_type"
    for position, call in enumerate(calls):
        if not isinstance(call, dict):
            return "tool_call_not_object"
        if not _valid_tool_call_index(call, position):
            return "tool_call_index"
    ids = []
    for call in calls:
        extras = call.keys() - {"id", "type", "function", "index"}
        if extras:
            diagnostics["extra_keys"] = safe_extra_keys(extras)
            return "tool_call_extra_keys"
        if "id" not in call:
            return "tool_call_id_missing"
        if "type" not in call:
            return "tool_call_type_value"
        function = call.get("function")
        if not isinstance(function, dict):
            return "function_not_object"
        extras = function.keys() - {"name", "arguments"}
        if extras:
            diagnostics["extra_keys"] = safe_extra_keys(extras)
            return "function_extra_keys"
        if "name" not in function:
            return "function_name_type"
        arguments = function.get("arguments")
        if isinstance(arguments, dict):
            return "arguments_type_object"
        if not isinstance(arguments, str):
            return "arguments_type"
        # parse_tool_calls validates argument text before checking the call type.
        try:
            encoded_arguments = arguments.encode("utf-8")
        except UnicodeEncodeError:
            return "arguments_not_json"
        if call["type"] != "function":
            return "tool_call_type_value"
        try:
            if not isinstance(read_json(encoded_arguments), dict):
                return "arguments_not_json"
        except (ValueError, RecursionError):
            return "arguments_not_json"
        call_id = call["id"]
        if call_id is None or call_id == "":
            return "tool_call_id_missing"
        if not isinstance(call_id, str) or not TOOL_ID.fullmatch(call_id):
            return "tool_call_id_type"
        name = function["name"]
        if not isinstance(name, str) or not TOOL_NAME_PATTERN.fullmatch(name):
            return "function_name_type"
        ids.append(call_id)
    return "unknown" if len(set(ids)) != len(ids) else None


def json_decode_detail(body, *, rules, allow_tools, diagnostics):
    # Follow the JSON adapter's validation order after the real decoder rejects the body.
    try:
        event = read_json(body)
    except (ValueError, RecursionError):
        return "body_not_json"
    if not isinstance(event, dict):
        return "no_choices"
    if "error" in event:
        return "unknown"
    try:
        choice = _single_choice(event)
    except (KeyError, GoDecodeError):
        return "no_choices"
    message = choice.get("message")
    if not isinstance(message, dict):
        return "no_message"
    extras = message.keys() - MESSAGE_KEYS
    if extras:
        diagnostics["message_extra_keys"] = safe_extra_keys(extras)
    if "function_call" in message:
        return "message_function_call"
    if "tool_calls" in message and not allow_tools:
        return "tool_call_type"
    try:
        _text_fields(message, allow_tools)
    except (ValueError, GoDecodeError):
        return "content_type"
    calls = message.get("tool_calls", [])
    detail = tool_calls_detail(calls, diagnostics)
    if detail is not None:
        return detail
    if "usage" in event:
        try:
            _check_usage(event["usage"], rules)
        except GoDecodeError:
            return "unknown"
    finish = choice.get("finish_reason")
    try:
        _check_finish(finish, calls)
    except GoDecodeError:
        return finish_detail(finish)
    return "unknown"


class ProbeAuth:
    def __init__(self, key, transport, delivery, *, capture_error=False):
        self.capture_error = capture_error
        self.error = {}
        self.key = key
        self.transport = transport
        self.delivery = delivery
        self.diagnostics = {"detail": "unknown"}

    def project_error(self, status, body, *, secrets):
        # Only release bounded scalar error fields, never the full body or headers.
        try:
            event = read_json(body)
        except (ValueError, RecursionError):
            return None, None
        if isinstance(event, dict):
            error = event.get("error", event if status is not None else None)
            if isinstance(error, dict):
                for field in ("code", "message"):
                    value = error.get(field)
                    if type(value) is int and field == "code":
                        self.error[field] = value
                    elif isinstance(value, str):
                        sensitive = (not value.isprintable() or len(value) > 512
                                     or any(reflected(value, secret) for secret in secrets)
                                     or re.search(r"(?i)authorization|bearer |api[ _-]?key|secret|password|token[=:]|sk-", value))
                        self.error[field] = "[redacted]" if sensitive else value
        return None, None

    def authorize(self, request):
        signed = replace(request, headers=(*request.headers, ("authorization", "Bearer " + self.key)))
        return AuthorizedHttpRequest(request, signed, "authorization", (self.key,))

    def exchange(self, request, decoder):
        self.diagnostics = {"detail": "unknown"}

        def decode(body):
            is_sse = body.lstrip().startswith((b"data:", b":", b"event:"))
            if is_sse != (self.delivery is Delivery.BUFFERED_STREAM):
                if is_sse:
                    self.diagnostics["detail"] = "body_sse_for_json"
                raise GoDecodeError()
            try:
                return decoder(body)
            except (InvalidRequest, ProviderFailure) as error:
                if self.capture_error and not is_sse:
                    self.project_error(None, body, secrets=(self.key,))
                if not is_sse:
                    # The driver binds the response rules and tool policy on the decoder.
                    self.diagnostics["detail"] = json_decode_detail(
                        body, rules=decoder.keywords["rules"], allow_tools=decoder.keywords["allow_tools"],
                        diagnostics=self.diagnostics)
                error_type = DECODER_ERROR_TYPES.get(type(error))
                if self.diagnostics["detail"] == "unknown" and error_type is not None:
                    self.diagnostics["error_type"] = error_type
                raise

        return exchange(request, decode, self, self.transport,
                        project_error=self.project_error if self.capture_error else None)


def request_chat(snapshot, seat, auth, delivery, messages, tools, effort=None):
    preset = seat.preset
    model = snapshot.settings[seat.id]
    deadline = Deadline(monotonic() + TIMEOUT)
    chat = ChatInput(messages, token_limit(model, None), None, effort, delivery, tools, None)
    call = preset.chat.prepare(snapshot.catalog, model, chat, None, deadline)
    adapter = preset.codec(auth, timeout=TIMEOUT, response_limit=DEFAULT_LIMITS["response_limit"],
                           output_limit=DEFAULT_LIMITS["output_limit"], snapshot=snapshot,
                           planner=None, egress=None, preset=preset)
    return preset.chat.complete(call, adapter)


def measure(snapshot, seat, auth, delivery, messages, stage, effort=None):
    try:
        tools = (TOOL,) if stage in ("call", "continuation") else None
        result = request_chat(snapshot, seat, auth, delivery, messages, tools, effort)
    except GoDecodeError:
        return "decode_error", None
    except ProviderFailure as failure:
        if failure.code is ErrorCode.REQUEST_TIMEOUT:
            return "timeout", None
        if failure.code is ErrorCode.EMPTY_BODY_LENGTH:
            return "decode_error", None
        status = failure.status
        if type(status) is int and 100 <= status <= 599:
            if stage == "continuation" and 400 <= status < 500:
                return "continuation_rejected", None
            return f"upstream_http_{status:03d}", None
        return "transport_error", None

    if stage == "reply":
        return ("pass" if result.reply.strip() else "decode_error"), None
    if stage == "control":
        return "pass", None
    if stage == "continuation":
        if result.finish_reason != "stop":
            auth.diagnostics["detail"] = finish_detail(result.finish_reason)
            return "decode_error", None
        if result.tool_calls or not result.reply.strip():
            return "decode_error", None
        return "pass", None

    calls = result.tool_calls
    if not calls:
        return "no_tool_call", None
    if len(calls) != 1 or calls[0].name != TOOL_NAME:
        return "wrong_tool", None
    if read_json(calls[0].arguments.encode("utf-8")) != {"value": VALUE}:
        return "wrong_arguments", None
    return "pass", Message("assistant", result.reply or None, calls)


class ProbeArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid probe arguments.\n")


class ReflectedKey(ValueError):
    pass


def reflected(text, key):
    return contains_credential(text, key) or contains_credential(normalize("NFKC", text), key)


def emit_error(message, key):
    print("!" if reflected(message, key) else message, file=sys.stderr)


def emit(record, key):
    line = json.dumps(record, ensure_ascii=True)
    if reflected(line, key):
        raise ReflectedKey()
    print(line, flush=True)


def emit_stage(record, stage, classification, auth, key):
    row = dict(record, stage=stage, classification=classification)
    if classification == "decode_error":
        row.update(auth.diagnostics)
    if auth.error:
        row["upstream_error"] = auth.error
    emit(row, key)


def probe_tools(snapshot, selected, key, transport):
    candidates = []
    initial = (Message("user", PROMPT),)
    for name in selected:
        seat = snapshot.seats[name]
        modes = [("json", Delivery.COMPLETE)]
        if snapshot.settings[name].upstream_stream:
            modes.append(("sse", Delivery.BUFFERED_STREAM))
        passed = True
        for mode, delivery in modes:
            auth = ProbeAuth(key, transport, delivery)
            record = {"check": "tools", "seat": name, "mode": mode}
            classification, assistant = measure(snapshot, seat, auth, delivery, initial, "call")
            emit_stage(record, "call", classification, auth, key)
            if assistant is not None:
                history = (*initial, assistant,
                           Message("tool", "ok", tool_call_id=assistant.tool_calls[0].id))
                classification, _ = measure(snapshot, seat, auth, delivery, history, "continuation")
                emit_stage(record, "continuation", classification, auth, key)
            elif mode == "json":
                control = (Message("user", "Reply briefly."),)
                control_classification, _ = measure(snapshot, seat, auth, delivery, control, "control")
                emit_stage(record, "control", control_classification, auth, key)
            passed = passed and classification == "pass"
        if passed:
            candidates.append(name)
    emit({"check": "tools", "candidates": candidates}, key)
    return 0 if len(candidates) == len(selected) else 1


def probe_replies(snapshot, selected, key, transport, check):
    candidates = []
    failed = False
    for name in selected:
        model = snapshot.settings[name]
        if check == "effort":
            values = model.efforts or (None,)
        else:
            values = [mime for mime in IMAGES if mime in model.public_mime]
        if not values:
            continue
        passed = True
        for value in values:
            record = {"check": check, "seat": name, "mode": "json"}
            effort = None
            if check == "effort":
                record["effort"] = effort = value
                content = "Reply with OK."
            else:
                record["mime"] = value
                content = (Text("Name the color in one word."), Image(IMAGES[value], value))
            auth = ProbeAuth(key, transport, Delivery.COMPLETE, capture_error=True)
            classification, _ = measure(snapshot, snapshot.seats[name], auth, Delivery.COMPLETE,
                                        (Message("user", content),), "reply", effort)
            emit_stage(record, "reply", classification, auth, key)
            if classification != "pass":
                passed = False
                failed = True
        if passed:
            candidates.append(name)
    emit({"check": check, "candidates": candidates}, key)
    return int(failed)


def main(argv=None):
    parser = ProbeArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--seat", action="append", default=[], metavar="ID")
    parser.add_argument("--check", action="append", choices=("tools", "effort", "image"),
                        help="repeat to combine checks (default: tools)")
    args = parser.parse_args(argv)
    try:
        snapshot, selected = select_seats(args.seat)
        with warnings.catch_warnings():
            # Fail before getpass falls back to an echoing stdin.
            warnings.simplefilter("error", GetPassWarning)
            key = getpass("OpenCode Go API key: ")
        if not key or not all(33 <= ord(char) <= 126 for char in key):
            raise ValueError("invalid key format")
    except (OSError, ValueError, KeyError, TypeError, EOFError, GetPassWarning, KeyboardInterrupt):
        print("Invalid probe input or definition.", file=sys.stderr)
        return 2
    try:
        transport = UrllibTransport()
        status = 0
        for check in dict.fromkeys(args.check or ["tools"]):
            if check == "tools":
                status |= probe_tools(snapshot, selected, key, transport)
            else:
                status |= probe_replies(snapshot, selected, key, transport, check)
        return status
    except ReflectedKey:
        emit_error("Probe output blocked.", key)
        return 1
    except (OSError, ValueError, KeyError, TypeError, ProviderFailure):
        emit_error("Probe failed.", key)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
