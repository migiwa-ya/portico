"""Compile portable credential descriptions and validate untrusted UTF-8 values."""

from base64 import b64decode, b64encode
from dataclasses import dataclass
import json
import re
from typing import Optional


# Foundation whitespace, including ZERO WIDTH SPACE, excluding U+001C through U+001F.
OAUTH_WHITESPACE = ("\t\n\v\f\r \u0085\u00a0\u1680\u2000\u2001\u2002\u2003\u2004"
                    "\u2005\u2006\u2007\u2008\u2009\u200a\u200b\u2028\u2029\u202f\u205f\u3000")
_RESERVED = ("portico-sdk-local-", "portico-b-dummy-local-")

API_KEY_SHAPE = {
    "type": "text", "max": 512, "trim": True, "reserved": True, "raw": r"[A-Za-z0-9._-]+",
    "prefix": {"row": "prefix"}, "suffix_min": 16, "suffix_max": 256,
}


def _require(condition):
    if not condition:
        raise ValueError("invalid credential shape")


def _keys(obj, required, optional=()):
    _require(type(obj) is dict and set(required) <= obj.keys() <= set(required) | set(optional))


def _number(n, minimum=1, maximum=2**31 - 1):
    _require(type(n) is int and minimum <= n <= maximum)
    return n


def _string(value):
    _require(type(value) is str and value.encode("utf-8"))
    return value


# Only positive ASCII classes, literals, groups, alternation and greedy repeats.
# In particular ICU set operations, wildcard/newline semantics and Unicode
# character properties are outside the grammar.
_TOKEN = re.compile(
    r"\(\?:|[()]|\||\[(?:[a-zA-Z0-9 ._+/%=!:;~@,\-])+\]|"
    r"\\[.rnt]|[a-zA-Z0-9 _/%=!:;~@,\-]|[?*+]|\{[0-9]+(?:,[0-9]+)?\}"
)


def _pattern(source):
    _string(source)
    pos = 0
    repeatable = False
    while pos < len(source):
        match = _TOKEN.match(source, pos)
        _require(match is not None)
        token = match.group()
        if token[0] in "?*+{":
            _require(repeatable)
            if token.startswith("{"):
                for bound in token[1:-1].split(","):
                    _number(int(bound), 0, 65535)
            repeatable = False
        else:
            _require("--" not in token or not token.startswith("["))
            repeatable = token[0] not in "(|"
        pos = match.end()
    try:
        return re.compile(source)
    except (re.error, OverflowError, RecursionError):
        raise ValueError("invalid credential pattern") from None


def _field(rule):
    _require(type(rule) is dict)
    if "row" in rule:
        _keys(rule, {"row", "pattern"})
        return ("row", _string(rule["row"]), _pattern(rule["pattern"]))
    _require(len(rule) == 1)
    kind, arg = next(iter(rule.items()))
    if kind == "pattern":
        return kind, _pattern(arg)
    if kind == "equals":
        _require(type(arg) is str)
        arg.encode()
        return kind, arg
    if kind == "integer":
        return kind, _number(arg, 1, 1)
    if kind == "base64":
        _keys(arg, {"max"})
        return kind, _number(arg["max"])
    if kind == "text":
        _keys(arg, {"max", "forbid"}, {"min"})
        forbidden = arg["forbid"]
        _require(type(forbidden) is list)
        return (kind, _number(arg["max"]), _number(arg.get("min", 1), 0, 1),
                bytes(_number(b, 0, 255) for b in forbidden))
    raise ValueError("invalid credential field")


def compile_shape(shape):
    common = {"type", "max"}
    options = {"trim", "reserved", "raw"}
    _require(type(shape) is dict and type(shape.get("type")) is str and shape["type"] in ("text", "json"))
    maximum = _number(shape.get("max"))
    trim, reserved = shape.get("trim", False), shape.get("reserved", False)
    _require(type(trim) is bool and type(reserved) is bool)
    raw = _pattern(shape["raw"]) if "raw" in shape else None
    if shape["type"] == "text":
        prefix = None
        if "prefix" in shape:
            common.update(("prefix", "suffix_min", "suffix_max"))
            _keys(shape["prefix"], {"row"})
            minimum = _number(shape.get("suffix_min"))
            prefix = (_string(shape["prefix"]["row"]), minimum, _number(shape.get("suffix_max"), minimum))
        _keys(shape, common | {"raw"}, options)
        return CredentialShape(maximum, trim, reserved, raw, prefix)
    if "any_fields" in shape:
        _keys(shape, common | {"any_fields"}, options)
        _require(shape["any_fields"] is True)
        return CredentialShape(maximum, trim, reserved, raw, fields={})
    _keys(shape, common | {"fields"}, options | {"optional"})
    fields, optional = shape["fields"], shape.get("optional", {})
    _require(type(fields) is dict and type(optional) is dict and not fields.keys() & optional.keys())
    rules = {_string(key): _field(rule) for key, rule in {**fields, **optional}.items()}
    return CredentialShape(maximum, trim, reserved, raw, fields=rules, required=frozenset(fields))


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError()
    return fields


def _reject(_):
    raise ValueError()


def _matches(rule, value, row, bootstrap):
    kind, arg, *rest = rule
    if kind == "integer":
        return type(value) is int and value == arg
    if type(value) is not str:
        return False
    if kind == "equals":
        return value == arg
    if kind == "pattern":
        return arg.fullmatch(value)
    if kind == "row":
        return value == row.get(arg) and rest[0].fullmatch(value)
    if kind == "base64":
        data = b64decode(value, validate=True)
        return (1 <= len(data) <= arg and b64encode(data).decode("ascii") == value
                and not (bootstrap and bootstrap.encode() in data))
    minimum, forbidden = rest
    data = value.encode()
    return minimum <= len(data) <= arg and not any(b in data for b in forbidden)


@dataclass(frozen=True)
class CredentialShape:
    maximum: int
    trim: bool
    reserved: bool
    raw: Optional[re.Pattern]
    prefix: Optional[tuple] = None
    fields: Optional[dict] = None
    required: Optional[frozenset] = None

    def validate(self, value, row=None, bootstrap=None):
        return self.parse(value, row, bootstrap)[0]

    def parse(self, value, row=None, bootstrap=None):
        """Return normalized text and the checked object, if present."""
        try:
            return self._parse(value, {} if row is None else row, bootstrap)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("invalid credential") from None

    def _parse(self, value, row, bootstrap):
        if (type(value) is not str or not hasattr(row, "get")
                or bootstrap is not None and type(bootstrap) is not str
                or bootstrap and bootstrap in value):
            raise ValueError()
        if self.trim:
            value = value.strip(OAUTH_WHITESPACE)
        if (not 1 <= len(value) <= self.maximum or len(value.encode()) > self.maximum
                or self.reserved and value.startswith(_RESERVED)
                or self.raw and not self.raw.fullmatch(value)):
            raise ValueError()
        if self.prefix:
            name, minimum, maximum = self.prefix
            prefix = row.get(name)
            if (type(prefix) is not str or not prefix or not value.startswith(prefix)
                    or not minimum <= len(value[len(prefix):].encode()) <= maximum):
                raise ValueError()
        if self.fields is None:
            return value, None
        data = json.loads(value, object_pairs_hook=_unique, parse_constant=_reject, parse_float=_reject)
        if type(data) is not dict or (self.required is not None and
                                     not self.required <= data.keys() <= self.fields.keys()):
            raise ValueError()
        for key, part in data.items():
            key.encode()
            if bootstrap and bootstrap in key:
                raise ValueError()
            if type(part) is str:
                part.encode()
                if (bootstrap and bootstrap in part) or (self.reserved and part.startswith(_RESERVED)):
                    raise ValueError()
            if self.required is None:
                if type(part) is not str:
                    raise ValueError()
            elif not _matches(self.fields[key], part, row, bootstrap):
                raise ValueError()
        return value, data
