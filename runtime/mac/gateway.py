"""Start the Mac gateway under isolated Python from the installed tree."""

import os
from pathlib import Path
from runpy import run_path
import sys


def main():
    root = Path(__file__).resolve().parents[2]
    # runtime is not importable yet under -I; load the approved helper by path.
    run_path(str(root / "runtime/common/isolated.py"))["load_packages"](root)
    if sys.argv[1:] == ["--cli"]:
        from runtime.common.cli_entry import run_deployed
        from runtime.mac.cli_entry import invoke

        return run_deployed(root.parent, sys.stdin.buffer, sys.stdout.buffer, os.environ,
                            invoke_cli=invoke)
    try:
        if len(sys.argv) == 1:
            from runtime.mac.lane_gateway import gateway

            return gateway(root.parent)
    except (OSError, ValueError):
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
