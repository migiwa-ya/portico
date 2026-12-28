"""Shared request errors and usage events."""

from dataclasses import dataclass
from typing import Optional

from .contracts import ErrorCode, Usage


class InvalidRequest(ValueError):
    code = ErrorCode.INVALID_REQUEST


@dataclass(frozen=True)
class UsageEvent:
    model_id: str
    lane_id: str
    elapsed_seconds: float
    usage: Usage
    error_code: Optional[ErrorCode]
    guard: object
