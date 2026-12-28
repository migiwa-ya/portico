"""OpenCode Go wire adapter. All sending and authorization belong to its Auth Port."""

import base64
from dataclasses import dataclass
from io import BytesIO
import json
from typing import Any, Dict, Optional

from portico.contracts import Auth, ErrorCode, Image, Message, PreparedCall, ProviderFailure, ProviderResult, SealedRequest, Usage


GO_ROUTE = "opencode-go-api"
GO_URL = "https://opencode.ai/inference/go/v1/chat/completions"
GO_METHOD = "POST"
GO_USER_AGENT = "Portico/1.0"
GO_TIMEOUT_SECONDS = 600


@dataclass(frozen=True)
class ChatCompletionOptions:
    session: str
    stream: bool = False
    effort: Optional[str] = None
    thinking_budget: Optional[int] = None


@dataclass(frozen=True)
class GoProviderResult(ProviderResult):
    # Retained internally for configured usage paths and credential reflection checks.
    raw_usage: Optional[Dict[str, Any]] = None


class GoDecodeError(ProviderFailure):
    """The upstream reply or finish reason violated the response contract."""

    def __init__(self):
        super().__init__(ErrorCode.UPSTREAM_FAILURE)


def _optional_text(value: object) -> Optional[str]:
    if value is None or isinstance(value, str):
        return value
    raise GoDecodeError()


def _wire_message(message: Message):
    if message.tool_calls:
        return {"role": "assistant", "content": message.content,
                "tool_calls": [call.wire() for call in message.tool_calls]}
    if message.tool_call_id is not None:
        return {"role": "tool", "content": message.content, "tool_call_id": message.tool_call_id}
    if isinstance(message.content, str):
        return {"role": message.role, "content": message.content}
    content = []
    for part in message.content:
        if isinstance(part, Image):
            encoded = base64.b64encode(part.data).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:{part.mime};base64,{encoded}"}})
        else:
            content.append({"type": "text", "text": part.text})
    return {"role": message.role, "content": content}


def planning_messages(messages):
    items = []
    for message in messages:
        content = message.content
        if isinstance(content, tuple):
            content = [
                {"mime": part.mime, "data": base64.b64encode(part.data).decode("ascii")}
                if isinstance(part, Image) else {"text": part.text}
                for part in content
            ]
        items.append({
            "role": message.role, "content": content,
            "calls": [{"id": item.id, "name": item.name, "arguments": item.arguments}
                      for item in message.tool_calls],
            "call_id": message.tool_call_id,
        })
    return items


def planning_input(call: PreparedCall, output_field="max_tokens"):
    options = call.options
    if options is None:
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    return {
        "model": call.upstream_model, "messages": planning_messages(call.messages), "max_tokens": call.max_tokens,
        "effort": options.effort, "budget": options.thinking_budget, "stream": options.stream,
        "tools": call.tools, "choice": call.tool_choice, "output_field": output_field,
    }


GoOptions = ChatCompletionOptions


def seal_go_request(call: PreparedCall, *, response_limit_bytes: int) -> SealedRequest:
    options = call.options
    if call.lane_id != GO_ROUTE or options is None:
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    if type(response_limit_bytes) is not int or response_limit_bytes < 1:
        raise ValueError("response limit must be a positive byte count")
    body = {
        "model": call.upstream_model,
        "messages": [_wire_message(message) for message in call.messages],
        "max_tokens": call.max_tokens,
    }
    if options.effort is not None:
        body["reasoning_effort"] = options.effort
    if options.thinking_budget is not None:
        body["thinking_budget"] = options.thinking_budget
    if options.stream:
        body["stream"] = True
    if call.tools is not None:
        body["tools"] = call.tools
        if call.tool_choice is not None:
            body["tool_choice"] = call.tool_choice
    headers = (
        ("content-type", "application/json"),
        ("user-agent", GO_USER_AGENT),
        ("x-opencode-session", options.session),
    )
    return SealedRequest(GO_ROUTE, GO_METHOD, GO_URL, headers,
                         json.dumps(body).encode("utf-8"), GO_TIMEOUT_SECONDS, response_limit_bytes)


def _int_or_missing(value):
    return value if type(value) is int else None


def _usage(raw: Optional[Dict[str, Any]], standard_only=False) -> Usage:
    data = raw or {}
    opencode = {} if standard_only else data.get("opencode") or {}
    tokens = opencode.get("tokens") or {}
    reasoning = (data.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if reasoning is None:
        reasoning = tokens.get("reasoning")

    cached = (data.get("prompt_tokens_details") or {}).get("cached_tokens")
    if cached is None and not standard_only:
        cached = data.get("prompt_cache_hit_tokens")
    if cached is None:
        cached = tokens.get("cache_read")

    cost = opencode.get("list_cost")
    return Usage(
        prompt_tokens=_int_or_missing(data.get("prompt_tokens")),
        completion_tokens=_int_or_missing(data.get("completion_tokens")),
        total_tokens=_int_or_missing(data.get("total_tokens")),
        reasoning_tokens=_int_or_missing(reasoning),
        cached_tokens=_int_or_missing(cached),
        list_cost=cost if type(cost) in (int, float) else None,
        cache_write_tokens=_int_or_missing((data.get("prompt_tokens_details") or {}).get("cache_write_tokens")),
    )


def decode_go_json(body: bytes, *, standard_only=False) -> GoProviderResult:
    data = json.loads(body)
    reply, finish, reasoning_chars = "", None, 0
    try:
        choice = data["choices"][0]
        message = choice["message"]
        content = message.get("content")
        finish_reason = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    else:
        reply = _optional_text(content) or ""
        finish = _optional_text(finish_reason)
        try:
            reasoning_chars = len(message.get("reasoning_content") or "")
        except TypeError:
            pass
    usage = data.get("usage") or {}
    return GoProviderResult(reply, finish, reasoning_chars, _usage(usage, standard_only), raw_usage=usage)


def decode_go_sse(body: bytes, *, deadline=None, standard_only=False) -> GoProviderResult:
    reply, reasoning = [], []
    finish = usage = None
    for raw in BytesIO(body):
        if deadline is not None:
            deadline.remaining()
        line = raw.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if payload == "[DONE]":
            continue
        chunk = json.loads(payload)
        choice = (chunk.get("choices") or [{}])[0]
        delta = choice.get("delta") or {}
        content = _optional_text(delta.get("content"))
        if content is not None:
            reply.append(content)
        if delta.get("reasoning_content") is not None:
            reasoning.append(delta["reasoning_content"])
        finish_reason = _optional_text(choice.get("finish_reason"))
        if finish_reason is not None:
            finish = finish_reason
        if chunk.get("usage") is not None:
            usage = chunk["usage"]
    return GoProviderResult("".join(reply), finish, len("".join(reasoning)), _usage(usage, standard_only), raw_usage=usage)


class GoAdapter:
    def __init__(self, auth: Auth, *, response_limit_bytes: int):
        self.auth = auth
        self.response_limit_bytes = response_limit_bytes

    def call(self, call: PreparedCall) -> ProviderResult:
        request = seal_go_request(call, response_limit_bytes=self.response_limit_bytes)
        assert call.options is not None
        decoder = decode_go_sse if call.options.stream else decode_go_json
        return self.auth.exchange(request, decoder)
