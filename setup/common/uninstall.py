"""Verify and list removal targets; only an explicit apply runs the removal."""

import os
from pathlib import Path
import shutil
import stat

from .admin import CLEANUP, REMOVING, deployment_review, root_required
from .verify_review import MANIFEST, inspect, read_review
from lanes.presets import using


def removal_review(root, expected, installed, protected, *, registration, directory, prefix=""):
    review = deployment_review(root)
    if review.name == MANIFEST:
        return installed(root, expected)
    protected(review)
    info = review.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o400 or info.st_nlink != 1:
        raise ValueError("invalid removal review")
    manifest = read_review(review.read_bytes(), expected)
    if root != Path(manifest["settings"]["root"]):
        raise ValueError("manifest belongs to another installation")
    for name, row in manifest["files"].items():
        targets = []
        if name.startswith(registration):
            external = directory / name.removeprefix(registration)
            if review.name == CLEANUP and os.path.lexists(external):
                raise ValueError("registration reappeared during removal")
            targets.append(external)
        if name.startswith(prefix):
            targets.append(root / name.removeprefix(prefix))
        for path in targets:
            if not os.path.lexists(path):
                if review.name == REMOVING and path.is_relative_to(root):
                    raise ValueError("missing installed file")
                continue
            protected(path)
            inspect(path, row)
    return manifest


def remove_release(root):
    # Keep the approved review until all other removals have succeeded.
    review = root / CLEANUP
    for path in root.iterdir():
        if path.name in ("state", CLEANUP):
            continue
        if stat.S_ISDIR(path.lstat().st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()
    if os.path.lexists(root / "state"):
        review.unlink(missing_ok=True)
        return
    raw = review.read_bytes() if review.exists() else None
    review.unlink(missing_ok=True)
    try:
        root.rmdir()
    except OSError:
        if raw is not None:
            with review.open("xb") as output:
                os.fchmod(output.fileno(), 0o400)
                output.write(raw)
        raise


def uninstall(root, expected, *, verify, validate, plan, apply=False, require_root=root_required):
    if apply:
        require_root()
    manifest = verify(root, expected)
    with using(manifest["settings"].get("presets")):
        _remove(root, manifest, validate, plan, apply)


def _remove(root, manifest, validate, plan, apply):
    validate(manifest["settings"])
    targets, remove = plan(root, manifest)
    for target in targets:
        print(target)
    if apply:
        remove()
