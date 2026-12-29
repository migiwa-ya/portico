"""Finish replacement from the freshly extracted, root-controlled source."""

from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

from lanes.presets import using
from setup.common.admin import BootstrapError


def contains(directory, path):
    # Also catch aliases on case-insensitive filesystems.
    return path.is_relative_to(directory) or (directory.exists() and any(
        p.exists() and directory.samefile(p) for p in (path, *path.parents)))


def overlap(left, right):
    left, right = left.resolve(), right.resolve()
    return contains(left, right) or contains(right, left)


def previous_copy(trusted, platform, root):
    if not trusted.exists():
        return None
    # A writable module or package directory would let another user run code as root.
    owner = os.geteuid()  # The standalone entry point requires root.
    for directory, folders, files in trusted.walk(on_error=raise_error):
        for name in folders + files:
            info = (directory / name).lstat()
            if (info.st_uid != owner or info.st_mode & 0o022
                    or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
                raise ValueError("unprotected trusted copy")
    commit = (trusted / "COMMIT").read_text().strip()
    if not re.fullmatch("[0-9a-f]{40}", commit) or not (trusted / "setup" / platform / "uninstall.py").is_file():
        raise ValueError("invalid trusted copy")
    record = trusted / "ROOT"
    if not record.is_file():
        raise ValueError(f"missing {record}: write the absolute path of the current deployment to this file")
    if record.read_text().strip() != str(root):
        raise ValueError("replacement destination changed")
    return commit


def raise_error(error):
    raise error


def preflight(platform, python, trusted, bootstrap, approved, archive, stage):
    if platform == "mac":
        from setup.mac import admin, install, verify_review
    else:
        from setup.linux import admin, install, verify_review
        from setup.linux.session_deployment import verify_directories

    manifest, files = verify_review.bundle(stage, approved)
    settings = manifest["settings"]
    with using(settings.get("presets")):
        root = admin.validate_destination(settings)
        if str(root) != settings["root"] or root == Path("/") or ".." in root.parts:
            raise ValueError("invalid destination")
        if overlap(trusted, root):
            raise ValueError(f"trusted copy {trusted} overlaps {root}")
        # Only the archive's location matters after the private copy has been made.
        parent = archive.parent.resolve()
        for directory in (trusted, root):
            if contains(directory.resolve(), parent):
                raise ValueError(f"{directory} overlaps {archive}")
        for path in (stage, bootstrap, python):
            if overlap(trusted, path):
                raise ValueError(f"trusted copy {trusted} overlaps {path}")
            if overlap(root, path):
                raise ValueError(f"deployment {root} overlaps {path}")
        admin.protected(root.parent)
        if not root.parent.is_dir():
            raise ValueError("invalid deployment parent")
        if os.path.lexists(root):
            admin.protected(root)
            if not root.is_dir():
                raise ValueError("invalid deployment directory")
        print(f"Checking trusted copy for {root}", flush=True)
        previous = previous_copy(trusted, platform, root)
        review = root / "review.json"
        if os.path.lexists(review):
            admin.protected(review)
            if not previous or not review.is_file():
                raise ValueError("missing trusted copy or invalid review")
        print("Checking approved Python and deployment prerequisites", flush=True)
        if platform == "mac":
            if install.verify(settings["python"], check_path=admin.protected) != python:
                raise ValueError("unexpected Python launcher")
            admin.protected(admin.JOBS)
            if os.path.lexists(root / "state"):
                install.check_retained_state(root, settings)
        else:
            if settings["python"]["executable"] != str(python):
                raise ValueError("unexpected Python executable")
            admin.verify_runtime(settings)
            admin.verify_tools(settings)
            admin.verify_units(files)
            install.check_resolvers(settings, files["portico.nft"][1])
            if root.exists():
                verify_directories(root, verify_review.reviewed_directories(manifest), allow_missing=True)
        print("Checking bootstrap inputs", flush=True)
        try:
            install.bootstrap_files(settings, bootstrap)
        except BootstrapError:
            raise
        except Exception:
            raise ValueError(f"{bootstrap}: cannot validate bootstrap inputs") from None
    return root, previous, manifest, install


def replace(platform, python, trusted, bootstrap, approved, archive, stage):
    new = Path.cwd()
    work = new.parent
    old = work / "old"

    def run(directory, module, *args):
        subprocess.run([python, "-E", "-s", "-B", "-m", f"setup.{platform}.{module}", *args],
                       cwd=directory, check=True)

    step = "3/6 verify bundle, destination, Python and key inputs"
    try:
        print(step, flush=True)
        if (new.name != "new" or work.parent != trusted.parent or not work.name.startswith(trusted.name + ".work.")
                or os.path.lexists(old) or not (new / "COMMIT").is_file()):
            raise ValueError("unexpected replacement workspace")
        root, previous, manifest, install = preflight(platform, python, trusted, bootstrap, approved, archive, stage)
        with (new / "ROOT").open("x") as record:
            print(root, file=record)
        commit = (new / "COMMIT").read_text().strip()
        review = root / "review.json"
        step = "4/6 remove current deployment"
        if review.exists():
            digest = sha256(review.read_bytes()).hexdigest()
            print(f"{step} at {root}, removing with {trusted} (commit {previous})", flush=True)
            run(trusted, "uninstall", root, digest)
            if input("Remove the deployment listed above? [y/N] ") != "y":
                raise SystemExit("!! stopped at: 4/6 not confirmed; deployment unchanged")
            run(trusted, "uninstall", root, digest, "--apply")
        if os.path.lexists(root):
            settings = manifest["settings"]
            with using(settings.get("presets")):
                policy = settings if platform == "mac" else install.reviewed_directories(manifest)
                install.check_retained_root(root, policy)
            print(f"4/6 using retained state at {root}")
        else:
            print(f"4/6 no current deployment at {root}")

        step = "5/6 install"
        print(step, flush=True)
        if previous:
            trusted.rename(old)
        try:
            new.rename(trusted)
            run(trusted, "install", stage, approved, bootstrap)
        except (OSError, subprocess.SubprocessError):
            # Keep the matching remover if installation left a manifest.
            if not os.path.lexists(review) and old.exists():
                if trusted.exists():
                    trusted.rename(new)
                old.rename(trusted)
            raise

        step = "6/6 verify installed deployment"
        print(step, flush=True)
        run(trusted, "verify_review", "installed", root, approved)
        if previous:
            shutil.rmtree(old)
        work.rmdir()
        print(f"redeployed {commit} (approval {approved})")
    except Exception as error:
        if isinstance(error, UnicodeError):
            reason = "invalid text encoding"
        elif isinstance(error, (ValueError, OSError, subprocess.CalledProcessError)):
            reason = str(error) or type(error).__name__
        else:
            reason = type(error).__name__
        raise SystemExit(f"!! stopped at: {step}\n{reason}") from None


if __name__ == "__main__":
    _, platform, python, trusted, bootstrap, approved, archive, stage = sys.argv
    replace(platform, Path(python), Path(trusted), Path(bootstrap), approved, Path(archive), Path(stage))
