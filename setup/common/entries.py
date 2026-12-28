"""Build reviewed commands next to the deployed python/ tree."""


def executable(interpreter, body):
    return 0o555, (f"#!{interpreter} -IB\n" + body).encode()


def gateway_entries(interpreter, platform):
    return {
        "portico": _gateway(interpreter, platform, cli=True),
        "portico-gateway": _gateway(interpreter, platform, cli=False),
    }


def _gateway(interpreter, platform, *, cli):
    arguments = 'sys.argv.append("--cli")\n' if cli else ""
    # Reuse the platform's startup checks, including Linux Python verification.
    return executable(interpreter, f"""from pathlib import Path
from runpy import run_path
import sys

if len(sys.argv) != 1:
    raise SystemExit(2)
root = Path(__file__).resolve().parent
{arguments}run_path(str(root / "python/runtime/{platform}/gateway.py"), run_name="__main__")
""")


def mac_client(interpreter, module, **defaults):
    arguments = ", ".join(f"{key}={ascii(value)}" for key, value in defaults.items())
    return executable(interpreter, f"""from pathlib import Path
from runpy import run_path

package = Path(__file__).resolve().parent / "python"
run_path(str(package / "runtime/common/isolated.py"))["load_packages"](package, ("runtime", "presets"))
from presets.{module} import main
raise SystemExit(main({arguments}))
""")
