"""Inspect native artifacts without loading libraries into the build process."""

from pathlib import Path
import re
import struct
import subprocess

ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}


def command(*args):
    return subprocess.check_output([str(arg) for arg in args], env=ENV, stderr=subprocess.PIPE, text=True)


def inspect_elf(path, *, required_exports=()):
    with Path(path).open("rb") as stream:
        header = stream.read(64)
    if (len(header) != 64 or header[:7] != b"\x7fELF\x02\x01\x01"
            or struct.unpack_from("<H", header, 18)[0] != 62
            or struct.unpack_from("<H", header, 16)[0] not in (2, 3)):
        raise ValueError("expected native x86_64 ELF")
    dynamic = command("readelf", "--dynamic", "--wide", path)
    needed = re.findall(r"\(NEEDED\).*?\[([^\]]+)\]", dynamic)
    rpath = re.findall(r"\(RPATH\).*?\[([^\]]*)\]", dynamic)
    runpath = re.findall(r"\(RUNPATH\).*?\[([^\]]*)\]", dynamic)
    if rpath or runpath or any(not re.fullmatch(r"[A-Za-z0-9_.+-]+", name) for name in needed):
        raise ValueError("unapproved ELF library search path")
    exports = []
    if required_exports:
        if struct.unpack_from("<H", header, 16)[0] != 3:
            raise ValueError("native library must be a shared object")
        for line in command("readelf", "--dyn-syms", "--wide", path).splitlines():
            fields = line.split()
            if len(fields) >= 8 and fields[3:6] == ["FUNC", "GLOBAL", "DEFAULT"] and fields[6] != "UND":
                exports.append(fields[7].split("@")[0])
        if not required_exports <= set(exports):
            raise ValueError("missing shared library exports")
    return dict(arch="x86_64", needed=sorted(needed), rpath=rpath, runpath=runpath,
                exports=sorted(exports))
