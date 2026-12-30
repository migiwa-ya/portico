"""Install an approved Portico Mac lane deployment from a verified bundle."""

import argparse
import json
import os
import stat
import subprocess
from pathlib import Path

from setup.common.admin import BootstrapError, bootstrap_input
from . import sections
from .sections import secret_inputs
from .admin import (DSCL, JOBS, LAUNCHCTL, account_identity, accounts, check_accounts_available,
                    check_runner_groups, connection_groups, create_account, create_caller_group,
                    flush_group_cache, job_order, protected, root_required, run, stop_processes, validate_destination, write_file)
from .lane_plist import KEY_SOCKET
from .python_release import verify
from lanes.presets import command, using
from .verify_review import MANIFEST, bundle, digest, installed
from .session_deployment import (check_retained_root, check_retained_state, clear_release_flags,
                                 prepare_directories, remove_release)


def bootstrap_files(settings, directory):
    if directory == Path("/var/root/portico-bootstrap"):
        directory = Path("/private/var/root/portico-bootstrap")
    with bootstrap_input(directory):
        if not directory.is_absolute() or ".." in directory.parts:
            raise BootstrapError("expected an absolute bootstrap directory without parent traversal")
        protected(directory)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
            raise BootstrapError("expected a root-owned 0700 bootstrap directory")
    files = {}
    for relative, adapter in secret_inputs(settings).items():
        name = Path(relative).name
        path = directory / name
        with bootstrap_input(name):
            info = path.lstat()
            protected(path)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
                raise BootstrapError(f"{name}: expected a root-owned 0600 regular file without symlinks")
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    raise BootstrapError(f"{name}: file changed while opening")
                data = stream.read(adapter.INPUT.maximum + 1)
        if info.st_nlink != 1:
            raise BootstrapError(f"{name}: expected exactly one hard link")
        if not 1 <= len(data) <= adapter.INPUT.maximum:
            raise BootstrapError(f"{name}: expected 1 to {adapter.INPUT.maximum} bytes")
        try:
            adapter.INPUT.decode(data)
        except Exception:
            raise BootstrapError(f"{name}: invalid input format") from None
        files[name] = data
    return files


def prepare_state(root, manifest, jobs):
    settings = manifest["settings"]
    pending = [hooks.prepare(root, settings, jobs) for _, hooks in sections.registered(settings) if hooks.prepare]
    prepare_directories(root, manifest.get("directories", {}))
    for finish in pending:
        finish()


def check_stage(settings, stage):
    sections.preflight(settings)
    run("/usr/bin/codesign", "--verify", "--strict", str(stage / "release/worker-bridge"))


def install(stage, approved, bootstrap_dir):
    root_required()
    manifest, files = bundle(stage, approved)
    raw = (stage / MANIFEST).read_bytes()
    if digest(raw) != approved:
        raise ValueError("manifest changed during verification")
    with using(manifest["settings"].get("presets")):
        return _install(stage, approved, bootstrap_dir, manifest, files, raw)


def _install(stage, approved, bootstrap_dir, manifest, files, raw):
    settings = manifest["settings"]
    root = validate_destination(settings)
    verify(settings["python"], check_path=protected)
    protected(root.parent)
    protected(JOBS)
    bootstrap = bootstrap_files(settings, bootstrap_dir)
    jobs = {JOBS / Path(name).name: pair for name, pair in files.items() if name.startswith("jobs/")}
    workers = {}
    file_groups = {}
    for name, hooks in sections.registered(settings):
        config = settings[name]
        if hooks.file_groups:
            file_groups.update(hooks.file_groups(config))
        if hooks.bindings:
            by_lane = {row["lane"]: row for row in hooks.accounts(config) if "lane" in row}
            for binding in hooks.bindings(config):
                lane = binding["lane"]
                workers[lane] = by_lane[lane]
    sections.preflight(settings)
    retained = os.path.lexists(root)
    if retained:
        check_retained_root(root, settings)
    if any(os.path.lexists(path) for path in jobs):
        raise ValueError("deployment target already exists")
    users = check_accounts_available(settings)
    check_runner_groups(settings)

    created = []
    staged_jobs = []
    loaded_jobs = []
    if not retained:
        root.mkdir(mode=0o755)
        root.chmod(0o755)
    try:
        for archive in sections.archives(settings):
            archive.review(files[archive.path][1], root)
        for name, (mode, data) in files.items():
            if name.startswith("release/"):
                path = root / name.split("/", 1)[1]
                path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
                gid = settings["bridge_uid"] if path == root / "lane-bindings.json" else 0
                relative = path.relative_to(root)
                gid = file_groups.get(str(relative), gid)
                if relative.suffix == ".json" and relative.stem in workers:
                    gid = workers[relative.stem]["uid"]
                write_file(path, data, mode, gid=gid)
        run("/usr/bin/codesign", "--verify", "--strict", str(root / "worker-bridge"))
        for name, uid in accounts(settings):
            create_account(name, uid, created)
        create_caller_group(settings, users, created)
        identities = {path: account_identity(path) for path in created}
        write_file(root / "accounts.json", json.dumps(identities).encode(), 0o444)
        write_file(root / MANIFEST, raw, 0o400)
        for name in ("run", "jobs", "secrets"):
            (root / name).mkdir(mode=0o755)
        key_directory = (root / KEY_SOCKET).parent
        key_directory.mkdir(mode=0o700)
        key_directory.chmod(0o700)
        for row in (*settings["accounts"].values(), *workers.values()):
            run("/bin/chmod", "+a", f'user:{row["user"]} allow search', str(key_directory))
        (root / "secrets").chmod(0o700)
        bridge_uid = settings["bridge_uid"]
        os.chown(root / "secrets", bridge_uid, bridge_uid)
        for name, data in bootstrap.items():
            write_file(root / "secrets" / name, data, 0o600, bridge_uid, bridge_uid)
        scratch_workers = sections.scratch_workers(settings)
        for lane, row in {**settings["accounts"], **scratch_workers}.items():
            scratch = root / "jobs" / lane
            scratch.mkdir(mode=0o700)
            os.chown(scratch, row["uid"], row["uid"])

        prepare_state(root, manifest, jobs)

        for path, (mode, data) in jobs.items():
            write_file(path, data, mode)
            staged_jobs.append(path)
        installed(root, approved)
        for path in sorted(jobs, key=job_order(settings["label"])):
            run(LAUNCHCTL, "bootstrap", "system", str(path))
            loaded_jobs.append(path)
    except BaseException:
        for path in reversed(loaded_jobs):
            run(LAUNCHCTL, "bootout", "system", str(path))
        if loaded_jobs:
            stop_processes(settings)
            clear_release_flags(root)
        for path in staged_jobs:
            path.unlink()
        for path in reversed(created):
            run(DSCL, ".", "-delete", path)
        remove_release(root)
        if any("/Groups/" + name in created for name, _ in connection_groups(settings)):
            try:
                flush_group_cache()
            except Exception:
                pass  # Preserve the original installation error.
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
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
