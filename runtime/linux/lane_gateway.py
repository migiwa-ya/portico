"""Single Linux HTTP gateway: validation and IPC, no credentials or egress."""

from lanes.registration import source_snapshot
from runtime.common.lane_gateway import build_lane_service as _build, gateway as _gateway
from runtime.common.paths import lane_socket_path
from .activation import listeners
from .diagnostics import record
from .lane_daemon import exchange_with_lane, lane_owners


def _exchange(*args, **kwargs):
    return exchange_with_lane(*args, **kwargs)


def build_lane_service(config, snapshot, paths, owners=None, *, concurrency=None):
    # Direct construction without runtime retains the systemd-only default.
    if owners is None:
        owners = {lane: frozenset({0}) for lane in paths}
    return _build(config, snapshot, paths, owners, exchange=_exchange, concurrency=concurrency)


def gateway_listener(address):
    return listeners({"gateway": address})["gateway"]


def gateway(base):
    return _gateway(base, socket_path=lane_socket_path, build_service=build_lane_service,
                    lane_owners=lane_owners, listener_factory=gateway_listener,
                    observe=record, snapshot=source_snapshot())
