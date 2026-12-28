"""Deployment policy and exact, integer microdollar accounting."""

from dataclasses import dataclass
from decimal import Decimal
import re
from zoneinfo import ZoneInfo

from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields

LANE = "openai-image"
MODEL = "gpt-image-2.6-sunburst"
GENERATE, EDIT, BUDGET = "image.generate", "image.edit", "image.budget"
MICROS = 1_000_000


def money(value):
    return f"{value // MICROS}.{value % MICROS:06d}"


def _dollars(value):
    if type(value) not in (str, int, float) or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,6})?", str(value)):
        raise ValueError("invalid image budget amount")
    result = int(Decimal(str(value)) * MICROS)
    if result <= 0:
        raise ValueError("expected positive image budget amount")
    return result


def _positive(value):
    if type(value) is not int or not 0 < value < 2**31:
        raise ValueError("invalid image budget integer")
    return value


def valid_size(value):
    return type(value) is str and re.fullmatch(r"[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", value)


def valid_quality(value):
    return type(value) is str and value in ("low", "medium", "high", "auto")


@dataclass(frozen=True)
class ImageBudget:
    timezone: ZoneInfo
    images: int
    usd: int
    version: str
    rates: tuple
    output_bounds: dict
    reference_bound: int

    def cost(self, text, reference, output):
        amount = sum(rate * tokens for rate, tokens in zip(self.rates, (text, reference, output)))
        return (amount + MICROS - 1) // MICROS

    def reservation(self, inputs):
        try:
            bound = self.output_bounds[inputs["size"]][inputs["quality"]]
        except KeyError:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST,
                                  details={"field": "size" if inputs["size"] not in self.output_bounds else "quality",
                                           "reason": "unsupported_value"}) from None
        return self.cost(len(inputs["prompt"].encode("utf-8")),
                         len(inputs.get("images", ())) * self.reference_bound, inputs.get("n", 1) * bound)


def load_image_budget(value):
    fields(value, ("daily_images", "daily_usd", "pricing"), ("timezone",))
    zone = value.get("timezone", "UTC")
    if type(zone) is not str:
        raise ValueError("invalid image budget timezone")
    try:
        timezone = ZoneInfo(zone)
    except KeyError:
        raise ValueError("invalid image budget timezone") from None
    pricing = fields(value["pricing"], ("model", "version", "usd_per_million_tokens",
                                         "max_output_image_tokens", "max_reference_image_tokens"))
    version = pricing["version"]
    if pricing["model"] != MODEL or type(version) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", version):
        raise ValueError("invalid image price table identity")
    keys = ("text_input", "image_input", "image_output")
    rates = fields(pricing["usd_per_million_tokens"], keys)
    bounds = pricing["max_output_image_tokens"]
    if type(bounds) is not dict or not bounds:
        raise ValueError("missing image output bounds")
    for size, qualities in bounds.items():
        if not valid_size(size) or type(qualities) is not dict or not qualities:
            raise ValueError("invalid image output bounds")
        for quality, count in qualities.items():
            if not valid_quality(quality):
                raise ValueError("invalid image output quality")
            _positive(count)
    return ImageBudget(timezone, _positive(value["daily_images"]), _dollars(value["daily_usd"]), version,
                       tuple(_dollars(rates[key]) for key in keys),
                       {size: dict(qualities) for size, qualities in bounds.items()},
                       _positive(pricing["max_reference_image_tokens"]))
