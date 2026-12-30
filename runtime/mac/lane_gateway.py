"""Wire Mac peer verification and launchd socket ownership into the gateway."""

from functools import partial
import socket
import sys

from runtime.common.lane_gateway import build_lane_service as _build, gateway as _gateway
from runtime.common.paths import lane_socket_path
from .lane_daemon import exchange_with_lane, lane_owners
from .diagnostics import Component, record


def _exchange(*args, **kwargs):
    return exchange_with_lane(*args, **kwargs)


def build_lane_service(config, snapshot, paths, owners=None, *, concurrency=None):
    # Direct construction without runtime retains the launchd-only default.
    if owners is None:
        owners = {lane: frozenset({0}) for lane in paths}
    return _build(config, snapshot, paths, owners, exchange=_exchange, concurrency=concurrency)


def gateway_listener(address):
    from .lane_entry import _listener

    channel = _listener(b"Gateway")
    try:
        channel.set_inheritable(False)
        if (channel.family != socket.AF_INET or channel.type != socket.SOCK_STREAM
                or channel.getsockname() != address
                or not channel.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)):
            raise OSError("invalid gateway listener")
        # Darwin lacks SO_PROTOCOL. Require a TCP-specific socket option.
        channel.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
        return channel
    except BaseException:
        channel.close()
        raise


def gateway(base):
    if sys.platform != "darwin" or sys.version_info < (3, 13):
        return 2
    return _gateway(base, socket_path=lane_socket_path, build_service=build_lane_service,
                    lane_owners=lane_owners, listener_factory=gateway_listener,
                    observe=partial(record, Component.GATEWAY))
