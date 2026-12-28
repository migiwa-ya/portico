"""Approved preset registration, catalog projection and request binding."""

from dataclasses import dataclass, field, replace
from hashlib import sha256
from ipaddress import ip_address
from math import isfinite
import re
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Callable, Mapping, Optional
from unicodedata import category
from urllib.parse import unquote_to_bytes, urlsplit

from .catalog import Catalog, CatalogError, Model, TokenPricing
from .contracts import Deadline, ErrorCode, ProviderFailure
from .plugins import credential_kinds
from .managed_worker import decode
from .media import AUDIO_MIMES, VIDEO_MIMES
from .operation import (
    CREATE, DELETE, LIST, PORTICO_SEAT, PUBLIC, STATUS, Operation, SessionOperations,
)


IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
HEADER_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
HEADER_VALUE = re.compile(r"[ -~]{1,256}")
SESSION_VALUE = re.compile(r"[A-Za-z0-9._-]{1,128}")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII | re.IGNORECASE)
IMAGE_MIMES = frozenset(("image/jpeg", "image/png", "image/gif", "image/webp"))


def fields(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() <= set(required) | set(optional):
        raise CatalogError("invalid object fields")
    return value


def validate_empty_parameters(value):
    if type(value) is not dict or value:
        raise ValueError("expected empty seat parameters")


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise CatalogError("invalid identifier")
    return value


def positive(value):
    if type(value) is not int or value < 1:
        raise CatalogError("expected positive integer")
    return value


def strings(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise CatalogError("expected strings")
    if len(value) != len(set(value)):
        raise CatalogError("duplicate string")
    return tuple(value)


def definition_json(data):
    if len(data) > 256 * 1024:
        raise CatalogError("oversize registration input")
    try:
        value = decode(data.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise CatalogError("invalid registration JSON") from error

    def check(item, depth):
        if depth > 12 or (isinstance(item, (str, list, dict)) and len(item) > 512):
            raise CatalogError("registration input exceeds structural bounds")
        if isinstance(item, dict):
            for key, member in item.items():
                check(key, depth + 1)
                check(member, depth + 1)
        elif isinstance(item, list):
            for member in item:
                check(member, depth + 1)

    check(value, 0)
    return value


@dataclass(frozen=True)
class Preset:
    id: str
    revision: int
    shape: str
    driver: str
    operation: str
    binding: Optional[str]
    codec: object
    chat: object
    operations: Mapping[str, Operation] = field(default_factory=lambda: MappingProxyType({}))
    validate_parameters: object = None
    parameters_template: object = None
    sessions: object = None

    def accepts(self, name):
        return name in self.operations if self.shape == "op" else name == self.operation


@dataclass(frozen=True)
class Binding:
    lane_id: str
    operation: str
    connector: str
    method: str
    url: str
    host: str
    auth_header: str
    fixed_headers: tuple
    session_header: str = None
    model_in_body: bool = True
    auth_kind: str = "bearer"
    dynamic_requests: bool = False
    seat_headers: Mapping[str, tuple] = field(default_factory=lambda: MappingProxyType({}))

    additional_origins: tuple = ()
    basic_username: str = None
    method_headers: Mapping[str, tuple] = field(default_factory=lambda: MappingProxyType({}))

    token_endpoint: str = None
    scope: str = None
    additional_header: str = None
    dynamic_origin: Optional["DynamicOrigin"] = None
    mcp: bool = False
    operation_targets: Mapping[str, tuple] = field(default_factory=lambda: MappingProxyType({}))
    operation_request_validator: Optional[Callable] = None
    dynamic_target_validator: Optional[Callable] = None
    token_auth: bool = False
    token_factory: Optional[Callable] = None

    @property
    def authorities(self):
        fixed = (self.authority, *(binding.authority for binding in self.additional_origins))
        if self.token_endpoint:
            token = urlsplit(self.token_endpoint)
            fixed += (f"{token.hostname}:{token.port or 443}",)
        return tuple(dict.fromkeys(fixed))

    @property
    def egress(self):
        return list(self.authorities) if len(self.authorities) > 1 or self.additional_origins else self.authority

    def for_target(self, url):
        target = urlsplit(url)
        for binding in (self, *self.additional_origins):
            origin = urlsplit(binding.url)
            if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
                return binding
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)

    @property
    def authority(self):
        return f"{self.host}:{urlsplit(self.url).port or 443}"

    def url_for(self, model):
        if "{upstream_model}" not in self.url:
            return self.url
        if not isinstance(model, str) or not IDENTIFIER.fullmatch(model):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        return self.url.replace("{upstream_model}", model)

    def valid_target(self, request, model):
        if not self.dynamic_requests or (self.token_auth and self.dynamic_target_validator is None):
            return (request.method, request.url) == (self.method, self.url_for(model))
        target = urlsplit(request.url)
        origin = urlsplit(self.url)
        return (target.scheme, target.netloc) == (origin.scheme, origin.netloc) and not target.fragment

    def headers_for(self, seat, method=None):
        return self.method_headers.get(method, self.fixed_headers) + self.seat_headers.get(seat, ())

    def valid_headers(self, headers, seat=None, method=None):
        expected = dict(self.headers_for(seat, method))
        values = dict(headers)
        if self.session_header is not None and (not self.mcp or self.session_header in values):
            session = values.get(self.session_header)
            if not isinstance(session, str) or not SESSION_VALUE.fullmatch(session):
                return False
            expected[self.session_header] = session
        if self.mcp and "mcp-protocol-version" in values:
            version = values["mcp-protocol-version"]
            if version not in ("2025-03-26", "2025-06-18", "2025-11-25"):
                return False
            expected["mcp-protocol-version"] = version
        return len(headers) == len(expected) and values == expected


@dataclass(frozen=True)
class CliSeatDefinition:
    id: str
    state: str


@dataclass(frozen=True)
class Seat:
    id: str
    state: str
    selection: str
    shape: str
    preset: Preset
    max_tokens: Optional[int]
    max_tokens_limit: Optional[int]
    public_mime: tuple
    public_tools: bool
    evidence: tuple
    parameters: object = None
    video_mime: tuple = ()
    audio_mime: tuple = ()


@dataclass(frozen=True)
class Snapshot:
    generation: str
    seats: Mapping[str, Seat]
    settings: Mapping[str, Model]
    bindings: Mapping[str, Binding]
    catalog: Catalog
    operations: Mapping[str, Preset] = field(default_factory=lambda: MappingProxyType({}))

    extensions: Mapping[str, object] = field(default_factory=lambda: MappingProxyType({}))
    caller_parameters: Mapping[int, Mapping[str, dict]] = field(default_factory=lambda: MappingProxyType({}))

    def for_caller(self, uid):
        """Use a private seat view without changing the deployment generation."""
        overrides = self.caller_parameters.get(uid)
        if not overrides:
            return self
        seats = dict(self.seats)
        for name, parameters in overrides.items():
            seats[name] = replace(seats[name], parameters=parameters)
        return replace(self, seats=MappingProxyType(seats))

    @property
    def enabled(self):
        return {seat.id: seat for seat in self.seats.values() if seat.state == "enabled"}

    def operation_seat(self, name, seat_id):
        seat = self.seats.get(seat_id)
        if seat is None or seat.state == "enabled":
            return seat
        sessions = seat.preset.sessions
        if sessions is not None and name in (STATUS, LIST, DELETE, sessions.status,
                                             sessions.delete, sessions.reconcile):
            return seat
        return None

    def operation_preset(self, name, seat):
        if name in PUBLIC:
            selected = self.seats.get(seat)
            if selected is not None and selected.preset.sessions is not None:
                return selected.preset
            return None
        selected = self.seats.get(seat)
        if selected is not None and name in selected.preset.operations:
            return selected.preset
        # Preserve UNKNOWN_MODEL for a known operation on an unrelated seat.
        return self.operations.get(name)

    def bind(self, call, request, *, lease=None, egress=None):
        seat = self.enabled.get(call.model_id)
        if seat is None or seat.shape != "chat":
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        return self._bind(seat, call.upstream_model, request, lease=lease, egress=egress)

    def bind_operation(self, seat, request, operation):
        if (seat.shape != "op" or seat.preset.binding is None
                or self.operation_seat(operation, seat.id) is not seat):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        return self._bind(seat, self.settings[seat.id].upstream_model, request, operation=operation)

    def _bind(self, seat, upstream_model, request, *, lease=None, egress=None, operation=None):
        binding = self.bindings[seat.preset.binding]
        record = BoundExchange(self.generation, seat.id, seat.preset.revision, operation or binding.operation,
                               seat.preset.binding, upstream_model, request.headers,
                               sha256(request.body).digest(), request.deadline,
                               lease.identity[0] if lease else None, lease, egress, binding.lane_id,
                               request.method, request.url, binding.dynamic_requests)
        sealed = replace(request, binding=record)
        self.validate(sealed)
        return sealed

    def validate(self, request, *, authorized=False):
        record = request.binding
        if not isinstance(record, BoundExchange) or record.generation != self.generation:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        seat = self.operation_seat(record.operation, record.seat)
        binding = self.bindings.get(record.binding)
        model = self.settings.get(record.seat)
        if binding is not None and binding.additional_origins:
            binding = binding.for_target(request.url)
        headers = tuple((key.lower(), value) for key, value in request.headers)
        if authorized and binding is not None:
            extra = tuple(value for key, value in headers if key == binding.auth_header)
            if len(extra) != 1:
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
            expected = dict(record.headers)
            expected[binding.auth_header] = extra[0]
            valid_headers = len(headers) == len(expected) and dict(headers) == expected
        else:
            valid_headers = request.headers == record.headers
        if (seat is None or binding is None or model is None
                or (record.revision, record.binding, record.model) !=
                   (seat.preset.revision, seat.preset.binding, model.upstream_model)
                or not seat.preset.accepts(record.operation)
                or (request.method, request.url) != (record.method, record.url)
                or request.lane_id != binding.lane_id
                or (binding.operation_targets.get(record.operation) != (request.method, request.url)
                    if binding.operation_targets else not binding.valid_target(request, model.upstream_model))
                or record.lane_id != binding.lane_id
                or not valid_headers
                or (binding.operation_request_validator is None
                    and not binding.valid_headers(record.headers, seat.id, request.method))
                or request.deadline is not record.deadline
                or sha256(request.body).digest() != record.digest):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        try:
            if binding.dynamic_target_validator is not None:
                binding.dynamic_target_validator(record.operation, request, seat.parameters)
            if binding.operation_request_validator is not None:
                binding.operation_request_validator(record.operation, record.headers, request.body, model.upstream_model)
            if binding.model_in_body and decode(request.body)["model"] != model.upstream_model:
                raise ValueError()
        except (ValueError, TypeError, KeyError, RecursionError):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
        request.timeout()
        return binding


@dataclass(frozen=True)
class BoundExchange:
    generation: str
    seat: str
    revision: int
    operation: str
    binding: str
    model: str
    headers: tuple
    digest: bytes
    deadline: Deadline
    request_id: str = None
    lease: object = None
    egress: str = None
    lane_id: str = None
    method: str = None
    url: str = None
    dynamic_requests: bool = False


def registration_index(data):
    raw = fields(definition_json(data), ("schema_version", "lanes"))
    if positive(raw["schema_version"]) != 1 or not isinstance(raw["lanes"], list):
        raise CatalogError("unsupported registry")
    ids, paths, bindings, operations = set(), set(), set(), {}
    for row in raw["lanes"]:
        contract_key = "operations" if isinstance(row, dict) and row.get("shape") == "op" else "operation"
        fields(row, ("id", "definition", "driver", "shape", contract_key, "revision", "binding", "connector"),
               ("sessions", "operation_namespace") if contract_key == "operations" else ())
        for key in ("id", "driver", "binding", "connector"):
            identifier(row[key])
        positive(row["revision"])
        if contract_key == "operations":
            names = strings(row[contract_key])
            namespace = identifier(row.get("operation_namespace", row["id"]))
            pattern = re.escape(namespace) + r"(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)+"
            owner = (row["driver"], namespace)
            if (not names or any(operations.get(name, owner) != owner for name in names)
                    or any(not re.fullmatch(pattern, identifier(name))
                           or name in PUBLIC or name == "chat.generate" or name.endswith(".passthrough") for name in names)):
                raise CatalogError("invalid or duplicate operation")
            operations.update(dict.fromkeys(names, owner))
        elif row["shape"] == "passthrough":
            operation = identifier(row["operation"])
            if not operation.endswith(".passthrough") or operation in operations:
                raise CatalogError("unsupported execution contract")
            operations[operation] = None
        elif (row["shape"], row["operation"]) != ("chat", "chat.generate"):
            raise CatalogError("unsupported execution contract")
        name = row["definition"]
        if not isinstance(name, str):
            raise CatalogError("invalid definition path")
        path = PurePosixPath(name)
        if (path.as_posix() != name or len(path.parts) < 2 or path.parts[0] != "presets"
                or path.suffix != ".json" or any(not IDENTIFIER.fullmatch(part) for part in path.parts)):
            raise CatalogError("invalid definition path")
        if row["id"] in ids or name in paths or row.get("binding") in bindings:
            raise CatalogError("duplicate registration")
        ids.add(row["id"])
        paths.add(name)
        bindings.add(row["binding"])
    return raw["lanes"]


def header_name(value):
    if (not isinstance(value, str) or not HEADER_NAME.fullmatch(value)
            or value in {"host", "connection", "keep-alive", "authorization", "cookie", "te",
                         "trailer", "transfer-encoding", "upgrade", "content-length", "content-type",
                         "expect", "via", "forwarded"}
            or value.startswith(("proxy-", "x-forwarded-"))):
        raise CatalogError("reserved or invalid header")
    return value


def dns_labels(host):
    labels = host.split(".")
    if len(host) > 253 or not all(DNS_LABEL.fullmatch(label) for label in labels):
        raise ValueError("invalid DNS name")
    return labels


def https_target(url, *, allow_empty_path=False, fixed_port=None, allow_encoded_semicolon=False):
    if not isinstance(url, str) or not re.fullmatch(r"[!-~]+", url) or any(c in url for c in "\\?#"):
        raise ValueError("invalid HTTPS target")
    target = urlsplit(url)
    if (not url.startswith("https://") or not target.hostname or target.username is not None
            or target.netloc.lower() != (target.hostname if target.port is None else f"{target.hostname}:{target.port}")
            or target.port == 0
            or fixed_port is not None and (target.port or 443) != fixed_port
            or not (target.path.startswith("/") or allow_empty_path and not target.path)):
        raise ValueError("invalid HTTPS target")
    dns_labels(target.hostname)
    try:
        ip_address(target.hostname)
    except ValueError:
        # Reject legacy numeric IPv4 spellings as well.
        if not target.hostname.rsplit(".", 1)[-1][0].isalpha():
            raise ValueError("invalid DNS suffix") from None
    else:
        raise ValueError("IP literal forbidden")
    safe_path(target.path or "/", allow_encoded_semicolon=allow_encoded_semicolon)
    return target


def safe_path(path, *, allow_encoded_semicolon=False):
    if (not re.fullmatch(r"/[A-Za-z0-9._~!$&'()*+,=:@/%-]*", path)
            or re.search(r"%(?![0-9a-f]{2})|%(?:25|2e|2f|5c|3f|23)", path, re.I)
            or not allow_encoded_semicolon and "%3b" in path.lower()):
        raise ValueError("invalid HTTPS path")
    decoded = unquote_to_bytes(path).decode("utf-8")
    if any(category(char) == "Cc" for char in decoded) or any(
            segment in {".", ".."} for segment in decoded.split("/")):
        raise ValueError("invalid HTTPS path")


@dataclass(frozen=True)
class DynamicOrigin:
    labels: int
    suffix: str
    path_prefixes: tuple
    methods: tuple
    headers: tuple
    request_headers: tuple = ()

    def extra_headers(self, headers):
        rules = dict(self.request_headers)
        patterns = {"json": r"application/json", "identity": r"identity",
                    "byte-range": r"bytes=(0|[1-9][0-9]{0,9})-(0|[1-9][0-9]{0,9})"}
        seen = set()
        for name, value in headers:
            if name in seen or name not in rules or type(value) is not str:
                raise ValueError("unapproved dynamic header")
            match = re.fullmatch(patterns[rules[name]], value)
            if match is None or rules[name] == "byte-range" and int(match[1]) > int(match[2]):
                raise ValueError("invalid dynamic header")
            seen.add(name)
        return tuple(headers)

    def check(self, url, *, base=False):
        target = https_target(url, allow_empty_path=base, fixed_port=443,
                              allow_encoded_semicolon=bool(self.request_headers))
        host = dns_labels(target.hostname)
        suffix = self.suffix.split(".")
        if (len(host) != self.labels + len(suffix) or host[self.labels:] != suffix
                or not (base and target.path in {"", "/"} or
                        target.path.startswith(self.path_prefixes))):
            raise ValueError("unapproved dynamic target")
        return target


def dynamic_origin_policy(value):
    policy = fields(value, ("scheme", "labels", "suffix", "port", "path_prefixes", "methods", "headers"),
                    ("request_headers",))
    suffix, labels = policy["suffix"], policy["labels"]
    try:
        if (policy["scheme"] != "https" or type(policy["port"]) is not int or policy["port"] != 443
                or type(labels) is not int or not 1 <= labels <= 16
                or not isinstance(suffix, str) or suffix != suffix.lower()
                or not dns_labels(suffix)[-1][0].isalpha()):
            raise ValueError()
        for key in ("path_prefixes", "methods", "headers"):
            entries = policy[key]
            if (type(entries) is not list or not entries or any(type(entry) is not str for entry in entries)
                    or len(entries) != len(set(entries))):
                raise ValueError()
        for path in policy["path_prefixes"]:
            safe_path(path)
            if path == "/" or not path.endswith("/") or "%" in path:
                raise ValueError()
        if any(method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"} for method in policy["methods"]):
            raise ValueError()
    except ValueError:
        raise CatalogError("invalid dynamic origin") from None
    tokens = tuple(header_name(name) for name in policy["headers"])
    rules = policy.get("request_headers", {})
    supported = {"content-type": "json", "accept-encoding": "identity", "range": "byte-range"}
    if type(rules) is not dict or any(name in tokens or supported.get(name) != rule or name not in supported
                                     for name, rule in rules.items()):
        raise CatalogError("invalid dynamic request headers")
    return DynamicOrigin(labels, suffix, tuple(policy["path_prefixes"]), tuple(policy["methods"]),
                         tokens, tuple(rules.items()))


def credential_headers(policy, values):
    name = policy.additional_header
    if (name is None or type(values) is not dict or values.keys() != {name}
            or not isinstance(values[name], str) or not HEADER_VALUE.fullmatch(values[name])
            or values[name] != values[name].strip()):
        raise ValueError("invalid approved credential headers")
    return ((name, values[name]),)


def _bearer(_row, data):
    fields(data["credential"], ("kind", "binding"))
    return "authorization", {}


def _api_key(_row, data):
    credential = fields(data["credential"], ("kind", "binding", "header"))
    return header_name(credential["header"]), {}


def oauth_options(credential):
    endpoint, scope = credential["token_endpoint"], credential["scope"]
    try:
        https_target(endpoint)
    except ValueError:
        raise CatalogError("invalid token endpoint") from None
    if credential["auth"] != "bearer" or not isinstance(scope, str) or not re.fullmatch(r"[!-~]{1,256}", scope):
        raise CatalogError("invalid OAuth configuration")
    return dict(token_endpoint=endpoint, scope=scope, token_auth=True)


def oauth_refresh(_row, data):
    credential = fields(data["credential"], ("kind", "binding", "token_endpoint", "scope", "auth"),
                        ("additional_header",))
    options = oauth_options(credential)
    if "additional_header" in credential:
        options["additional_header"] = header_name(credential["additional_header"])
    return "authorization", options


CORE_CREDENTIAL_KINDS = MappingProxyType({
    "bearer": _bearer, "api-key-header": _api_key,
})


def make_binding(row, data, headers, *, session_header=None, model_in_body=True, template=False, dynamic_requests=False, mcp=False):
    credential = data["credential"]
    if not isinstance(credential, dict) or credential.get("binding") != row["binding"]:
        raise CatalogError("unresolved binding")
    kind = credential.get("kind")
    if not isinstance(kind, str):
        raise CatalogError("unsupported authentication")
    validate = CORE_CREDENTIAL_KINDS.get(kind) or credential_kinds.get().get(kind)
    if validate is None:
        raise CatalogError("unsupported authentication")
    auth, options = validate(row, data)
    if "additional_header" in options:
        name = options["additional_header"]
        if name in headers or name == session_header:
            raise CatalogError("conflicting headers")
    if "dynamic_origin" in data:
        if row.get("shape") != "op":
            raise CatalogError("dynamic origin requires an operation lane")
        options["dynamic_origin"] = dynamic_origin_policy(data["dynamic_origin"])
    endpoint = data["endpoint"]
    if not isinstance(endpoint, str) or not endpoint.isascii() or not HEADER_VALUE.fullmatch(endpoint):
        raise CatalogError("invalid endpoint")
    url = urlsplit(endpoint)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                       for label in url.hostname.split(".")) or url.port == 0
            or url.netloc.endswith(":")
            or not url.path.startswith("/") or any(ch in endpoint for ch in " \\?#")
            or (not template and any(ch in endpoint for ch in "{}"))):
        raise CatalogError("invalid endpoint")
    if auth in headers or auth == session_header or session_header in headers:
        raise CatalogError("conflicting headers")
    return Binding(row["id"], row.get("operation"), row["connector"], "POST", endpoint, url.hostname,
                   auth,
                   (("content-type", "application/json"), *headers.items()), session_header, model_in_body, kind, dynamic_requests, mcp=mcp, **options)


def project_seat(raw, lane_id, *, effort=None, rule=None, supports_media=False):
    name = identifier(raw["id"])
    if raw["state"] not in ("enabled", "disabled", "pending-verification"):
        raise CatalogError("invalid seat state")
    if raw["selection"] not in ("regular", "explicit-only"):
        raise CatalogError("invalid seat selection")
    model = raw["upstream_model"]
    if not isinstance(model, str) or not model.strip() or not model.isprintable():
        raise CatalogError("invalid upstream model")
    limits = fields(raw["limits"], ("output_min", "output_default", "output_max"))
    minimum, default, maximum = (positive(limits[key]) for key in ("output_min", "output_default", "output_max"))
    if not minimum <= default <= maximum:
        raise CatalogError("invalid output limits")
    capabilities = fields(raw["capabilities"], ("images", "tools", "upstream_stream"),
                          ("video", "audio") if supports_media else ())
    images = strings(capabilities["images"])
    video = strings(capabilities.get("video", []))
    audio = strings(capabilities.get("audio", []))
    if (not set(images) <= IMAGE_MIMES or not set(video) <= VIDEO_MIMES or not set(audio) <= AUDIO_MIMES
            or type(capabilities["tools"]) is not bool
            or type(capabilities["upstream_stream"]) is not bool):
        raise CatalogError("invalid seat capabilities")
    pricing = None
    if "pricing_usd_per_million_tokens" in raw:
        price = fields(raw["pricing_usd_per_million_tokens"], ("input", "output"), ("cache_read", "cache_write"))
        if any(type(value) not in (int, float) or value < 0 or not isfinite(value) for value in price.values()):
            raise CatalogError("invalid token pricing")
        pricing = TokenPricing(**price)
    return Model(name, raw["state"], raw["selection"], lane_id, model,
                 "enum" if effort else "unsupported", tuple(effort["values"]) if effort else (),
                 images, rule, default,
                 effort.get("default") if effort else None, strings(raw.get("evidence", [])),
                 maximum, capabilities["tools"], pricing, minimum, capabilities["upstream_stream"],
                 video, audio)


def load_snapshot(registry, read_file, drivers):
    entries = registration_index(registry)
    seats, settings, bindings, operations = {}, {}, {}, {}
    digest = sha256(registry)
    try:
        for row in entries:
            data = read_file(row["definition"])
            digest.update(b"\0" + data)
            definition = definition_json(data)
            if (positive(definition["schema_version"]) != 1 or any(
                    definition[key] != row[key] for key in ("id", "shape", "driver",
                        "operations" if row["shape"] == "op" else "operation"))):
                raise CatalogError("definition differs from registration")
            if ("sessions" in row) != ("sessions" in definition) or row.get("sessions") != definition.get("sessions"):
                raise CatalogError("session roles differ from registration")
            binding, chat, codec, models = drivers[row["driver"]](row, definition)
            if not isinstance(binding, Binding):
                raise CatalogError("missing HTTP binding")
            if row["shape"] == "passthrough":
                https_target(binding.url, fixed_port=443)
                if (binding.url != definition.get("endpoint") or binding.method != "POST"
                        or binding.operation != row["operation"]):
                    raise CatalogError("invalid passthrough origin")
            bindings[row["binding"]] = binding
            contracts = {}
            if row["shape"] == "op":
                request_method = "requests" if binding.dynamic_requests else "encode"
                if binding.operation_targets:
                    request_method = "request_parts"
                if (not isinstance(chat, dict) or set(chat) != set(row["operations"])
                        or not callable(getattr(codec, "complete", None))
                        or not callable(getattr(codec, request_method, None))):
                    raise CatalogError("invalid operation contract")
                for contract in chat.values():
                    if (not isinstance(contract, Operation) or not callable(contract.validate_input)
                            or not callable(contract.validate_result)):
                        raise CatalogError("invalid operation contract")
                    positive(contract.input_limit_bytes)
                    for limit in (contract.response_limit_bytes, contract.output_limit_bytes):
                        if limit is not None:
                            positive(limit)
                contracts, chat = chat, None
            validate_parameters = getattr(codec, "validate_parameters", None)
            parameters_template = getattr(codec, "parameters_template", None)
            if ((validate_parameters is None) != (parameters_template is None)
                    or validate_parameters is not None and not callable(validate_parameters)):
                raise CatalogError("invalid parameter contract")
            sessions = None
            if "sessions" in row:
                roles = fields(row["sessions"], ("create", "status", "delete", "reconcile", "uses"),
                               ("keepalive",))
                uses = roles["uses"]
                if type(uses) is not dict:
                    raise ValueError("invalid session use mapping")
                sessions = SessionOperations(
                    *(identifier(roles[role]) for role in ("create", "status", "delete", "reconcile")),
                    tuple((identifier(public), identifier(worker)) for public, worker in uses.items()),
                    getattr(codec, "validate_reference", None),
                    getattr(codec, "validate_auxiliary_reference", None),
                    identifier(roles["keepalive"]) if "keepalive" in roles else None,
                )
                sessions.validate(contracts)
                public = dict(PUBLIC)
                for name, role in ((CREATE, sessions.create), (STATUS, sessions.status),
                                   (DELETE, sessions.delete)):
                    public[name] = replace(public[name], error_details=contracts[role].error_details,
                                           exchange_error_details=contracts[role].exchange_error_details)
                contracts = {**contracts, **public}
            preset = Preset(row["id"], row["revision"], row["shape"], row["driver"],
                            row.get("operation"), row.get("binding"), codec, chat, MappingProxyType(contracts),
                            validate_parameters, parameters_template, sessions)
            for name in set(contracts) - PUBLIC.keys():
                operations.setdefault(name, preset)
            for model in models:
                if model.id == PORTICO_SEAT:
                    raise CatalogError("reserved seat ID")
                if model.id in seats:
                    raise CatalogError("duplicate seat ID")
                if preset.shape == "passthrough":
                    if model.state not in (
                        "enabled", "disabled", "pending-verification",
                    ):
                        raise CatalogError("invalid passthrough seat")
                    seats[model.id] = Seat(model.id, model.state, "explicit-only", preset.shape, preset,
                                           None, None, (), False, ())
                elif preset.shape == "op":
                    if (model.selection != "explicit-only" or not IDENTIFIER.fullmatch(model.upstream_model)
                            or model.state not in ("enabled", "disabled", "pending-verification")):
                        raise CatalogError("invalid operation seat")
                    binding.url_for(model.upstream_model)
                    settings[model.id] = model
                    seats[model.id] = Seat(model.id, model.state, model.selection, preset.shape, preset,
                                           None, None, (), False, ())
                else:
                    binding.url_for(model.upstream_model)
                    settings[model.id] = model
                    seats[model.id] = Seat(model.id, model.state, model.selection, preset.shape, preset,
                                           model.public_max_tokens, model.public_max_tokens_limit, model.public_mime,
                                           model.public_tools, model.evidence,
                                           video_mime=model.video_mime, audio_mime=model.audio_mime)
    except CatalogError:
        raise
    except (OSError, TypeError, ValueError, KeyError, AttributeError, OverflowError, ProviderFailure) as error:
        raise CatalogError("invalid managed lane snapshot") from error
    return Snapshot(digest.hexdigest(), MappingProxyType(seats), MappingProxyType(settings),
                    MappingProxyType(bindings),
                    Catalog(1, tuple(model for name, model in settings.items() if seats[name].shape == "chat")),
                    MappingProxyType(operations))


def build_routes(snapshot, factory):
    routes, presets = {}, {}
    for seat in snapshot.enabled.values():
        preset = seat.preset
        if preset.shape == "chat" and preset.id not in routes:
            routes[preset.id] = factory(preset.codec, preset)
            presets[preset.id] = preset.chat
    return routes, presets
