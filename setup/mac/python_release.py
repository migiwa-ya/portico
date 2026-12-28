"""Validate the configured python.org framework release before deployment."""

import argparse
import hashlib
from pathlib import Path
import subprocess

from runtime.mac.launcher import launcher

PROBE = """
import ctypes
import os
import sys

buffer = ctypes.create_string_buffer(4096)
if ctypes.CDLL(None).proc_pidpath(os.getpid(), buffer, len(buffer)) <= 0:
    raise SystemExit(1)
print(sys.version.split()[0])
print(os.fsdecode(buffer.value))
"""


def verify(release, *, check_path):
    binary = launcher(release)
    executable = Path(release["executable"])
    for path in (binary, executable):
        check_path(path)
    if hashlib.sha256(executable.read_bytes()).hexdigest() != release["sha256"]:
        raise ValueError("Python executable SHA-256 mismatch")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "--all-architectures", str(executable)],
                   check=True)
    signature = subprocess.run(["/usr/bin/codesign", "-dv", "--verbose=4", str(executable)],
                               check=True, capture_output=True, text=True).stderr.splitlines()
    if [line for line in signature if line.startswith("TeamIdentifier=")] != [
            "TeamIdentifier=" + release["team_id"]]:
        raise ValueError("Python Team ID mismatch")
    actual = subprocess.check_output([str(binary), "-I", "-B", "-c", PROBE],
                                     text=True, env={"PATH": "/usr/bin:/bin"}).splitlines()
    if actual != [release["version"], str(executable)]:
        raise ValueError("Python runtime identity mismatch")
    return binary


def main():
    from .admin import protected

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("executable")
    parser.add_argument("version")
    parser.add_argument("team_id")
    parser.add_argument("sha256")
    print(verify(vars(parser.parse_args()), check_path=protected))


if __name__ == "__main__":
    main()
