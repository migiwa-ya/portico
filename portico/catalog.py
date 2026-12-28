"""Public seat projection."""

from dataclasses import dataclass
from typing import Optional, Tuple, Union


@dataclass(frozen=True)
class TokenPricing:
    input: Union[int, float]
    output: Union[int, float]
    cache_read: Union[int, float] = 0
    cache_write: Union[int, float] = 0


@dataclass(frozen=True)
class Model:
    id: str
    state: str
    selection: str
    lane_id: str
    upstream_model: Optional[str]
    effort_mode: str
    efforts: Tuple[str, ...]
    public_mime: Tuple[str, ...]
    guard: object
    public_max_tokens: Optional[int]
    public_effort: Optional[str]
    evidence: Tuple[str, ...]
    public_max_tokens_limit: Optional[int] = None
    public_tools: bool = False
    pricing_usd_per_million_tokens: Optional[TokenPricing] = None
    output_min: int = 1
    upstream_stream: bool = False
    video_mime: Tuple[str, ...] = ()
    audio_mime: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Catalog:
    schema_version: int
    models: Tuple[Model, ...]


class CatalogError(ValueError):
    pass
