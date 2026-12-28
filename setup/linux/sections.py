"""Linux section contracts for deployment and administration."""

from dataclasses import dataclass
import json
import os
import re
import stat
import subprocess
from typing import Callable, Optional

from lanes.hooks import SectionHooks, section_hooks


@dataclass(frozen=True)
class CallerGroup:
    name: str
    gid: int
    members: tuple
    invalid: str


@dataclass(frozen=True)
class LinuxSection(SectionHooks):
    template: Optional[Callable] = None
    options: tuple = ()
    arguments: tuple = ()
    finalize: Optional[Callable] = None
    caller_group: Optional[Callable] = None
    discovery: Optional[Callable] = None
    roles: Optional[Callable] = None
    visibility_error: str = "section requires a visible caller seat"
    references: Optional[Callable] = None
    bindings: Optional[Callable] = None
    payload: Optional[Callable] = None
    files: Optional[Callable] = None
    file_groups: Optional[Callable] = None
    check_file: Optional[Callable] = None
    scratch: Optional[Callable] = None
    directories: Optional[Callable] = None
    worker_units: Optional[Callable] = None
    boot_services: Optional[Callable] = None
    drain: Optional[Callable] = None
    preflight: Optional[Callable] = None
    probe: Optional[Callable] = None
    verify_workers: Optional[Callable] = None
    check_access: Optional[Callable] = None


def registered(settings=None):
    for name, hooks in section_hooks(settings):
        if type(hooks) is SectionHooks:
            hooks = LinuxSection(**vars(hooks))
        if type(hooks) is not LinuxSection or hooks == LinuxSection():
            raise ValueError("invalid Linux section")
        for key in LinuxSection.__annotations__:
            if key in ("visibility_error", "options", "arguments"):
                continue
            value = getattr(hooks, key)
            if value is not None and not callable(value):
                raise ValueError("invalid Linux section callback")
        if (type(hooks.options) is not tuple or any(type(k) is not str or not k.isidentifier() for k in hooks.options)
                or len(set(hooks.options)) != len(hooks.options) or hooks.options and not hooks.template
                or type(hooks.visibility_error) is not str or not hooks.visibility_error
                or hooks.boot_services and not hooks.activation or hooks.discovery and not hooks.caller_group
                or not hooks.accounts and any((hooks.roles, hooks.bindings, hooks.finalize, hooks.directories,
                                               hooks.scratch, hooks.file_groups))):
            raise ValueError("invalid Linux section metadata")
        yield name, hooks


def check_relay(root, runtime, report, *, config_name, units, lane, expected, verify,
                access, registered, unit_property, unit_active):
    config = root / config_name
    *sockets, service = units
    if not expected and not any(os.path.lexists(path) for path in
                                (config, *(root / "systemd" / name for name in units))):
        return 0
    try:
        info = config.lstat()
        if (not expected or not stat.S_ISREG(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0)
                or stat.S_IMODE(info.st_mode) != 0o444 or access(config, os.W_OK)):
            raise ValueError("proxy configuration mismatch")
        egress = json.loads(config.read_bytes())
        lane_uid = runtime[lane]["uid"]
        if egress["lane_uid"] != lane_uid or egress["uid"] == lane_uid:
            raise ValueError("proxy UID mismatch")
        verify(egress, root, root.name, runtime, unit_property)
        ok = all(registered(name) for name in sockets) and unit_active(service)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
        ok = False
    report(config.stem + (" PASS" if ok else " FAIL"))
    return int(not ok)


def check_identities(settings, callers, dedicated, socket_gid):
    from .systemd import ACCOUNT

    ids = {settings["bridge_uid"], settings.get("bridge_gid"), socket_gid}
    names = {settings["bridge_user"], settings.get("bridge_group"), settings.get("caller_group"), *callers}
    ids.update(row[key] for row in callers.values() for key in ("uid", "gid"))
    for row in settings["accounts"].values():
        ids.add(row["uid"])
        names.add(row["user"])
    for row in dedicated:
        uid, user = row["uid"], row["user"]
        if (type(uid) is not int or not 0 < uid < 2**32 - 1 or uid in ids
                or type(user) is not str or not re.fullmatch(ACCOUNT, user) or user in names):
            raise ValueError("dedicated account must have a distinct identity")
        ids.add(uid)
        names.add(user)
    return names, ids


def bindings(name, hooks, config):
    from runtime.linux.bridge import BRIDGE_RULES, worker_rules

    workers, _, _ = worker_rules(BRIDGE_RULES)
    owners = {(row["lane"], row["uid"]) for row in hooks.accounts(config)}
    for row in hooks.bindings(config):
        if (row["lane"] not in workers or workers[row["lane"]].section != name
                or (row["lane"], row["uid"]) not in owners):
            raise ValueError("unregistered bridge worker")
        yield row


def finalize(settings, callers, socket_gid):
    active = dict(registered(settings))
    result = {name: settings[name] for name in active}
    dedicated = [row for name, hooks in active.items() if hooks.accounts and not hooks.finalize
                 for row in hooks.accounts(result[name])]
    for name, hooks in active.items():
        if hooks.finalize:
            context = dict(settings, socket_gid=socket_gid)
            result[name] = hooks.finalize(context, callers, dedicated)
            dedicated.extend(hooks.accounts(result[name]))
    names, ids = check_identities(settings, callers, dedicated, socket_gid)
    for group in caller_groups(dict(result, callers=callers)):
        if group.name in names or group.gid in ids:
            raise ValueError("invalid fixed caller group")
    return result


def project(name, hooks, config, runtime, snapshot):
    if hooks.discovery:
        grants = hooks.discovery(config)
        members = list(dict(hooks.caller_group(config).members).values())
        if type(grants) is not dict or grants.keys() != set(members):
            raise ValueError("invalid section discovery")
        for uid, operations in grants.items():
            if type(uid) is not int or type(operations) is not dict:
                raise ValueError("invalid section discovery")
            visible = (row.get("seats", {}).get(seat, {}).get("state", snapshot.seats[seat].state)
                       for row in runtime.values()
                       for seat in row["callers"].get(str(uid), {}).get("seats", ()))
            if not any(state in ("enabled", "pending-verification") for state in visible):
                raise ValueError(hooks.visibility_error)
            for row in runtime.values():
                grant = row["callers"].get(str(uid))
                if grant and grant.get("seats"):
                    grant[name + "_operations"] = operations
        for row in runtime.values():
            row[name + "_uids"] = members
    if hooks.roles:
        roles = hooks.roles(config)
        if (type(roles) is not dict or any(type(role) is not dict or role.keys() != {"uid"}
                                           or type(role["uid"]) is not int for role in roles.values())
                or {role["uid"] for role in roles.values()} != {row["uid"] for row in hooks.accounts(config)}):
            raise ValueError("invalid section roles")
        for row in runtime.values():
            row[name + "_roles"] = roles


def caller_groups(settings):
    from .systemd import ACCOUNT

    names, ids = set(), set()
    for name, hooks in registered(settings):
        if not hooks.caller_group:
            continue
        group = hooks.caller_group(settings[name])
        if (type(group) is not CallerGroup or type(group.name) is not str
                or not re.fullmatch(ACCOUNT, group.name) or group.name in names
                or type(group.gid) is not int or not 0 < group.gid < 2**32 - 1 or group.gid in ids
                or type(group.invalid) is not str or not group.invalid
                or type(group.members) is not tuple or not group.members):
            raise ValueError("invalid fixed caller group")
        names.add(group.name)
        ids.add(group.gid)
        members = set()
        for pair in group.members:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid fixed caller group")
            user, uid = pair
            if (type(user) is not str or not re.fullmatch(ACCOUNT, user) or user in members
                    or type(uid) is not int or not 0 < uid < 2**32 - 1 or uid == group.gid
                    or settings["callers"].get(user, {}).get("uid") != uid):
                raise ValueError(group.invalid)
            members.add(user)
        yield group


def boot_services(settings):
    services = []
    for name, hooks in registered(settings):
        if hooks.boot_services:
            config, label = settings[name], settings["label"]
            active = {service for _, service in hooks.activation(config, label)}
            for unit in hooks.boot_services(config, label):
                if unit not in active or unit in services:
                    raise ValueError("invalid boot service")
                services.append(unit)
    return services
