"""Start the reviewed CONNECT relay with its PID 1 listeners."""

import asyncio
import json
import os
from pathlib import Path
from runpy import run_path
import socket
import sys

if __package__ in (None, ""):
    source = Path(__file__).resolve().parents[2]
    run_path(str(source / "runtime/common/isolated.py"))["load_packages"](source)

from runtime.linux.activation import listeners
from runtime.linux.egress_dns import resolver_addresses
from lanes.hook_index import relay_module
from runtime.linux.diagnostics import record
from runtime.linux.egress_proxy import Proxy
from runtime.linux.sockets import socket_metadata


def ready():
    address = os.environ.pop("NOTIFY_SOCKET")
    if address.startswith("@"):
        address = "\0" + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.settimeout(1)
        channel.sendto(b"READY=1", address)


async def serve(relay, proxy, channels):
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: proxy.event("internal_failure"))
    ready()
    await relay.serve(proxy, channels)


def main():
    channels = {}
    try:
        hook, = sys.argv[1:]
        relay = relay_module(hook)
        root = Path(__file__).resolve().parents[3]
        config = json.loads((root / relay.CONFIG).read_bytes())
        uid = config["uid"]
        if (os.getuid() != uid or os.geteuid() != uid or os.getgid() != uid
                or os.getegid() != uid or not set(os.getgroups()) <= {uid}):
            raise ValueError("proxy account mismatch")
        channels = listeners(relay.listeners(root, config, socket_metadata))
        proxy = relay.build_proxy(Proxy, config, resolver_addresses(config["resolvers"]))
        asyncio.run(serve(relay, proxy, channels), debug=False)
    except Exception:
        record("egress_startup_or_service_failure", count=1)
        return 1
    finally:
        for channel in channels.values():
            channel.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
