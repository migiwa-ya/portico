"""Code-owned driver entry points for the explicitly selected lane index."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from types import MappingProxyType

from portico.managed import credential_headers, load_snapshot
from portico.plugins import build_drivers
from lanes.passthrough import credential_readers
from lanes.plugins import enabled, extensions
from lanes.presets import Table, current, registry_bytes
from lanes.source import ROOT, read_source


DRIVERS = Table(lambda _: build_drivers(enabled()))
_PLUGIN_NAMES = Table(lambda _: {d: p.name for p in enabled() for d in p.drivers})
_WORKER_CODECS = Table(lambda _: {d: p.worker_codec for p in enabled() if p.worker_codec for d in p.drivers})


def source_snapshot():
    selection = current()
    credential_readers()
    extensions()
    snapshot = load_snapshot(registry_bytes(), lambda path: selection.definition(
        path, selection.read(path, read_source)), DRIVERS)
    from lanes.hooks import request_hooks, runtime_hooks
    for seat in snapshot.seats.values():
        lane = seat.preset.id
        if request_hooks(lane).worker_state and (seat.preset.sessions or runtime_hooks(lane).completion):
            raise ValueError("worker_state conflicts with sessions or completion")
    return snapshot


def configured_snapshot(snapshot, runtime):
    """Apply reviewed per-seat settings and bind them into the generation."""
    from portico.callers import narrow_parameters, valid_callers

    if not isinstance(runtime, dict) or any(not isinstance(row, dict) for row in runtime.values()):
        raise ValueError("invalid lane runtime settings")
    seats = dict(snapshot.seats)
    bindings = dict(snapshot.bindings)
    approved_headers = {}
    for key, policy in snapshot.bindings.items():
        if policy.additional_header is None:
            continue
        config = runtime.get(policy.lane_id)
        if config is None:
            continue
        values = config.get("credential_headers")
        bindings[key] = replace(policy, fixed_headers=policy.fixed_headers + credential_headers(policy, values))
        approved_headers[policy.lane_id] = values
    if any("credential_headers" in row and lane not in approved_headers for lane, row in runtime.items()):
        raise ValueError("unapproved credential headers")
    parameters = {}
    for name, seat in seats.items():
        if seat.preset.id not in runtime and seat.state == "enabled":
            seats[name] = replace(seat, state="disabled")
            parameters[name] = None
    scoped = {}
    for seat in snapshot.seats.values():
        if (seat.preset.validate_parameters is not None
                and (seat.state != "disabled" or seat.preset.sessions is not None)):
            scoped.setdefault(seat.preset.id, {})[seat.id] = seat
    for lane, row in runtime.items():
        if "seats" in row and (lane not in scoped or type(row["seats"]) is not dict
                               or row["seats"].keys() != scoped[lane].keys()):
            raise ValueError("invalid lane seat settings")
    for seat in (seat for group in scoped.values() for seat in group.values()):
        config = runtime.get(seat.preset.id)
        if config is None:
            continue
        if "seats" not in config:
            raise ValueError("missing lane seat settings")
        value = config["seats"][seat.id]
        if type(value) is not dict or value.keys() != {"state", "parameters"}:
            raise ValueError("invalid seat configuration")
        state = value["state"]
        if (state not in ("enabled", "pending-verification")
                and (state != "disabled" or seat.preset.sessions is None)
                or seat.state == "disabled" and state != "disabled"):
            raise ValueError("invalid configured seat state")
        seat.preset.validate_parameters(value["parameters"])
        seats[seat.id] = replace(seat, state=state, parameters=deepcopy(value["parameters"]))
        parameters[seat.id] = value
    for lane, group in scoped.items():
        if (lane in runtime and any(seat.shape == "chat" for seat in group.values())
                and not any(seats[seat_id].state == "enabled" for seat_id in group)):
            raise ValueError(f"chat lane {lane} requires at least one enabled seat")
    if not parameters and not approved_headers:
        return snapshot
    extensions = {}
    generation_fields = {}
    for plugin in enabled():
        if plugin.configure_runtime is None:
            continue
        config = plugin.configure_runtime(snapshot, runtime)
        if config is None:
            continue
        for name, extra in config.seat_fields.items():
            if parameters[name].keys() & extra.keys():
                raise ValueError("duplicate seat setting")
            parameters[name] = {**parameters[name], **extra}
        if "configured" in config.generation_fields or generation_fields.keys() & config.generation_fields.keys():
            raise ValueError("duplicate generation setting")
        generation_fields.update(config.generation_fields)
        if config.extension is not None:
            extensions[plugin.name] = config.extension
    generation_data = parameters
    if approved_headers:
        generation_data = {"seats": parameters, "credential_headers": approved_headers}
    caller_parameters = {}
    for lane, row in runtime.items():
        callers = row.get("callers", {})
        if not valid_callers(callers):
            raise ValueError("invalid lane callers")
        for uid, grant in callers.items():
            for name, effective in grant.get("parameters", {}).items():
                seat = seats.get(name)
                if seat is None or seat.preset.id != lane or seat.parameters is None:
                    raise ValueError("invalid caller parameter seat")
                seat.preset.validate_parameters(effective)
                changes = {key: value for key, value in effective.items() if seat.parameters.get(key) != value}
                if narrow_parameters(seat, changes) != effective:
                    raise ValueError("incomplete caller parameters")
                caller_parameters.setdefault(int(uid), {})[name] = deepcopy(effective)
    if caller_parameters:
        generation_data = {"configured": generation_data, "caller_parameters": caller_parameters}
    if generation_fields:
        generation_data = {"configured": generation_data, **generation_fields}
    canonical = json.dumps(generation_data, sort_keys=True, ensure_ascii=True, allow_nan=False).encode("ascii")
    generation = sha256(snapshot.generation.encode("ascii") + b"\0" + canonical).hexdigest()
    settings = {name: replace(model, state=seats[name].state) if model.state != seats[name].state else model
                for name, model in snapshot.settings.items()}
    catalog = replace(snapshot.catalog, models=tuple(settings[model.id] for model in snapshot.catalog.models))
    return replace(snapshot, seats=MappingProxyType(seats), settings=MappingProxyType(settings),
                   caller_parameters=MappingProxyType(caller_parameters),
                   bindings=MappingProxyType(bindings), catalog=catalog, generation=generation,
                   extensions=MappingProxyType(extensions))


def runtime_extension(snapshot, preset):
    return snapshot.extensions.get(_PLUGIN_NAMES.get(preset.driver))


def worker_codec(preset):
    factory = _WORKER_CODECS.get(preset.driver)
    return factory(preset) if factory is not None else preset.codec
