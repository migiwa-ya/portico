"""Wire Mac peer verification and launchd socket ownership into the gateway."""

from functools import partial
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


def gateway(base):
    if sys.platform != "darwin" or sys.version_info < (3, 13):
        return 2
    return _gateway(base, socket_path=lane_socket_path, build_service=build_lane_service,
                    lane_owners=lane_owners, observe=partial(record, Component.GATEWAY))
