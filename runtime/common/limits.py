from copy import deepcopy

from portico.callers import valid_max_active
from portico.chat import DEFAULT_CHAT_BODY_LIMIT, MAX_CHAT_BODY_LIMIT

DEFAULT_SUBSCRIPTION_CONCURRENCY = 10

DEFAULT_LIMITS = dict(maximum_seconds=60, response_limit=131072,
                      output_limit=65536, image_limit=4194304, body_limit=DEFAULT_CHAT_BODY_LIMIT)


def chat_body_limit(limits):
    value = limits.get("body_limit", DEFAULT_CHAT_BODY_LIMIT)
    if type(value) is not int or not 1 <= value <= MAX_CHAT_BODY_LIMIT:
        raise ValueError("invalid worker limits.body_limit")
    return value


def operation_limits(runtime, preset, name):
    contract = preset.operations.get(name)
    overrides = runtime.get("operation_limits", {}).get(name, {})
    result = []
    for key, attr in (("response_limit", "response_limit_bytes"), ("output_limit", "output_limit_bytes")):
        default = getattr(contract, attr, None)
        result.append(min(default, overrides.get(key, default)) if default is not None else runtime[key])
    return tuple(result)


DEFAULT_RECONCILE_TIMEOUT_S = 300
DEFAULT_CAPACITY_WAIT_S = 1800
DEFAULT_KEEPALIVE_INTERVAL_S = 300


def session_settings(value, seats, *, retain_missing=False):
    """Validate deployment identities, the active limit and per-seat policies."""
    from math import isfinite

    from portico.operation import uuid_text

    required = {"deployment_id", "subject_id", "seats"}
    if type(value) is not dict or required - value.keys() or value.keys() - (required | {"max_active"}):
        raise ValueError("invalid session settings")
    maximum = value.get("max_active", 1)
    if not valid_max_active(maximum):
        raise ValueError("invalid session max_active")
    for key in ("deployment_id", "subject_id"):
        if uuid_text(value[key]) != value[key]:
            raise ValueError("invalid session identity")
    if (type(value["seats"]) is not dict or not seats <= value["seats"].keys()
            or not retain_missing and value["seats"].keys() != seats):
        raise ValueError("missing session seat policy")
    value = deepcopy(value)
    required = {"scope_id", "max_age_s", "idle_timeout_s"}
    allowed = required | {"compute_units_per_hour", "create_enabled", "reconcile_timeout_s",
                          "capacity_wait_s", "keepalive_interval_s"}
    for row in value["seats"].values():
        if (type(row) is not dict or required - row.keys()
                or row.keys() - allowed):
            raise ValueError("invalid session seat policy")
        if (uuid_text(row["scope_id"]) != row["scope_id"]
                or type(row["max_age_s"]) is not int or type(row["idle_timeout_s"]) is not int
                or not 0 < row["idle_timeout_s"] <= row["max_age_s"] < 2**31):
            raise ValueError("invalid session seat timeout")
        timeout = row.get("reconcile_timeout_s", DEFAULT_RECONCILE_TIMEOUT_S)
        if type(timeout) is not int or not 60 <= timeout <= 3600:
            raise ValueError("invalid session reconcile timeout")
        capacity_wait = row.get("capacity_wait_s", DEFAULT_CAPACITY_WAIT_S)
        if type(capacity_wait) is not int or not 0 <= capacity_wait <= 3600:
            raise ValueError("invalid session capacity wait")
        interval = row.get("keepalive_interval_s", DEFAULT_KEEPALIVE_INTERVAL_S)
        if type(interval) is not int or interval != 0 and not 60 <= interval <= 900:
            raise ValueError("invalid session keep-alive interval")
        if "create_enabled" in row and type(row["create_enabled"]) is not bool:
            raise ValueError("invalid session create policy")
        rate = row.get("compute_units_per_hour")
        if rate is not None and (type(rate) not in (int, float) or not isfinite(rate) or not 0 <= rate < 2**31):
            raise ValueError("invalid session compute rate")
    return value
