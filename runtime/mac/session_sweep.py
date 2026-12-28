"""Run the common sweep command from the approved isolated Mac installation."""

from pathlib import Path
from runpy import run_path
import sys


if __name__ == "__main__":
    source = Path(__file__).resolve().parents[2]
    run_path(str(source / "runtime/common/isolated.py"))["load_packages"](source)

    from runtime.common.sessions.sweep import main
    from runtime.mac.diagnostics import Component, record

    status = main()
    if status:
        record(Component.DAEMON, "session_sweep_failed", lane=sys.argv[2] if len(sys.argv) == 4 else None,
               exit_code=status)
    raise SystemExit(status)
