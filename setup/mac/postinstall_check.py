"""Check a Mac deployment from its configured caller account."""

import argparse
import json
import os
from pathlib import Path
import plistlib
import pwd
from runpy import run_path
import stat
import subprocess
import sys

# This file is also executed directly with -I from the protected installation.
if __package__ in (None, ""):
    source = Path(__file__).resolve().parents[2]
    run_path(str(source / "runtime/common/isolated.py"))["load_packages"](source, ("portico", "lanes", "runtime", "setup"))

from runtime.common.lane_daemon import ADMISSION_SECONDS
from runtime.mac.gateway_agent import GatewayAgent
from setup.mac.admin import JOBS, PRIVILEGED_GIDS, _user_groups
from setup.mac.sections import registered
from setup.mac.lane_plist import SOCKET_NAME
from setup.mac.session_deployment import session_directories, sweep_label, verify_directory

from portico.callers import caller_seats
from setup.common.postinstall_check import (
    INVALID_CLI, INVALID_HTTP, OUTPUT_LIMIT, TIMEOUT, check as _check, check_lanes, credential_pattern,
    http_probe, inaccessible, key_channel_result as _key_channel_result, protected_tree as _protected_tree,
)

# The bridge allows one second to read a claim after admitting a peer.
KEY_REJECTION_TIMEOUT = 0.75
FIXED = ("run", "run/keys", "jobs", "secrets", "accounts.json", "review.json", "lane-bindings.json",
         "lane-runtime.json", "gateway-settings.json", "bridge-identity.json", "python-release.json", "worker-bridge")


def process_listing():
    result = subprocess.run(
        ["/bin/ps", "-A", "-E", "-ww", "-o", "command="],
        capture_output=True, check=True, timeout=TIMEOUT, env={"LC_ALL": "C"},
    )
    return result.stdout if not result.stderr else b""


def cli_probe(root, body):
    result = subprocess.run(
        [str(root / "portico")],
        input=body, capture_output=True, timeout=TIMEOUT,
    )
    return result.returncode, result.stdout, result.stderr


def key_channel_result(path):
    return _key_channel_result(path, timeout=KEY_REJECTION_TIMEOUT)


def protected_tree(root, access):
    return (all(inaccessible(root / "secrets", mode, access) for mode in (os.R_OK, os.X_OK))
            and _protected_tree(root, access, fixed=FIXED))


def sweep_loaded(label):
    result = subprocess.run(["/bin/launchctl", "print", "system/" + label], capture_output=True,
                            timeout=TIMEOUT)
    return result.returncode == 0


def check_sessions(root, report, *, cli, loaded, uid):
    runtime = json.loads((root / "lane-runtime.json").read_bytes())
    directories = session_directories(runtime)
    if not directories:
        return 0
    label = json.loads((root / "gateway-settings.json").read_bytes())["label"]
    passed = True
    pattern = credential_pattern(row["credential_prefix"] for row in runtime.values()
                                 if row.get("credential_prefix") is not None)

    def check_one(name, probe):
        nonlocal passed
        try:
            ok = bool(probe())
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            ok = False
        report(f"{name} {'PASS' if ok else 'FAIL'}")
        passed = passed and ok

    def verify(relative, policy):
        verify_directory(root / relative, policy)
        return True

    def list_sessions(seat):
        payload = {"operation": "session.list", "model": seat, "input": {"limit": 1}}
        status, output, errors = cli(root, json.dumps(payload).encode())
        if status or errors or len(output) > OUTPUT_LIMIT or pattern.search(output):
            return False
        result = json.loads(output)
        return (result.get("operation") == "session.list" and result.get("model") == seat
                and isinstance(result.get("result", {}).get("items"), list))

    for relative, policy in directories.items():
        check_one(relative, lambda: verify(relative, policy))
    check_lanes(root, runtime, uid, run=check_one, cli=cli,
                verify_directory=verify_directory, directories=directories, pattern=pattern)
    for lane, row in sorted(runtime.items()):
        if "sessions" in row:
            check_one(f"sweep/{lane}", lambda: loaded(sweep_label(label, lane)))
            for seat in sorted(row["sessions"]["seats"].keys() & set(caller_seats(row, uid))):
                check_one(f"session.list/{seat}", lambda: list_sessions(seat))
    return int(not passed)


def _private_job(config, listener, uid, gid, label, access, loaded):
    try:
        info, sock = config.lstat(), listener.lstat()
        return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o440
              and (info.st_uid, info.st_gid) == (0, uid)
              and stat.S_ISSOCK(sock.st_mode) and stat.S_IMODE(sock.st_mode) == 0o660
              and (sock.st_uid, sock.st_gid) == (0, gid)
              and not access(config, os.R_OK) and not access(config, os.W_OK) and not access(listener, os.W_OK)
              and loaded(label))
    except (OSError, subprocess.SubprocessError):
        return False


def _probe_command(root, access, name):
    command = root / name
    try:
        info = command.lstat()
        return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o500
                and info.st_uid == 0 and not access(command, os.X_OK))
    except OSError:
        return False


def check_sections(root, gateway, report, *, access, loaded, uid=None):
    failed = 0
    # Check service workers before the shared intake workers.
    for _, hooks in reversed(list(registered())):
        if hooks.postinstall:
            failed |= hooks.postinstall(root, gateway, report, uid=uid, access=access, loaded=loaded,
                                        verify_directory=verify_directory, private_job=_private_job, probe=_probe_command)
    return failed


def request_socket_ok(path, job, owner, groups):
    gid = plistlib.loads(job.read_bytes())["Sockets"][SOCKET_NAME]["SockPathGroup"]
    info = path.lstat()
    return (stat.S_ISSOCK(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o660
            and info.st_uid == owner and info.st_gid == gid and gid in groups)


def check_requests(root, runtime, report, *, uid, label, groups):
    failed = False
    for lane, row in sorted(runtime.items()):
        path = root / "run" / (lane + ".sock")
        job = JOBS / f"{label}.{lane}.plist"
        owner = row["uid"] if "sessions" in row else 0
        try:
            ok = request_socket_ok(path, job, owner, groups)
        except (OSError, ValueError, KeyError, TypeError, plistlib.InvalidFileException):
            ok = False
        report(f"request-socket/{lane}" + (" PASS" if ok else " FAIL"))
        failed |= not ok
        if str(uid) in row["callers"]:
            continue
        # launchd holds the socket, but lane_entry exits before accepting
        # when a non-session lane has only pending seats.
        seats = row.get("seats")
        if ("sessions" not in row and seats
                and all(seat["state"] == "pending-verification" for seat in seats.values())):
            report(f"request-denied/{lane} SKIP")
            continue
        try:
            closed = ok and _key_channel_result(path, timeout=0.75 * ADMISSION_SECONDS) == "closed"
        except OSError:
            closed = False
        report(f"request-denied/{lane}" + (" PASS" if closed else " FAIL"))
        failed |= not closed
    return int(failed)


def check_caller(root, runtime, gateway, report, *, uid, loaded):
    privileged = all(row["callers"][str(uid)].get("privileged") is True
                     for row in runtime.values() if str(uid) in row["callers"])
    if privileged:
        report("caller-privileged ACK")
    try:
        groups = _user_groups(pwd.getpwuid(uid))
    except (KeyError, OSError):
        groups = None
    if groups is not None and PRIVILEGED_GIDS.isdisjoint(groups):
        report("admin-group PASS")
        result = 0
    elif groups is not None and privileged:
        report("admin-group ACK (privileged)")
        result = 0
    else:
        report("admin-group FAIL")
        result = 1
    result |= check_requests(root, runtime, report, uid=uid, label=gateway["label"], groups=groups or ())
    for _, hooks in registered():
        if hooks.check_caller:
            result |= hooks.check_caller(root, report, key_channel_result)
    daemon = gateway.get("daemon_gateways", {}).get(str(uid))
    if daemon is not None:
        try:
            ok = loaded(daemon["label"])
        except (OSError, subprocess.SubprocessError):
            ok = False
        report("gateway-daemon" + (" PASS" if ok else " FAIL"))
        result |= int(not ok)
    return result


def check(root, environment, report, *, access=os.access, caller=os.geteuid,
          probe_key=key_channel_result, processes=process_listing, http=http_probe, cli=cli_probe, loaded=sweep_loaded):
    result = _check(root, environment, report, agent_factory=GatewayAgent, tree=protected_tree, access=access, caller=caller,
                    bootstrap_paths=lambda path: json.loads((path / "gateway-settings.json").read_bytes())["bootstrap_paths"],
                    probe_key=probe_key, processes=processes, http=http, cli=cli)
    if result:
        return result
    try:
        runtime = json.loads((root / "lane-runtime.json").read_bytes())
        gateway = json.loads((root / "gateway-settings.json").read_bytes())
        result = check_caller(root, runtime, gateway, report, uid=caller(), loaded=loaded)
        result |= check_sections(root, gateway, report, uid=caller(), access=access, loaded=loaded)
        return result | check_sessions(root, report, cli=cli, loaded=loaded, uid=caller())
    except (OSError, ValueError, KeyError, TypeError):
        report("session-settings FAIL")
        return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment_root", type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin":
        print("macos FAIL")
        return 1
    return check(args.deployment_root, os.environ, print)


if __name__ == "__main__":
    raise SystemExit(main())
