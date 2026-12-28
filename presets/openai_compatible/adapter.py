"""Strict, bounded Go decoding for the public broker."""

from dataclasses import replace
from io import BytesIO

from .codec import GO_ROUTE
from portico.contracts import ErrorCode, ProviderFailure
from .codec import GO_METHOD, GO_URL, GoDecodeError, decode_go_json, decode_go_sse
from portico.public import FINISH_REASONS, MAX_TOOLS, TOOL_ID, parse_tool_calls, read_json, valid_cost


def _single_choice(event):
    choices = event["choices"]
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise GoDecodeError()
    choice = choices[0]
    if type(choice.get("index", 0)) is not int or choice.get("index", 0) != 0:
        raise GoDecodeError()
    return choice


def _text_fields(message, allow_tools):
    if (not isinstance(message, dict) or "function_call" in message
            or ("tool_calls" in message and not allow_tools)):
        raise GoDecodeError()
    for key in ("content", "reasoning_content"):
        text = message.get(key)
        if text is not None:
            if not isinstance(text, str):
                raise GoDecodeError()
            text.encode("utf-8")


def _counts(data, keys):
    for key in keys:
        if key in data and (type(data[key]) is not int or not 0 <= data[key] < 2**63):
            raise GoDecodeError()


def _usage_object(data, key):
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise GoDecodeError()
    return value


def _check_usage(value, rules):
    if not isinstance(value, dict):
        raise GoDecodeError()
    _counts(value, ("prompt_tokens", "completion_tokens", "total_tokens"))
    _counts(_usage_object(value, "completion_tokens_details"), ("reasoning_tokens",))
    _counts(_usage_object(value, "prompt_tokens_details"), ("cached_tokens", "cache_write_tokens"))
    for paths in rules.get("usage_fallbacks", {}).values():
        for path in paths:
            count = _path(value, path)
            if count is not None and (type(count) is not int or not 0 <= count < 2**63):
                raise GoDecodeError()
    if "list_cost_path" in rules:
        cost = _path(value, rules["list_cost_path"])
        if cost is not None and not valid_cost(cost):
            raise GoDecodeError()


def _path(value, path):
    for key in path[:-1]:
        if key not in value:
            return None
        value = _usage_object(value, key)
    if path[-1] not in value:
        return None
    result = value[path[-1]]
    if result is None:
        raise GoDecodeError()
    return result


def _check_error(event, rules):
    if "error" in event:
        if rules.get("empty_length_error") and event == {"error": {"code": ErrorCode.EMPTY_BODY_LENGTH.value}}:
            raise ProviderFailure(ErrorCode.EMPTY_BODY_LENGTH)
        raise GoDecodeError()


def _apply_usage(result, rules):
    raw = result.raw_usage or {}
    usage = result.usage
    updates = {
        "reasoning_tokens": _path(raw, ("completion_tokens_details", "reasoning_tokens")),
        "cached_tokens": _path(raw, ("prompt_tokens_details", "cached_tokens")),
        "list_cost": _path(raw, rules["list_cost_path"]) if "list_cost_path" in rules else None,
    }
    for field, paths in rules.get("usage_fallbacks", {}).items():
        if updates[field] is None:
            for path in paths:
                value = _path(raw, path)
                if value is not None:
                    updates[field] = value
                    break
    return replace(result, usage=replace(usage, **updates))


def _merge_tool_deltas(chunks, deltas, remaining_bytes):
    if not isinstance(deltas, list) or len(deltas) > MAX_TOOLS:
        raise GoDecodeError()
    for delta in deltas:
        if not isinstance(delta, dict) or delta.keys() - {"index", "id", "type", "function"}:
            raise GoDecodeError()
        index = delta.get("index")
        if type(index) is not int or not 0 <= index < MAX_TOOLS or delta.get("type", "function") != "function":
            raise GoDecodeError()
        function = delta.get("function", {})
        if not isinstance(function, dict) or function.keys() - {"name", "arguments"}:
            raise GoDecodeError()
        fields = chunks.setdefault(index, {"id": "", "name": [], "arguments": []})
        if "id" in delta:
            call_id = delta["id"]
            if (not isinstance(call_id, str) or not TOOL_ID.fullmatch(call_id)
                    or (fields["id"] and fields["id"] != call_id)):
                raise GoDecodeError()
            if not fields["id"]:
                remaining_bytes -= len(call_id)
                if remaining_bytes < 0:
                    raise GoDecodeError()
                fields["id"] = call_id
        for key in ("name", "arguments"):
            if key not in function:
                continue
            fragment = function[key]
            if not isinstance(fragment, str):
                raise GoDecodeError()
            remaining_bytes -= len(fragment.encode("utf-8"))
            if remaining_bytes < 0:
                raise GoDecodeError()
            if fragment:
                fields[key].append(fragment)
    return remaining_bytes


def _finish_tool_deltas(chunks):
    if sorted(chunks) != list(range(len(chunks))):
        raise GoDecodeError()
    return parse_tool_calls([
        {"id": fields["id"], "type": "function",
         "function": {"name": "".join(fields["name"]), "arguments": "".join(fields["arguments"])}}
        for _, fields in sorted(chunks.items())
    ])


def _valid_tool_call_index(call, position):
    index = call.get("index", position)
    return type(index) is int and index == position


def _parse_json_tool_calls(calls):
    if not isinstance(calls, list) or len(calls) > MAX_TOOLS:
        raise GoDecodeError()
    normalized = []
    for position, call in enumerate(calls):
        if not isinstance(call, dict) or not _valid_tool_call_index(call, position):
            raise GoDecodeError()
        normalized.append({key: value for key, value in call.items() if key != "index"})
    return parse_tool_calls(normalized)


def _check_finish(finish, calls):
    if finish not in (("tool_calls",) if calls else FINISH_REASONS):
        raise GoDecodeError()


def _check_sse(body, deadline, allow_tools, tool_byte_limit, rules):
    finish = None
    done = False
    error_event = False
    chunks = {}
    for line in BytesIO(body):
        if deadline is not None:
            deadline.remaining()
        line = line.strip()
        if line.startswith(b":"):
            continue
        if not error_event and (not line or line == b"event: message"):
            continue
        if not done and not error_event and line in (b"event: error", b"event:error"):
            error_event = True
            continue
        if done or not line.startswith(b"data:"):
            raise GoDecodeError()
        data = line[5:].strip()
        if data == b"[DONE]":
            if error_event:
                raise GoDecodeError()
            done = True
            continue
        event = read_json(data)
        if event.get("usage") is not None:
            _check_usage(event["usage"], rules)
        _check_error(event, rules)
        if error_event:
            raise GoDecodeError()
        if finish is not None and event.get("choices", []) == [] and "usage" in event:
            continue
        choice = _single_choice(event)
        if finish is not None:
            raise GoDecodeError()
        delta = choice["delta"]
        _text_fields(delta, allow_tools)
        if "tool_calls" in delta:
            tool_byte_limit = _merge_tool_deltas(chunks, delta["tool_calls"], tool_byte_limit)
        finish = choice.get("finish_reason")
        if finish is not None:
            _check_finish(finish, chunks)
    if not done or finish is None:
        raise GoDecodeError()
    return _finish_tool_deltas(chunks)


GO_RESPONSE = {
    "empty_length_error": True,
    "list_cost_path": ("opencode", "list_cost"),
    "usage_fallbacks": {
        "reasoning_tokens": (("opencode", "tokens", "reasoning"),),
        "cached_tokens": (("prompt_cache_hit_tokens",), ("opencode", "tokens", "cache_read")),
    },
}


def decode_public_go(body, **kwargs):
    return decode_chat_completions(body, rules=GO_RESPONSE, **kwargs)


def decode_chat_completions(body, *, rules, deadline=None, allow_tools=False, tool_byte_limit=None):
    if deadline is not None:
        deadline.remaining()
    try:
        if body.lstrip().startswith((b"data:", b":", b"event:")):
            limit = len(body) if tool_byte_limit is None else tool_byte_limit
            calls = _check_sse(body, deadline, allow_tools, limit, rules)
            return replace(_apply_usage(decode_go_sse(body, deadline=deadline, standard_only=True), rules), tool_calls=calls)
        event = read_json(body)
        _check_error(event, rules)
        choice = _single_choice(event)
        message = choice["message"]
        _text_fields(message, allow_tools)
        calls = _parse_json_tool_calls(message.get("tool_calls", []))
        if "usage" in event:
            _check_usage(event["usage"], rules)
        _check_finish(choice.get("finish_reason"), calls)
        if deadline is not None:
            deadline.remaining()
        return replace(_apply_usage(decode_go_json(body, standard_only=True), rules), tool_calls=calls)
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise GoDecodeError() from None


class StubAuth:
    """Check the sealed Go request and return a synthetic response."""

    def exchange(self, request, decoder):
        request.timeout()
        if (request.lane_id, request.method, request.url) != (GO_ROUTE, GO_METHOD, GO_URL):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        body = (b'{"choices":[{"message":{"content":"Portico test stub"},"finish_reason":"stop"}],'
                b'"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}}')
        if len(body) > request.response_limit_bytes:
            raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
        return decoder(body)
