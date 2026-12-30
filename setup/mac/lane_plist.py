"""Render a launchd socket activation definition without touching the system."""

from pathlib import PurePosixPath
import plistlib
import re

from portico.wire import TCP_HOST
from runtime.common.paths import KEY_SOCKET, lane_socket_path, valid_script

from runtime.mac import ACCOUNT_NAME_PATTERN

SOCKET_NAME = "Requests"


def lane_plist(root, lane, label, socket_gid, entry, *, lane_users, python, socket_owner=0):
    root = PurePosixPath(root)
    if (not root.is_absolute() or ".." in root.parts or not valid_script(entry)
            or type(socket_gid) is not int or socket_gid <= 0
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]+", label)):
        raise ValueError("invalid lane deployment")
    username = lane_users.get(lane)
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane)
            or not isinstance(username, str)
            or not re.fullmatch(ACCOUNT_NAME_PATTERN, username)):
        raise ValueError("unknown Mac lane")
    socket_path = lane_socket_path(root, lane)
    if "\0" in str(root) or len(socket_path.encode("utf-8")) >= 104:
        raise ValueError("invalid Unix socket path")
    return plistlib.dumps({
        "Label": label + "." + lane,
        "UserName": username,
        "GroupName": username,
        "ProgramArguments": [str(python), "-I", "-B", str(root / "python" / entry), lane],
        "WorkingDirectory": str(root),
        "Umask": 0o077,
        "Sockets": {
            SOCKET_NAME: {
                "SockType": "stream",
                "SockPathName": socket_path,
                "SockPathOwner": socket_owner,
                "SockPathGroup": socket_gid,
                "SockPathMode": 0o660,
            }
        },
    })


def gateway_plist(root, label, user, port, token):
    return plistlib.dumps({
        "Label": label,
        "UserName": user,
        "ProgramArguments": [str(root / "portico-gateway")],
        "EnvironmentVariables": {"PORTICO_PORT": str(port), "PORTICO_LOCAL_TOKEN_FILE": token,
                                 "PORTICO_GATEWAY_SOCKET": "1"},
        "Sockets": {"Gateway": {"SockFamily": "IPv4", "SockType": "stream", "SockProtocol": "TCP",
                                "SockNodeName": TCP_HOST, "SockServiceName": port}},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "Umask": 0o077,
        "WorkingDirectory": "/",
    })


def sweep_plist(root, lane, label, user, python):
    return plistlib.dumps({
        "Label": label,
        "UserName": user,
        "GroupName": user,
        "ProgramArguments": [str(python), "-I", "-B",
                             str(root / "python/runtime/mac/session_sweep.py"), str(root), lane,
                             "runtime.mac.lane_daemon"],
        "WorkingDirectory": str(root),
        "Umask": 0o077,
        "RunAtLoad": True,
        "StartInterval": 60,
    })


def intake_worker_plist(root, label, lane, user, intake, python, config, daemon, *, socket_lane=None):
    socket_lane = socket_lane or lane
    data = plistlib.loads(lane_plist(
        root, socket_lane, label, intake["uid"], daemon,
        lane_users={socket_lane: user}, python=python))
    data["Label"] = label + "." + lane
    data["ProgramArguments"][-1:] = [str(root), str(root / config)]
    return plistlib.dumps(data)
