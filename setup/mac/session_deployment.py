"""Reviewed directory layout and retained state for Mac session lanes."""

import ctypes
import os
import stat

from lanes.hooks import for_lane
from setup.common.uninstall import remove_release

from .admin import accounts, protected, run


STATE = "state"
SESSIONS = "state/sessions"
WORKSPACES = "state/workspaces"


def sweep_label(label, lane):
    return f"{label}.{lane}.sweep"


def session_directories(accounts):
    lanes = {f"{SESSIONS}/{lane}": {"uid": row["uid"], "gid": row["uid"], "mode": 0o700}
             for lane, row in accounts.items() if "sessions" in row or for_lane(lane).retain_ledger}
    if not lanes:
        return {}
    parent = {"uid": 0, "gid": 0, "mode": 0o755}
    return {STATE: parent, SESSIONS: parent, **lanes}


def deployment_directories(settings):
    directories = session_directories(settings["accounts"])
    from .sections import registered
    for name, hooks in registered(settings):
        if hooks.directories:
            directories.update(hooks.directories(settings[name]))
    for _, hooks in registered(settings):
        if hooks.states and not hooks.directories:
            directories.setdefault(STATE, {"uid": 0, "gid": 0, "mode": 0o755})
            for path, uid in hooks.states().items():
                directories[path] = {"uid": uid, "gid": uid, "mode": 0o700}
    return directories


def directory_matches(path, policy):
    info = path.lstat()
    return (stat.S_ISDIR(info.st_mode)
            and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode))
            == (policy["uid"], policy["gid"], policy["mode"]))


def verify_directory(path, policy):
    if not directory_matches(path, policy):
        raise ValueError(f"invalid session directory metadata: {path}")
    # Apply the Mac ACL check to the lane directory too, without requiring
    # the lane directory itself to be root-owned.
    if len(run("/bin/ls", "-lde", str(path)).splitlines()) != 1:
        raise ValueError(f"unexpected session directory ACL: {path}")


def prepare_directories(root, directories):
    for relative, policy in directories.items():
        path = root / relative
        if not os.path.lexists(path):
            path.mkdir(mode=policy["mode"])
            path.chmod(policy["mode"])
            os.chown(path, policy["uid"], policy["gid"])
        verify_directory(path, policy)


def check_retained_root(root, settings=None):
    protected(root)
    if not directory_matches(root, {"uid": 0, "gid": 0, "mode": 0o755}):
        raise ValueError("invalid retained deployment root")
    if {path.name for path in root.iterdir()} != {STATE}:
        raise ValueError("deployment target already exists")
    check_retained_state(root, settings)


def check_retained_state(root, settings=None):
    """Check retained state alone, so a replacement can stop before removing the old release."""
    parent = {"uid": 0, "gid": 0, "mode": 0o755}
    verify_directory(root / STATE, parent)
    if os.path.lexists(root / SESSIONS):
        verify_directory(root / SESSIONS, parent)
        if settings is not None:
            dedicated = {uid for _, uid in accounts(settings)}
            policies = deployment_directories(settings)
            for path in (root / SESSIONS).iterdir():
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != info.st_gid or not info.st_uid:
                    raise ValueError(f"invalid retained session owner: {path}")
                policy = policies.get(f"{SESSIONS}/{path.name}")
                if (policy is None and info.st_uid in dedicated
                        or policy is not None and policy["uid"] != info.st_uid):
                    raise ValueError(f"retained session identity conflict: {path}")
                verify_directory(path, {"uid": info.st_uid, "gid": info.st_uid, "mode": 0o700})
    if os.path.lexists(root / WORKSPACES):
        verify_directory(root / WORKSPACES, parent)
    allowed = {"sessions", "workspaces"}
    from .sections import registered
    states = {path: uid for _, hooks in registered() if hooks.states for path, uid in hooks.states().items()}
    for path, uid in states.items():
        if os.path.lexists(root / path):
            verify_directory(root / path, {"uid": uid, "gid": uid, "mode": 0o700})
            allowed.add((root / path).name)
    for _, hooks in registered():
        if hooks.retained:
            allowed.update(hooks.retained(root, settings))
    if {path.name for path in (root / STATE).iterdir()} - allowed:
        raise ValueError("unexpected retained state directory contents")
    if settings is not None:
        dedicated = {uid for _, uid in accounts(settings)}
        for name, hooks in reversed(list(registered())):
            if name not in settings and hooks.states and any(
                    uid in dedicated and os.path.lexists(root / path) for path, uid in hooks.states().items()):
                raise ValueError(f"retained {name} identity conflict")


def clear_release_flags(root):
    mask = stat.UF_IMMUTABLE | stat.UF_APPEND
    change = ctypes.CDLL(None, use_errno=True).fchflags
    change.argtypes = (ctypes.c_int, ctypes.c_uint)
    change.restype = ctypes.c_int
    links = {}

    def visit(fd, top=False):
        info = os.fstat(fd)
        if info.st_flags & mask:
            # Clear a shared inode only after locating every link in the release.
            if not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1:
                key = (info.st_dev, info.st_ino)
                links[key] = links.get(key, 0) + 1
                if links[key] < info.st_nlink:
                    return
                del links[key]
            if change(fd, info.st_flags & ~mask):
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
        if not stat.S_ISDIR(info.st_mode):
            return
        with os.scandir(fd) as children:
            for entry in children:
                if top and entry.name == STATE:
                    continue
                before = entry.stat(follow_symlinks=False)
                flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
                if stat.S_ISDIR(before.st_mode):
                    flags |= os.O_DIRECTORY
                elif not before.st_flags & mask:
                    continue
                elif stat.S_ISLNK(before.st_mode):
                    # Darwin opens the link itself only without O_NOFOLLOW.
                    flags = os.O_SYMLINK | os.O_NONBLOCK
                child = os.open(entry.name, flags, dir_fd=fd)
                try:
                    if not os.path.samestat(before, os.fstat(child)):
                        raise ValueError("deployment entry changed during removal")
                    visit(child)
                finally:
                    os.close(child)

    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        visit(fd, top=True)
        if links:
            raise ValueError("flagged file linked outside the release")
    finally:
        os.close(fd)
