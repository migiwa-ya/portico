"""Verify and list removal targets; only an explicit apply runs the removal."""

from .admin import root_required
from lanes.presets import using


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
