"""List an approved installation; remove it only with --apply."""

import argparse
import grp
import os
from pathlib import Path

from lanes.hooks import shared_directories
from lanes.presets import command
from setup.common.admin import CLEANUP, REMOVING, deployment_review
from setup.common.uninstall import removal_review, uninstall as _uninstall
from setup.common.verify_review import MANIFEST
from . import admin
from .install import table_present
from .session_deployment import STATE, remove_release, verify_directories
from .sections import boot_services
from .systemd import systemd_paths, unit_names
from .verify_review import installed, reviewed_directories, table_name


def plan(root, manifest):
    settings = manifest["settings"]
    paths = systemd_paths(manifest["files"])
    units = unit_names(paths)
    registered = [admin.UNITS / path for path in paths]
    dropin_dirs = sorted({admin.UNITS / path.parent for path in paths if len(path.parts) > 1})
    nft = settings["label"] + "-nftables.service"
    sockets = [unit for unit in units if unit.endswith(".socket")]
    services = [unit for unit in units if unit.endswith(".service") and unit != nft]
    timers = [unit for unit in units if unit.endswith(".timer")]
    retained = os.path.lexists(root / STATE)
    destination = f"{root} (retains {root / STATE})" if retained else root
    targets = [*registered, destination,
               *("user " + name for name, _ in admin.accounts(settings)),
               *("group " + name for name, _ in admin.accounts(settings)),
               *("group " + name for name, _ in admin.connection_groups(settings)),
               "nft inet " + table_name(settings)]

    review = deployment_review(root)
    missing_users, missing_groups = set(), set()
    if review.name != MANIFEST:
        verify_directories(root, reviewed_directories(manifest))
        if review.name == REMOVING:
            missing_users, missing_groups = admin.verify_accounts(settings, removing=True)
    parents = []
    directories = []
    for directory, owner, gid in shared_directories(settings["accounts"]):
        if review.name == CLEANUP:
            continue
        if os.path.lexists(directory):
            if review.name == REMOVING:
                admin._prepare_directory(directory, admin.settings_callers(settings)[owner]["uid"], gid, None)
            if any(directory.iterdir()):
                raise ValueError("staging directory must be empty")
            directories.append(directory)
            targets.append(f"remove empty directory {directory}")
        for parent in directory.parents[:2]:
            if parent not in parents and os.path.lexists(parent):
                admin.protected(parent, directory=True)
                if admin.STAGING_MARKER not in os.listxattr(parent):
                    continue
                parents.append(parent)
                targets.append(f"remove if empty {parent}")

    targets.extend(f"retain {root / path} uid={row['uid']} gid={row['gid']}"
                   for path, row in manifest.get("directories", {}).items())

    def stop():
        admin.stop_services(root, settings, sockets, services, timers)
        for service in boot_services(settings):
            admin.run(admin.SYSTEMCTL, "disable", service)
        # ExecStop removes only the reviewed table. Direct delete is needed
        # if a previously inactive oneshot did not execute ExecStop.
        admin.run(admin.SYSTEMCTL, "stop", nft)
        admin.run(admin.SYSTEMCTL, "disable", *sockets, nft)
        if table_present(settings):
            admin.run(admin.NFT, "delete", "table", "inet", table_name(settings))

    def unregister():
        for directory in directories:
            directory.rmdir()
        for parent in parents:
            admin.remove_empty_directory(parent)
        for path in registered:
            path.unlink(missing_ok=review.name == REMOVING)
        for directory in dropin_dirs:
            admin.remove_empty_directory(directory)
        admin.run(admin.SYSTEMCTL, "daemon-reload")
        accounts = admin.accounts(settings)
        for name, _ in reversed(accounts):
            if name not in missing_users:
                admin.run("/usr/sbin/userdel", name)
        for name, gid in reversed(accounts):
            # With USERGROUPS_ENAB, userdel can also remove the primary group.
            try:
                group = grp.getgrnam(name)
            except KeyError:
                continue
            if group.gr_gid != gid:
                raise ValueError(f"primary group GID mismatch: {name} ({group.gr_gid}, expected {gid})")
            admin.run("/usr/sbin/groupdel", name)
        for name, gid in reversed(list(admin.connection_groups(settings))):
            if name in missing_groups:
                continue
            if grp.getgrnam(name).gr_gid != gid:
                raise ValueError("connection group identity mismatch")
            admin.run("/usr/sbin/groupdel", name)

    def remove():
        if review.name == MANIFEST:
            stop()
            review.rename(root / REMOVING)
        else:
            admin.check_processes(settings, admin.accounts(settings), admin.processes)
        if review.name != CLEANUP:
            unregister()
            (root / REMOVING).rename(root / CLEANUP)
        remove_release(root)
        if retained:
            print(f"Retained state at {root / STATE}")

    return targets, remove


def uninstall(root, expected, *, apply=False):
    def verify(path, value):
        return removal_review(path, value, lambda p, v: installed(p, v, live=False), admin.protected,
                              registration="systemd/", directory=admin.UNITS)

    return _uninstall(root, expected, apply=apply, verify=verify,
                      validate=admin.validate_destination, plan=plan, require_root=admin.root_required)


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
