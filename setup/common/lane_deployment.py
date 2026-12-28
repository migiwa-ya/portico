"""Assemble lane identities, fixed credential bindings and worker limits."""

import re

import adapters

from lanes.hooks import for_lane
from lanes.registration import configured_snapshot

from portico.callers import DEFAULT_CALLER_MAX_ACTIVE, narrow_parameters
from portico.managed import credential_headers
from portico.passthrough import STREAM_LIMIT, TOTAL_SECONDS
from lanes.passthrough import FORMATS, ROUTES

from runtime.common import CREDENTIAL_PREFIX_PATTERN, simple_credential, subscription_concurrency
from runtime.common.limits import DEFAULT_SUBSCRIPTION_CONCURRENCY, chat_body_limit, session_settings
from .settings import deployment_callers


def validate_seat_ids(accounts, snapshot):
    def check(name):
        if isinstance(name, str) and len(name) > 24:
            raise ValueError(f"seat or lane ID {name!r} exceeds 24 characters; shorten the service name")

    for lane, account in accounts.items():
        check(lane)
        if isinstance(account, dict) and isinstance(account.get("seats"), dict):
            for name in account["seats"]:
                check(name)
    for name, seat in snapshot.seats.items():
        check(name)
        check(seat.preset.id)


def _caller_seats(caller, available):
    if "seats" not in caller:
        return available
    patterns = caller["seats"]
    if type(patterns) is not list or not patterns:
        raise ValueError("expected nonempty caller seats")
    allowed = set()
    for pattern in patterns:
        if type(pattern) is not str:
            raise ValueError("invalid caller seat")
        if pattern.endswith("*"):
            matches = {name for name in available if name.startswith(pattern[:-1])}
        else:
            matches = {pattern} & available
        if not matches or matches & allowed:
            raise ValueError("unknown or duplicate caller seat")
        allowed.update(matches)
    return allowed


def _configure_callers(runtime, bindings, snapshot, callers, *, legacy, caller_item):
    by_lane = {row["lane"]: row for row in bindings}
    available = {name for name, seat in snapshot.seats.items() if seat.preset.id in runtime}
    for caller in callers.values():
        allowed = _caller_seats(caller, available)
        overrides = caller.get("parameters", {})
        if overrides.keys() - allowed:
            raise ValueError("caller parameters require an allowed seat")
        has_sessions = False
        uid = str(caller["uid"])
        for name in sorted(allowed):
            seat = snapshot.seats[name]
            row = runtime[seat.preset.id]
            grant = row["callers"].setdefault(uid, {"seats": []})
            grant["seats"].append(name)
            if "sessions" in row:
                has_sessions = True
                maximum = caller.get("sessions", {}).get("max_active", DEFAULT_CALLER_MAX_ACTIVE)
                if legacy:
                    # A legacy single caller could use the entire account quota.
                    maximum = max(maximum, row["sessions"].get("max_active", 1))
                grant["sessions"] = {"max_active": maximum}
            if name in overrides:
                grant.setdefault("parameters", {})[name] = narrow_parameters(seat, overrides[name])
        for lane, entry in caller.get("credentials", {}).items():
            if lane not in by_lane:
                raise ValueError("unknown caller credential lane")
            if uid not in runtime[lane]["callers"]:
                raise ValueError("caller credential requires an allowed seat")
            row = by_lane[lane]
            if not simple_credential(row, sessions="sessions" in runtime[lane]):
                raise ValueError("caller credential requires a simple key")
            item = caller_item(row["binding"], entry["item"])
            row.setdefault("caller_items", {})[uid] = item
        if "sessions" in caller and not has_sessions:
            raise ValueError("caller sessions require a session seat")


def deployment_inputs(accounts, *, bridge_user, bridge_uid, snapshot, limits, interpreter,
                      account_name_pattern, **caller_fields):
    callers = deployment_callers(check_item=adapters.check_item, **caller_fields)
    return lane_inputs(accounts, callers=callers, legacy="callers" not in caller_fields,
                       bridge_user=bridge_user, bridge_uid=bridge_uid, snapshot=snapshot, limits=limits,
                       interpreter=interpreter, account_name_pattern=account_name_pattern)


def lane_inputs(accounts, *, callers, legacy, bridge_user, bridge_uid, snapshot, limits, interpreter,
                account_name_pattern, describe=adapters.describe, caller_item=adapters.caller_item):
    """Build lane inputs from normalized lane callers only."""
    validate_seat_ids(accounts, snapshot)
    presets = {seat.preset.id: seat.preset for seat in snapshot.seats.values()
               if seat.preset.id in accounts and (seat.state != "disabled"
                                                  or getattr(seat.preset, "sessions", None) is not None)}
    lanes = accounts.keys()
    # A deployment without any registered seats can still carry other sections.
    if (not lanes and snapshot.seats) or lanes != presets.keys() or not re.fullmatch(account_name_pattern, bridge_user):
        raise ValueError("invalid lane deployment accounts")
    dedicated = [bridge_uid, *(account["uid"] for account in accounts.values())]
    uid_values = [*dedicated, *(row["uid"] for row in callers.values())]
    names = [bridge_user, *(account["user"] for account in accounts.values())]
    if (any(type(uid) is not int or not 0 < uid < 2**32 - 1 for uid in uid_values)
            or any(row["gid"] in dedicated for row in callers.values())
            or len(set(uid_values)) != len(uid_values) or len(set(names)) != len(names)):
        raise ValueError("deployment accounts must have distinct identities")
    limits = dict(limits)
    overrides = limits.pop("operations", {})
    body_limit = chat_body_limit(limits)
    has_body_limit = "body_limit" in limits
    limits.pop("body_limit", None)
    if (set(limits) != {"maximum_seconds", "response_limit", "output_limit", "image_limit"}
            or any(type(value) is not int or value <= 0 for value in limits.values())
            or limits["maximum_seconds"] > 600):
        raise ValueError("invalid worker limits")

    known = {name: contract for preset in presets.values() if preset.shape == "op"
             for name, contract in preset.operations.items()}
    if type(overrides) is not dict or overrides.keys() - known.keys():
        raise ValueError("invalid operation limits")
    for name, entry in overrides.items():
        contract = known[name]
        allowed = {"response_limit": contract.response_limit_bytes, "output_limit": contract.output_limit_bytes}
        if (type(entry) is not dict or not entry or entry.keys() - allowed.keys()
                or any(type(value) is not int or allowed[key] is None or not 0 < value <= allowed[key]
                       for key, value in entry.items())):
            raise ValueError("invalid operation limits")

    runtime = {}
    bindings = []
    identities = {}
    distinct = set()
    for lane in sorted(lanes):
        account = accounts[lane]
        preset = presets[lane]
        policy = snapshot.bindings[preset.binding]
        auth_kind = getattr(policy, "auth_kind", None)
        credential = FORMATS.get(auth_kind)
        formatted = getattr(policy, "token_auth", False) or credential is not None
        format_field = "credential_format" if formatted else "prefix"
        expected_fields = {"uid", "user", "binding", format_field}
        if credential:
            expected_fields.add("account_id")
        if getattr(policy, "additional_header", None):
            expected_fields.add("credential_headers")
        validator = getattr(preset, "validate_parameters", None)
        if validator is not None:
            expected_fields.add("seats")
        if getattr(preset, "sessions", None) is not None:
            expected_fields.add("sessions")
        hooks = for_lane(lane)
        if hooks.distinct_item:
            distinct.add(lane)
        expected_fields.update(hooks.account_fields)
        if preset.shape == "passthrough" and "concurrency" in account:
            expected_fields.add("concurrency")
        if account.keys() != expected_fields:
            raise ValueError("invalid account fields for lane shape")
        binding = account["binding"]
        identity, relative = describe(binding)
        identities[lane] = identity
        if ((formatted and account["credential_format"] != auth_kind)
                or (not formatted and not re.fullmatch(CREDENTIAL_PREFIX_PATTERN, account["prefix"]))):
            raise ValueError("invalid fixed credential binding")
        runtime[lane] = dict(limits, uid=account["uid"], callers={},
                             interpreter=str(interpreter), bootstrap=relative,
                             credential_prefix=account.get("prefix"))
        if preset.shape == "chat" and has_body_limit:
            runtime[lane]["body_limit"] = body_limit
        if preset.shape == "passthrough":
            contract = ROUTES[lane]
            if contract.prefix and account.get("prefix") != contract.prefix:
                raise ValueError("invalid subscription credential prefix")
            concurrency = subscription_concurrency(account.get("concurrency", DEFAULT_SUBSCRIPTION_CONCURRENCY))
            runtime[lane].update(concurrency=concurrency, maximum_seconds=TOTAL_SECONDS, response_limit=STREAM_LIMIT,
                                 output_limit=contract.body_limit)
        if formatted:
            runtime[lane]["credential_format"] = auth_kind
        if credential:
            runtime[lane]["account_id"] = credential.account_id(account["account_id"])
        if getattr(policy, "additional_header", None):
            values = credential_headers(policy, account.get("credential_headers"))
            runtime[lane]["credential_headers"] = dict(values)
        runtime[lane]["egress"] = policy.egress
        if "sessions" in account:
            seats = {seat.id for seat in snapshot.seats.values()
                     if seat.preset is preset}
            runtime[lane]["sessions"] = session_settings(
                account["sessions"], seats)
        operation_limits = {name: overrides[name] for name in overrides if preset.shape == "op" and name in preset.operations}
        if hooks.runtime_fields:
            runtime[lane].update(hooks.runtime_fields(account))
        if operation_limits:
            runtime[lane]["operation_limits"] = operation_limits
        if validator is not None:
            runtime[lane]["seats"] = account["seats"]
        if hooks.configure_account:
            runtime[lane].update(hooks.configure_account(lane, account, callers))
        row = dict(lane=lane, uid=account["uid"], binding=binding, shape=preset.shape)
        if preset.shape == "passthrough":
            row["concurrency"] = runtime[lane]["concurrency"]
        if credential:
            row["account_id"] = runtime[lane]["account_id"]
        if formatted:
            row["credential_format"] = auth_kind
        else:
            row["prefix"] = account["prefix"]
        bindings.append(row)
    if any({"seats", "credential_headers", "account_id"} & row.keys() for row in runtime.values()):
        snapshot = configured_snapshot(snapshot, runtime)
    _configure_callers(runtime, bindings, snapshot, callers, legacy=legacy, caller_item=caller_item)
    # Include per-caller overrides in the same isolation check as default items.
    items = {}
    for row in bindings:
        lane = row["lane"]
        kind, item = identities[lane]
        for key in (item, *row.get("caller_items", {}).values()):
            other = items.setdefault((kind, key), lane)
            if other != lane and (lane in distinct or other in distinct):
                raise ValueError("lane requires a distinct credential item")
    return runtime, bindings
