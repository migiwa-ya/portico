"""Exercise the replacement steps without root, system services or credentials."""

from hashlib import sha256
import os
from pathlib import Path
import shlex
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
def verify_runtime(settings):
    if os.environ["FAIL"] == "hash": raise ValueError()
def verify_tools(settings): pass
def verify_units(files):
    if os.environ["FAIL"] == "units": raise ValueError("systemd unit verification failed")
"""

CHECKS = """
def bundle(stage, digest):
    if os.environ["FAIL"] == "io": raise OSError("missing file")
    if os.environ["FAIL"] == "unicode": raise UnicodeError("decoder details")
    if os.environ["FAIL"] == "approval": raise ValueError()
    executable = "different" if os.environ["FAIL"] == "python" else os.environ["BIN"]
    return {"settings": {"root": os.environ["TARGET"], "python": {"executable": executable}}}, {"portico.nft": (0o444, b"rules")}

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


class RedeployTests(TestCase):
    def replace(self, platform, layout, fail="", user_paths=False):
        repo = Path(__file__).resolve().parents[1]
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
        shutil.copyfile(repo / "setup/common/admin.py", common / "admin.py")
        shutil.copyfile(repo / "setup/redeploy.py", package.parent / "redeploy.py")
        lanes = source / "lanes"
        lanes.mkdir(exist_ok=True)
        (lanes / "__init__.py").touch()
        (lanes / "presets.py").write_text("from contextlib import nullcontext as using")
        archive = self.base / "fixture.tar"
        with tarfile.open(archive, "w") as output:
            output.add(source, arcname=".")
        inputs = self.base / "inputs"
        inputs.mkdir(exist_ok=True)
        (inputs / "fixture").write_text("synthetic-input-marker")
        (self.base / "stage").mkdir(exist_ok=True)
        root = self.base / "root"
        trusted = self.base / "trusted"
        python = Path(sys.executable).resolve()
        target = self.base / "changed" if fail == "destination" else root
        if fail == "overlap":
            target = trusted / "subdir"
        env = dict(os.environ, ROOT=str(root), TARGET=str(target), BIN=str(python), INPUTS=str(inputs),
                   OS=platform, FAIL=fail)
        # Substitute only privileged operations, host metadata and the Git repository.
        script = (repo / "setup" / platform / "redeploy.sh").read_text()
        script = script.replace("$(/usr/bin/id -u)", "0")
        metadata = """
        case "$entry" in
            "$SOURCE"|"$STAGE") metadata="501 755" ;;
            *) metadata="0 755" ;;
        esac
"""
        script = script[:script.index("        metadata=")] + metadata + script[script.index('        [ "${metadata'):]
        script = script.replace("/usr/bin/git ", "fake_git ")
        script = script[:script.index("FULL=")] + """
fake_git() {
    [ "$1" = -c ] && [ "$2" = "safe.directory=$SOURCE" ] || exit 1
    shift 5
    if [ "$1" = rev-parse ]; then printf '%s' "$COMMIT"
    else cp ARCHIVE "$WORK/source.tar"; fi
}
chown() { :; }
""".replace("ARCHIVE", shlex.quote(str(archive))) + script[script.index("FULL="):]
        if fail in ("alias", "root_alias"):
            link = self.base / "link"
            link.unlink(missing_ok=True)
            link.symlink_to(trusted if fail == "alias" else root)
            source = link / "python" if fail == "root_alias" else link / "setup"
        if fail == "no_root":
            (trusted / "ROOT").unlink()
        stage = self.base / "stage"
        if user_paths:
            alias = self.base / "checkout-parent"
            alias.symlink_to(self.base)
            source, stage = alias / layout, alias / "stage"
        args = ["--python", python, "--bootstrap", inputs, "--trusted", trusted,
                "a" * 40, sha256(layout.encode()).hexdigest(), source, stage]
        shell = (shutil.which("dash") or "/bin/sh") if platform == "linux" else "/bin/sh"
        result = subprocess.run([shell, "-c", script, "redeploy.sh", *args], cwd=self.base, env=env,
                                input=b"n\n" if fail == "cancel" else b"y\n", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, int(bool(fail)), (result.stdout, result.stderr))
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertNotIn(b"synthetic-input-marker", result.stdout + result.stderr)
        self.assertNotIn(b"decoder details", result.stdout + result.stderr)
        if fail == "alias":
            self.assertIn(str(source).encode(), result.stderr)
            self.assertIn(str(trusted).encode(), result.stderr)
        elif fail:
            step = {"cancel": 4, "install": 5, "verify": 6}.get(fail, 3)
            self.assertIn(f"stopped at: {step}/6".encode(), result.stderr)
            reason = {"destination": "replacement destination changed", "python": "unexpected Python",
                      "inputs": "cannot validate bootstrap inputs", "no_root": "ROOT: write the absolute path",
                      "root_alias": "overlaps", "verify": "non-zero exit", "install": "non-zero exit",
                      "format": "fixture: invalid input format", "resolvers": "nameservers do not match",
                      "io": "missing file", "retained": "identity conflict", "unicode": "invalid text encoding"}.get(fail)
            if reason:
                self.assertIn(reason.encode(), result.stderr)
        else:
            self.assertEqual((root / "review.json").read_text(), layout)

    def test_reject_unsafe_arguments(self):
        for platform in ("mac", "linux"):
            script = Path(__file__).resolve().parents[1] / "setup" / platform / "redeploy.sh"
            positional = ["a" * 40, "b" * 64, "/source", "/stage"]
            for bad in ("", "/", "/tmp/../etc", "relative", "/tmp/.", "//etc", "/tmp/"):
                for option in ("--python", "--trusted", "--bootstrap"):
                    args = [] if option == "--python" else ["--python", "/bin/sh"]
                    result = subprocess.run(["/bin/sh", script, *args, option, bad, *positional], capture_output=True)
                    self.assertIn(b"usage:", result.stderr, (option, bad))
            result = subprocess.run(["/bin/sh", script, *positional], capture_output=True)
            self.assertIn(b"usage:", result.stderr)

    def test_protected_paths_before_python_or_git(self):
        with TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            (base / "inputs").mkdir()
            link = base / "link"
            link.symlink_to(sys.executable)
            for platform in ("mac", "linux"):
                path = Path(__file__).resolve().parents[1] / "setup" / platform / "redeploy.sh"
                script = path.read_text().replace("$(/usr/bin/id -u)", "0")
                prefix = script[:script.index("        metadata=")]
                rest = script[script.index('        [ "${metadata'):script.index("git_source()")]
                for metadata, python, trusted, expected in (
                    ("0 755", link, base / "trusted", "symbolic link"),
                    ("1 755", Path(sys.executable).resolve(), base / "trusted", "unprotected"),
                    ("0 775", Path(sys.executable).resolve(), base / "trusted", "unprotected"),
                    ("0 755", Path(sys.executable).resolve(), base / "source", "inside an input"),
                ):
                    args = ["--python", python, "--trusted", trusted, "--bootstrap", base / "inputs",
                            "a" * 40, "b" * 64, base, base]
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
                for failure in ("approval", "destination", "overlap", "python", "hash", "inputs",
                                "format", "io", "unicode", "cancel", "alias", "root_alias",
                                *(("resolvers", "units") if platform == "linux" else ("retained",)), "no_root"):
                    self.replace(platform, "runtime", failure)
                    self.assertEqual((self.base / "root/review.json").read_text(), "setup")
                    self.assertEqual((self.base / "trusted/layout").read_text(), "setup")

    def test_user_owned_source_and_stage_through_symlink(self):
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
