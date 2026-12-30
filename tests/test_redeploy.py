"""Exercise the replacement steps without root, system services or credentials."""

from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from textwrap import indent
from unittest import TestCase


# Each synthetic release only understands its own reviewed entry path.
TOOL = """
from hashlib import sha256
from pathlib import Path
import os, sys

root = Path(os.environ["ROOT"])
review = root / "review.json"
layout = Path("layout").read_text()
entry = root / "python" / layout / os.environ["OS"] / "lane_entry.py"
approval = sha256(layout.encode()).hexdigest()
action = __spec__.name.split(".")[-1]
if action == "install":
    assert sys.argv[2] == approval
    assert (Path(sys.argv[1]) / "payload").read_bytes() == b"approved"
    if os.environ["FAIL"] == "install":
        raise SystemExit(1)
    assert not review.exists()
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(layout)
    review.write_text(layout)
else:
    assert entry.read_text() == review.read_text() == layout
    assert approval in sys.argv
    if action == "uninstall" and "--apply" in sys.argv:
        (root.parent / "stage/payload").write_bytes(b"changed")
        entry.unlink()
        review.unlink()
    if action == "verify_review" and os.environ["FAIL"] == "verify":
        raise SystemExit(1)
"""


ADMIN = """
from pathlib import Path
import os
JOBS = Path("/")
def protected(*args, **kwargs): pass
def validate_destination(settings): return Path(settings["root"])
def verify_host(settings):
    if os.environ["FAIL"] == "hash": raise ValueError()
def verify_units(files):
    if os.environ["FAIL"] == "units": raise ValueError("systemd unit verification failed")
"""

CHECKS = """
def bundle(stage, digest):
    assert (stage / "payload").read_bytes() == b"approved"
    assert stage.parent.name.startswith("trusted.work.")
    if os.environ["FAIL"] == "io": raise OSError("missing file")
    if os.environ["FAIL"] == "unicode": raise UnicodeError("decoder details")
    if os.environ["FAIL"] == "approval": raise ValueError()
    executable = "different" if os.environ["FAIL"] == "python" else os.environ["BIN"]
    return {"settings": {"root": os.environ["TARGET"], "python": {"executable": executable}}}, {"portico.nft": (0o444, b"rules")}

def check_stage(settings, stage):
    assert stage.parent.name.startswith("trusted.work.")
    assert (stage / "payload").read_bytes() == b"approved"
    if os.environ["FAIL"] == "stage_check": raise ValueError("stage check failed")

def check_resolvers(settings, rules):
    assert rules == b"rules"
    if os.environ["FAIL"] == "resolvers": raise ValueError("nameservers do not match")

def verify(record, **kwargs):
    if os.environ["FAIL"] == "hash": raise ValueError()
    return Path(record["executable"])

def bootstrap_files(settings, directory):
    assert str(directory) == os.environ["INPUTS"]
    if os.environ["FAIL"] in ("inputs", "format"):
        from setup.common.admin import BootstrapError
        value = (directory / "fixture").read_text()
        if os.environ["FAIL"] == "inputs":
            raise ValueError(value)
        raise BootstrapError("fixture: invalid input format")

def reviewed_directories(manifest): return {}
def check_retained_root(*args): pass
def check_retained_state(root, settings):
    assert (root / "state").is_dir()
    if os.environ["FAIL"] == "retained": raise ValueError("retained session identity conflict")
"""


REPO = Path(__file__).resolve().parents[1]
COMMIT = "a" * 40


class RedeployTests(TestCase):
    def release(self, platform, layout, fault):
        source = self.base / layout
        package = source / "setup" / platform
        package.mkdir(parents=True, exist_ok=True)
        (source / "layout").write_text(layout)
        (package.parent / "__init__.py").touch()
        (package / "__init__.py").touch()
        (package / "admin.py").write_text(ADMIN)
        (package / "session_deployment.py").write_text("def verify_directories(*args, **kw): pass")
        for name in ("install", "uninstall", "verify_review"):
            (package / (name + ".py")).write_text(
                "if __name__ == '__main__':\n" + indent(TOOL, "    ") +
                "else:\n" + indent("import os\nfrom pathlib import Path\n" + CHECKS, "    "))
        common = package.parent / "common"
        common.mkdir(exist_ok=True)
        (common / "__init__.py").touch()
        shutil.copyfile(REPO / "setup/common/admin.py", common / "admin.py")
        shutil.copyfile(REPO / "setup/redeploy.py", package.parent / "redeploy.py")
        lanes = source / "lanes"
        lanes.mkdir(exist_ok=True)
        (lanes / "__init__.py").touch()
        (lanes / "presets.py").write_text("from contextlib import nullcontext as using")
        archive = self.base / "fixture.tar"
        headers = {"comment": "b" * 40 if fault == "commit" else COMMIT}
        if fault in ("missing", "local"):
            headers = {}
        with tarfile.open(archive, "w", pax_headers=headers) as output:
            for child in source.iterdir():
                output.add(child, arcname=child.name)
            extra = tarfile.TarInfo("extra")
            if fault == "local":
                extra.pax_headers["comment"] = COMMIT
            if fault in ("symlink", "hardlink"):
                extra.type = tarfile.SYMTYPE if fault == "symlink" else tarfile.LNKTYPE
                extra.linkname = "layout"
            if fault == "device":
                extra.type = tarfile.CHRTYPE
            if fault == "parent":
                extra.name = "sub/../file"
            if fault == "absolute":
                extra.name = str(self.base / "escape")
            if fault == "pax":
                extra.pax_headers["path"] = "../escape"
            if fault in ("setuid", "setgid", "sticky"):
                extra.mode |= {"setuid": 0o4000, "setgid": 0o2000, "sticky": 0o1000}[fault]
            output.addfile(extra)
        return archive

    def replace(self, platform, layout, fail="", user_paths=False, rewrite=False, early=None):
        archive = self.release(platform, layout, fail)
        digest = sha256(archive.read_bytes()).hexdigest()
        if fail == "digest":
            with archive.open("ab") as f:
                f.write(b"private-archive-marker")
        if fail == "large":
            with archive.open("wb") as f:
                f.truncate(1024 ** 3)
        if fail == "fifo":
            archive = self.base / "fifo"
            os.mkfifo(archive)
        if fail == "directory":
            archive = self.base / layout
        if fail == "null":
            archive = Path("/dev/null")
        if fail == "link":
            link = self.base / "source-link"
            link.symlink_to(archive)
            archive = link
        inputs = self.base / "inputs"
        inputs.mkdir(exist_ok=True)
        (inputs / "fixture").write_text("synthetic-input-marker")
        (self.base / "stage").mkdir(exist_ok=True)
        (self.base / "stage/payload").write_bytes(b"approved")
        root = self.base / "root"
        trusted = self.base / "trusted"
        python = Path(sys.executable).resolve()
        target = self.base / "changed" if fail == "destination" else root
        if fail == "overlap":
            target = trusted / "subdir"
        env = dict(os.environ, ROOT=str(root), TARGET=str(target), BIN=str(python), INPUTS=str(inputs),
                   OS=platform, FAIL=fail)
        # Keep the real copy, hash and extraction steps.
        script = (REPO / "setup" / platform / "redeploy.sh").read_text()
        script = script.replace("$(/usr/bin/id -u)", "0")
        metadata = """
        case "$entry" in
            "$ARCHIVE"|"$STAGE") metadata="501 755" ;;
            *) metadata="0 755" ;;
        esac
"""
        script = script[:script.index("        metadata=")] + metadata + script[script.index('        [ "${metadata'):]
        script = "chown() { :; }\n" + script
        if platform == "linux" and not shutil.which("sha256sum", path="/usr/bin:/bin:/usr/sbin:/sbin"):
            script = "sha256sum() { /usr/bin/shasum -a 256; }\n" + script
        if fail == "swap":
            archive = archive.rename(self.base / "swap.tar")
            script = script.replace("    fd = os.open(", "    os.unlink(path)\n    os.mkfifo(path)\n    fd = os.open(")
        if rewrite:
            script = script.replace("DIGEST=$(", 'printf changed > "$ARCHIVE"\nDIGEST=$(')
        if fail in ("alias", "root_alias"):
            link = self.base / "link"
            link.unlink(missing_ok=True)
            link.symlink_to(trusted if fail == "alias" else root)
            archive = shutil.copyfile(archive, link / "source.tar")
        if fail == "no_root":
            (trusted / "ROOT").unlink()
        stage = self.base / "stage"
        if user_paths:
            alias = self.base / "input-parent"
            alias.symlink_to(self.base)
            archive, stage = alias / archive.name, alias / "stage"
        args = ["--python", python, "--bootstrap", inputs, "--trusted", trusted,
                COMMIT, digest, sha256(layout.encode()).hexdigest(), archive, stage]
        shell = (shutil.which("dash") or "/bin/sh") if platform == "linux" else "/bin/sh"
        result = subprocess.run([shell, "-c", script, "redeploy.sh", *args], cwd=self.base, env=env,
                                input=b"n\n" if fail == "cancel" else b"y\n", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, int(bool(fail)), (result.stdout, result.stderr))
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertNotIn(b"synthetic-input-marker", result.stdout + result.stderr)
        self.assertNotIn(b"decoder details", result.stdout + result.stderr)
        self.assertNotIn(b"private-archive-marker", result.stdout + result.stderr)
        if early:
            self.assertIn(f"stopped at: {early}/6".encode(), result.stderr)
            self.assertNotIn(f"{early + 1}/6".encode(), result.stdout)
            if fail == "digest":
                self.assertIn(b"SHA-256 mismatch", result.stderr)
        elif fail:
            step = {"cancel": 4, "install": 5, "verify": 6}.get(fail, 3)
            self.assertIn(f"stopped at: {step}/6".encode(), result.stderr)
            reason = {"destination": "replacement destination changed", "python": "unexpected Python",
                      "inputs": "cannot validate bootstrap inputs", "no_root": "ROOT: write the absolute path",
                      "alias": "overlaps", "root_alias": "overlaps", "verify": "non-zero exit", "install": "non-zero exit",
                      "format": "fixture: invalid input format", "resolvers": "nameservers do not match",
                      "io": "missing file", "retained": "identity conflict", "unicode": "invalid text encoding"}.get(fail)
            if reason:
                self.assertIn(reason.encode(), result.stderr)
        else:
            self.assertEqual((root / "review.json").read_text(), layout)
            self.assertEqual((trusted / "COMMIT").read_text(), COMMIT + "\n")
            if rewrite:
                self.assertEqual(archive.read_bytes(), b"changed")

    def test_archive_rejected_before_removal(self):
        for platform in ("mac", "linux"):
            with self.subTest(platform=platform), TemporaryDirectory() as folder:
                self.base = Path(folder).resolve()
                self.replace(platform, "setup")
                previous = self.base / "trusted.work.saved"
                previous.mkdir()
                for step, faults in (
                    (1, ("digest", "link", "directory", "fifo", "null", "large", "swap")),
                    (2, ("symlink", "hardlink", "parent", "absolute", "device", "pax", "setuid",
                         "setgid", "sticky", "commit", "missing", "local")),
                ):
                    for fault in faults:
                        with self.subTest(platform=platform, fault=fault):
                            self.replace(platform, "runtime", fault, early=step)
                            self.assertEqual((self.base / "root/review.json").read_text(), "setup")
                            self.assertEqual((self.base / "trusted/layout").read_text(), "setup")
                            self.assertFalse((self.base / "escape").exists())
                            self.assertEqual(list(self.base.glob("trusted.work.*")), [previous])
                            if fault == "swap":
                                self.assertTrue((self.base / "swap.tar").is_fifo())

    def test_only_the_copy_is_hashed_and_extracted(self):
        for platform in ("mac", "linux"):
            with self.subTest(platform=platform), TemporaryDirectory() as folder:
                self.base = Path(folder).resolve()
                self.replace(platform, "setup", rewrite=True)

    def test_stage_copy_rejects_links_special_files_and_excess_bytes(self):
        from setup.redeploy import copy_stage
        with TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "source"
            source.mkdir()
            (source / "file").write_bytes(b"1234")
            child = source / "child"
            for kind in ("symlink", "fifo", "large"):
                with self.subTest(kind=kind):
                    if kind == "symlink":
                        child.symlink_to(base)
                    elif kind == "fifo":
                        os.mkfifo(child)
                    else:
                        child.write_bytes(b"1234")
                    with self.assertRaises(ValueError):
                        copy_stage(source, base / kind, limit=7)
                    child.unlink()

    def test_private_stage_survives_input_change_during_removal(self):
        for platform in ("mac", "linux"):
            with self.subTest(platform=platform), TemporaryDirectory() as folder:
                self.base = Path(folder).resolve()
                self.replace(platform, "setup")
                self.replace(platform, "runtime")
                self.assertEqual((self.base / "stage/payload").read_bytes(), b"changed")
                self.assertFalse(list(self.base.glob("trusted.work.*")))

    def test_no_git_or_legacy_invocation(self):
        for platform in ("mac", "linux"):
            script = REPO / "setup" / platform / "redeploy.sh"
            with self.subTest(platform=platform):
                self.assertNotRegex(script.read_text(), r"\bgit\b")
            with self.subTest(platform=platform, legacy=True):
                args = ["--python", sys.executable, COMMIT, "b" * 64, "/source", "/stage"]
                result = subprocess.run(["/bin/sh", script, *args], capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(b"usage:", result.stderr)

    def test_reject_unsafe_arguments(self):
        for platform in ("mac", "linux"):
            script = REPO / "setup" / platform / "redeploy.sh"
            positional = [COMMIT, "b" * 64, "c" * 64, "/source.tar", "/stage"]
            for index, bad in ((0, "a" * 39), (0, "A" * 40), (0, "a" * 41), (1, "b" * 63),
                               (1, "g" * 64), (2, "c" * 65), (2, "C" * 64), (3, "relative")):
                args = positional.copy()
                args[index] = bad
                result = subprocess.run(["/bin/sh", script, "--python", sys.executable, *args], capture_output=True)
                self.assertIn(b"usage:", result.stderr, (index, bad))
            for bad in ("", "/", "/tmp/../etc", "relative", "/tmp/.", "//etc", "/tmp/"):
                for option in ("--python", "--trusted", "--bootstrap"):
                    args = [] if option == "--python" else ["--python", "/bin/sh"]
                    result = subprocess.run(["/bin/sh", script, *args, option, bad, *positional], capture_output=True)
                    self.assertIn(b"usage:", result.stderr, (option, bad))
            result = subprocess.run(["/bin/sh", script, *positional], capture_output=True)
            self.assertIn(b"usage:", result.stderr)

    def test_protected_paths_before_python(self):
        with TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            (base / "inputs").mkdir()
            link = base / "link"
            link.symlink_to(sys.executable)
            for platform in ("mac", "linux"):
                path = REPO / "setup" / platform / "redeploy.sh"
                script = path.read_text().replace("$(/usr/bin/id -u)", "0")
                prefix = script[:script.index("        metadata=")]
                rest = script[script.index('        [ "${metadata'):script.index("WORK=$(mktemp")]
                for metadata, python, trusted, expected in (
                    ("0 755", link, base / "trusted", "symbolic link"),
                    ("1 755", Path(sys.executable).resolve(), base / "trusted", "unprotected"),
                    ("0 775", Path(sys.executable).resolve(), base / "trusted", "unprotected"),
                    ("0 755", Path(sys.executable).resolve(), base / "source", "inside an input"),
                ):
                    args = ["--python", python, "--trusted", trusted, "--bootstrap", base / "inputs",
                            COMMIT, "b" * 64, "c" * 64, base / "source.tar", base]
                    body = prefix + f'        metadata="{metadata}"\n' + rest
                    result = subprocess.run(["/bin/sh", "-c", body, "redeploy.sh", *args], capture_output=True)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(expected.encode(), result.stderr)
                    self.assertIn(str(trusted if trusted.name == "source" else python).encode(), result.stderr)

    def test_stop_before_removal(self):
        for platform in ("mac", "linux"):
            with self.subTest(platform=platform), TemporaryDirectory() as folder:
                self.base = Path(folder).resolve()
                self.replace(platform, "setup")
                (self.base / "root/state").mkdir()
                for failure in ("approval", "stage_check", "destination", "overlap", "python", "hash", "inputs",
                                "format", "io", "unicode", "cancel", "alias", "root_alias",
                                *(("resolvers", "units") if platform == "linux" else ("retained",)), "no_root"):
                    self.replace(platform, "runtime", failure)
                    self.assertEqual((self.base / "root/review.json").read_text(), "setup")
                    self.assertEqual((self.base / "trusted/layout").read_text(), "setup")

    def test_user_owned_archive_and_stage_through_symlink(self):
        for platform in ("mac", "linux"):
            with self.subTest(platform=platform), TemporaryDirectory() as folder:
                self.base = Path(folder).resolve()
                self.replace(platform, "setup", user_paths=True)

    def test_upgrade_and_downgrade(self):
        for platform in ("mac", "linux"):
            with self.subTest(platform=platform), TemporaryDirectory() as folder:
                self.base = Path(folder).resolve()
                for layout in ("setup", "runtime", "setup"):
                    self.replace(platform, layout)
                    other = "setup" if layout == "runtime" else "runtime"
                    self.assertFalse((self.base / "root/python" / other / platform / "lane_entry.py").exists())

    def test_recover_previous_release(self):
        for platform in ("mac", "linux"):
            for failure in ("install", "verify"):
                with self.subTest(platform=platform, failure=failure), TemporaryDirectory() as folder:
                    self.base = Path(folder).resolve()
                    self.replace(platform, "setup")
                    self.replace(platform, "runtime", failure)
                    previous = self.base / "trusted" if failure == "install" else next(self.base.glob("trusted.work.*/old"))
                    self.assertEqual((previous / "layout").read_text(), "setup")
                    self.replace(platform, "setup")
