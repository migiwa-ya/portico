"""Anthropic Messages request preparation and single-response decoding."""

from base64 import b64encode
from dataclasses import replace
from functools import partial
import json
import logging
from types import MappingProxyType

from portico.plugins import LanePlugin
from portico.catalog import CatalogError
from portico.chat import ChatCall, ChatPreset
from portico.contracts import ErrorCode, Image, PreparedCall, ProviderFailure, ProviderResult, SealedRequest, Text, Usage
from portico.core import InvalidRequest
from portico.managed import HEADER_VALUE, fields, identifier, make_binding, project_seat, strings, validate_empty_parameters
from portico.public import parse_tool_calls, read_json

from .planning import plan_claude


EFFORTS = {"low", "medium", "high", "xhigh", "max"}
FINISHES = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length"}
REFUSAL_CATEGORIES = ("cyber", "bio", "frontier_llm", "reasoning_extraction", "general_harms")
USAGE_FIELDS = {
    "input_tokens": "prompt_tokens",
    "output_tokens": "completion_tokens",
    "cache_creation_input_tokens": "cache_write_tokens",
    "cache_read_input_tokens": "cached_tokens",
}
ERROR_TYPES = {"authentication_error": ErrorCode.UNAUTHORIZED, "permission_error": ErrorCode.UNAUTHORIZED}
LOGGER = logging.getLogger("portico.worker.diagnostics")


def _wire_message(message, mimes):
    role, content = message.role, message.content
    if role == "tool":
        if not content or not content.strip() or not message.tool_call_id:
            raise InvalidRequest()
        return {"role": role, "content": [{
            "type": "tool_result", "tool_use_id": message.tool_call_id, "content": content,
        }]}
    if role not in ("system", "user", "assistant"):
        raise InvalidRequest()
    source = (Text(content),) if isinstance(content, str) else content or ()
    parts = []
    for part in source:
        if isinstance(part, Text):
            if part.text.strip():
                parts.append({"type": "text", "text": part.text})
        elif isinstance(part, Image) and role == "user" and part.mime in mimes and part.data:
            parts.append({"type": "image", "source": {
                "type": "base64", "media_type": part.mime, "data": b64encode(part.data).decode("ascii"),
            }})
        else:
            raise InvalidRequest()
    for call in message.tool_calls:
        arguments = read_json(call.arguments.encode("utf-8"))
        if role != "assistant" or not isinstance(arguments, dict):
            raise InvalidRequest()
        parts.append({"type": "tool_use", "id": call.id, "name": call.name, "input": arguments})
    if not parts:
        raise InvalidRequest()
    return {"role": role, "content": parts}


class ClaudeChat(ChatPreset):
    def __init__(self, options):
        self.options = options

    def prepare(self, catalog, model, request, default_session, deadline):
        if request.session is not None or (request.effort is not None and request.effort not in model.efforts):
            raise InvalidRequest()
        if (request.tools is not None or request.tool_choice is not None) and not model.public_tools:
            raise InvalidRequest()
        thinking, fallbacks = self.options[model.id]
        tools = []
        for item in request.tools or ():
            function = item["function"]
            tool = {"name": function["name"],
                    "input_schema": function.get("parameters", {"type": "object", "properties": {}})}
            if "description" in function:
                tool["description"] = function["description"]
            tools.append(tool)
        payload = {
            "model": model.upstream_model, "max_tokens": request.max_tokens,
            "messages": [_wire_message(message, model.public_mime) for message in request.messages],
            "tools": tools, "tool_choice": request.tool_choice,
            "effort": request.effort, "thinking": thinking, "fallbacks": fallbacks,
        }
        # Validate the plan before the gateway starts a worker or claims a credential.
        _plan_bytes(payload)
        return ChatCall(PreparedCall(model.id, model.lane_id, model.upstream_model, request.messages,
                                     request.max_tokens, payload, deadline, request.tools, request.tool_choice))


def _plan_bytes(payload):
    return json.dumps(plan_claude(payload), allow_nan=False).encode("utf-8")


def decode_claude(raw, expected_model):
    try:
        return _decode(raw, expected_model)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None


def _decode(raw, expected_model):
    data = read_json(raw)
    if data.get("type") == "error":
        raise ProviderFailure(ERROR_TYPES.get(data["error"]["type"], ErrorCode.UPSTREAM_FAILURE))
    stop = data["stop_reason"]
    if stop == "refusal":
        details = data.get("stop_details")
        category = details.get("category") if isinstance(details, dict) else None
        LOGGER.warning("Messages refusal category=%s", category if category in REFUSAL_CATEGORIES else "unknown")
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    finish = FINISHES[stop]
    model = identifier(data["model"])
    content = data["content"]
    if not isinstance(content, list):
        raise ValueError()
    texts, tools = [], []
    for block in content:
        kind = block["type"]
        if kind == "text" and isinstance(block["text"], str):
            texts.append(block["text"])
        elif kind == "tool_use" and isinstance(block["input"], dict):
            tools.append({"id": block["id"], "type": "function", "function": {
                "name": block["name"],
                "arguments": json.dumps(block["input"], ensure_ascii=False, allow_nan=False,
                                        sort_keys=True, separators=(",", ":")),
            }})
        elif kind not in ("thinking", "redacted_thinking"):
            raise ValueError()
    reply = "".join(texts)
    reply.encode("utf-8")
    if bool(tools) != (finish == "tool_calls") or (not reply.strip() and not tools and finish != "length"):
        raise ValueError()
    usage = data.get("usage", {})
    if not isinstance(usage, dict):
        raise ValueError()
    counts = {target: usage[source] for source, target in USAGE_FIELDS.items() if source in usage}
    if any(type(count) is not int or not 0 <= count < 2**63 for count in counts.values()):
        raise ValueError()
    return ProviderResult(reply, finish, 0, Usage(**counts), parse_tool_calls(tools),
                          model if model != expected_model else None)


class ClaudeAdapter:
    parameters_template = {}
    validate_parameters = staticmethod(validate_empty_parameters)

    def __init__(self, auth, *, timeout, response_limit, output_limit, snapshot, planner, egress,
                 preset, diagnose=False):
        self.auth = auth
        self.timeout = timeout
        self.response_limit = response_limit
        self.snapshot = snapshot
        self.planner = planner
        self.egress = egress
        self.preset = preset

    def call(self, call):
        if call.deadline is not None:
            call.deadline.remaining()
        try:
            body = _plan_bytes(call.options)
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
        lease = None
        if self.planner is not None:
            args = self.snapshot.generation, call.options, call.deadline
            assignment = dict(driver=self.preset.driver, lane_id=self.preset.id, operation=self.preset.operation)
            if self.egress is None:
                planned = self.planner.plan(*args, **assignment)
            else:
                planned, lease = self.planner.plan_bound(*args, **assignment)
            if planned != body:
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        binding = self.snapshot.bindings[self.preset.binding]
        request = SealedRequest(call.lane_id, binding.method, binding.url, binding.headers_for(call.model_id),
                                body, self.timeout, self.response_limit, call.deadline)
        sealed = self.snapshot.bind(call, request, lease=lease, egress=self.egress)
        return self.auth.exchange(sealed, partial(decode_claude, expected_model=call.upstream_model))


def register(row, definition):
    fields(definition, ("schema_version", "id", "shape", "operation", "driver", "endpoint",
                        "method", "content_type", "credential", "headers", "fallback_headers", "seats"))
    if (definition["endpoint"] != "https://api.anthropic.com/v1/messages"
            or definition["method"] != "POST" or definition["content_type"] != "application/json"):
        raise CatalogError("invalid Messages endpoint")
    headers = fields(definition["headers"], ("anthropic-version",))
    fallback = fields(definition["fallback_headers"], ("anthropic-beta",))
    if any(not isinstance(value, str) or not HEADER_VALUE.fullmatch(value)
           for value in (*headers.values(), *fallback.values())):
        raise CatalogError("invalid Messages header value")
    binding = make_binding(row, definition, headers)
    if binding.auth_header != "x-api-key":
        raise CatalogError("invalid Messages authentication")
    seats = definition["seats"]
    if not isinstance(seats, list) or not seats:
        raise CatalogError("missing seats")
    models, options, seat_headers = [], {}, {}
    for raw in seats:
        fields(raw, ("id", "state", "selection", "upstream_model", "limits", "capabilities",
                     "effort", "thinking"), ("fallbacks", "evidence", "pricing_usd_per_million_tokens"))
        effort = fields(raw["effort"], ("values",))
        values = strings(effort["values"])
        thinking, fallbacks = raw["thinking"], raw.get("fallbacks")
        if not values or not set(values) <= EFFORTS or type(thinking) is not bool or fallbacks not in (None, "default"):
            raise CatalogError("invalid Messages options")
        model = project_seat(raw, row["id"], effort=effort)
        identifier(model.upstream_model)
        if model.upstream_stream:
            raise CatalogError("unsupported Messages streaming")
        models.append(model)
        options[model.id] = (thinking, fallbacks)
        if fallbacks is not None:
            seat_headers[model.id] = tuple(fallback.items())
    binding = replace(binding, seat_headers=MappingProxyType(seat_headers))
    return binding, ClaudeChat(MappingProxyType(options)), ClaudeAdapter, models


PLUGIN = LanePlugin("claude", {"claude": register})
