"""Kernel identity of a connected Mac Unix socket."""

import ctypes
from struct import Struct
import sys


def peer_uid(channel):
    getpeereid = ctypes.CDLL(None, use_errno=True).getpeereid
    getpeereid.argtypes = (ctypes.c_int, ctypes.POINTER(ctypes.c_uint), ctypes.POINTER(ctypes.c_uint))
    getpeereid.restype = ctypes.c_int
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    if getpeereid(channel.fileno(), ctypes.byref(uid), ctypes.byref(gid)):
        raise PermissionError("peer_denied")
    return uid.value


AUDIT_TOKEN = Struct("=8I")


def audit_uid(channel):
    if sys.platform != "darwin":
        raise OSError("audit token unavailable")
    token = channel.getsockopt(0, 0x006, AUDIT_TOKEN.size)  # SOL_LOCAL, LOCAL_PEERTOKEN
    if len(token) != AUDIT_TOKEN.size:
        raise OSError("invalid audit token")
    return AUDIT_TOKEN.unpack(token)[1]


def caller_uid(channel):
    uid = peer_uid(channel)
    if audit_uid(channel) != uid:
        raise PermissionError("peer_denied")
    return uid
