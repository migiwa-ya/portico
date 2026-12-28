"""Mac caller identities, dedicated runners and per-user gateways."""

from pathlib import PurePosixPath
import re

from setup.common.settings import CALLER_FIELDS, deployment_callers

NAME = r"[a-z][a-z0-9_-]{0,31}"
CALLER_GROUP_FIELDS = {"caller_group", "caller_group_gid"}
TOKEN_PATH = ".config/portico/local-token"


def settings_callers(settings):
    from adapters import check_item
    from .sections import caller_groups, runners
    groups = runners()
    callers = deployment_callers(
        {*groups, "gateway"}, NAME, check_item=check_item,
        **{key: settings[key] for key in CALLER_FIELDS & settings.keys()})
    for group in caller_groups(settings).values():
        if any(callers.get(name, {}).get("uid") != uid or groups.keys() & callers[name].keys()
               for name, uid in group.members):
            raise ValueError(group.invalid)
    ports = set()
    external = {}
    for row in callers.values():
        if fields := groups.keys() & row.keys():
            # Preserve the managed group's rejection when a caller mixes roles.
            field = next((key for key in fields if groups[key][1].name), next(iter(fields)))
            name, group = groups[field]
            gid = row[field]
            if (group.name and name not in settings or type(gid) is not int or not 0 < gid < 2**32 - 1
                    or row["privileged"] or row.keys() != {"uid", "gid", "privileged", field}):
                raise ValueError(group.invalid)
            if group.name is None and external.setdefault(field, gid) != gid:
                raise ValueError(group.inconsistent)
        elif "gateway" in row:
            gateway = row["gateway"]
            if type(gateway) is not dict or gateway.keys() != {"port", "home"}:
                raise ValueError("invalid caller gateway")
            port, home = gateway["port"], gateway["home"]
            if type(port) is not int or not 1024 <= port <= 65535:
                raise ValueError("invalid gateway port")
            if port in ports:
                raise ValueError("duplicate gateway port")
            ports.add(port)
            if (type(home) is not str or not home.isprintable()
                    or PurePosixPath("/Users") not in PurePosixPath(home).parents
                    or ".." in PurePosixPath(home).parts or len(f"{home}/{TOKEN_PATH}".encode()) >= 1024):
                raise ValueError("invalid gateway home")
    if set(external.values()) & {row["gid"] for row in callers.values()}:
        raise ValueError("intake socket requires a dedicated runner group")
    return callers


def lane_callers(callers):
    from .sections import runners
    fields = runners().keys()
    lanes = {name: row for name, row in callers.items() if not row.keys() & fields}
    if not lanes:
        raise ValueError("expected at least one lane caller")
    return lanes
