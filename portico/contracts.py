"""Values shared by the service, provider, and injected I/O boundaries."""

from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from threading import Event, Lock
from time import monotonic
from typing import Callable, Literal, Mapping, Optional, Protocol, Tuple, Union


@dataclass(frozen=True)
class Text:
    text: str


@dataclass(frozen=True)
class Image:
    data: bytes
    mime: str


@dataclass(frozen=True)
class Media:
    data: bytes = field(repr=False)
    mime: str


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str

    def wire(self):
        return {"id": self.id, "type": "function",
                "function": {"name": self.name, "arguments": self.arguments}}


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: Optional[Union[str, Tuple[Union[Text, Image, Media], ...]]]
    tool_calls: Tuple[ToolCall, ...] = ()
    tool_call_id: Optional[str] = None


@dataclass(frozen=True)
class PreparedCall:
    model_id: str
    lane_id: str
    upstream_model: str
    messages: Tuple[Message, ...]
    max_tokens: int
    options: object = None
    deadline: Optional["Deadline"] = None
    tools: Optional[Tuple[Mapping, ...]] = None
    tool_choice: Optional[Union[str, Mapping]] = None


@dataclass(frozen=True)
class Usage:
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None
    reasoning_tokens: Optional[int] = None
    cached_tokens: Optional[int] = None
    list_cost: Optional[Union[int, float]] = None
    cache_write_tokens: Optional[int] = None
    modality_tokens: Optional[Mapping[str, int]] = None


PROMPT_MODALITIES = frozenset(("TEXT", "IMAGE", "VIDEO", "AUDIO", "DOCUMENT"))


def valid_modality_tokens(value):
    return value is None or (type(value) is dict and value.keys() <= PROMPT_MODALITIES
                             and all(type(count) is int and 0 <= count < 2**63 for count in value.values()))


@dataclass(frozen=True)
class ProviderResult:
    reply: str
    finish_reason: Optional[str]
    reasoning_chars: int
    usage: Usage
    tool_calls: Tuple[ToolCall, ...] = ()
    upstream_model: Optional[str] = None


class ErrorCode(str, Enum):
    INVALID_REQUEST = "invalid_request"
    EXPECTATION_FAILED = "expectation_failed"
    UNKNOWN_MODEL = "unknown_model"
    UNAUTHORIZED = "unauthorized"
    CREDENTIAL_UNAVAILABLE = "credential_unavailable"
    UPSTREAM_FAILURE = "upstream_failure"
    RESPONSE_TOO_LARGE = "response_too_large"
    PROTOCOL_UNSUPPORTED = "protocol_unsupported"
    EMPTY_BODY_LENGTH = "empty_body_length"
    REQUEST_TIMEOUT = "request_timeout"
    BUSY = "busy"
    NOT_FOUND_OR_FORBIDDEN = "not_found_or_forbidden"
    CAPACITY_UNAVAILABLE = "capacity_unavailable"
    INVALID_STATE = "invalid_state"
    AGREEMENT_REQUIRED = "agreement_required"
    RATE_LIMITED = "rate_limited"
    CLEANUP_UNCONFIRMED = "cleanup_unconfirmed"
    SESSION_LEDGER_UNAVAILABLE = "session_ledger_unavailable"
    BUDGET_EXHAUSTED = "budget_exhausted"
    BUDGET_UNCONFIGURED = "budget_unconfigured"
    BUDGET_LEDGER_UNAVAILABLE = "budget_ledger_unavailable"
    OUTCOME_UNKNOWN = "outcome_unknown"


class ProviderFailure(Exception):
    def __init__(self, code: ErrorCode, status: Optional[int] = None, *, rate_limited=False, request_sent=None, details=None):
        super().__init__(code.value)
        self.code = code
        self.status = status
        self.rate_limited = rate_limited
        self.request_sent = request_sent
        self.details = details


class Deadline:
    """One request's time budget and its current transport interrupt hook."""

    def __init__(self, expires_at: float, *, retain_background=None):
        self.expires_at = expires_at
        self._cancelled = Event()
        self._lock = Lock()
        self._interrupt: Optional[Callable[[], None]] = None
        self._retain_background = retain_background

    def retain_background(self):
        """Keep the owning broker request tracked until detached I/O finishes."""
        if self._retain_background is None:
            return lambda: None
        return self._retain_background(self)

    def remaining(self) -> float:
        left = self.expires_at - monotonic()
        if left <= 0 or self._cancelled.is_set():
            raise ProviderFailure(ErrorCode.REQUEST_TIMEOUT)
        return left

    @contextmanager
    def interrupt_with(self, interrupt: Callable[[], None]):
        """Register a non-blocking, non-raising interrupt while the request owns its I/O."""
        with self._lock:
            self.remaining()
            self._interrupt = interrupt
        try:
            yield
        finally:
            with self._lock:
                self._interrupt = None

    def cancel(self) -> None:
        with self._lock:
            if self._cancelled.is_set():
                return
            self._cancelled.set()
            if self._interrupt is not None:
                self._interrupt()


@dataclass(frozen=True)
class SealedRequest:
    lane_id: str
    method: str
    url: str
    headers: Tuple[Tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)
    timeout_seconds: float
    response_limit_bytes: int
    deadline: Optional[Deadline] = None

    binding: object = None
    binary_response: bool = False

    def timeout(self) -> float:
        return min(self.timeout_seconds, self.deadline.remaining()) if self.deadline else self.timeout_seconds


class Inference(Protocol):
    def call(self, call: PreparedCall) -> ProviderResult:
        """Bound blocking operations by the supplied absolute deadline, if present."""
        ...


class Auth(Protocol):
    def exchange(self, request: SealedRequest,
                 decoder: Callable[[bytes], ProviderResult]) -> ProviderResult:
        """Authorize, send, and decode one fixed request within its deadline."""
        ...


class HttpTransport(Protocol):
    def send(self, request: SealedRequest) -> bytes:
        """Enforce the request's byte limit and deadline while reading the response."""
        ...
