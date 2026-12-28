"""Typed chat preparation and outcome projection, independent of public rendering."""

from dataclasses import dataclass, replace
from enum import Enum
from typing import Mapping, Optional, Protocol, Tuple, Union

from .catalog import Catalog, Model
from .contracts import Deadline, Inference, Message, PreparedCall, ProviderFailure, ProviderResult, Usage
from .core import InvalidRequest, UsageEvent


DEFAULT_CHAT_BODY_LIMIT = 32 * 1024 * 1024
MAX_CHAT_BODY_LIMIT = 64 * 1024 * 1024


def chat_request_frame_limit(body_limit):
    # Normalized compact UTF-8 JSON can add fields or expand numbers in tool
    # schemas (e.g. 1e15). Allow for that growth and the fixed IPC envelope.
    return 4 * body_limit + 4096


class Delivery(Enum):
    COMPLETE = "complete"
    BUFFERED_STREAM = "buffered_stream"


@dataclass(frozen=True)
class ChatInput:
    messages: Tuple[Message, ...]
    max_tokens: int
    session: Optional[str]
    effort: Optional[str]
    delivery: Delivery
    tools: Optional[Tuple[Mapping, ...]]
    tool_choice: Optional[Union[str, Mapping]]


@dataclass(frozen=True)
class ChatCall:
    upstream: PreparedCall


class ChatPort(Protocol):
    def prepare(self, catalog: Catalog, model: Model, request: ChatInput, default_session: str,
                deadline: Deadline) -> ChatCall: ...

    def complete(self, call: ChatCall, route: Inference) -> ProviderResult: ...

    def event(self, call: ChatCall, outcome: Union[ProviderResult, ProviderFailure],
              elapsed: float) -> UsageEvent: ...


class ChatPreset:
    def prepare(self, catalog: Catalog, model: Model, request: ChatInput, default_session: str,
                deadline: Deadline) -> ChatCall:
        if request.session is not None or request.effort is not None or request.tools is not None:
            raise InvalidRequest()
        return ChatCall(PreparedCall(model.id, model.lane_id, model.upstream_model, request.messages,
                                     request.max_tokens, deadline=deadline))

    def complete(self, call, route):
        return route.call(call.upstream)

    def event(self, call, outcome, elapsed):
        upstream = call.upstream
        failed = isinstance(outcome, ProviderFailure)
        return UsageEvent(upstream.model_id, upstream.lane_id, elapsed, Usage() if failed else outcome.usage,
                          outcome.code if failed else None, None)


NEUTRAL_CHAT = ChatPreset()


def token_limit(model, requested):
    default = model.public_max_tokens
    limit = model.public_max_tokens_limit or default
    value = default if requested is None else requested
    if value < model.output_min or value > limit:
        raise InvalidRequest()
    return value
