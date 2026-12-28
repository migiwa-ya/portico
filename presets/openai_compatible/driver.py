"""Definition-driven OpenAI-compatible preparation, sealing and decoding."""

from dataclasses import replace
from functools import partial
import json

from portico.plugins import LanePlugin
from portico.catalog import CatalogError
from portico.chat import ChatCall, ChatPreset, Delivery
from portico.contracts import ErrorCode, PreparedCall, ProviderFailure, SealedRequest, Text
from portico.core import InvalidRequest
from portico.managed import (
    HEADER_VALUE, SESSION_VALUE, fields, header_name, identifier, make_binding, positive, project_seat, strings,
    validate_empty_parameters,
)

from .adapter import decode_chat_completions
from .codec import ChatCompletionOptions, planning_input
from .planning import plan_request
from .responses import ResponsesChat, decode_responses


OPENAI_API_LANE = "openai-api"


class OpenAIChat(ChatPreset):
    def __init__(self, request):
        self.request = request

    def fixed_bridge_headers(self, binding):
        """Headers represented implicitly by the existing native pipe protocol."""
        headers = binding.fixed_headers
        session = self.request.get("session_header")
        if session is not None:
            headers += ((session["name"], session["default"]),)
        return headers

    def prepare(self, catalog, model, request, default_session, deadline):
        session_header = self.request.get("session_header")
        session = request.session
        if session_header:
            session = session or default_session or session_header["default"]
            if not SESSION_VALUE.fullmatch(session):
                raise InvalidRequest()
        elif session is not None:
            raise InvalidRequest()

        effort = request.effort if request.effort is not None else model.public_effort
        if effort is not None and effort not in model.efforts:
            raise InvalidRequest()
        budget = None
        rule = model.guard
        if rule and rule["kind"] == "remap":
            if effort in rule["from"] or (request.effort is None and rule["when_omitted"]):
                effort = rule["to"]
        elif rule and effort is not None:
            budget = min(rule["cap"], max(rule["floor"], request.max_tokens // rule["divisor"]))
            effort = None

        messages = request.messages
        if self.request.get("user_text_blocks"):
            messages = tuple(replace(message, content=(Text(message.content),))
                             if message.role == "user" and isinstance(message.content, str) else message
                             for message in messages)
        stream = request.delivery is Delivery.BUFFERED_STREAM and model.upstream_stream
        options = ChatCompletionOptions(session, stream=stream, effort=effort, thinking_budget=budget)
        return ChatCall(PreparedCall(model.id, model.lane_id, model.upstream_model, messages,
                                     request.max_tokens, options, deadline, request.tools, request.tool_choice))


class _OpenAIAdapter:
    def __init__(self, auth, *, binding, request, response, timeout, response_limit, output_limit,
                 snapshot, planner, egress, preset, diagnose=False):
        self.auth = auth
        self.binding = binding
        self.request = request
        self.response = response
        self.timeout = timeout
        self.response_limit = response_limit
        self.output_limit = output_limit
        self.snapshot = snapshot
        self.planner = planner
        self.egress = egress
        self.preset = preset

    def call(self, call):
        if call.deadline is not None:
            call.deadline.remaining()
        payload, decoder = self._wire(call)
        body = json.dumps(plan_request(payload), allow_nan=False).encode("utf-8")
        lease = None
        if self.planner is not None:
            args = self.snapshot.generation, payload, call.deadline
            assignment = dict(driver=self.preset.driver, lane_id=self.preset.id, operation=self.preset.operation)
            if self.egress is None:
                planned = self.planner.plan(*args, **assignment)
            else:
                planned, lease = self.planner.plan_bound(*args, **assignment)
            if planned != body:
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        headers = self.binding.fixed_headers
        if self.binding.session_header:
            headers += ((self.binding.session_header, call.options.session),)
        request = SealedRequest(call.lane_id, self.binding.method, self.binding.url, headers,
                                body, self.timeout, self.response_limit, call.deadline)
        request = self.snapshot.bind(call, request, lease=lease, egress=self.egress)
        return self.auth.exchange(request, partial(decoder, deadline=call.deadline,
                                                   allow_tools=call.tools is not None,
                                                   tool_byte_limit=self.output_limit))


class ChatCompletions(_OpenAIAdapter):
    def _wire(self, call):
        return planning_input(call, self.request["output_tokens_field"]), partial(
            decode_chat_completions, rules=self.response)


class Responses(_OpenAIAdapter):
    def _wire(self, call):
        return call.options, partial(decode_responses, expected_model=call.upstream_model)


def _seat(raw, lane_id, wire):
    fields(raw, ("id", "state", "selection", "upstream_model", "limits", "capabilities"),
           ("effort", "evidence", "pricing_usd_per_million_tokens"))
    effort = None
    rule = None
    if "effort" in raw:
        effort = fields(raw["effort"], ("values",), ("default", "rule"))
        values = strings(effort["values"])
        if not values or ("default" in effort and effort["default"] not in values):
            raise CatalogError("invalid effort")
        for value in values:
            identifier(value)
        if "rule" in effort:
            if wire == "responses":
                raise CatalogError("Responses does not support effort rules")
            rule = effort["rule"]
            if rule["kind"] == "remap":
                fields(rule, ("kind", "from", "when_omitted", "to"))
                sources = strings(rule["from"])
                if (not set(sources) <= set(values) or rule["to"] not in values
                        or rule["to"] in sources or type(rule["when_omitted"]) is not bool):
                    raise CatalogError("invalid effort remap")
            elif rule["kind"] == "budget":
                fields(rule, ("kind", "cap", "floor", "divisor"))
                cap, floor, divisor = (positive(rule[key]) for key in ("cap", "floor", "divisor"))
                if floor > cap or divisor < 2 or floor >= positive(raw["limits"]["output_min"]):
                    raise CatalogError("invalid effort budget")
            else:
                raise CatalogError("unsupported effort rule")
    return project_seat(raw, lane_id, effort=effort, rule=rule)


def _path(value):
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        raise CatalogError("invalid usage path")
    for key in value:
        identifier(key)


def register(row, definition):
    fields(definition, ("schema_version", "id", "shape", "operation", "driver", "wire",
                        "endpoint", "credential", "request", "seats"), ("headers", "response"))
    wire = definition["wire"]
    request = fields(definition["request"], ("output_tokens_field",), ("user_text_blocks", "session_header"))
    if wire == "responses":
        if request != {"output_tokens_field": "max_output_tokens"} or definition.get("response", {}) != {}:
            raise CatalogError("invalid Responses wire options")
    elif wire != "chat-completions" or request["output_tokens_field"] not in ("max_tokens", "max_completion_tokens"):
        raise CatalogError("invalid Chat Completions wire")
    headers = definition.get("headers", {})
    if not isinstance(headers, dict):
        raise CatalogError("invalid fixed headers")
    for key, value in headers.items():
        header_name(key)
        if not isinstance(value, str) or not HEADER_VALUE.fullmatch(value):
            raise CatalogError("invalid fixed header value")
    if type(request.get("user_text_blocks", False)) is not bool:
        raise CatalogError("invalid text block setting")
    session_header = None
    if "session_header" in request:
        session = fields(request["session_header"], ("name", "default"))
        session_header = header_name(session["name"])
        if not isinstance(session["default"], str) or not SESSION_VALUE.fullmatch(session["default"]):
            raise CatalogError("invalid default session")
    response = fields(definition.get("response", {}), (), ("list_cost_path", "usage_fallbacks", "empty_length_error"))
    if type(response.get("empty_length_error", False)) is not bool:
        raise CatalogError("invalid empty response setting")
    if "list_cost_path" in response:
        _path(response["list_cost_path"])
    fallbacks = fields(response.get("usage_fallbacks", {}), (), ("reasoning_tokens", "cached_tokens"))
    for paths in fallbacks.values():
        if not isinstance(paths, list) or not 1 <= len(paths) <= 8:
            raise CatalogError("invalid usage fallbacks")
        for path in paths:
            _path(path)
    binding = make_binding(row, definition, headers, session_header=session_header)
    seats = definition["seats"]
    if not isinstance(seats, list) or not seats:
        raise CatalogError("missing seats")
    models = [_seat(seat, row["id"], wire) for seat in seats]
    if wire == "responses" and any(model.public_mime or model.upstream_stream for model in models):
        raise CatalogError("unsupported Responses capabilities")
    adapter = Responses if wire == "responses" else ChatCompletions
    codec = partial(adapter, binding=binding, request=request, response=response)
    if row["id"] == OPENAI_API_LANE:
        codec.parameters_template = {}
        codec.validate_parameters = validate_empty_parameters
    chat = ResponsesChat() if wire == "responses" else OpenAIChat(request)
    return binding, chat, codec, models


PLUGIN = LanePlugin("openai-compatible", {"openai-compatible": register})
