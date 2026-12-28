"""Mac audit-token identity adapter for the shared lane endpoint."""

from functools import partial

from runtime.common.lane_daemon import LaneDaemon as _LaneDaemon, exchange_with_lane as _exchange
from .diagnostics import Component, record
from .peer import audit_uid as peer_uid


def lane_owners(runtime_entry):
    """UIDs a lane socket peer may report.

    LOCAL_PEERTOKEN names the process that last used the peer socket: launchd
    (root) before the daemon accepts, the lane UID after. The socket lives in a
    root-owned directory, so only root can place a listener there.
    """
    uid = runtime_entry.get("uid") if isinstance(runtime_entry, dict) else None
    if type(uid) is not int or uid <= 0:
        raise ValueError("invalid lane UID")
    return frozenset({0, uid})


def exchange_with_lane(path, uid, assignment, payload, deadline, *, snapshot=None, **options):
    return _exchange(path, uid, assignment, payload, deadline, peer_uid=peer_uid, snapshot=snapshot,
                     observe=partial(record, Component.GATEWAY), **options)


class LaneDaemon(_LaneDaemon):
    def __init__(self, lane, uid, callers, *, launch, validate, maximum_seconds, snapshot=None,
                 base=None, runtime=None, on_subscription_expiring=None, on_subscription_credential=None):
        super().__init__(lane, uid, callers, launch=launch, validate=validate,
                         maximum_seconds=maximum_seconds, snapshot=snapshot, base=base, runtime=runtime,
                         peer_uid=lambda channel: peer_uid(channel),
                         observe=partial(record, Component.DAEMON),
                         on_subscription_expiring=on_subscription_expiring,
                         on_subscription_credential=on_subscription_credential)
