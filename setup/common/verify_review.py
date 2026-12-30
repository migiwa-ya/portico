"""Review manifests, exact deployment payload lists and installed file checks."""

from hashlib import sha256
import json
from pathlib import Path
import stat

from portico.public import read_json

MANIFEST = "review.json"


def digest(data):
    return sha256(data).hexdigest()


def describe(files):
    return {name: {"mode": mode, "sha256": digest(data)} for name, (mode, data) in files.items()}


def package_files(source, *, packages, setup_files, required_files=()):
    required = set(required_files)
    missing = required.copy()
    for package in packages:
        for path in sorted((source / package).rglob("*")):
            relative = path.relative_to(source)
            if path.suffix not in {".py", ".json"} or "tests" in relative.parts:
                continue
            if package in ("presets", "lanes") and str(relative) not in required:
                continue
            if any(parent.is_symlink() for parent in (path, *path.parents) if parent.is_relative_to(source)):
                raise ValueError("symlink in protected source payload")
            if package in ("setup", "runtime") and relative.parts != ("setup", "__init__.py"):
                if relative.as_posix() not in setup_files:
                    continue
            missing.discard(relative.as_posix())
            yield relative, path
    if missing:
        raise ValueError("missing required source payload: " + ", ".join(sorted(missing)))


def build(settings, binary, output, *, approved_files, package_files, directories=None):
    files = approved_files(settings)
    files["release/worker-bridge"] = (0o555, binary.read_bytes())
    for relative, path in package_files:
        files["release/python/" + relative.as_posix()] = (0o444, path.read_bytes())
    manifest = {"settings": settings, "files": describe(files)}
    if directories:
        manifest["directories"] = directories
    raw = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode()
    output.mkdir(mode=0o700)
    for name, (mode, data) in {**files, MANIFEST: (0o444, raw)}.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    return digest(raw)


def read_review(raw, expected):
    if digest(raw) != expected:
        raise ValueError("manifest SHA-256 mismatch")
    return read_json(raw)


def inspect(path, approved):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != approved["mode"]:
        raise ValueError(f"unexpected file type or mode: {path}")
    data = path.read_bytes()
    if digest(data) != approved["sha256"]:
        raise ValueError(f"SHA-256 mismatch: {path}")
    return approved["mode"], data


def verify_sources(files, sources):
    if any(files[name][1] != path.read_bytes() for name, path in sources.items()):
        raise ValueError("packaged source differs from trusted copy")


def bundle(stage, expected, *, approved_files, package_files):
    manifest = read_review((stage / MANIFEST).read_bytes(), expected)
    settings = manifest["settings"]
    generated = approved_files(settings)
    rows = manifest["files"]
    sources = {"release/python/" + relative.as_posix(): path for relative, path in package_files}
    required = set(generated) | {"release/worker-bridge"} | sources.keys()
    if set(rows) != required:
        raise ValueError("unexpected deployment file list")
    files = {name: inspect(stage / name, row) for name, row in rows.items()}
    verify_sources(files, sources)
    if any(files[name] != value for name, value in generated.items()):
        raise ValueError("generated configuration differs from reviewed settings")
    return manifest, files


def inspect_installed(root, expected, *, directories, check_path, check_file):
    path = root / MANIFEST
    check_path(path)
    manifest = read_review(path.read_bytes(), expected)
    if root != Path(manifest["settings"]["root"]):
        raise ValueError("manifest belongs to another installation")
    for name, row in manifest["files"].items():
        directory, relative = name.split("/", 1)
        target = directories.get(directory, root) / relative
        check_path(target)
        inspect(target, row)
        check_file(target, relative, row, manifest["settings"])
    return manifest
