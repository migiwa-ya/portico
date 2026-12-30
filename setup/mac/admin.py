"""Shared Mac deployment operations."""

from pathlib import Path
import grp
import os
import pwd
import re
import stat
import subprocess
from uuid import uuid4

from .callers import settings_callers
from setup.common.admin import accounts as _accounts
from setup.common.admin import (check_available, check_processes, dedicated_uids, root_required, run, write_file,
                                protected as _protected)

PRIVILEGED_GIDS = frozenset({0, 80})
JOBS = Path("/Library/LaunchDaemons")
DSCL = "/usr/bin/dscl"
LAUNCHCTL = "/bin/launchctl"


def protected(path):
    return _protected(path, extra_check=lambda entry: len(run("/bin/ls", "-lde", str(entry)).splitlines()) == 1)


def validate_destination(settings):
    root = Path(settings["root"])
    if (root.parent != Path("/Library") or not re.fullmatch(r"Portico[A-Za-z0-9_-]*", root.name)
            or not settings["label"].startswith("local.portico.")):
        raise ValueError("invalid Mac deployment destination")
    return root


def record(kind, name):
    return f"/{kind}/{name}"


def job_order(label):
    from .sections import registered
    intakes = tuple(lane for _, hooks in registered() for lane in hooks.intakes)
    suffixes = tuple("." + lane + ".plist" for lane in intakes)

    def key(path):
        name = path.name
        return (name.startswith(label + ".gateway."), not name.endswith(".worker-bridge.plist"),
                name.endswith(suffixes), name.endswith(".sweep.plist"), name)

    return key


def _create_record(path, attributes, created):
    run(DSCL, ".", "-create", path)
    created.append(path)
    run(DSCL, ".", "-create", path, "GeneratedUID", str(uuid4()).upper())
    for key, value in attributes.items():
        run(DSCL, ".", "-create", path, key, str(value))


def create_group(name, gid, created):
    _create_record(record("Groups", name), {"PrimaryGroupID": gid, "Password": "*"}, created)


def create_account(name, uid, created):
    create_group(name, uid, created)
    _create_record(record("Users", name), {
        "UniqueID": uid, "PrimaryGroupID": uid, "UserShell": "/usr/bin/false",
        "NFSHomeDirectory": "/var/empty", "IsHidden": 1, "Password": "*",
    }, created)


def flush_group_cache():
    run("/usr/bin/dscacheutil", "-flushcache")
    run("/usr/bin/dsmemberutil", "flushcache")


def connection_groups(settings):
    from .sections import caller_groups
    for group in caller_groups(settings).values():
        yield group.name, group.gid
    if "caller_group" in settings:
        yield settings["caller_group"], settings["caller_group_gid"]
    for name, (gid, _) in _runner_groups(settings).items():
        yield name, gid


def _runner_groups(settings):
    from .sections import runners
    return {group.name: (group.gid(settings["callers"]), {row["uid"] for row in group.members(settings["callers"]).values()})
            for _, group in runners(settings).values() if group.name is not None}


def create_caller_group(settings, users, created):
    from .sections import caller_groups
    for name, gid in connection_groups(settings):
        create_group(name, gid, created)
        members = users
        if group := caller_groups(settings).get(name):
            members = dict(group.members)
        elif name != settings.get("caller_group"):
            members = [pwd.getpwuid(uid).pw_name for uid in _runner_groups(settings)[name][1]]
        for user in sorted(members):
            run(DSCL, ".", "-append", record("Groups", name), "GroupMembership", user)
        flush_group_cache()


def account_identity(path):
    return run(DSCL, ".", "-read", path, "GeneratedUID").strip().split()[-1]


def accounts(settings):
    identities = _accounts(settings)
    from .sections import accounts as section_accounts
    identities.extend((row["user"], row["uid"]) for row in section_accounts(settings))
    return identities


def _user_groups(user):
    # macOS pwd exposes unsigned GIDs, but getgrouplist takes a signed C int.
    primary_gid = user.pw_gid
    if primary_gid >= 2**31:
        primary_gid -= 2**32
    return os.getgrouplist(user.pw_name, primary_gid)


def caller_users(settings, *, installed=False):
    from .sections import caller_groups, runners
    callers = settings_callers(settings)
    groups_by_field = runners(settings)
    external = {field: (group.gid(callers), group.membership)
                for field, (_, group) in runners().items() if group.name is None and group.members(callers)}
    fixed = {name: group.invalid for group in caller_groups(settings).values() for name, _ in group.members}
    users = {}
    for name, caller in callers.items():
        try:
            user = pwd.getpwuid(caller["uid"])
        except KeyError:
            raise ValueError("caller account missing") from None
        if name in fixed and user.pw_name != name:
            raise ValueError(fixed[name])
        if user.pw_gid != caller["gid"]:
            raise ValueError("caller primary GID mismatch")
        groups = _user_groups(user)
        runner = bool(caller.keys() & external.keys())
        if not runner and settings["bridge_uid"] in groups:
            raise ValueError("caller belongs to bridge connection group")
        if not caller["privileged"] and not PRIVILEGED_GIDS.isdisjoint(groups):
            raise ValueError("unmarked caller belongs to privileged group")
        if fields := (groups_by_field.keys() & caller.keys()) - external.keys():
            if (any(gid in groups for gid, _ in external.values())
                    or installed and settings.get("caller_group_gid") in groups):
                raise ValueError(groups_by_field[fields.pop()][1].membership)
            continue
        if runner:
            if installed and settings.get("caller_group_gid") in groups:
                raise ValueError("unexpected caller group members")
            continue
        for gid, reason in external.values():
            if gid in groups:
                raise ValueError(reason)
        if "gateway" in caller:
            if user.pw_name != name:
                raise ValueError("gateway account name mismatch")
            if user.pw_dir != caller["gateway"]["home"]:
                raise ValueError("gateway home mismatch")
            try:
                home = Path(user.pw_dir).lstat()
            except (FileNotFoundError, NotADirectoryError):
                raise ValueError("gateway home mismatch") from None
            if not stat.S_ISDIR(home.st_mode) or home.st_uid != user.pw_uid:
                raise ValueError("gateway home mismatch")
        users[user.pw_name] = groups
    return users


def processes():
    rows = run("/bin/ps", "-A", "-o", "pid=", "-o", "ruid=", "-o", "uid=", "-o", "svuid=").splitlines()
    if not rows:
        raise ValueError("empty process list")
    for row in rows:
        pid, real, effective, saved = map(int, row.split())
        yield pid, {real, effective, saved}


def close_domains(settings):
    # launchd restarts per-user helpers such as distnoted until their domain is gone.
    for uid in dedicated_uids(settings, accounts(settings)):
        subprocess.run([LAUNCHCTL, "bootout", f"user/{uid}"], stderr=subprocess.DEVNULL, timeout=30)


def stop_processes(settings):
    close_domains(settings)
    check_processes(settings, accounts(settings), processes, terminate=True)


def check_accounts_available(settings):
    primary_gids = {user.pw_gid for user in pwd.getpwall()}
    for name, uid in accounts(settings):
        check_available(name, uid)
        if uid in primary_gids:
            raise ValueError("dedicated primary GID already in use")
    for name, gid in connection_groups(settings):
        for lookup, key in ((grp.getgrnam, name), (grp.getgrgid, gid)):
            try:
                lookup(key)
            except KeyError:
                continue
            raise ValueError("connection group already exists")
        if gid in primary_gids:
            raise ValueError("connection group GID already in use")
    users = caller_users(settings)
    # Helpers can outlive an account removed by an earlier release. No account owns these UIDs now.
    close_domains(settings)
    check_processes(settings, accounts(settings), processes, wait=True)
    return users


def verify_callers(settings):
    from .sections import caller_groups
    users = caller_users(settings, installed=True)
    for name, gid in connection_groups(settings):
        try:
            group = grp.getgrnam(name)
            reverse = grp.getgrgid(gid)
        except KeyError:
            raise ValueError("caller group identity mismatch") from None
        if group.gr_name != name or group.gr_gid != gid or reverse.gr_name != name:
            raise ValueError("caller group identity mismatch")
        if fixed := caller_groups(settings).get(name):
            _check_runner_members(gid, set(dict(fixed.members).values()))
            continue
        if name != settings.get("caller_group"):
            _check_runner_members(gid, _runner_groups(settings)[name][1])
            continue
        members = set(group.gr_mem) | {user.pw_name for user in pwd.getpwall() if user.pw_gid == gid}
        if members != users.keys() or any(gid not in groups for groups in users.values()):
            raise ValueError("unexpected caller group members")


def check_runner_groups(settings):
    from .sections import runners
    callers = settings_callers(settings)
    for _, group in runners(settings).values():
        if group.name is None and (members := group.members(callers)):
            _check_runner_members(group.gid(callers), {row["uid"] for row in members.values()})


def _check_runner_members(gid, allowed):
    group = grp.getgrgid(gid)
    for uid in allowed:
        user = pwd.getpwuid(uid)
        if gid not in _user_groups(user):
            raise ValueError("runner UID is missing from its socket group")
    if any(pwd.getpwnam(name).pw_uid not in allowed for name in group.gr_mem):
        raise ValueError("unexpected member of intake socket group")
    for user in pwd.getpwall():
        if user.pw_uid not in allowed and gid in _user_groups(user):
            raise ValueError("unexpected member of intake socket group")
