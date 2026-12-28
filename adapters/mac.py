"""Select Swift sources and pinned native dependencies for one Mac bridge."""

from hashlib import sha256
from pathlib import Path
from shutil import copyfile
import re
import subprocess
import sys

from lanes.presets import deployment
from setup.mac.sections import secret_inputs
from setup.mac.lane_deployment import read_settings

ROOT = Path(__file__).resolve().parent
CORE = ("Wire", "StrictJSON", "SecretSource", "CredentialShape", "WorkerPeer",
        "WorkerGrant", "WorkerBridge", "WorkerBridgeService", "BridgeMain")


def source_table(work, sources):
    entries = []
    for source in sources:
        kind, name = source.kind, source.mac_type
        if (type(kind) is not str or not re.fullmatch(r"[a-z][a-z0-9_-]*", kind)
                or type(name) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or name == "_"):
            raise ValueError("invalid Mac source identifier")
        entries.append(f'    "{kind}": {name}.decode,')
    table = work / "SourceTable.swift"
    body = "[\n" + "\n".join(sorted(entries)) + "\n]" if entries else "[:]"
    table.write_bytes(f"let secretDecoders: [String: ([String: String]) throws -> any SecretSource] = {body}\n".encode())
    return table


@deployment
def compiler_inputs(settings, work, archive, digest):
    sources = sorted(set(secret_inputs(settings).values()), key=lambda module: module.kind)
    native = [source for source in sources if getattr(source, "mac_header", None)]
    if len(native) > 1 or (archive != "-") != bool(native) or (digest != "-") != bool(native):
        raise ValueError("archive arguments do not match selected sources")
    args = [ROOT.parent / "runtime/mac" / (name + ".swift") for name in CORE]
    args.append(source_table(work, sources))
    for source in sources:
        directory = Path(source.__file__).parent
        if getattr(source, "mac_flag", None):
            args.extend(("-D", source.mac_flag))
        args.append(directory / source.mac_swift)
        if source in native:
            library = work / "approved.a"
            copyfile(archive, library)
            actual = sha256()
            with library.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    actual.update(block)
            if actual.hexdigest() != digest:
                raise ValueError("unapproved archive")
            args.extend(("-import-objc-header", directory / source.mac_header, library))
    return args


def main(settings, work, archive, digest):
    work = Path(work)
    args = compiler_inputs(read_settings(Path(settings)), work, archive, digest)
    subprocess.run(["/usr/bin/xcrun", "swiftc", "-swift-version", "5", "-module-cache-path", work / "cache",
                    *args, "-Xlinker", "-S", "-o", work / "worker-bridge"], check=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
