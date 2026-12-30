"""POSIX deployment account checks and exclusive protected file writes."""

from contextlib import contextmanager
import grp
import os
import pwd
import stat
import subprocess
import time


class BootstrapError(ValueError):
    """A file name and a fixed validation condition safe to show to operators."""


@contextmanager
def bootstrap_input(name):
    try:
        yield
    except BootstrapError:
        raise
    except FileNotFoundError:
        raise BootstrapError(f"{name}: required input is missing") from None
    except Exception:
        raise BootstrapError(f"{name}: expected a readable, protected path without symlinks") from None


def run(*args):
    return subprocess.check_output(args, text=True)


def protected(path, *, extra_check):
    for entry in (path, *path.parents):
        info = entry.lstat()
        if (info.st_uid != 0 or info.st_mode & 0o7022
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or not extra_check(entry)):
            raise ValueError(f"unprotected path: {entry}")


def root_required():
    if os.geteuid() != 0:
        raise ValueError("run this command as root")


def accounts(settings):
    return [(settings["bridge_user"], settings["bridge_uid"]),
            *((row["user"], row["uid"]) for row in settings["accounts"].values())]


class ProcessError(ValueError):
    pass


def dedicated_uids(settings, accounts):
    protected = {0, os.getuid(), os.geteuid(), settings.get("caller_uid")}
    protected.update(row["uid"] for row in settings.get("callers", {}).values())
    dedicated = {}
    for name, uid in accounts:
        if type(uid) is not int or not 0 < uid < 2**32 - 1 or uid in protected or uid in dedicated:
            raise ProcessError("unsafe dedicated UID")
        dedicated[uid] = name
    return dedicated


def check_processes(settings, accounts, processes, *, terminate=False, wait=False):
    dedicated = dedicated_uids(settings, accounts)
    start = time.monotonic()
    sent = set()
    while True:
        remaining = {}
        for pid, identities in processes():
            matches = dedicated.keys() & identities
            if not matches:
                continue
            if len(identities) != 1 or pid <= 1:
                raise ProcessError("dedicated process has mixed or protected identity")
            remaining[pid] = next(iter(matches))
        if not remaining:
            return
        elapsed = time.monotonic() - start
        if not (terminate or wait) or elapsed >= 5:
            raise ProcessError(f"dedicated process still running for UID {min(remaining.values())}")
        if not terminate:
            time.sleep(0.05)
            continue
        if any(user.pw_uid in dedicated and user.pw_name != dedicated[user.pw_uid] for user in pwd.getpwall()):
            raise ProcessError("dedicated account mismatch")
        signal = "-TERM" if elapsed < 2 else "-KILL"
        for pid, uid in remaining.items():
            if (pid, uid, signal) in sent:
                continue
            if time.monotonic() - start >= 5:
                raise ProcessError(f"dedicated process still running for UID {uid}")
            if pwd.getpwuid(uid).pw_name != dedicated[uid]:
                raise ProcessError("dedicated account mismatch")
            # A reused PID must never receive a signal with root authority.
            subprocess.run(["/bin/kill", signal, str(pid)], user=uid, group=uid, extra_groups=(),
                           cwd="/", env={}, stderr=subprocess.DEVNULL, timeout=1)
            sent.add((pid, uid, signal))
        time.sleep(0.05)


def check_available(name, uid):
    for lookup, key in ((pwd.getpwnam, name), (pwd.getpwuid, uid),
                        (grp.getgrnam, name), (grp.getgrgid, uid)):
        try:
            lookup(key)
        except KeyError:
            continue
        raise ValueError(f"account or group already exists: {name} ({uid})")


def write_file(path, data, mode, uid=0, gid=0):
    output = path.open("xb")
    try:
        with output:
            os.fchown(output.fileno(), uid, gid)
            os.fchmod(output.fileno(), mode)
            output.write(data)
    except BaseException:
        path.unlink()
        raise


REMOVING = ".removing.json"
CLEANUP = ".cleanup.json"


def deployment_review(root):
    paths = [root / name for name in ("review.json", REMOVING, CLEANUP) if os.path.lexists(root / name)]
    if len(paths) > 1:
        raise ValueError("conflicting deployment reviews")
    return paths[0] if paths else root / "review.json"
