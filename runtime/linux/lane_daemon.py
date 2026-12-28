"""Linux peer credentials injected into the common dedicated-lane protocol."""

from runtime.common.lane_daemon import LaneDaemon as _Daemon, exchange_with_lane as _exchange
from .diagnostics import record
from .identity import peer_uid


def lane_owners(runtime_entry):
    """Allow only the systemd listener's UID, never the lane daemon's UID.

    Linux SO_PEERCRED reports the credentials of the process that called
    listen(), unchanged after another process accepts. Our system sockets
    are created and listened on by systemd (PID 1, root), so only UID 0 is
    allowed. Require a valid dedicated lane UID in runtime to reject malformed
    deployment records, but do not add it to the allowed set.
    """
    uid = runtime_entry.get("uid") if isinstance(runtime_entry, dict) else None
    if type(uid) is not int or uid <= 0:
        raise ValueError("invalid lane UID")
    return frozenset({0})


class LaneDaemon(_Daemon):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, peer_uid=peer_uid)


def exchange_with_lane(*args, observe=record, **kwargs):
    return _exchange(*args, **kwargs, peer_uid=peer_uid, observe=observe)
