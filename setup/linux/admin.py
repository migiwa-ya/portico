"""Linux preflight and exact system account operations. No import-time effects."""

from contextlib import ExitStack, contextmanager
import errno
import grp
import json
import os
from pathlib import Path
import platform
import pwd
import re
import socket
import stat
import subprocess
from tempfile import TemporaryDirectory
from collections import deque

from setup.common.settings import settings_callers as _settings_callers
from setup.common.admin import accounts as base_accounts, check_available, check_processes, root_required, write_file
from runtime.linux.artifacts import command as run, inspect_elf
from lanes.hooks import shared_directories
from .sections import bindings, caller_groups, registered
from runtime.linux.identity import absolute_path, protected_file, verify_python
from .session_deployment import check_retained_root, retained_directories
from runtime.linux.sockets import socket_metadata
from .systemd import ACCOUNT, systemd_paths, unit_names
from runtime.linux.worker_sandbox import landlock_abi

UNITS = Path("/etc/systemd/system")
NFT = "/usr/sbin/nft"
SYSTEMCTL = "/usr/bin/systemctl"
NOLOGIN = "/usr/sbin/nologin"
PRIVILEGED_GROUPS = ("docker", "wheel", "sudo", "adm", "lxd", "libvirt", "disk")


@contextmanager
def drained(root, settings):
    # Close guards without letting a section suppress a failed stop.
    stack = ExitStack()
    try:
        for name, hooks in registered(settings):
            if hooks.drain:
                stack.enter_context(hooks.drain(root, settings[name]))
        yield
    finally:
        stack.close()


def stop_services(root, settings, sockets, services, timers):
    with drained(root, settings):
        if timers:
            run(SYSTEMCTL, "disable", "--now", *timers)
        for name, hooks in registered(settings):
            if hooks.shutdown:
                for group in hooks.shutdown(settings[name], settings["label"]):
                    run(SYSTEMCTL, "stop", *group)
                    sockets = [unit for unit in sockets if unit not in group]
                    services = [unit for unit in services if unit not in group]
        if sockets or services:
            run(SYSTEMCTL, "stop", *sockets, *services)
        check_processes(settings, accounts(settings), processes, terminate=True)


def processes():
    # /proc directory ownership can change when the process is non-dumpable.
    for entry in Path("/proc").iterdir():
        if entry.name.isdecimal():
            try:
                with (entry / "status").open("rb") as status:
                    for line in status:
                        if line.startswith(b"Uid:"):
                            _, real, effective, saved, fs = line.split()
                            yield int(entry.name), {int(real), int(effective), int(saved), int(fs)}
                            break
                    else:
                        raise ValueError("missing process UID")
            except (FileNotFoundError, ProcessLookupError):
                continue


STAGING_MARKER = "user.portico.youtube"


def prepare_shared_directories(settings, created=None):
    for path, owner, gid in shared_directories(settings["accounts"]):
        callers = settings_callers(settings)
        if owner not in callers:
            raise ValueError("staging owner must be a configured caller")
        _prepare_directory(path, callers[owner]["uid"], gid, created)


def _prepare_directory(path, uid, gid, created):
    protected(path.parents[2], directory=True)
    for parent in (path.parents[1], path.parent):
        if created is not None and not os.path.lexists(parent):
            parent.mkdir(mode=0o755)
            created.append(parent)
            parent.chmod(0o755)
            os.setxattr(parent, STAGING_MARKER, b"1")
        protected(parent, directory=True)
        if not parent.stat().st_mode & stat.S_IXOTH or "system.posix_acl_default" in os.listxattr(parent):
            raise ValueError("invalid staging parent permissions")
    if created is not None and not os.path.lexists(path):
        path.mkdir(mode=0o700)
        created.append(path)
        os.chown(path, uid, gid)
        path.chmod(0o2750)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, 0o2750)
            or {"system.posix_acl_access", "system.posix_acl_default"}.intersection(os.listxattr(path))):
        raise ValueError("invalid staging directory")


def remove_empty_directory(path):
    try:
        path.rmdir()
    except OSError as error:
        if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
            raise


def settings_callers(settings):
    from adapters import check_item
    return _settings_callers(settings, check_item=check_item)


def file_gid(settings, name, configs):
    if name == "lane-bindings.json" or name in configs:
        return settings["bridge_uid"]
    gid = 0
    for section, hooks in registered(settings):
        if hooks.file_groups:
            config = settings[section]
            groups = hooks.file_groups(config)
            if name in groups:
                if gid or type(groups[name]) is not int or groups[name] not in {r["uid"] for r in hooks.accounts(config)}:
                    raise ValueError("invalid section file group")
                gid = groups[name]
    return gid


def scratch_accounts(settings):
    accounts = dict(settings["accounts"])
    for name, hooks in registered(settings):
        if hooks.scratch:
            config = settings[name]
            owners = tuple(hooks.accounts(config))
            for row in hooks.scratch(config):
                if row not in owners or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", row["lane"]):
                    raise ValueError("invalid scratch account")
                if row["lane"] in accounts:
                    raise ValueError("duplicate scratch account")
                accounts[row["lane"]] = row
    return accounts


def verify_tools(settings):
    for name, hooks in registered(settings):
        if hooks.preflight:
            hooks.preflight(settings[name])


# redeploy.sh from another version calls this name before removal.
def verify_git(settings):
    from lanes.presets import using
    with using(settings.get("presets")):
        verify_tools(settings)


def accounts(settings):
    result = base_accounts(settings)
    # Allocate worker groups before auxiliary services.
    for name, hooks in sorted(registered(settings), key=lambda pair: pair[1].bindings is None):
        if hooks.accounts:
            result.extend((row["user"], row["uid"]) for row in hooks.accounts(settings[name]))
    return result


def bridge_members(settings):
    members = {name for name, _ in base_accounts(settings)}
    for name, hooks in registered(settings):
        if hooks.bindings:
            config = settings[name]
            workers = {(row["lane"], row["uid"]) for row in bindings(name, hooks, config)}
            members.update(row["user"] for row in hooks.accounts(config) if (row["lane"], row["uid"]) in workers)
    return members


def connection_groups(settings):
    yield settings["bridge_group"], settings["bridge_gid"]
    for group in caller_groups(settings):
        yield group.name, group.gid
    if "caller_group" in settings:
        yield settings["caller_group"], settings["caller_group_gid"]


def check_group_names(settings):
    if any(name in PRIVILEGED_GROUPS for name, _ in connection_groups(settings)):
        raise ValueError("reserved privileged group name")


def caller_users(settings):
    users = {}
    privileged_gids = set()
    for name in PRIVILEGED_GROUPS:
        try:
            privileged_gids.add(grp.getgrnam(name).gr_gid)
        except KeyError:
            continue
    fixed = list(caller_groups(settings))
    for label, caller in settings_callers(settings).items():
        try:
            user = pwd.getpwuid(caller["uid"])
        except KeyError:
            raise ValueError("caller account missing") from None
        for group in fixed:
            if label in dict(group.members) and (user.pw_name != label or pwd.getpwnam(label).pw_uid != caller["uid"]):
                raise ValueError(group.invalid)
        if user.pw_gid != caller["gid"]:
            raise ValueError("caller primary GID mismatch")
        groups = os.getgrouplist(user.pw_name, user.pw_gid)
        if settings["bridge_gid"] in groups:
            raise ValueError("caller belongs to bridge connection group")
        if not caller["privileged"] and not privileged_gids.isdisjoint(groups):
            raise ValueError("unmarked caller belongs to privileged group")
        users[user.pw_name] = groups
    return users


def create_connection_groups(settings, created_groups):
    check_group_names(settings)
    for name, gid in connection_groups(settings):
        run("/usr/sbin/groupadd", "--system", "--gid", str(gid), name)
        created_groups.append(name)
    for group in caller_groups(settings):
        for name, _ in group.members:
            run("/usr/bin/gpasswd", "--add", name, group.name)
    if "caller_group" in settings:
        for name in sorted(caller_users(settings)):
            run("/usr/bin/gpasswd", "--add", name, settings["caller_group"])


def verify_service_identity(service, config, query):
    user, uid = config["user"], config["uid"]
    if not isinstance(user, str) or not re.fullmatch(ACCOUNT, user):
        raise ValueError("invalid proxy account name")
    account = pwd.getpwnam(user)
    if (type(uid) is not int or uid <= 0 or (account.pw_uid, account.pw_gid) != (uid, uid)
            or query(service, "User") != user or query(service, "Group") != user):
        raise ValueError("proxy service identity mismatch")


def protected_path(path):
    value = str(path)
    # System SONAME paths include '+', e.g. libstdc++.so.6. These are only
    # filesystem checks, never systemd or nft syntax interpolation.
    if (not re.fullmatch(r"/(?:[A-Za-z0-9_./+-]+)?", value)
            or value != "/" and any(part in {"", ".", ".."} for part in value.split("/")[1:])):
        raise ValueError("invalid protected filesystem path")
    return Path(value)


def protected(path, *, directory=False):
    path = protected_path(path)
    for entry in (*reversed(path.parents), path):
        info = entry.lstat()
        if (info.st_uid != 0 or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode)
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise ValueError("unprotected installation path: " + str(entry))
    if directory and not stat.S_ISDIR(path.lstat().st_mode):
        raise ValueError("expected protected directory")


def validate_destination(settings):
    root = absolute_path(settings["root"])
    if root.name != settings["label"] or not root.name.startswith("portico-") or len(root.parts) < 4:
        raise ValueError("root basename must equal portico-<label>")
    return root


def protected_resolve(path):
    """Resolve system library aliases while checking every traversed ancestor."""
    path = protected_path(path)
    pending, current, links = deque(path.parts[1:]), Path("/"), 0
    protected(current, directory=True)
    while pending:
        part = pending.popleft()
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        info = candidate.lstat()
        if info.st_uid != 0:
            raise ValueError("unprotected library alias")
        if stat.S_ISLNK(info.st_mode):
            links += 1
            if links > 40:
                raise ValueError("too many library aliases")
            target = Path(os.readlink(candidate))
            if target.is_absolute():
                current = Path("/")
                pending.extendleft(reversed(target.parts[1:]))
            else:
                pending.extendleft(reversed(target.parts))
            continue
        if info.st_mode & 0o022 or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError("unprotected library path")
        if pending and not stat.S_ISDIR(info.st_mode):
            raise ValueError("non-directory library ancestor")
        current = candidate
    return current


def dependencies(path, *, check_origin=True):
    """Resolve DT_NEEDED via the root-managed loader cache, never ldd/dlopen."""
    cache = {}
    for line in run("/sbin/ldconfig", "-p").splitlines():
        match = re.fullmatch(r"\s*(\S+) \(.*x86-64.*\) => (/\S+)", line)
        if match:
            cache.setdefault(match[1], set()).add(match[2])
    pending, checked = [Path(path)], set()
    while pending:
        current = pending.pop()
        if current in checked:
            continue
        if check_origin or current != Path(path):
            protected(current)
        checked.add(current)
        for name in inspect_elf(current)["needed"]:
            if name not in cache:
                raise ValueError("unresolved native dependency")
            pending.extend(protected_resolve(Path(candidate)) for candidate in cache[name])
    return sorted(str(item) for item in checked)


def verify_runtime(settings):
    record = settings["python"]
    executable = verify_python(record)
    prefix = Path(executable).parent.parent
    if not prefix.is_relative_to("/usr/local/lib/portico-python"):
        raise ValueError("Python must use a dedicated source-build prefix")
    protected(prefix, directory=True)
    # Authenticate all import sources before running even the fixed probe.
    for path in prefix.rglob("*"):
        protected(path)
        if path.is_file() and path.suffix == ".so":
            dependencies(path)
    dependencies(Path(executable))
    # The interpreter was authenticated before executing this fixed probe.
    probe = ('import _ssl,hashlib,json,ssl,sys,sysconfig; hashlib.sha256(b"").digest(); '
             'print(json.dumps(dict(version=sys.version.split()[0],'
             'executable=__import__("os").readlink("/proc/self/exe"),prefix=sys.base_prefix,'
             'paths=sys.path,stdlib=sysconfig.get_path("stdlib"),'
             'platlibdir=sys.platlibdir,ssl_file=_ssl.__file__,'
             'ca_count=ssl.create_default_context().cert_store_stats()["x509_ca"])))')
    result = json.loads(run(executable, "-I", "-B", "-c", probe))
    if result["version"] != record["version"] or result["executable"] != executable:
        raise ValueError("Python runtime identity mismatch")
    if Path(result["prefix"]) != prefix or not Path(result["stdlib"]).is_relative_to(prefix):
        raise ValueError("Python prefix mismatch")
    libdir = result["platlibdir"]
    python_minor = record["version"].rsplit(".", 1)[0]
    stdlib = prefix / libdir / ("python" + python_minor)
    dynload = stdlib / "lib-dynload"
    if (not re.fullmatch(r"[A-Za-z0-9_-]+", libdir) or Path(result["stdlib"]) != stdlib
            or Path(result["ssl_file"]).parent != dynload or str(dynload) not in result["paths"]):
        raise ValueError("Python platlibdir and lib-dynload do not match")
    for path in result["paths"]:
        target = Path(path)
        if target.exists():
            protected(target)
        else:
            protected(target.parent, directory=True)
        if not target.is_relative_to(prefix):
            raise ValueError("Python imports outside dedicated prefix")
    if result["ca_count"] < 1:
        raise ValueError("Python default TLS trust store contains no CA certificates")


def check_accounts_available(settings):
    check_group_names(settings)
    for name, uid in accounts(settings):
        check_available(name, uid)
    primary_gids = {user.pw_gid for user in pwd.getpwall()}
    if any(uid in primary_gids for _, uid in accounts(settings)):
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
    caller_users(settings)
    check_processes(settings, accounts(settings), processes)


def verify_units(files):
    analyzer = Path("/usr/bin/systemd-analyze")
    protected(protected_resolve(analyzer))
    paths = systemd_paths(files)
    # Verify the reviewed bytes together so socket/service references resolve.
    with TemporaryDirectory(dir="/run") as directory:
        base = Path(directory)
        for path in paths:
            (base / path).parent.mkdir(exist_ok=True)
            (base / path).write_bytes(files["systemd/" + str(path)][1])
        result = subprocess.run(
            [analyzer, "verify", "--man=no", "--generators=no", *(base / name for name in unit_names(paths))],
            env={"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "SYSTEMD_UNIT_PATH": directory + ":"},
            capture_output=True, text=True)
        # Unknown directives can be warnings with exit status zero. Ignore
        # unrelated diagnostics from other system units on the host.
        if result.returncode or any(path.name + ":" in result.stderr for path in paths):
            raise ValueError("systemd unit verification failed")


def verify_host(settings):
    root_required()
    match = re.match(r"(\d+)\.(\d+)", platform.release())
    if not match or tuple(map(int, match.groups())) < (6, 9):
        raise ValueError("kernel 6.9 or newer required")
    if landlock_abi() < 7:
        raise ValueError("Landlock ABI 7 required")
    if (not Path("/sys/fs/cgroup/cgroup.controllers").is_file()
            or not re.fullmatch(rb"0::/[^\n]*\n", Path("/proc/self/cgroup").read_bytes())):
        raise ValueError("unified cgroup v2 required")
    if Path("/proc/1/comm").read_text().strip() != "systemd":
        raise ValueError("systemd must be PID 1")
    for path in (NFT, SYSTEMCTL, NOLOGIN):
        protected(protected_resolve(Path(path)))
    root = validate_destination(settings)
    protected(root.parent, directory=True)
    protected(UNITS, directory=True)
    verify_tools(settings)
    for name, hooks in registered(settings):
        if hooks.probe:
            hooks.probe(settings[name])
    verify_runtime(settings)
    return root


def preflight(settings):
    root = verify_host(settings)
    if os.path.lexists(root):
        check_retained_root(root, retained_directories(settings))
    check_accounts_available(settings)
    for name, hooks in registered(settings):
        addresses = hooks.listeners(settings[name]) if hooks.listeners else ()
        for address in addresses:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(address)
    return root


def _absent(name, number, by_name, by_number):
    try:
        by_name(name)
    except KeyError:
        try:
            by_number(number)
        except KeyError:
            return True
        raise ValueError("dedicated identity reassigned") from None
    return False


def verify_accounts(settings, *, removing=False):
    dedicated = {uid: name for name, uid in accounts(settings)}
    missing_users, missing_groups = set(), set()
    if removing:
        missing_users = {name for uid, name in dedicated.items()
                         if _absent(name, uid, pwd.getpwnam, pwd.getpwuid)}
        missing_groups = {name for name, gid in (*accounts(settings), *connection_groups(settings))
                          if _absent(name, gid, grp.getgrnam, grp.getgrgid)}
    for uid, name in dedicated.items():
        if name not in missing_users and pwd.getpwuid(uid).pw_name != name:
            raise ValueError("dedicated account mismatch")
        if name not in missing_groups:
            group = grp.getgrnam(name)
            if group.gr_gid != uid or group.gr_mem or grp.getgrgid(uid).gr_name != name:
                raise ValueError("dedicated account mismatch")
    for user in pwd.getpwall():
        if (user.pw_gid == settings["bridge_gid"]
                or user.pw_gid in dedicated and user.pw_name != dedicated[user.pw_gid]):
            raise ValueError("unexpected primary group member")
    expected_members = bridge_members(settings) - missing_users
    if settings["bridge_group"] not in missing_groups:
        group = grp.getgrnam(settings["bridge_group"])
        if group.gr_gid != settings["bridge_gid"]:
            raise ValueError("connection group identity mismatch")
        if set(group.gr_mem) != expected_members:
            raise ValueError("unexpected bridge group members")
    for name, uid in accounts(settings):
        if name in missing_users:
            continue
        user, primary = pwd.getpwnam(name), grp.getgrnam(name)
        if ((user.pw_uid, user.pw_gid, primary.gr_gid) != (uid, uid, uid)
                or user.pw_shell != NOLOGIN or user.pw_dir != "/nonexistent"
                or primary.gr_mem):
            raise ValueError("dedicated account mismatch")
        allowed = {uid} | ({settings["bridge_gid"]} if name in expected_members else set())
        if set(os.getgrouplist(name, uid)) != allowed:
            raise ValueError("unexpected supplementary groups")
    callers = caller_users(settings)
    groups = []
    if "caller_group" in settings:
        groups.append((settings["caller_group"], settings["caller_group_gid"], set(callers)))
    groups.extend((group.name, group.gid, set(dict(group.members))) for group in caller_groups(settings))
    for name, gid, expected in groups:
        if name in missing_groups:
            continue
        try:
            group = grp.getgrnam(name)
            reverse = grp.getgrgid(gid)
        except KeyError:
            raise ValueError("caller group identity mismatch") from None
        if group.gr_name != name or group.gr_gid != gid or reverse.gr_name != name:
            raise ValueError("caller group identity mismatch")
        members = set(group.gr_mem) | {user.pw_name for user in pwd.getpwall() if user.pw_gid == gid}
        if members != expected or {n for n, ids in callers.items() if gid in ids} != expected:
            raise ValueError("unexpected caller group members")
    return missing_users, missing_groups
