from pathlib import Path
from unittest import SkipTest

from runtime.mac.tests import _quiet_syslog  # noqa: F401


def require_presets(*names):
    root = Path(__file__).resolve().parents[1] / "presets"
    missing = [name for name in names if not (root / name / "preset.json").is_file()]
    if missing:
        raise SkipTest("requires presets " + ", ".join(missing))
