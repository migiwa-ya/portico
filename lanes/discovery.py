"""Describe deployed seats using the reviewed lane sources."""

from pathlib import PurePosixPath

from lanes import plugins
from lanes.passthrough import ROUTES
from lanes.registration import read_source, runtime_extension
from portico.callers import caller_seats
from portico.contracts import ErrorCode, ProviderFailure
from lanes.presets import current, registry_bytes
from portico.managed import registration_index
from portico.operation import PORTICO_SEAT, ErrorToken, ErrorTokenList, OperationResult
from portico.public import CHAT_PATH, json_bytes, read_json

LIST = "portico.list"
HELP = "portico.help"
OPERATIONS = frozenset((LIST, HELP))
OUTPUT_LIMIT = 64 * 1024

COMMON_ERRORS = (
    "invalid_request", "unknown_model", "unauthorized", "credential_unavailable",
    "upstream_failure", "response_too_large", "request_timeout", "busy",
)


def public_operations(preset):
    if preset.shape != "op":
        return {preset.operation: None}
    internal = preset.sessions.internal if preset.sessions else ()
    return {name: contract for name, contract in preset.operations.items() if name not in internal}


def help_path(row):
    return PurePosixPath(row["definition"]).with_name("help.json").as_posix()


def help_for(row, preset):
    metadata = read_json(current().read(help_path(row), read_source))
    if (type(metadata["schema_version"]) is not int or metadata["schema_version"] != 1
            or metadata["operations"].keys() != public_operations(preset).keys()):
        raise ValueError("invalid lane help operation coverage")
    return metadata


def error_type(rule):
    if rule is bool:
        return {"type": "boolean"}
    if isinstance(rule, range):
        return {"type": "integer", "minimum": rule[0], "maximum": rule[-1], "step": rule.step}
    if isinstance(rule, ErrorToken):
        return {"type": "string", "pattern": rule.pattern.pattern}
    if isinstance(rule, ErrorTokenList):
        return {"type": "array", "max_items": rule.max_items, "unique_items": True,
                "items": {"type": "string", "pattern": rule.pattern.pattern}}
    return {"type": "string", "values": sorted(rule)}


def errors_for(contract, extra=()):
    errors = dict.fromkeys((*COMMON_ERRORS, *extra), None)
    if contract is not None:
        if contract.mutation:
            errors.setdefault("outcome_unknown", None)
        for code, rules in (contract.error_details or {}).items():
            errors[code.value] = {"fields": {key: error_type(rule) for key, rule in rules.items()}}
        for code, details in (contract.exchange_error_details or {}).items():
            errors[code.value] = {**(errors.get(code.value) or {}), "exchange_example": details}
        if contract.input_error_details is not None:
            names, reasons = contract.input_error_details
            errors["invalid_request"] = {"required": ["field", "reason"],
                                         "fields": {"field": error_type(names), "reason": error_type(reasons)}}
    return errors


def plugin_for(preset):
    return next((plugin for plugin in plugins.enabled() if preset.driver in plugin.drivers), None)


def allowed_values(preset, name, contract):
    plugin = plugin_for(preset)
    if plugin is None or plugin.describe_allowed is None:
        return {}
    return plugin.describe_allowed(preset, name, contract) or {}


def input_fields(spec, allowed):
    if "required" not in allowed:
        return spec["input"]
    # The plugin's validation table owns the field names and required flags.
    required = allowed["required"]
    return {key: {**spec["input"][key], "required": key in required}
            for key in (*required, *allowed["optional"])}


def transport(preset):
    if preset.shape == "chat":
        return {"method": "POST", "path": CHAT_PATH}
    if preset.shape == "passthrough":
        route = ROUTES[preset.id]
        result = {"method": "POST", "path": route.path, "max_body_bytes": route.body_limit,
                  "forwarded_headers": sorted(route.request_headers),
                  "required_forwarded_header_values": dict(route.required_header_values)}
        if route.models_path:
            result["models_path"] = route.models_path
        if route.post_query:
            result["optional_post_query"] = route.post_query
        return result
    return {"type": "cli"}


def public_settings(metadata, seat, runtime, extension):
    # Allowlists name leaf values. Never include an entire settings object.
    parameters = seat.parameters or {}
    settings = {}
    plugin = plugin_for(seat.preset)
    for path in metadata.get("public_settings", ()):
        if extension is None and plugin and path.startswith(plugin.extension_setting_prefixes):
            continue
        value = runtime
        for key in path.split("."):
            value = value.get(seat.id if key == "$model" else key) if type(value) is dict else None
        if type(value) in (str, int, float, bool):
            settings[path] = value
    return {"parameters": {key: parameters[key] for key in metadata.get("public_parameters", ())
                           if key in parameters}, "settings": settings}


def validate_request(payload):
    name = payload["operation"]
    value = payload.get("input")
    if (payload.keys() != {"operation", "model", "input"} or type(payload["model"]) is not str
            or type(value) is not dict):
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    if payload["model"] != PORTICO_SEAT:
        raise ProviderFailure(ErrorCode.UNKNOWN_MODEL)
    if name == LIST:
        if value:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    elif (value.keys() - {"operation", "model"} or type(value.get("operation")) is not str
          or not value["operation"] or ("model" in value and (type(value["model"]) is not str or not value["model"]))):
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)


def preset_help(value, snapshot, visible, runtime, describe):
    name = value["operation"]
    presets = {seat.preset.id: seat.preset for seat in snapshot.seats.values()}
    if not any(name in public_operations(preset) for preset in presets.values()):
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    if "model" in value:
        seat = visible.get(value["model"])
        if seat is None:
            raise ProviderFailure(ErrorCode.UNKNOWN_MODEL)
        if name not in public_operations(seat.preset):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        selected = [seat]
    else:
        selected = [seat for seat in visible.values() if name in public_operations(seat.preset)]

    result = {"operation": name}
    if "model" not in value:
        result["models"] = sorted(seat.id for seat in selected)
    # Both chat and session names can be shared by several lanes.
    by_lane = {seat.preset.id: seat.preset for seat in selected}
    descriptions = {}
    for lane, preset in sorted(by_lane.items()):
        spec = describe(preset)["operations"][name]
        contract = public_operations(preset)[name]
        allowed = allowed_values(preset, name, contract)
        descriptions[lane] = {
            **{key: spec[key] for key in ("summary", "result", "examples")},
            "input": input_fields(spec, allowed),
            "transport": transport(preset),
            "allowed": allowed,
            "errors": errors_for(contract, spec.get("errors", ())),
        }
        if contract is not None:
            descriptions[lane]["input_limit_bytes"] = contract.input_limit_bytes
    result["lanes"] = descriptions
    if "model" in value:
        seat = selected[0]
        result.update(model=seat.id, **public_settings(
            describe(seat.preset), seat, runtime[seat.preset.id], runtime_extension(snapshot, seat.preset)))

    return result


def invoke(payload, snapshot, runtime, uid):
    snapshot = snapshot.for_caller(uid)
    visible = {seat.id: seat for seat in snapshot.seats.values()
               if seat.state in ("enabled", "pending-verification")
               and seat.id in caller_seats(runtime.get(seat.preset.id, {}), uid)}
    rows = {row["id"]: row for row in registration_index(registry_bytes())}
    metadata = {}

    def describe(preset):
        if preset.id not in metadata:
            metadata[preset.id] = help_for(rows[preset.id], preset)
        return metadata[preset.id]

    extensions = [(ext, ext.grants(runtime, uid)) for ext in plugins.extensions()]

    if payload["operation"] == LIST:
        result = {"seats": [
            {"id": seat.id, "state": seat.state, "lane": seat.preset.id,
             "shape": "session" if seat.preset.sessions else seat.shape,
             "operations": {name: spec["summary"] for name, spec in
                            describe(seat.preset)["operations"].items()}}
            for seat in sorted(visible.values(), key=lambda seat: seat.id)
        ]}
        extra = [seat for ext, grants in extensions for seat in ext.list_seats(grants)]
        if extra:
            result["seats"].extend(extra)
            result["seats"].sort(key=lambda row: row["id"])
    else:
        value = payload["input"]
        name = value["operation"]
        for ext, grants in extensions:
            if ext.handles(name, runtime):
                result = ext.describe(name, value, grants)
                break
        else:
            result = preset_help(value, snapshot, visible, runtime, describe)

    envelope = {"operation": payload["operation"], "model": PORTICO_SEAT, "result": result, "usage": {}}
    if len(json_bytes(envelope)) + 1 > OUTPUT_LIMIT:
        raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
    return OperationResult(result, {})
