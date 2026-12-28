"""POSIX deployment account checks and exclusive protected file writes."""

from contextlib import contextmanager
import grp
import os
import pwd
import stat
import subprocess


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
