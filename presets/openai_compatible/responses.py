"""Stateless Responses preparation and single-JSON result decoding."""

from portico.chat import ChatCall, ChatPreset
from portico.contracts import ErrorCode, PreparedCall, ProviderFailure, ProviderResult, Usage
from portico.core import InvalidRequest
from portico.managed import identifier
from portico.public import MAX_TOOLS, parse_tool_calls, read_json

from .codec import planning_messages
from .planning import plan_responses


class ResponsesChat(ChatPreset):
    def fixed_bridge_headers(self, binding):
        return binding.fixed_headers

    def prepare(self, catalog, model, request, default_session, deadline):
        effort = request.effort if request.effort is not None else model.public_effort
        if request.session is not None or (effort is not None and effort not in model.efforts):
            raise InvalidRequest()
        payload = {
            "model": model.upstream_model, "messages": planning_messages(request.messages),
            "max_tokens": request.max_tokens, "effort": effort, "tools": request.tools,
            "choice": request.tool_choice, "output_field": "max_output_tokens",
        }
        try:
            plan_responses(payload)
        except (KeyError, TypeError, ValueError, RecursionError):
            raise InvalidRequest() from None
        return ChatCall(PreparedCall(model.id, model.lane_id, model.upstream_model, request.messages,
                                     request.max_tokens, payload, deadline, request.tools, request.tool_choice))


def _count(data, key):
    if key in data and (type(data[key]) is not int or not 0 <= data[key] < 2**63):
        raise ValueError()
    return data.get(key)


def _usage(data):
    details = data.get("input_tokens_details", {})
    output = data.get("output_tokens_details", {})
    if not all(isinstance(item, dict) for item in (data, details, output)):
        raise ValueError()
    return Usage(prompt_tokens=_count(data, "input_tokens"), completion_tokens=_count(data, "output_tokens"),
                 total_tokens=_count(data, "total_tokens"), cached_tokens=_count(details, "cached_tokens"),
                 reasoning_tokens=_count(output, "reasoning_tokens"))


def decode_responses(body, *, expected_model, deadline=None, allow_tools=False, tool_byte_limit=None):
    try:
        return _decode(body, expected_model, deadline, allow_tools, tool_byte_limit)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None
    finally:
        if deadline is not None:
            deadline.remaining()


def _decode(body, expected_model, deadline, allow_tools, tool_byte_limit):
    if deadline is not None:
        deadline.remaining()
    data = read_json(body)
    error = data.get("error")
    if data.get("type") == "error":
        kind = error.get("type") if isinstance(error, dict) else error
        code = ErrorCode.UNAUTHORIZED if kind in ("authentication_error", "permission_error") else ErrorCode.UPSTREAM_FAILURE
        raise ProviderFailure(code)
    status = data["status"]
    if error is not None:
        raise ValueError()
    if status == "completed":
        finish = "stop"
    elif status == "incomplete" and data["incomplete_details"]["reason"] == "max_output_tokens":
        finish = "length"
    else:
        raise ValueError()

    model = identifier(data["model"])
    items = data["output"]
    if not isinstance(items, list):
        raise ValueError()
    texts, calls = [], []
    remaining = len(body) if tool_byte_limit is None else tool_byte_limit
    for item in items:
        if deadline is not None:
            deadline.remaining()
        kind = item["type"]
        if kind == "message":
            if not isinstance(item["content"], list):
                raise ValueError()
            for part in item["content"]:
                if part["type"] != "output_text" or not isinstance(part["text"], str):
                    raise ValueError()
                texts.append(part["text"])
        elif kind == "function_call":
            if not allow_tools:
                raise ValueError()
            if finish == "length":
                continue
            call_id, name, arguments = (item[key] for key in ("call_id", "name", "arguments"))
            remaining -= sum(len(value.encode("utf-8")) for value in (call_id, name, arguments))
            if remaining < 0 or len(calls) >= MAX_TOOLS:
                raise ValueError()
            calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
        elif kind != "reasoning":
            raise ValueError()
    reply = "".join(texts)
    reply.encode("utf-8")
    usage = _usage(data.get("usage", {}))
    return ProviderResult(reply, "tool_calls" if calls else finish, 0, usage, parse_tool_calls(calls),
                          model if model != expected_model else None)
