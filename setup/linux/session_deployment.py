"""Reviewed session directories and state retained across Linux releases."""

from contextlib import suppress
import os
from pathlib import Path
import re
import shutil
import stat

STATE = "state"
SESSIONS = "state/sessions"
PARENT = {"uid": 0, "gid": 0, "mode": 0o755}
LOCAL_FILESYSTEMS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "f2fs", "zfs"}


def has_ledger(lane, row):
    """A retained ledger need not have a sweep job."""
    from lanes.hooks import for_lane

    return "sessions" in row or for_lane(lane).retain_ledger


def session_directories(accounts):
    lanes = {f"{SESSIONS}/{lane}": {"uid": row["uid"], "gid": row["uid"], "mode": 0o700}
             for lane, row in accounts.items() if has_ledger(lane, row)}
    return {STATE: PARENT, SESSIONS: PARENT, **lanes} if lanes else {}


def retained_directories(settings):
    from .sections import registered

    directories = session_directories(settings["accounts"])
    for name, hooks in registered(settings):
        if hooks.directories:
            config = settings[name]
            owners = {row["uid"] for row in hooks.accounts(config)}
            directories[STATE] = PARENT
            for path, policy in hooks.directories(config).items():
                if (type(path) is not str or not re.fullmatch(r"state/[a-z0-9][a-z0-9-]*", path)
                        or path in directories or path == SESSIONS or type(policy) is not dict
                        or type(policy.get("gid")) is not int or policy.get("uid") not in owners
                        or type(policy["uid"]) is not int or not 0 < policy["uid"] < 2**32 - 1
                        or policy != dict(uid=policy["uid"], gid=policy["uid"], mode=0o700)):
                    raise ValueError("invalid section directory")
                directories[path] = policy
    return directories


def check_state_mounts(root):
    # A bind mount can have the same st_dev as its parent. Check mount points
    # throughout state, including any mounted ledger or SQLite sidecar.
    with open("/proc/self/mountinfo", "rb") as stream:
        mounts = {}
        for line in stream:
            entry, details = line.split(b" - ", 1)
            mount_id, _, _, _, mountpoint, *_ = entry.split()
            mountpoint = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), mountpoint)
            mounts[mount_id] = (Path(os.fsdecode(mountpoint)), details.split()[0].decode("ascii"))
    fd = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with open(f"/proc/self/fdinfo/{fd}", "rb") as stream:
            mount_id = next(line.split()[1] for line in stream if line.startswith(b"mnt_id:"))
    finally:
        os.close(fd)
    if (mounts[mount_id][1] not in LOCAL_FILESYSTEMS
            or any(path.is_relative_to(root / STATE) for path, _ in mounts.values())):
        raise ValueError("session state must be on the local deployment filesystem without submounts")


def verify_directory(path, policy):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            != (policy["uid"], policy["gid"], policy["mode"])):
        raise ValueError(f"invalid session directory metadata: {path}")
    if {"system.posix_acl_access", "system.posix_acl_default"}.intersection(
            os.listxattr(path, follow_symlinks=False)):
        raise ValueError(f"unexpected session directory ACL: {path}")


def verify_directories(root, directories, *, allow_missing=False):
    if not directories:
        if os.path.lexists(root / STATE):
            raise ValueError("retained state has no matching session settings")
        return
    check_state_mounts(root)
    for relative, policy in directories.items():
        try:
            verify_directory(root / relative, policy)
        except FileNotFoundError:
            if not allow_missing:
                raise
    state = root / STATE
    sessions = root / SESSIONS
    if state.exists() and set(state.iterdir()) - {root / name for name in directories}:
        raise ValueError("unexpected retained state directory contents")
    expected = {root / relative for relative in directories if relative.startswith(SESSIONS + "/")}
    if sessions.exists() and set(sessions.iterdir()) - expected:
        raise ValueError("retained state has an unconfigured session lane")


def prepare_directories(root, directories):
    verify_directories(root, directories, allow_missing=True)
    created = []
    try:
        for relative, policy in directories.items():
            path = root / relative
            if os.path.lexists(path):
                continue
            path.mkdir(mode=policy["mode"])
            created.append(path)
            path.chmod(policy["mode"])
            os.chown(path, policy["uid"], policy["gid"])
        verify_directories(root, directories)
    except BaseException:
        for path in reversed(created):
            with suppress(OSError):
                path.rmdir()
        raise


def check_retained_root(root, directories):
    verify_directory(root, PARENT)
    if {path.name for path in root.iterdir()} != {STATE}:
        raise ValueError("deployment target already exists")
    verify_directories(root, directories, allow_missing=True)


def remove_release(root):
    if not os.path.lexists(root / STATE):
        shutil.rmtree(root)
        return
    for path in root.iterdir():
        if path.name == STATE:
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
