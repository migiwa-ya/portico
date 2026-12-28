"""List the approved Mac deployment or remove it with --apply."""

import argparse
from pathlib import Path
import os

from lanes.presets import command
from setup.common.uninstall import uninstall as _uninstall

from .admin import (DSCL, JOBS, LAUNCHCTL, accounts, connection_groups, flush_group_cache, job_order, record,
                    root_required, run, validate_destination)
from .verify_review import installed
from .sections import registered
from .session_deployment import SESSIONS, STATE, remove_release


def _plan(root, manifest):
    settings = manifest["settings"]
    jobs = [JOBS / Path(name).name for name in manifest["files"] if name.startswith("jobs/")]
    jobs.sort(key=job_order(settings["label"]), reverse=True)
    retained = os.path.lexists(root / STATE)
    records = [f"/{kind}/{name}" for name, _ in accounts(settings) for kind in ("Users", "Groups")]

    groups = ["group " + name for name, _ in connection_groups(settings)]

    def remove():
        for job in jobs:
            run(LAUNCHCTL, "bootout", "system", str(job))
        for job in jobs:
            job.unlink()
        for _, hooks in registered():
            if hooks.cleanup:
                hooks.cleanup(root)
        remove_release(root)
        if (root / SESSIONS).exists():
            print(f"Retained session state at {root / SESSIONS}")
        for name, hooks in registered():
            if hooks.cleanup and hooks.uninstall:
                hooks.uninstall(root, settings.get(name))
        for name, hooks in reversed(list(registered(settings))):
            if hooks.uninstall and not hooks.cleanup:
                hooks.uninstall(root, settings[name])
        for path in records:
            run(DSCL, ".", "-delete", path)
        for name, _ in connection_groups(settings):
            run(DSCL, ".", "-delete", record("Groups", name))
        if groups:
            flush_group_cache()

    target = f"{root} (retains {root / STATE})" if retained else root
    return (*jobs, target, *records, *groups), remove


def uninstall(root, expected, *, apply=False):
    return _uninstall(root, expected, apply=apply, verify=installed, validate=validate_destination,
                      plan=_plan, require_root=root_required)


@command
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    uninstall(args.root, args.sha256, apply=args.apply)


if __name__ == "__main__":
    main()
