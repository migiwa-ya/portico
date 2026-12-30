"""List the approved Mac deployment or remove it with --apply."""

import argparse
import grp
import json
import os
from pathlib import Path
import pwd
import subprocess

from lanes.presets import command
from setup.common.admin import CLEANUP, REMOVING, deployment_review
from setup.common.uninstall import removal_review, uninstall as _uninstall
from setup.common.verify_review import MANIFEST

from .admin import (DSCL, JOBS, LAUNCHCTL, account_identity, accounts, check_processes, processes, protected,
                    connection_groups, flush_group_cache, job_order, record,
                    root_required, run, stop_processes, validate_destination)
from .verify_review import installed
from .sections import registered
from .session_deployment import SESSIONS, STATE, clear_release_flags, remove_release, verify_directory


def _bootout(job):
    try:
        run(LAUNCHCTL, "bootout", "system", str(job))
    except subprocess.CalledProcessError:
        # A previous attempt may already have unloaded this label.
        try:
            run(LAUNCHCTL, "print", "system/" + job.stem)
        except subprocess.CalledProcessError as error:
            if error.returncode == 113:
                return
            raise
        raise


def _remaining_records(root, records, settings):
    ledger = root / "accounts.json"
    protected(ledger)
    identities = json.loads(ledger.read_bytes())
    if set(records) != identities.keys():
        raise ValueError("installed account identity mismatch")
    present = {record(kind, name) for kind in ("Users", "Groups")
               for name in run(DSCL, ".", "-list", "/" + kind).splitlines()}
    result = [path for path in records if path in present]
    if any(account_identity(path) != identities[path] for path in result):
        raise ValueError("installed account identity mismatch")
    for name, uid in accounts(settings):
        if record("Users", name) in result:
            user = pwd.getpwnam(name)
            if ((user.pw_uid, user.pw_gid, user.pw_dir, user.pw_shell) != (uid, uid, "/var/empty", "/usr/bin/false")
                    or pwd.getpwuid(uid).pw_name != name):
                raise ValueError("dedicated account configuration mismatch")
    for name, gid in (*accounts(settings), *connection_groups(settings)):
        if record("Groups", name) in result and grp.getgrnam(name).gr_gid != gid:
            raise ValueError("dedicated group identity mismatch")
    return result


def _plan(root, manifest):
    settings = manifest["settings"]
    jobs = [JOBS / Path(name).name for name in manifest["files"] if name.startswith("jobs/")]
    jobs.sort(key=job_order(settings["label"]), reverse=True)
    retained = os.path.lexists(root / STATE)
    records = [f"/{kind}/{name}" for name, _ in accounts(settings) for kind in ("Users", "Groups")]

    groups = ["group " + name for name, _ in connection_groups(settings)]
    pending = records + [record("Groups", name) for name, _ in connection_groups(settings)]
    review = deployment_review(root)
    if review.name != MANIFEST:
        for relative, policy in manifest.get("directories", {}).items():
            verify_directory(root / relative, policy)
        if review.name == REMOVING:
            pending = _remaining_records(root, pending, settings)
            jobs = [job for job in jobs if os.path.lexists(job)]

    def remove():
        if review.name != CLEANUP:
            for job in jobs:
                _bootout(job)
        if review.name == MANIFEST:
            stop_processes(settings)
        else:
            check_processes(settings, accounts(settings), processes)
        clear_release_flags(root)
        if review.name != CLEANUP:
            if review.name == MANIFEST:
                review.rename(root / REMOVING)
            unregister()
            (root / REMOVING).rename(root / CLEANUP)
        remove_release(root)
        if (root / SESSIONS).exists():
            print(f"Retained session state at {root / SESSIONS}")

    def unregister():
        for job in jobs:
            job.unlink()
        for _, hooks in registered():
            if hooks.cleanup:
                hooks.cleanup(root)
        for name, hooks in registered():
            if hooks.cleanup and hooks.uninstall:
                hooks.uninstall(root, settings.get(name))
        for name, hooks in reversed(list(registered(settings))):
            if hooks.uninstall and not hooks.cleanup:
                hooks.uninstall(root, settings[name])
        for path in pending:
            run(DSCL, ".", "-delete", path)
        if groups:
            flush_group_cache()

    target = f"{root} (retains {root / STATE})" if retained else root
    return (*jobs, target, *records, *groups), remove


def uninstall(root, expected, *, apply=False):
    def verify(path, value):
        return removal_review(path, value, installed, protected, registration="jobs/", directory=JOBS, prefix="release/")

    return _uninstall(root, expected, apply=apply, verify=verify, validate=validate_destination,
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
