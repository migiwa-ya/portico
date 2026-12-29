"""Build test entry points against the bridge, using registered descriptions."""
import json
from pathlib import Path
import subprocess

from adapters import file
from adapters.mac import CORE, ROOT, source_table
from setup.mac.lane_deployment import credential_shapes


JOB_SHAPES = {
    "sample-config": {"type": "json", "max": 65536, "any_fields": True},
    "sample-verify": {"type": "text", "max": 4096, "raw": r"github_pat_[!-~]+"},
    "sample-process": {"type": "json", "max": 4096, "fields": {
        "access_key_id": {"pattern": r"[A-Za-z0-9/+=]{1,128}"},
        "secret_access_key": {"pattern": r"[A-Za-z0-9/+=]{1,128}"},
    }},
}


def compile_test(executable, entry, *, extra=()):
    mac = ROOT.parent / "runtime/mac"
    sources = [mac / (name + ".swift") for name in CORE if name != "BridgeMain"]
    if isinstance(entry, str):
        entry = mac / "tests" / (entry + ".swift")
    adapters = (file, *extra)
    sources.append(source_table(executable.parent, adapters))
    sources.extend(Path(adapter.__file__).parent / adapter.mac_swift
                   for adapter in adapters)
    sources.extend([mac / "tests/Fixtures.swift", entry])
    shapes = {k or "api-key": v for k, v in credential_shapes().items()}
    executable.with_name("shapes.json").write_text(json.dumps(shapes | JOB_SHAPES))
    compile_sources(executable, sources)


def compile_sources(executable, sources):
    subprocess.run(["swiftc", "-swift-version", "5",
                    "-module-cache-path", executable.parent / "cache", *sources, "-o", executable],
                   check=True, timeout=90)
