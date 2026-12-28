"""Linux CLI/op ingress dispatch; no key or upstream operation here."""

from lanes.registration import source_snapshot
from runtime.common.cli_entry import invoke as _invoke
from runtime.common.paths import lane_socket_path
from .lane_daemon import exchange_with_lane, lane_owners


def invoke(base, payload, config):
    return _invoke(base, payload, config, socket_path=lane_socket_path,
                   exchange=exchange_with_lane, lane_owners=lane_owners, snapshot=source_snapshot())
