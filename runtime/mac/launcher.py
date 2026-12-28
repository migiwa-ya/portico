from pathlib import Path
import re

FRAMEWORK = Path("/Library/Frameworks/Python.framework/Versions")


def launcher(release):
    version = release["version"]
    if (set(release) != {"version", "executable", "sha256", "team_id"}
            or not re.fullmatch(r"3\.(?:1[3-9]|[2-9][0-9]|[1-9][0-9]{2,})\.[0-9]+", version)
            or not re.fullmatch(r"[A-Z0-9]{10}", release["team_id"])
            or not re.fullmatch(r"[a-f0-9]{64}", release["sha256"])):
        raise ValueError("invalid approved Python release")
    series = version.rsplit(".", 1)[0]
    home = FRAMEWORK / series
    if release["executable"] != str(home / "Resources/Python.app/Contents/MacOS/Python"):
        raise ValueError("invalid Python framework executable path")
    return home / "bin" / ("python" + series)
