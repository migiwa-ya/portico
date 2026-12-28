"""Stateless Responses API projection over the public Chat Completions contract."""

from dataclasses import dataclass
from hashlib import sha256
from time import time
from typing import Mapping, Union
from uuid import uuid4

from .contracts import ErrorCode, ProviderFailure
from .core import InvalidRequest
from .public import (
    JSON_TYPE, SSE_TYPE, TOOL_ID, RequestInput, Response, _chat_request, _object, _text, _tool_string, json_bytes, read_json,
)


RESPONSES_PATH = "/v1/responses"
INCOMPLETE_REASONS = {"length": "max_output_tokens", "content_filter": "content_filter"}


@dataclass(frozen=True)
class ResponsesRequest(RequestInput):
    parallel_tool_calls: bool
    response_tool_choice: Union[str, Mapping]


def _content(value, role):
    if isinstance(value, str):
        return _text(value)
    if not isinstance(value, list) or not value:
        raise InvalidRequest()
    parts = []
    for item in value:
        if not isinstance(item, dict):
            raise InvalidRequest()
        kind = item.get("type")
        if kind == "input_text":
            _object(item, ("type", "text"))
            parts.append({"type": "text", "text": _text(item["text"])})
        elif kind == "output_text" and role == "assistant":
            _object(item, ("type", "text"), ("annotations", "logprobs"))
            if item.get("annotations", []) != [] or item.get("logprobs", []) != []:
                raise InvalidRequest()
            parts.append({"type": "text", "text": _text(item["text"])})
        elif kind == "input_image" and role == "user":
            _object(item, ("type", "image_url"), ("detail",))
            if item.get("detail", "auto") != "auto":
                raise InvalidRequest()
            parts.append({"type": "image_url", "image_url": {"url": _text(item["image_url"])}})
        else:
            raise InvalidRequest()
    return parts


def _input_messages(value):
    if isinstance(value, str):
        return [{"role": "user", "content": _text(value)}]
    if not isinstance(value, list) or not value:
        raise InvalidRequest()
    messages = []
    calls = []
    for item in value:
        if not isinstance(item, dict):
            raise InvalidRequest()
        kind = item.get("type", "message")
        if item.get("status", "completed") != "completed":
            raise InvalidRequest()
        if "id" in item:
            _tool_string(item["id"], TOOL_ID)
        if kind == "function_call":
            _object(item, ("type", "call_id", "name", "arguments"), ("id", "status"))
            calls.append({"type": "function", "id": item["call_id"],
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
            continue
        if calls:
            messages.append({"role": "assistant", "tool_calls": calls})
            calls = []
        if kind == "message":
            _object(item, ("role", "content"), ("type", "id", "status"))
            role = item["role"]
            if role not in ("user", "assistant", "system", "developer"):
                raise InvalidRequest()
            messages.append({"role": "system" if role == "developer" else role,
                             "content": _content(item["content"], role)})
        elif kind == "function_call_output":
            _object(item, ("type", "call_id", "output"), ("id", "status"))
            messages.append({"role": "tool", "tool_call_id": item["call_id"],
                             "content": _content(item["output"], "tool")})
        else:
            raise InvalidRequest()
    if calls:
        # A stateless request must include a result for each call in its history.
        raise InvalidRequest()
    return messages


def _tools(value):
    if not isinstance(value, list):
        raise InvalidRequest()
    tools = []
    for tool in value:
        if not isinstance(tool, dict) or not _text(tool.get("type")):
            raise InvalidRequest()
        if tool["type"] != "function":
            continue
        _object(tool, ("type", "name"), ("description", "parameters", "strict"))
        tools.append({"type": "function", "function": {key: field for key, field in tool.items() if key != "type"}})
    return tools


def request_input(body, *, allow_tools=True):
    request = read_json(body)
    if not isinstance(request, dict) or not {"model", "input"} <= request.keys():
        raise InvalidRequest()
    if {"previous_response_id", "conversation"} & request.keys():
        raise InvalidRequest()
    # Accept requests for encrypted reasoning content even though we emit no reasoning items.
    if request.get("store", False) is not False or request.get("include", []) not in ([], ["reasoning.encrypted_content"]):
        raise InvalidRequest()
    # The stateless adapter neither caches by client key nor forwards client metadata.
    if "prompt_cache_key" in request:
        _text(request["prompt_cache_key"])
    metadata = request.get("client_metadata", {})
    if not isinstance(metadata, dict):
        raise InvalidRequest()
    for key, value in metadata.items():
        _text(key)
        _text(value)
    messages = _input_messages(request["input"])
    if "instructions" in request:
        messages.insert(0, {"role": "system", "content": _text(request["instructions"])})
    chat = {"model": request["model"], "messages": messages,
            "stream": request.get("stream", False)}
    if "max_output_tokens" in request:
        chat["max_tokens"] = request["max_output_tokens"]
    if request.get("reasoning") is not None:
        reasoning = request["reasoning"]
        if not isinstance(reasoning, dict) or "effort" not in reasoning:
            raise InvalidRequest()
        chat["reasoning_effort"] = reasoning["effort"]
    offered = request.get("tools", [])
    tools = _tools(offered)
    choice = request.get("tool_choice", "auto")
    # An explicit auto choice can degrade to text on the Mac native route.
    if "tool_choice" in request and not allow_tools:
        tools = []
    parallel = request.get("parallel_tool_calls", True)
    if type(parallel) is not bool:
        raise InvalidRequest()
    if choice == "required" and offered and not tools:
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    if isinstance(choice, dict):
        kind = _text(choice.get("type"))
        if kind == "function":
            _object(choice, ("type", "name"))
            name = _text(choice["name"])
            if not allow_tools and any(tool["type"] == kind and tool.get("name") == name for tool in offered):
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
            choice = {"type": "function", "function": {"name": name}}
        elif any(tool["type"] == kind and ("name" not in tool or tool["name"] == choice.get("name"))
                 for tool in offered):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        else:
            raise InvalidRequest()
    if tools and not parallel:
        raise InvalidRequest()
    if tools:
        chat["tools"] = tools
    if tools or choice not in ("auto", "none"):
        chat["tool_choice"] = choice
    return ResponsesRequest(**vars(_chat_request(chat)), parallel_tool_calls=parallel,
                            response_tool_choice=request.get("tool_choice", "auto"))


def _usage(usage):
    counts = (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens, usage.cached_tokens,
              usage.cache_write_tokens, usage.reasoning_tokens)
    if any(count is None for count in counts):
        # A non-null Responses usage object requires integer totals and details.
        return None
    return {"input_tokens": usage.prompt_tokens, "output_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "input_tokens_details": {"cached_tokens": usage.cached_tokens, "cache_write_tokens": usage.cache_write_tokens},
            "output_tokens_details": {"reasoning_tokens": usage.reasoning_tokens}}


def _stream(response):
    frames = []

    def emit(kind, **fields):
        event = {"type": kind, "sequence_number": len(frames), **fields}
        frames.append(b"event: " + kind.encode("ascii") + b"\ndata: " + json_bytes(event) + b"\n\n")

    initial = dict(response, status="in_progress", output=[], usage=None, incomplete_details=None)
    emit("response.created", response=initial)
    emit("response.in_progress", response=initial)
    for index, item in enumerate(response["output"]):
        start_item = dict(item, status="in_progress")
        if item["type"] == "message":
            start_item["content"] = []
        else:
            start_item["arguments"] = ""
        emit("response.output_item.added", output_index=index, item=start_item)
        position = {"output_index": index, "item_id": item["id"]}
        if item["type"] == "message":
            part = item["content"][0]
            position["content_index"] = 0
            emit("response.content_part.added", **position, part=dict(part, text=""))
            if part["text"]:
                emit("response.output_text.delta", **position, delta=part["text"], logprobs=[])
            emit("response.output_text.done", **position, text=part["text"], logprobs=[])
            emit("response.content_part.done", **position, part=part)
        else:
            emit("response.function_call_arguments.delta", **position, delta=item["arguments"])
            emit("response.function_call_arguments.done", **position, name=item["name"], arguments=item["arguments"])
        emit("response.output_item.done", output_index=index, item=item)
    emit("response." + response["status"], response=response)
    return b"".join(frames)


def completion(request, result):
    # The chat pipeline has buffered and validated the provider result before rendering.
    if not result.tool_calls and (request.tool_choice == "required" or isinstance(request.tool_choice, dict)):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    identifier = uuid4().hex
    reason = INCOMPLETE_REASONS.get(result.finish_reason)
    status = "completed" if reason is None else "incomplete"
    output = []
    if result.reply or not result.tool_calls:
        output.append({"type": "message", "id": "msg_" + identifier, "role": "assistant", "status": status,
                       "content": [{"type": "output_text", "text": result.reply, "annotations": [], "logprobs": []}]})
    for index, call in enumerate(result.tool_calls):
        output.append({"type": "function_call", "id": f"fc_{identifier}_{index}", "status": status,
                       "call_id": call.id, "name": call.name, "arguments": call.arguments})
    response = {"id": "resp_" + identifier, "object": "response", "created_at": int(time()), "model": request.model,
                "status": status, "output": output, "usage": _usage(result.usage), "error": None,
                "parallel_tool_calls": request.parallel_tool_calls, "tool_choice": request.response_tool_choice,
                "tools": [dict(tool["function"], type="function") for tool in (request.tools or ())],
                "incomplete_details": None if reason is None else {"reason": reason}}
    if result.upstream_model is not None:
        response["upstream_model"] = result.upstream_model
    evidence = {"id": response["id"], "reply_sha256": sha256(result.reply.encode("utf-8")).hexdigest(),
                "finish_reason": result.finish_reason, "usage": response["usage"]}
    if request.stream:
        return Response(200, SSE_TYPE, _stream(response), evidence)
    return Response(200, JSON_TYPE, json_bytes(response), evidence)
