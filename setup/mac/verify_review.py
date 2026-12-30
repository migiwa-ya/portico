"""Build and verify an independently approved Mac deployment bundle."""

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import plistlib
import grp
import pwd
import socket
import stat
import subprocess

from lanes.registration import source_snapshot
from lanes.presets import command, deployment, using
from setup.common import presets
from lanes.hooks import deploy_hooks, required_files
from setup.common import verification_failure
from setup.common.verify_review import (
    MANIFEST, build as _build, bundle as _bundle, describe, digest, inspect, inspect_installed,
    package_files as _package_files, read_review,
)
from . import sections
from .admin import (JOBS, _user_groups, account_identity, accounts, check_runner_groups, connection_groups,
                    protected, record, run, verify_callers)
from .lane_deployment import read_settings, render
from .python_release import verify
from .session_deployment import deployment_directories, verify_directory

SOURCE = Path(__file__).resolve().parents[2]
PACKAGES = ("portico", "lanes", "setup", "runtime", "presets")
MAC_FILES = {
    "__init__.py", "admin.py", "callers.py", "lane_plist.py", "postinstall_check.py",
    "python_release.py", "sections.py", "session_deployment.py",
}
RUNTIME_MAC_FILES = {
    "__init__.py", "cli_entry.py", "diagnostics.py", "gateway.py", "gateway_agent.py",
    "inference_worker.py", "lane_daemon.py", "lane_entry.py", "lane_gateway.py", "launcher.py",
    "peer.py", "session_sweep.py", "worker_auth.py", "worker_process.py", "worker_seatbelt.py",
    "worker_supervisor.py",
}
COMMON_FILES = {
    "__init__.py", "admin.py", "entries.py", "lane_deployment.py",
    "postinstall_check.py", "presets.py", "settings.py", "shapes.py", "uninstall.py",
    "verification_failure.py", "verify_review.py",
}
RUNTIME_COMMON_FILES = {
    "__init__.py", "bridge_control.py", "cli_entry.py", "deployment_shapes.py",
    "github_oidc.py", "inference_worker.py",
    "isolated.py", "lane_daemon.py", "lane_gateway.py", "limits.py", "paths.py",
    "sessions/__init__.py", "sessions/service.py", "sessions/store.py", "sessions/sweep.py",
    "worker_auth.py", "worker_process.py", "worker_supervisor.py",
}


@deployment
def approved_files(settings, read_input=None, *, compiled=None):
    presets.validate(settings, "mac")
    snapshot = source_snapshot()
    presets.check_accounts(settings, snapshot)
    generated, _ = render(**settings, snapshot=snapshot, read_input=read_input)
    files = {("jobs/" if name.endswith(".plist") else "release/") + name: value
             for name, value in generated.items()}
    payload = {path for _, hooks in sections.registered(settings) if hooks.payload for path in hooks.payload()}
    for path in sorted(payload):
        target = SOURCE / path
        if any(p.is_symlink() for p in (target, *target.parents) if p.is_relative_to(SOURCE)):
            raise ValueError("symlink in protected source payload")
        files["release/python/" + path] = (0o444, target.read_bytes())
    for name, hooks in sections.registered(settings):
        if hooks.compile_files:
            extra = hooks.compile_files(settings[name], SOURCE)
            files.update(extra)
            if compiled is not None:
                compiled.update(extra)
    files.update(presets.generated("release/python/"))
    return files


def package_files(source):
    setup_files = {f"setup/mac/{name}" for name in MAC_FILES} | {
        f"setup/common/{name}" for name in COMMON_FILES
    }
    setup_files.update(f"runtime/mac/{name}" for name in RUNTIME_MAC_FILES)
    setup_files.update(f"runtime/common/{name}" for name in RUNTIME_COMMON_FILES)
    setup_files.add("runtime/__init__.py")
    required = setup_files | set(required_files()) | presets.payload("mac")
    for _, hooks in sections.registered():
        required.update(hooks.package)
    return _package_files(source, packages=PACKAGES, setup_files=required,
                          required_files=required)


@deployment
def build(settings, binary, output, archive=None, sha256=None):
    archives = list(sections.archives(settings))
    if not archives and (archive is not None or sha256 is not None):
        reason = next((hooks.unexpected_archive for _, hooks in sections.registered() if hooks.tools),
                      "unexpected tool archive")
        raise ValueError(reason)
    if len(archives) > 1:
        raise ValueError("ambiguous tool archive")
    if archives:
        tool, = archives
        if archive is None or not archive.is_absolute() or sha256 != tool.digest:
            raise ValueError(tool.invalid)
        data = archive.read_bytes()
        tool.review(data)
    approval = _build(settings, binary, output, approved_files=approved_files, package_files=package_files(SOURCE),
                      directories=deployment_directories(settings))
    if archives:
        # The approved settings bind this stage-only input. Never install the tar itself.
        path = output / tool.path
        path.write_bytes(data)
        path.chmod(0o444)
    presets.report_omissions(settings)
    return approval


def bundle(stage, expected):
    if stage.is_symlink() or any(path.is_symlink() for path in stage.rglob("*")):
        raise ValueError("symlink in bundle")
    settings = read_review((stage / MANIFEST).read_bytes(), expected)["settings"]
    with using(settings.get("presets")):
        return _stage(stage, expected)


def _stage(stage, expected):
    def read_input(path, limit):
        with (stage / "release" / path).open("rb") as source:
            return source.read(limit + 1)

    compiled = {}

    def staged_files(settings):
        return approved_files(settings, read_input, compiled=compiled)

    manifest, files = _bundle(stage, expected, approved_files=staged_files, package_files=package_files(SOURCE))
    if manifest.get("directories", {}) != deployment_directories(manifest["settings"]):
        raise ValueError("unexpected state directory list")
    for tool in sections.archives(manifest["settings"]):
        pair = inspect(stage / tool.path, {"mode": 0o444, "sha256": tool.digest})
        tool.review(pair[1])
        files[tool.path] = pair
    # Install the locally reproduced bytes after comparison with the stage.
    files.update(compiled)
    return manifest, files


def _check_file(target, relative, row, settings):
    for name, hooks in sections.registered(settings):
        if hooks.check_file:
            hooks.check_file(target, relative, settings[name])
        if hooks.file_groups:
            gid = hooks.file_groups(settings[name]).get(relative)
            if gid is not None and target.stat().st_gid != gid:
                raise ValueError(f"invalid {hooks.reason_name or name} settings group")
    if relative == "lane-bindings.json" and row["mode"] == 0o440:
        if target.stat().st_gid != settings["bridge_uid"]:
            raise ValueError("invalid credential bindings group")


def installed(root, expected):
    protected(root / MANIFEST)
    settings = read_review((root / MANIFEST).read_bytes(), expected)["settings"]
    with using(settings.get("presets")):
        return _installed(root, expected)


def _installed(root, expected):
    manifest = inspect_installed(root, expected, directories={"jobs": JOBS},
                                 check_path=protected, check_file=_check_file)
    if any(manifest["files"].get(path) != row for path, row in describe(presets.generated("release/python/")).items()):
        raise ValueError("generated configuration differs from reviewed settings")
    directories = deployment_directories(manifest["settings"])
    if manifest.get("directories", {}) != directories:
        raise ValueError("unexpected state directory list")
    for relative, policy in directories.items():
        verify_directory(root / relative, policy)
    settings = manifest["settings"]
    for name, hooks in sections.registered(settings):
        if hooks.verify:
            hooks.verify(root, settings[name], manifest)
    for lane, worker in sections.scratch_workers(settings).items():
        verify_directory(root / "jobs" / lane, {"uid": worker["uid"], "gid": worker["uid"], "mode": 0o700})
    verify_callers(settings)
    check_runner_groups(settings)
    ledger = root / "accounts.json"
    protected(ledger)
    identities = json.loads(ledger.read_bytes())
    records = {f"/{kind}/{name}" for name, _ in accounts(manifest["settings"])
               for kind in ("Users", "Groups")}
    records.update(record("Groups", name) for name, _ in connection_groups(settings))
    if identities.keys() != records or any(account_identity(path) != guid for path, guid in identities.items()):
        raise ValueError("installed account identity mismatch")
    private = set()
    for name, hooks in sections.registered(settings):
        if hooks.private_groups:
            private.update(hooks.private_groups(settings[name]))
        elif hooks.accounts:
            private.update(row["uid"] for row in hooks.accounts(settings[name]))
    if private:
        for candidate in pwd.getpwall():
            if (set(_user_groups(candidate)) & private) - {candidate.pw_uid}:
                raise ValueError("unexpected private group member")
    for name, uid in accounts(manifest["settings"]):
        user = pwd.getpwnam(name)
        group = grp.getgrnam(name)
        if ((user.pw_uid, user.pw_gid, group.gr_gid) != (uid, uid, uid)
                or user.pw_dir != "/var/empty" or user.pw_shell != "/usr/bin/false"):
            raise ValueError(f"dedicated account configuration mismatch: {name}")
    return manifest


_BUNDLE_REASONS = {
    "packaged source differs from trusted copy",
    "caller_group and caller_group_gid required", "caller group must have a distinct identity",
    "invalid caller identity", "invalid caller privileged flag", "duplicate caller UID",
    "expected at least one lane caller",
    "invalid caller gateway", "invalid gateway port", "duplicate gateway port", "invalid gateway home",
    "invalid Mac caller fields",
    "unknown caller credential lane", "conflicting credential sources", "invalid credential shape", "oversized lane bindings",
    "generated configuration differs from reviewed settings",
    "intake socket requires a dedicated runner group",
    "invalid bridge socket path",
    "missing required source payload", "session lane requires a distinct credential item",
    "unexpected deployment file list",
}

_REASONS = {
    "caller account missing", "caller primary GID mismatch", "unmarked caller belongs to privileged group",
    "caller belongs to bridge connection group",
    "gateway account name mismatch", "gateway home mismatch",
    "caller group identity mismatch", "unexpected caller group members",
    "Python Team ID mismatch", "Python executable SHA-256 mismatch", "Python runtime identity mismatch",
    "SHA-256 mismatch",
    "bootstrap directory metadata mismatch", "bootstrap metadata mismatch", "invalid bootstrap input format",
    "dedicated account configuration mismatch", "installed account identity mismatch",
    "unexpected private group member", "invalid credential bindings group",
    "invalid Python framework executable path", "invalid approved Python release",
    "invalid launchd socket", "launchd port not listening", "invalid session directory metadata",
    "manifest SHA-256 mismatch",
    "manifest belongs to another installation", "runner UID is missing from its socket group",
    "unexpected file type or mode", "unexpected member of intake socket group",
    "unexpected session directory ACL", "unexpected state directory list", "unprotected path",
}


_COMMAND_REASONS = {
    "/bin/launchctl": "launchd job query failed",
    "/usr/bin/codesign": "code signature check failed",
    "/usr/bin/dscl": "directory service query failed",
    "/bin/ls": "filesystem ACL inspection failed",
}


def _verification_reason(error, action):
    def allowed(reason):
        if reason in _REASONS or any(reason in h.installed_reasons for _, h in sections.registered()):
            return reason
        if action == "bundle" and (reason in _BUNDLE_REASONS or
                any(reason in h.reasons for _, h in sections.registered()) or
                any(reason in h.mac_reasons for _, h in deploy_hooks())):
            return reason
        return verification_failure.INVALID_DATA

    return verification_failure.reason(error, _COMMAND_REASONS, allowed)


@contextmanager
def _quiet_stderr():
    # Child processes inherit fd 2 even when Python's sys.stderr is redirected.
    saved = os.dup(2)
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 2)
            try:
                yield
            finally:
                os.dup2(saved, 2)
    finally:
        os.close(saved)


def verify_bootstrap(root, settings):
    uid = settings["bridge_uid"]
    directory = root / "secrets"
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(parent)
        if ((info.st_uid, info.st_gid) != (uid, uid) or stat.S_IMODE(info.st_mode) != 0o700
                or len(run("/bin/ls", "-lde", str(directory)).splitlines()) != 1):
            raise ValueError("bootstrap directory metadata mismatch")
        for relative, adapter in sections.secret_inputs(settings).items():
            path = root / relative
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or (info.st_uid, info.st_gid) != (uid, uid)
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                        or not 1 <= info.st_size <= adapter.INPUT.maximum
                        or len(run("/bin/ls", "-lde", str(path)).splitlines()) != 1
                        or not os.path.samestat(info, path.lstat())):
                    raise ValueError("bootstrap metadata mismatch")
                data = stream.read(info.st_size + 1)
                if len(data) != info.st_size:
                    raise ValueError("bootstrap metadata mismatch")
                try:
                    adapter.INPUT.decode(data)
                except Exception:
                    raise ValueError("invalid bootstrap input format") from None
    finally:
        os.close(parent)


def _verify(args):
    manifest = (bundle(args.path, args.sha256)[0] if args.action == "bundle"
                else installed(args.path, args.sha256))
    if args.action == "installed":
        settings = manifest["settings"]
        verify_bootstrap(args.path, settings)
        for name, hooks in sections.registered(settings):
            if hooks.installed_check:
                hooks.installed_check(settings[name])
        sections.preflight(settings)
        verify(manifest["settings"]["python"], check_path=protected)
        run("/usr/bin/codesign", "--verify", "--strict", str(args.path / "worker-bridge"))
        for name in manifest["files"]:
            if name.startswith("jobs/"):
                job = plistlib.loads((JOBS / Path(name).name).read_bytes())
                run("/bin/launchctl", "print", "system/" + job["Label"])
                for policy in job.get("Sockets", {}).values():
                    if "SockPathName" not in policy:
                        # launchd holds a gateway's loopback port even while its process is down.
                        address = policy["SockNodeName"], int(policy["SockServiceName"])
                        try:
                            socket.create_connection(address, timeout=1).close()
                        except OSError:
                            raise ValueError("launchd port not listening") from None
                        continue
                    path = Path(policy["SockPathName"])
                    info = path.lstat()
                    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != policy["SockPathOwner"]
                            or info.st_gid != policy.get("SockPathGroup", info.st_gid)
                            or stat.S_IMODE(info.st_mode) != policy["SockPathMode"]):
                        raise ValueError(f"invalid launchd socket: {path}")


@command
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    build_parser = sub.add_parser("build")
    for key in ("settings", "binary", "output"):
        build_parser.add_argument(key, type=Path)
    build_parser.add_argument("archive", type=Path, nargs="?")
    build_parser.add_argument("sha256", nargs="?")
    for command in ("bundle", "installed"):
        child = sub.add_parser(command)
        child.add_argument("path", type=Path)
        child.add_argument("sha256")
    args = parser.parse_args()
    if args.action == "build":
        print(build(read_settings(args.settings), args.binary, args.output, args.archive, args.sha256))
        return
    try:
        with _quiet_stderr():
            _verify(args)
    except verification_failure.VERIFICATION_ERRORS as error:
        parser.exit(1, _verification_reason(error, args.action) + "\n")
    print("approved deployment verified")


if __name__ == "__main__":
    main()
