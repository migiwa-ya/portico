"""Protected -I entry point for the credential-only systemd service."""

import os
from pathlib import Path
from runpy import run_path
import sys


def main():
    if sys.platform != "linux" or sys.version_info < (3, 13):
        return 2
    # A source may make HTTPS connections outside the lane transport.
    os.environ.pop("SSLKEYLOGFILE", None)
    root = Path(__file__).resolve().parents[2]
    run_path(str(root / "runtime/common/isolated.py"))["load_packages"](root, ("portico", "lanes", "runtime", "adapters"))
    from portico.public import read_json
    from runtime.linux.identity import PeerIdentity, verify_python
    from runtime.linux.activation import listeners
    from runtime.linux.bridge import Bridge, CONTROL_SOCKET, KEY_SOCKET, validate_bindings
    from adapters import resolver

    base = root.parent
    os.environ.pop("RUST_LOG", None)
    identity = read_json((base / "bridge-identity.json").read_bytes())
    if identity["uid"] != os.geteuid() or os.geteuid() <= 0:
        return 2
    python = read_json((base / "python-release.json").read_bytes())
    verify_python(python)
    rows = read_json((base / "lane-bindings.json").read_bytes())
    peers = PeerIdentity({uid: row["cgroup"] for uid, row in validate_bindings(rows).items()})
    bridge = Bridge(rows, peers, resolver(base, rows))
    activated = listeners({"WorkerControl": base / CONTROL_SOCKET, "WorkerKey": base / KEY_SOCKET})
    with activated["WorkerControl"] as control, activated["WorkerKey"] as key:
        bridge.serve(control, key)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("bridge_stopped exit_code=1", file=sys.stderr)
        raise SystemExit(1) from None
