"""Read concrete per-lane seat grants from the reviewed runtime."""

DEFAULT_CALLER_MAX_ACTIVE = 2
MAX_ACTIVE = 8


def valid_max_active(value):
    return type(value) is int and 1 <= value <= MAX_ACTIVE


def valid_caller_sessions(value):
    return type(value) is dict and value.keys() == {"max_active"} and valid_max_active(value["max_active"])


def narrow_parameters(seat, overrides):
    codec = getattr(seat.preset, "codec", None)
    narrow = getattr(codec, "narrow_parameters", None)
    if not callable(narrow) or seat.parameters is None or type(overrides) is not dict:
        raise ValueError("invalid caller parameters for seat")
    return narrow(seat.parameters, overrides)


def valid_callers(callers):
    return type(callers) is dict and all(
        type(uid) is str and uid.isascii() and uid.isdecimal() and len(uid) <= 10
        and not uid.startswith("0") and int(uid) < 2**32 - 1
        and type(grant) is dict and type(grant.get("seats")) is list and grant["seats"]
        and all(type(seat) is str and seat and "*" not in seat for seat in grant["seats"])
        and len(set(grant["seats"])) == len(grant["seats"])
        and type(grant.get("parameters", {})) is dict
        and all(name in grant["seats"] and type(value) is dict
                for name, value in grant.get("parameters", {}).items())
        and ("sessions" not in grant or valid_caller_sessions(grant["sessions"]))
        for uid, grant in callers.items()
    )


def caller_seats(row, uid):
    """Return the seats for this kernel UID, denying missing or invalid grants."""
    callers = row.get("callers")
    if type(uid) is not int or not valid_callers(callers):
        return ()
    return callers.get(str(uid), {}).get("seats", ())


def is_caller(runtime, uid):
    return (type(runtime) is dict and type(uid) is int
            and all(type(row) is dict and valid_callers(row.get("callers")) for row in runtime.values())
            and any(str(uid) in row["callers"] for row in runtime.values()))
