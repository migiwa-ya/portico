"""List an approved installation; remove it only with --apply."""

import argparse
import grp
import os
from pathlib import Path

from lanes.hooks import shared_directories
from lanes.presets import command
from setup.common.uninstall import uninstall as _uninstall
from . import admin
from .install import table_present
from .session_deployment import STATE, remove_release
from .sections import boot_services
from .systemd import systemd_paths, unit_names
from .verify_review import installed, table_name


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

    parents = []
    directories = [path for path, _, _ in shared_directories(settings["accounts"])]
    for directory in directories:
        if any(directory.iterdir()):
            raise ValueError("staging directory must be empty")
        targets.append(f"remove empty directory {directory}")
        for parent in directory.parents[:2]:
            if parent not in parents and admin.STAGING_MARKER in os.listxattr(parent):
                parents.append(parent)
                targets.append(f"remove if empty {parent}")

    targets.extend(f"retain {root / path} uid={row['uid']} gid={row['gid']}"
                   for path, row in manifest.get("directories", {}).items())

    def remove():
        admin.stop_services(root, settings, sockets, services, timers)
        for directory in directories:
            directory.rmdir()
        for parent in parents:
            admin.remove_empty_directory(parent)
        for service in boot_services(settings):
            admin.run(admin.SYSTEMCTL, "disable", service)
        # ExecStop removes only the reviewed table. Direct delete is needed
        # if a previously inactive oneshot did not execute ExecStop.
        admin.run(admin.SYSTEMCTL, "stop", nft)
        admin.run(admin.SYSTEMCTL, "disable", *sockets, nft)
        if table_present(settings):
            admin.run(admin.NFT, "delete", "table", "inet", table_name(settings))
        for path in registered:
            path.unlink()
        for directory in dropin_dirs:
            admin.remove_empty_directory(directory)
        admin.run(admin.SYSTEMCTL, "daemon-reload")
        remove_release(root)
        if retained:
            print(f"Retained state at {root / STATE}")
        accounts = admin.accounts(settings)
        for name, _ in reversed(accounts):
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
            if grp.getgrnam(name).gr_gid != gid:
                raise ValueError("connection group identity mismatch")
            admin.run("/usr/sbin/groupdel", name)

    return targets, remove


def uninstall(root, expected, *, apply=False):
    return _uninstall(root, expected, apply=apply,
                      verify=lambda path, value: installed(path, value, live=False),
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
