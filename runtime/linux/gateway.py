"""Protected -I entry point for the HTTP gateway and Portico CLI."""

import os
from pathlib import Path
from runpy import run_path
import sys


def main():
    if sys.platform != "linux" or sys.version_info < (3, 13):
        return 2
    root = Path(__file__).resolve().parents[2]
    run_path(str(root / "runtime/common/isolated.py"))["load_packages"](root)
    from runtime.linux.identity import verify_python
    from portico.public import read_json
    verify_python(read_json((root.parent / "python-release.json").read_bytes()))
    if sys.argv[1:] == ["--cli"]:
        from runtime.common.cli_entry import run_deployed
        from runtime.linux.cli_entry import invoke
        from runtime.linux.diagnostics import silence
        # The CLI contract is a JSON result on stdout and an empty stderr.
        silence()
        return run_deployed(root.parent, sys.stdin.buffer, sys.stdout.buffer, os.environ,
                            invoke_cli=invoke)
    if len(sys.argv) == 1:
        from runtime.linux.lane_gateway import gateway
        return gateway(root.parent)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("gateway_stopped exit_code=1", file=sys.stderr)
        raise SystemExit(1) from None
