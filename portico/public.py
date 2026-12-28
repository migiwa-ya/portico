"""Shared public input, catalog routing, and response contracts."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
import re
from time import monotonic, time
from types import MappingProxyType
from typing import Callable, Mapping, Optional, Union
from uuid import uuid4

from .catalog import Catalog, CatalogError
from .chat import ChatInput, ChatPort, Delivery, NEUTRAL_CHAT, token_limit
from .contracts import (Deadline, ErrorCode, Image, Inference, Media, Message, ProviderFailure, ProviderResult,
                        Text, ToolCall, Usage, valid_modality_tokens)
from .core import InvalidRequest, UsageEvent
from .managed import IDENTIFIER
from .media import AUDIO_FORMATS, MEDIA_LIMIT_BYTES, matches_media_signature
from .credentials import contains_credential


JSON_TYPE = "application/json"
SSE_TYPE = "text/event-stream"
MODELS_PATH = "/v1/models"
CHAT_PATH = "/v1/chat/completions"
CHAT_REQUIRED_FIELDS = frozenset(("model", "messages"))
CHAT_FIELDS = CHAT_REQUIRED_FIELDS | {
    "stream", "stream_options", "max_tokens", "max_completion_tokens", "reasoning_effort",
    "session", "tools", "tool_choice", "store",
}
PUBLIC_FIELD_NAME = re.compile(r"[a-z0-9_]{1,64}")
FINISH_REASONS = ("stop", "length", "content_filter")
SESSION_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,128}")
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
TOOL_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
MAX_TOOLS = 32
ERROR_STATUS = MappingProxyType({
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.EXPECTATION_FAILED: 417,
    ErrorCode.UNKNOWN_MODEL: 400,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.CREDENTIAL_UNAVAILABLE: 503,
    ErrorCode.UPSTREAM_FAILURE: 502,
    ErrorCode.RESPONSE_TOO_LARGE: 502,
    ErrorCode.PROTOCOL_UNSUPPORTED: 502,
    ErrorCode.EMPTY_BODY_LENGTH: 502,
    ErrorCode.REQUEST_TIMEOUT: 504,
    ErrorCode.BUSY: 503,
    ErrorCode.NOT_FOUND_OR_FORBIDDEN: 404,
    ErrorCode.AGREEMENT_REQUIRED: 403,
    ErrorCode.CAPACITY_UNAVAILABLE: 503,
    ErrorCode.INVALID_STATE: 409,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.CLEANUP_UNCONFIRMED: 502,
    ErrorCode.SESSION_LEDGER_UNAVAILABLE: 503,
    ErrorCode.OUTCOME_UNKNOWN: 502,
})
IMAGE_SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff",
                    "image/gif": (b"GIF87a", b"GIF89a")}


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("non-JSON constant")


def _parse_int(value):
    if len(value) > 20:
        raise ValueError("oversize JSON integer")
    return int(value)


def read_json(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=_reject_constant, parse_int=_parse_int)


def _object(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required + optional):
        raise InvalidRequest()
    return value


def _text(value):
    if not isinstance(value, str):
        raise InvalidRequest()
    value.encode("utf-8", "strict")
    return value


def _tool_string(value, pattern):
    if not pattern.fullmatch(_text(value)):
        raise InvalidRequest()
    return value


def _tool_request(request):
    tools = request.get("tools", [])
    if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
        raise InvalidRequest()
    names = set()
    for item in tools:
        item = _object(item, ("type", "function"))
        function = _object(item["function"], ("name",), ("description", "parameters", "strict"))
        name = _tool_string(function["name"], TOOL_NAME)
        if item["type"] != "function" or name in names:
            raise InvalidRequest()
        names.add(name)
        if "description" in function:
            _text(function["description"])
        if "parameters" in function:
            if not isinstance(function["parameters"], dict):
                raise InvalidRequest()
            json_bytes(function["parameters"])
        if "strict" in function and type(function["strict"]) is not bool:
            raise InvalidRequest()
    choice = None
    if "tool_choice" in request:
        choice = request["tool_choice"]
        if not names:
            raise InvalidRequest()
        if choice not in ("auto", "none", "required"):
            fields = _object(choice, ("type", "function"))
            function = _object(fields["function"], ("name",))
            if fields["type"] != "function" or _tool_string(function["name"], TOOL_NAME) not in names:
                raise InvalidRequest()
    return (tuple(tools) if "tools" in request else None), choice


def parse_tool_calls(raw):
    if not isinstance(raw, list) or len(raw) > MAX_TOOLS:
        raise InvalidRequest()
    calls = []
    for item in raw:
        item = _object(item, ("id", "type", "function"))
        function = _object(item["function"], ("name", "arguments"))
        arguments = _text(function["arguments"])
        if item["type"] != "function" or not isinstance(read_json(arguments.encode("utf-8")), dict):
            raise InvalidRequest()
        calls.append(ToolCall(_tool_string(item["id"], TOOL_ID),
                              _tool_string(function["name"], TOOL_NAME), arguments))
    if len({call.id for call in calls}) != len(calls):
        raise InvalidRequest()
    return tuple(calls)


def tool_call_texts(calls):
    for call in calls:
        yield call.id
        yield call.name
        yield call.arguments
        arguments = read_json(call.arguments.encode("utf-8"))
        yield json_bytes(arguments).decode("utf-8")
        yield from _json_strings(arguments)


def _json_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _json_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _json_strings(child)


@dataclass(frozen=True)
class RequestInput:
    model: str
    messages: tuple
    stream: bool
    include_usage: bool
    max_tokens: Optional[int]
    reasoning_effort: Optional[str]
    session: Optional[str]
    tools_enabled: bool
    tools: Optional[tuple]
    tool_choice: Optional[Union[str, Mapping]]


def _request_input(body):
    return _chat_request(read_json(body))


class _ChatFieldError(InvalidRequest):
    def __init__(self, message, field=None, *, reason=None, details=None):
        super().__init__(message)
        self.field = field
        self.reason = reason
        self.details = details


def _chat_request(value):
    if not isinstance(value, dict):
        raise InvalidRequest()
    for key in value:
        if key not in CHAT_FIELDS:
            field = key if PUBLIC_FIELD_NAME.fullmatch(key) else None
            raise _ChatFieldError("Unsupported top-level field", field)
    if value.get("store", False) is not False:
        raise _ChatFieldError("Only false is supported for 'store'.")
    if not CHAT_REQUIRED_FIELDS <= value.keys():
        raise InvalidRequest()
    request = value
    model = _text(request["model"])
    messages = request["messages"]
    stream = request.get("stream", False)
    if not model or not isinstance(messages, list) or not messages or type(stream) is not bool:
        raise InvalidRequest()
    history = any(isinstance(item, dict) and (item.get("role") == "tool" or "tool_calls" in item)
                  for item in messages)
    tools_enabled = history or "tools" in request or "tool_choice" in request
    include_usage = False
    if "stream_options" in request:
        options = _object(request["stream_options"], ("include_usage",))
        include_usage = options["include_usage"]
        if not stream or type(include_usage) is not bool:
            raise InvalidRequest()
    max_tokens = None
    for key in ("max_tokens", "max_completion_tokens"):
        if key in request:
            value = request[key]
            if type(value) is not int or value < 1 or (max_tokens is not None and value != max_tokens):
                raise InvalidRequest()
            max_tokens = value
    effort = _text(request["reasoning_effort"]) if "reasoning_effort" in request else None
    session = _text(request["session"]) if "session" in request else None
    if session is not None and not SESSION_PATTERN.fullmatch(session):
        raise InvalidRequest()
    tools, tool_choice = _tool_request(request)
    return RequestInput(model, tuple(messages), stream, include_usage, max_tokens, effort, session,
                        tools_enabled, tools, tool_choice)


def _decode_base64(payload):
    data = b64decode(payload, validate=True)
    if not data or b64encode(data).decode("ascii") != payload:
        raise ValueError()
    return data


def _image(value, allowed_mime, image_limit):
    fields = _object(value, ("url",))
    url = _text(fields["url"])
    match = re.match(r"data:(image/[a-z]+);base64,", url)
    if match is None:
        raise InvalidRequest()
    mime = match[1]
    if mime not in allowed_mime:
        raise _ChatFieldError("Unsupported image MIME type for", "image_url", reason="image_mime_unsupported")
    payload = url[match.end():]
    try:
        data = _decode_base64(payload)
    except ValueError:
        raise _ChatFieldError("Invalid image Base64 for", "image_url", reason="image_base64_invalid") from None
    if len(data) > image_limit:
        raise _ChatFieldError(f"Decoded image is {len(data)} bytes and exceeds the {image_limit}-byte limit for",
                              "image_url", reason="image_limit_exceeded")
    matches = (data.startswith(b"RIFF") and data[8:12] == b"WEBP") if mime == "image/webp" else (
        data.startswith(IMAGE_SIGNATURES[mime])
    )
    if not matches:
        raise _ChatFieldError("Image signature does not match MIME type for", "image_url",
                              reason="image_signature_mismatch")
    return Image(data, mime)


def _tool_content(content):
    if isinstance(content, list) and content:
        parts = (_object(part, ("type", "text")) for part in content)
        text = []
        for part in parts:
            if part["type"] != "text":
                raise InvalidRequest()
            text.append(_text(part["text"]))
        return "".join(text)
    return _text(content)


def _part_error(location, reason, **details):
    part_type = location["part_type"]
    return _ChatFieldError(f"Invalid content part ({part_type})", reason=reason,
                           details={**location, "reason": reason, **details})


def _media(block, model, location):
    kind = block["type"]
    allowed = model.video_mime if kind == "file" else model.audio_mime
    if not allowed:
        raise _part_error(location, "part_type_unsupported")
    try:
        _object(block, ("type", kind))
        if kind == "file":
            fields = _object(block[kind], ("file_data",), ("filename",))
            if "filename" in fields:
                _text(fields["filename"])
            header, _, payload = _text(fields["file_data"]).partition(",")
            mime = next((value for value in allowed if header == f"data:{value};base64"), None)
        else:
            fields = _object(block[kind], ("data", "format"))
            mime = AUDIO_FORMATS.get(_text(fields["format"]))
            payload = _text(fields["data"])
    except (ValueError, TypeError):
        raise _part_error(location, "media_part_invalid") from None
    if mime not in allowed:
        raise _part_error(location, "media_format_unsupported")
    try:
        data = _decode_base64(payload)
    except ValueError:
        raise _part_error(location, "media_base64_invalid") from None
    if len(data) > MEDIA_LIMIT_BYTES:
        raise _part_error(location, "media_limit_exceeded",
                          decoded_bytes=len(data), limit_bytes=MEDIA_LIMIT_BYTES)
    if not matches_media_signature(data, mime):
        raise _part_error(location, "media_signature_mismatch")
    return Media(data, mime)


def _messages(raw, model, image_limit):
    messages = []
    pending = set()
    for message_index, item in enumerate(raw):
        role = item.get("role") if isinstance(item, dict) else None
        if role == "tool":
            message = _object(item, ("role", "content", "tool_call_id"))
            call_id = _tool_string(message["tool_call_id"], TOOL_ID)
            if call_id not in pending:
                raise InvalidRequest()
            pending.remove(call_id)
            messages.append(Message("tool", _tool_content(message["content"]), tool_call_id=call_id))
            continue
        if pending:
            raise InvalidRequest()
        optional = ("reasoning_content",) if role == "assistant" else ()
        if role == "assistant" and item.get("reasoning_content") is not None:
            _text(item["reasoning_content"])
        if role == "assistant" and "tool_calls" in item:
            message = _object(item, ("role", "tool_calls"), ("content",) + optional)
            calls = parse_tool_calls(message["tool_calls"])
            if not calls:
                raise InvalidRequest()
            content = message.get("content")
            pending.update(call.id for call in calls)
            messages.append(Message("assistant", None if content is None else _tool_content(content), calls))
            continue
        message = _object(item, ("role", "content"), optional)
        role, content = message["role"], message["content"]
        if role not in ("system", "user", "assistant"):
            raise InvalidRequest()
        if isinstance(content, str):
            messages.append(Message(role, _text(content)))
            continue
        if not isinstance(content, list) or not content:
            raise InvalidRequest()
        parts = []
        for part_index, block in enumerate(content):
            kind = block.get("type") if isinstance(block, dict) else None
            part_type = kind if isinstance(kind, str) and PUBLIC_FIELD_NAME.fullmatch(kind) else "unknown"
            location = {"message_index": message_index, "part_index": part_index, "part_type": part_type}
            if kind == "text" and block.keys() == {"type", "text"}:
                parts.append(Text(_text(block["text"])))
            elif role == "user" and kind == "image_url" and block.keys() == {"type", "image_url"}:
                image = _object(block["image_url"], ("url",))
                if _text(image["url"]).startswith(("data:video/", "data:audio/")):
                    raise _part_error(location, "media_in_image_url")
                parts.append(_image(image, model.public_mime, image_limit))
            elif role == "user" and kind in ("file", "input_audio"):
                parts.append(_media(block, model, location))
            elif kind in ("text", "image_url"):
                raise InvalidRequest()
            else:
                raise _part_error(location, "part_type_unsupported")
        messages.append(Message(role, tuple(parts)))
    if pending:
        raise InvalidRequest()
    return tuple(messages)


def validate_managed_selection(catalog: Catalog, default: str, batch: str, fallback: Optional[str] = None):
    """Check configured regular seats before an operator's caller selects a model."""
    regular = {model.id for model in catalog.models if model.state == "enabled" and model.selection == "regular"}
    slots = (default, batch) if fallback is None else (default, batch, fallback)
    if any(not isinstance(seat, str) or seat not in regular for seat in slots):
        raise CatalogError("managed selection requires enabled regular seats")


def _valid_count(value):
    return type(value) is int and 0 <= value < 2**63


def valid_cost(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _usage_fields(usage):
    fields = {key: getattr(usage, key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")
              if getattr(usage, key) is not None}
    if usage.reasoning_tokens is not None:
        fields["completion_tokens_details"] = {"reasoning_tokens": usage.reasoning_tokens}
    prompt_details = {key: getattr(usage, key) for key in ("cached_tokens", "cache_write_tokens")
                      if getattr(usage, key) is not None}
    if usage.modality_tokens is not None:
        prompt_details["modality_tokens"] = usage.modality_tokens
    if prompt_details:
        fields["prompt_tokens_details"] = prompt_details
    if usage.list_cost is not None:
        fields["cost"] = usage.list_cost
    return fields


def _sse(value):
    return b"data: " + json_bytes(value) + b"\n\n"


@dataclass(frozen=True)
class Response:
    status: int
    content_type: str
    body: bytes
    completion: Optional[dict] = None
    reason: Optional[str] = None


def error_response(code, *, message=None, reason=None, details=None):
    error = {"code": code.value}
    if message is not None:
        error["message"] = message
    body = {"error": error}
    if details is not None:
        body["error_details"] = details
    return Response(ERROR_STATUS[code], JSON_TYPE, json_bytes(body), reason=reason)


def _completion(request, result):
    usage = _usage_fields(result.usage)
    common = {"id": "chatcmpl-" + uuid4().hex, "created": int(time()), "model": request.model}
    if result.upstream_model is not None:
        common["upstream_model"] = result.upstream_model
    evidence = {"id": common["id"], "reply_sha256": sha256(result.reply.encode()).hexdigest(),
                "finish_reason": result.finish_reason, "usage": usage}
    if not request.stream:
        choice = {"index": 0, "message": {"role": "assistant", "content": result.reply},
                  "finish_reason": result.finish_reason}
        if result.tool_calls:
            choice["message"].update(content=result.reply or None,
                                     tool_calls=[call.wire() for call in result.tool_calls])
        body = json_bytes(dict(common, object="chat.completion", choices=[choice], usage=usage))
        return Response(200, JSON_TYPE, body, evidence)
    common["object"] = "chat.completion.chunk"
    delta = {"index": 0, "delta": {"role": "assistant", "content": result.reply}, "finish_reason": None}
    if result.tool_calls:
        delta["delta"].update(content=result.reply or None,
                              tool_calls=[dict(call.wire(), index=i) for i, call in enumerate(result.tool_calls)])
    end = {"index": 0, "delta": {}, "finish_reason": result.finish_reason}
    body = _sse(dict(common, choices=[delta])) + _sse(dict(common, choices=[end]))
    if request.include_usage:
        body += _sse(dict(common, choices=[], usage=usage))
    return Response(200, SSE_TYPE, body + b"data: [DONE]\n\n", evidence)


class PublicService:
    def __init__(self, catalog: Catalog, routes: Mapping[str, Inference], *, session: str, image_limit: int, output_limit: int,
                 local_token: Optional[str], usage_sink: Optional[Callable[[UsageEvent], None]] = None,
                 presets: Optional[Mapping[str, ChatPort]] = None, allow_tools: bool = True,
                 listed_explicit_models=()):
        if catalog.schema_version != 1 or any(not callable(getattr(route, "call", None)) for route in routes.values()):
            raise CatalogError("invalid public route registry")
        enabled = {model.id: model for model in catalog.models if model.state == "enabled"}
        for model in enabled.values():
            if model.lane_id not in routes or not model.upstream_model:
                raise CatalogError("unresolved public route")
        self.catalog = catalog
        self.enabled = MappingProxyType(enabled)
        self.routes = MappingProxyType(dict(routes))
        self.presets = MappingProxyType(dict(presets or {}))
        self.session = session
        self.image_limit = image_limit
        self.output_limit = output_limit
        self.local_token = local_token
        self.usage_sink = usage_sink
        self.allow_tools = allow_tools
        self.model_list = json_bytes({"object": "list", "data": [
            {"id": model.id, "object": "model", "created": 0, "owned_by": "portico"}
            for model in enabled.values() if model.selection == "regular" or model.id in listed_explicit_models
        ]})
        if len(self.model_list) > output_limit or self._contains_local_token(self.model_list.decode("utf-8")):
            raise CatalogError("invalid public model list")

    def models(self):
        return Response(200, JSON_TYPE, self.model_list)

    def _contains_local_token(self, value):
        return value is not None and self.local_token is not None and contains_credential(value, self.local_token)

    def _result(self, call, request, preset, render):
        prepared = call.upstream
        prepared.deadline.remaining()
        result = preset.complete(call, self.routes[prepared.lane_id])
        prepared.deadline.remaining()
        if not isinstance(result, ProviderResult) or not isinstance(result.usage, Usage):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        allowed_finishes = FINISH_REASONS
        if result.tool_calls:
            names = {item["function"]["name"] for item in (prepared.tools or ())}
            if isinstance(prepared.tool_choice, dict):
                names = {prepared.tool_choice["function"]["name"]}
            if (not names or prepared.tool_choice == "none" or result.finish_reason != "tool_calls"
                    or any(call.name not in names for call in result.tool_calls)):
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
            allowed_finishes = ("tool_calls",)
        if (not isinstance(result.reply, str) or len(result.reply.encode("utf-8")) > self.output_limit
                or result.finish_reason not in allowed_finishes or not _valid_count(result.reasoning_chars)):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        counts = (result.usage.prompt_tokens, result.usage.completion_tokens, result.usage.total_tokens,
                  result.usage.reasoning_tokens, result.usage.cached_tokens)
        cache_write = result.usage.cache_write_tokens
        if any(value is not None and not _valid_count(value) for value in (*counts, cache_write)):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        cost = result.usage.list_cost
        if cost is not None and not valid_cost(cost):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if self._contains_local_token(result.reply) or any(
                self._contains_local_token(text) for text in tool_call_texts(result.tool_calls)):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if result.upstream_model is not None and (not isinstance(result.upstream_model, str)
                or not IDENTIFIER.fullmatch(result.upstream_model)
                or self._contains_local_token(result.upstream_model)):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        modalities = result.usage.modality_tokens
        if not valid_modality_tokens(modalities):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        usage = Usage(*counts, list_cost=cost, cache_write_tokens=cache_write, modality_tokens=modalities)
        result = ProviderResult(result.reply, result.finish_reason, result.reasoning_chars, usage,
                                result.tool_calls, result.upstream_model)
        response = render(request, result)
        if (len(response.body) > self.output_limit
                or self._contains_local_token(response.body.decode("utf-8"))):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        return result, response

    def evaluate_chat(self, body, deadline: Deadline):
        return self.evaluate_request(body, deadline, parse=_request_input, render=_completion)

    def evaluate_request(self, body, deadline: Deadline, *, parse, render):
        try:
            request = parse(body)
            model = self.enabled.get(request.model)
            if model is None:
                return error_response(ErrorCode.UNKNOWN_MODEL), None
            if request.tools_enabled and not (model.public_tools and self.allow_tools):
                raise InvalidRequest()
            preset = self.presets.get(model.lane_id, NEUTRAL_CHAT)
            messages = _messages(request.messages, model, self.image_limit)
            max_tokens = token_limit(model, request.max_tokens)
            if self._contains_local_token(self.session if request.session is None else request.session):
                raise InvalidRequest()
            delivery = (Delivery.BUFFERED_STREAM if request.stream else Delivery.COMPLETE)
            chat_input = ChatInput(messages, max_tokens, request.session, request.reasoning_effort,
                                   delivery, request.tools, request.tool_choice)
            call = preset.prepare(self.catalog, model, chat_input, self.session, deadline)
        except _ChatFieldError as error:
            message = str(error)
            if error.field is not None and not self._contains_local_token(error.field):
                message += f" '{error.field}'"
            details = error.details
            if details is not None and self._contains_local_token(details["part_type"]):
                details = {**details, "part_type": "unknown"}
                message = "Invalid content part"
            return error_response(ErrorCode.INVALID_REQUEST, message=message, reason=error.reason,
                                  details=details), None
        except (TypeError, ValueError, RecursionError):
            return error_response(ErrorCode.INVALID_REQUEST), None

        started = monotonic()
        try:
            if started >= deadline.expires_at:
                return error_response(ErrorCode.REQUEST_TIMEOUT), None
            outcome, response = self._result(call, request, preset, render)
        except ProviderFailure as failure:
            # Upstream may only supply provider-side errors.
            allowed = (ErrorCode.UNAUTHORIZED, ErrorCode.CREDENTIAL_UNAVAILABLE,
                       ErrorCode.UPSTREAM_FAILURE, ErrorCode.REQUEST_TIMEOUT, ErrorCode.EMPTY_BODY_LENGTH,
                       ErrorCode.RESPONSE_TOO_LARGE)
            code = failure.code if failure.code in allowed else ErrorCode.UPSTREAM_FAILURE
            outcome, response = ProviderFailure(code), None
        except Exception:
            outcome, response = ProviderFailure(ErrorCode.UPSTREAM_FAILURE), None
        ended = monotonic()
        if ended >= deadline.expires_at:
            outcome, response = ProviderFailure(ErrorCode.REQUEST_TIMEOUT), None
        event = preset.event(call, outcome, ended - started)
        if response is None:
            response = error_response(event.error_code)
        return response, event

    def publish_chat(self, response, event):
        if event is not None and self.usage_sink is not None:
            try:
                self.usage_sink(event)
            except Exception:
                return error_response(ErrorCode.UPSTREAM_FAILURE)
        return response

    def chat(self, body, deadline):
        return self.publish_chat(*self.evaluate_chat(body, Deadline(deadline)))
