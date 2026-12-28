"""Pinned installation files and fail-closed Unix peer cgroup authentication."""

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
from select import poll, POLLIN
import socket
import stat
import struct

from .diagnostics import Code

ACCOUNT = r"[a-z][a-z0-9_-]{0,31}"


class PeerRejected(PermissionError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def absolute_path(value):
    if (not isinstance(value, str) or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value)
            or any(part in {"", ".", ".."} for part in value.split("/")[1:])):
        raise ValueError("invalid protected path")
    return Path(value)


def validate_executable(record):
    if (not isinstance(record, dict) or record.keys() != {"path", "sha256"}
            or not re.fullmatch(r"[a-f0-9]{64}", record.get("sha256", ""))):
        raise ValueError("invalid executable approval")
    absolute_path(record["path"])


def validate_python(record):
    if (not isinstance(record, dict)
            or record.keys() != {"executable", "sha256", "device", "inode", "version"}
            or not re.fullmatch(r"3\.(?:1[3-9]|[2-9][0-9])\.[0-9]+", record.get("version", ""))
            or any(type(record[key]) is not int or record[key] < 0 for key in ("device", "inode"))):
        raise ValueError("invalid Python approval")
    validate_executable({"path": record["executable"], "sha256": record["sha256"]})


def fd_digest(fd):
    result = sha256()
    offset = 0
    while block := os.pread(fd, 1024 * 1024, offset):
        result.update(block)
        offset += len(block)
    return result.hexdigest()


@contextmanager
def protected_file(path):
    """Traverse root-owned directories without following any symbolic links."""
    path = absolute_path(str(path))
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        initial = os.fstat(fd)
        if initial.st_uid != 0 or initial.st_mode & 0o022:
            raise ValueError("unprotected installation root")
        for index, part in enumerate(path.parts[1:]):
            last = index == len(path.parts) - 2
            flags = os.O_RDONLY | os.O_NONBLOCK if last else os.O_PATH | os.O_DIRECTORY
            next_fd = os.open(part, flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            info = os.fstat(fd)
            if (info.st_uid != 0 or info.st_mode & 0o022
                    or not (stat.S_ISREG(info.st_mode) if last else stat.S_ISDIR(info.st_mode))):
                raise ValueError("unprotected installation path")
        yield fd
    finally:
        os.close(fd)


def verify_python(record):
    validate_python(record)
    with protected_file(record["executable"]) as fd:
        info = os.fstat(fd)
        if ((info.st_dev, info.st_ino) != (record["device"], record["inode"])
                or fd_digest(fd) != record["sha256"] or not info.st_mode & 0o111):
            raise ValueError("Python approval mismatch")
    return record["executable"]


def peer_credentials(channel):
    raw = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII"))
    return struct.unpack("iII", raw)  # pid, uid, gid


def peer_uid(channel):
    return peer_credentials(channel)[1]


def validate_cgroup_path(value):
    if (not isinstance(value, str) or not re.fullmatch(r"/[^\x00-\x20:\x7f]*", value)
            or (value != "/" and any(part in {"", ".", ".."} for part in value.split("/")[1:]))):
        raise ValueError("invalid cgroup path")


def read_process_cgroup(pid):
    return Path(f"/proc/{pid}/cgroup").read_bytes()


class PeerIdentity:
    def __init__(self, lane_cgroups):
        self.cgroups = dict(lane_cgroups)
        if any(type(uid) is not int or uid <= 0 for uid in self.cgroups):
            raise ValueError("invalid dedicated lane UIDs")
        for path in self.cgroups.values():
            validate_cgroup_path(path)

    def authenticate(self, channel):
        pid, uid, _ = peer_credentials(channel)
        if uid not in self.cgroups or pid <= 0:
            raise PeerRejected(Code.PEER_UID_MISMATCH, "unapproved lane identity")
        # SO_PEERPIDFD binds the task that created the connection. Comparing it
        # with pidfd_open closes even reuse *before* pidfd_open, not just reuse
        # while reading /proc. Kernel 6.18 supports SO_PEERPIDFD (Linux 6.5+).
        socket_pidfd = channel.getsockopt(socket.SOL_SOCKET, 77)
        try:
            os.set_inheritable(socket_pidfd, False)
            pidfd = os.pidfd_open(pid)
            try:
                if os.fstat(socket_pidfd).st_ino != os.fstat(pidfd).st_ino:
                    raise PeerRejected(Code.PEER_PROCESS_CHANGED, "peer process changed")
                self._check_process(pid, pidfd, self.cgroups[uid])
                return uid
            finally:
                os.close(pidfd)
        finally:
            os.close(socket_pidfd)

    def _check_process(self, pid, pidfd, expected):
        watcher = poll()
        watcher.register(pidfd, POLLIN)
        if watcher.poll(0):
            raise PeerRejected(Code.PEER_PROCESS_EXITED, "peer process exited")
        # Compare raw bytes: exactly one unified-v2 line, no sub-cgroups,
        # extra lines, v1 controllers or whitespace normalization.
        if read_process_cgroup(pid) != b"0::" + expected.encode("utf-8") + b"\n":
            raise PeerRejected(Code.PEER_CGROUP_MISMATCH, "peer cgroup mismatch")
        # A pidfd remains bound to its original task. If the numeric PID was
        # reused during the read, that original task is now dead/readable.
        if watcher.poll(0):
            raise PeerRejected(Code.PEER_PROCESS_CHANGED, "peer process changed")
