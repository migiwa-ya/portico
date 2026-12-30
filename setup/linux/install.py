"""Install an approved Linux stage as root, undoing only newly created objects."""

import argparse
from ipaddress import ip_address
import json
import os
from pathlib import Path
import stat

import adapters
from adapters.credentials import CredentialError, read_value
from setup.common.admin import BootstrapError, ProcessError, bootstrap_input
from . import admin
from .session_deployment import check_retained_root, prepare_directories, remove_release
from lanes.hooks import activation_order as section_activation
from .sections import boot_services
from .systemd import systemd_paths, unit_names
from lanes.presets import command, using
from .verify_review import MANIFEST, bundle, digest, installed, reviewed_directories, table_name


def bootstrap_files(settings, directory):
    with bootstrap_input(directory):
        admin.protected(directory, directory=True)
        info = directory.stat()
        if info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
            raise BootstrapError(f"{directory}: expected root:root 0700")
    result = {}
    for relative, spec in adapters.deployment(settings).inputs.items():
        name = Path(relative).name
        path = directory / name
        # Read via a checked FD; never print, hash, persist in review, or pass
        # bootstrap values as process arguments/environment.
        with bootstrap_input(name), admin.protected_file(path) as fd:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != 0 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o600):
                raise BootstrapError(f"{name}: expected a single-link regular file with root:root 0600")
            try:
                data, _ = read_value(fd, info, spec.maximum, spec.decode)
            except CredentialError as error:
                if error.args == ("invalid credential size",):
                    raise BootstrapError(f"{name}: expected 1 to {spec.maximum} bytes") from None
                if error.args == ("credential size changed",):
                    raise BootstrapError(f"{name}: file size changed during read") from None
                raise BootstrapError(f"{name}: invalid input format") from None
            except Exception:
                raise BootstrapError(f"{name}: cannot read or decode input") from None
        result[name] = data
    return result


def table_present(settings):
    tables = json.loads(admin.run(admin.NFT, "-j", "list", "tables"))
    return any(row.get("table", {}).get("family") == "inet"
               and row["table"].get("name") == table_name(settings) for row in tables["nftables"])


class ResolverMismatch(ValueError):
    """Only numeric nameserver addresses may appear in the CLI diagnostic."""


RESOLV_CONF = (Path("/etc/resolv.conf"), Path("/usr/etc/resolv.conf"))


def check_resolvers(settings, rules, paths=None):
    # The reviewed output distinguishes direct lanes from relay clients.
    lanes = {row["uid"] for row in settings["accounts"].values()}
    if not any(int(line.split()[2]) in lanes for line in rules.splitlines()
               if line.startswith(b"    meta skuid ") and line.endswith(b" udp dport 53 accept")):
        return
    servers = []
    for path in (RESOLV_CONF if paths is None else paths):
        try:
            lines = path.read_bytes().splitlines()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ResolverMismatch("Cannot read resolv.conf. Check nameserver access and retry.") from error
        for line in lines:
            fields = line.split()
            if len(fields) >= 2 and fields[0] == b"nameserver" and b"%" not in fields[1]:
                try:
                    servers.append(ip_address(fields[1].decode("ascii")))
                except ValueError:
                    continue
        break
    if not set(servers).intersection(map(ip_address, settings["resolvers"])):
        found = ", ".join(map(str, servers)) or "none"
        raise ResolverMismatch(f"resolv.conf nameservers ({found}) do not match resolvers. "
                               "Configure an approved nameserver in resolv.conf, include its IP "
                               "in resolvers and rebuild the stage.")


def check_stage(settings, stage):
    admin.run(admin.NFT, "--check", "-f", stage / "portico.nft")
    plan = adapters.deployment(settings)
    if plan.native:
        plan.native.preflight(stage)
    return plan


def install(stage, approved, bootstrap_dir):
    admin.root_required()
    manifest, files = bundle(stage, approved)
    raw = (stage / MANIFEST).read_bytes()
    if digest(raw) != approved:
        raise ValueError("manifest changed during verification")
    with using(manifest["settings"].get("presets")):
        return _install(stage, approved, bootstrap_dir, manifest, files, raw)


def _install(stage, approved, bootstrap_dir, manifest, files, raw):
    settings = manifest["settings"]
    root = admin.preflight(settings)
    admin.verify_units(files)
    check_resolvers(settings, files["portico.nft"][1])
    directories = reviewed_directories(manifest)
    retained = os.path.lexists(root)
    paths = systemd_paths(files)
    units = unit_names(paths)
    dropin_dirs = sorted({admin.UNITS / path.parent for path in paths if len(path.parts) > 1})
    for directory in dropin_dirs:
        if os.path.lexists(directory):
            admin.protected(directory, directory=True)
    for path in paths:
        if os.path.lexists(admin.UNITS / path):
            raise ValueError("unit target already exists")
    for unit in units:
        if admin.run(admin.SYSTEMCTL, "show", "--property=LoadState", "--value", unit).strip() != "not-found":
            raise ValueError("systemd unit name already registered")
    if table_present(settings):
        raise ValueError("nft table already exists")
    plan = check_stage(settings, stage)
    bootstrap = bootstrap_files(settings, bootstrap_dir)
    created_users, created_groups = [], []
    created_dropin_dirs, written_systemd_files = [], []
    staging_dirs = []
    boot = boot_services(settings)
    activated = False
    root_ready = False
    timers = [unit for unit in units if unit.endswith(".timer")]
    try:
        if retained:
            check_retained_root(root, directories)
            root_ready = True
        else:
            root.mkdir(mode=0o755)
            root_ready = True
            root.chmod(0o755)
        admin.create_connection_groups(settings, created_groups)
        # Create primary groups separately so failures between groupadd and
        # useradd can also be rolled back exactly.
        bridge_members = admin.bridge_members(settings)
        for name, uid in admin.accounts(settings):
            admin.run("/usr/sbin/groupadd", "--system", "--gid", str(uid), name)
            created_groups.append(name)
            groups = ["--groups", settings["bridge_group"]] if name in bridge_members else []
            admin.run("/usr/sbin/useradd", "--system", "--uid", str(uid), "--gid", str(uid),
                      "--no-create-home", "--home-dir", "/nonexistent", "--shell", admin.NOLOGIN, *groups, name)
            created_users.append(name)
        for name, (mode, data) in files.items():
            path = root / name
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            gid = admin.file_gid(settings, name, plan.configs)
            admin.write_file(path, data, mode, gid=gid)
        admin.write_file(root / MANIFEST, raw, 0o400)
        for relative, mode, gid in (("run", 0o755, 0), ("jobs", 0o711, 0), ("secrets", 0o700, 0),
                                    ("run/keys", 0o710, settings["bridge_gid"])):
            path = root / relative
            path.mkdir(mode=mode)
            path.chmod(mode)
            os.chown(path, 0, gid)
        for name, data in bootstrap.items():
            admin.write_file(root / "secrets" / name, data, 0o600)
        bootstrap.clear()
        for lane, row in admin.scratch_accounts(settings).items():
            scratch = root / "jobs" / lane
            scratch.mkdir(mode=0o700)
            scratch.chmod(0o700)
            os.chown(scratch, row["uid"], row["uid"])
        admin.prepare_shared_directories(settings, staging_dirs)
        prepare_directories(root, directories)
        # Copies have new inodes: authenticate the final bytes, modes and
        # owners; only the separately installed Python has pinned device/inode.
        if plan.native:
            plan.native.installed(settings)
        for directory in dropin_dirs:
            try:
                directory.mkdir(mode=0o755)
            except FileExistsError:
                pass
            else:
                created_dropin_dirs.append(directory)
            admin.protected(directory, directory=True)
        for path in paths:
            mode, data = files["systemd/" + path.as_posix()]
            target = admin.UNITS / path
            admin.write_file(target, data, mode)
            written_systemd_files.append(target)
        installed(root, approved, live=False)
        admin.run(admin.SYSTEMCTL, "daemon-reload")
        activated = True  # start/enable can partially succeed before reporting failure
        nft = settings["label"] + "-nftables.service"
        admin.run(admin.SYSTEMCTL, "enable", "--now", nft)
        bridge = settings["label"] + "-bridge.service"
        started_sockets = set()
        started_services = set()
        extensions = section_activation(settings)
        if extensions:
            key_sockets = (settings["label"] + "-key.socket", settings["label"] + "-control.socket")
            order = [(key_sockets, bridge), *extensions]
            for socket_unit, service_unit in order:
                for unit in socket_unit:
                    admin.run(admin.SYSTEMCTL, "enable", "--now", unit)
                    started_sockets.add(unit)
                if service_unit in boot:
                    admin.run(admin.SYSTEMCTL, "enable", "--now", service_unit)
                else:
                    admin.run(admin.SYSTEMCTL, "start", service_unit)
                started_services.add(service_unit)
        for unit in units:
            if unit.endswith(".socket") and unit not in started_sockets:
                admin.run(admin.SYSTEMCTL, "enable", "--now", unit)
        enabled = json.loads(files["enabled-lanes.json"][1])
        active_services = {bridge} | {
            settings["label"] + "-lane-" + lane + ".service" for lane in enabled}
        for unit in units:
            if unit in active_services and unit not in started_services:
                admin.run(admin.SYSTEMCTL, "start", unit)
        for timer in timers:
            admin.run(admin.SYSTEMCTL, "enable", "--now", timer)
        installed(root, approved)
    except BaseException as original:
        errors = []

        def undo(operation, *args):
            try:
                operation(*args)
            except Exception as error:
                errors.append(type(error).__name__)

        if activated:
            sockets = [unit for unit in units if unit.endswith(".socket")]
            services = [unit for unit in units if unit.endswith(".service") and not unit.endswith("-nftables.service")]
            try:
                admin.stop_services(root, settings, sockets, services, timers)
            except Exception as error:
                raise RuntimeError("rollback stopped before firewall and account removal") from error
            undo(admin.run, admin.SYSTEMCTL, "stop", settings["label"] + "-nftables.service")
            sockets.extend(boot)
            undo(admin.run, admin.SYSTEMCTL, "disable", *sockets, settings["label"] + "-nftables.service")
            try:
                if table_present(settings):
                    undo(admin.run, admin.NFT, "delete", "table", "inet", table_name(settings))
            except Exception as error:
                errors.append(type(error).__name__)
        for target in reversed(written_systemd_files):
            undo(target.unlink)
        for directory in reversed(staging_dirs):
            undo(admin.remove_empty_directory, directory)
        for directory in reversed(created_dropin_dirs):
            undo(admin.remove_empty_directory, directory)
        if written_systemd_files:
            undo(admin.run, admin.SYSTEMCTL, "daemon-reload")
        for name in reversed(created_users):
            undo(admin.run, "/usr/sbin/userdel", name)
        for name in reversed(created_groups):
            undo(admin.run, "/usr/sbin/groupdel", name)
        if root_ready:
            undo(remove_release, root)
        if errors:
            raise RuntimeError("installation failed; rollback incomplete: " + ",".join(errors)) from original
        raise


@command
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("bootstrap_dir", type=Path)
    args = parser.parse_args()
    os.umask(0o022)
    try:
        install(args.stage, args.sha256, args.bootstrap_dir)
    except ResolverMismatch as error:
        parser.exit(1, f"portico_install_failed {error}\n")
    except (BootstrapError, ProcessError) as error:
        parser.exit(1, f"{error}\n")
    except RuntimeError:
        parser.exit(1, "portico_install_failed rollback_incomplete (inspect owned resources)\n")
    except Exception:
        parser.exit(1, "portico_install_failed (no credential details logged)\n")


if __name__ == "__main__":
    main()
