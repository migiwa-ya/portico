"""Bounded, protected systemd credential copies shared by Linux sources."""

import os
from pathlib import Path
import re
import stat
from struct import iter_unpack, unpack_from

from runtime.linux.diagnostics import Code


def valid_name(name):
    return (type(name) is str and re.fullmatch(r"[a-z][a-z0-9-]{0,62}", name)
            and name not in {"bootstrap", "delete-witness"})


# Linux POSIX access ACL xattr tags and the ID used by unqualified entries.
ACL_USER_OBJ = 0x01
ACL_USER = 0x02
ACL_GROUP_OBJ = 0x04
ACL_MASK = 0x10
ACL_OTHER = 0x20
ACL_UNDEFINED_ID = 0xffffffff


def _credential_acl_is_protected(raw, owner, euid, *, directory):
    if len(raw) < 4 or (len(raw) - 4) % 8 or unpack_from("<I", raw)[0] != 2:
        return False
    entries = {}
    previous_tag = 0
    for tag, permissions, uid in iter_unpack("<HHI", raw[4:]):
        # This policy permits at most one entry of each allowed tag.
        if tag <= previous_tag or permissions & ~0o7:
            return False
        if tag == ACL_USER:
            if uid != euid or uid == ACL_UNDEFINED_ID:
                return False
        elif (tag not in {ACL_USER_OBJ, ACL_GROUP_OBJ, ACL_MASK, ACL_OTHER}
              or uid != ACL_UNDEFINED_ID):
            return False
        entries[tag] = permissions
        previous_tag = tag

    if not {ACL_USER_OBJ, ACL_GROUP_OBJ, ACL_OTHER} <= entries.keys():
        return False
    if entries[ACL_GROUP_OBJ] or entries[ACL_OTHER]:
        return False
    if ACL_USER in entries and ACL_MASK not in entries:
        return False
    if owner != euid and ACL_USER not in entries:
        return False
    allowed_user = 0o5 if directory else 0o4
    return (not entries.get(ACL_USER, 0) & ~allowed_user
            and (directory or not entries[ACL_USER_OBJ] & 0o3))


def _protected_credential_permissions(fd, info, euid, *, directory):
    mode = info.st_mode
    if info.st_uid not in {0, euid} or mode & 0o007 or (not directory and mode & 0o300):
        return False
    if not mode & 0o070:
        return True
    # Linux uses the ACL mask for the group mode bits when a mask exists.
    try:
        acl = os.getxattr(fd, "system.posix_acl_access")
    except OSError:
        # Without a readable ACL, group mode bits still make the copy unsafe.
        return False
    return _credential_acl_is_protected(acl, info.st_uid, euid, directory=directory)


class CredentialError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def read_copy(name, maximum, decode):
    """Read only systemd's per-unit credential copy, never the source file.

    PID 1 reads the root:root 0600 source specified by LoadCredential. The
    service sees a read-only copy owned by its UID or root. Systemd can use
    a POSIX access ACL to grant the service UID access to a root-owned copy.
    """
    if not valid_name(name):
        raise CredentialError(Code.INVALID_NAME, "invalid credential name")
    location = os.environ.get("CREDENTIALS_DIRECTORY")
    if location is None:
        raise CredentialError(Code.MISSING_DIRECTORY, "missing credential directory")
    directory = Path(location)
    if not directory.is_absolute() or directory.is_symlink():
        raise CredentialError(Code.INVALID_DIRECTORY, "invalid credential directory")
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        euid = os.geteuid()
        if not _protected_credential_permissions(parent, os.fstat(parent), euid, directory=True):
            raise CredentialError(Code.UNPROTECTED_DIRECTORY, "unprotected credential directory")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not 1 <= info.st_size <= maximum
                    or not _protected_credential_permissions(fd, info, euid, directory=False)):
                raise CredentialError(Code.UNPROTECTED_COPY, "unprotected credential copy")
            return read_value(fd, info, maximum, decode)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def read_value(fd, info, maximum, decode):
    if not 1 <= info.st_size <= maximum:
        raise CredentialError(Code.INVALID_FORMAT, "invalid credential size")
    data = os.read(fd, maximum + 1)
    if len(data) != info.st_size or os.read(fd, 1) or os.fstat(fd).st_size != info.st_size:
        raise CredentialError(Code.INVALID_FORMAT, "credential size changed")
    try:
        return data, decode(data)
    except ValueError:
        raise CredentialError(Code.INVALID_FORMAT, "invalid credential format") from None
