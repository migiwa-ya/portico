from hashlib import sha256
import os
from pathlib import Path
import sys
from time import monotonic
from unittest.mock import patch

from portico.worker_exchange import WorkerAssignment

ROOT = Path(__file__).resolve().parents[3]
KEY = "sk-test-" + "A" * 32
LANE_UID = os.geteuid() or 63000


def lane_peer():
    """Keep real socket credentials, mapping the test runner to a non-root lane."""
    from runtime.linux.identity import peer_credentials

    def credentials(channel):
        pid, uid, gid = peer_credentials(channel)
        if uid != os.geteuid():
            raise AssertionError("unexpected fixture peer")
        return pid, LANE_UID, gid

    return patch("runtime.linux.identity.peer_credentials", credentials)


def python_approval():
    path = Path(sys.executable).resolve()
    info = path.stat()
    return dict(executable=str(path), sha256=sha256(path.read_bytes()).hexdigest(),
                device=info.st_dev, inode=info.st_ino, version=sys.version.split()[0])


def current_cgroup():
    raw = Path("/proc/self/cgroup").read_bytes()
    assert raw.startswith(b"0::/") and raw.count(b"\n") == 1 and raw.endswith(b"\n"), raw
    return raw[3:-1].decode("utf-8")


def row():
    from portico.credential_shapes import API_KEY_SHAPE
    return {"credential_shape": API_KEY_SHAPE, "lane": "fixture", "uid": LANE_UID, "shape": "chat", "prefix": "sk-test-",
            "cgroup": current_cgroup(),
            "binding": {"kind": "file", "name": "fixture"}}


def job(name="request", seconds=5):
    return WorkerAssignment("generation", name, "fixture", "driver", "chat.generate", "seat",
                            monotonic() + seconds, 4096, 2048, name)


def all_lanes_snapshot():
    import json
    from lanes.registration import DRIVERS, read_source
    from lanes.presets import registry_bytes
    from portico.managed import load_snapshot
    registry = json.loads(registry_bytes())
    registry["lanes"] = [row for row in registry["lanes"] if row["shape"] == "chat" or row["id"] == "jev-api"]
    paths = {row["definition"] for row in registry["lanes"]}
    def read(name):
        raw = read_source(name)
        if name in paths:
            definition = json.loads(raw)
            entries = definition["seats"]
            for seat in entries:
                if seat["state"] == "pending-verification":
                    seat["state"] = "enabled"
            return json.dumps(definition).encode()
        return raw
    return load_snapshot(json.dumps(registry).encode(), read, DRIVERS)
