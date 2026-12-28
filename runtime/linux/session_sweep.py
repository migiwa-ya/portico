"""Run the private session sweep from the approved Linux installation."""

import os
from pathlib import Path
from runpy import run_path
import sys

if __package__ in (None, ""):
    source = Path(__file__).resolve().parents[2]
    run_path(str(source / "runtime/common/isolated.py"))["load_packages"](source)

from runtime.common.sessions.sweep import main as sweep
from runtime.linux.diagnostics import record
from runtime.linux.identity import absolute_path
from runtime.linux.sockets import socket_metadata, sweep_socket_path


def main():
    args = sys.argv[1:]
    if len(args) != 2:
        return 2
    base, lane = args
    try:
        path = sweep_socket_path(absolute_path(base), lane)
        socket_metadata(path, os.getegid())
        status = sweep([base, lane, "runtime.linux.lane_daemon"], socket_path=path)
    except (OSError, ValueError):
        status = 1
    if status:
        record("session_sweep_failed", lane=lane, exit_code=status)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
