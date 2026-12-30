"""Read-only deployment checks from the entry UID; output fixed status labels."""

import argparse
import json
import os
from pathlib import Path
from runpy import run_path
import socket
import stat
import subprocess
import sys

if __package__ in (None, ""):
    source = Path(__file__).resolve().parents[2]
    run_path(str(source / "runtime/common/isolated.py"))["load_packages"](source, ("portico", "lanes", "runtime", "setup"))

from setup.linux.sections import registered as registered_sections
from portico.callers import caller_seats, is_caller
from runtime.common.lane_daemon import ADMISSION_SECONDS
from runtime.linux.gateway_agent import GatewayAgent
from setup.common.postinstall_check import (
    TIMEOUT, OUTPUT_LIMIT, check as _check, check_lanes, credential_pattern, http_probe,
    key_channel_result, protected_tree,
)
from setup.linux.admin import SYSTEMCTL, UNITS
from setup.linux.session_deployment import retained_directories, verify_directories, verify_directory
from setup.linux.systemd import (KNOWN_FLUSH_UNITS, flush_units, nftables_check_units,
                                 sweep_unit_name)
from runtime.linux.sockets import reviewed_request_gid, socket_metadata, sweep_socket_path

FIXED = ("run", "run/keys", "jobs", "secrets", "review.json", "lane-bindings.json", "lane-runtime.json",
         "bridge-identity.json", "python-release.json",
         "systemd", "portico.nft", "enabled-lanes.json")
DOCKER_SOCKETS = (Path("/var/run/docker.sock"), Path("/run/docker.sock"))


def docker_denied(path):
    try:
        info = path.stat()
    except (FileNotFoundError, PermissionError):
        return True
    if not stat.S_ISSOCK(info.st_mode):
        raise OSError("expected Docker socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(TIMEOUT)
        try:
            peer.connect(str(path))
        except PermissionError:
            return True
        # A refused/hung listener does not prove access denial.
        return False


def proc_checks(runtime, *, proc=Path("/proc"), caller=os.geteuid, enabled=None, report=None):
    pattern = credential_pattern(row["credential_prefix"] for row in runtime.values()
                                 if row["credential_prefix"] is not None)
    required = {row["uid"] for lane, row in runtime.items() if enabled is None or lane in enabled}
    required |= {row["bridge_uid"] for row in runtime.values()}
    for name, hooks in registered_sections():
        if hooks.roles:
            required.update(role["uid"] for row in runtime.values() for role in row.get(name + "_roles", {}).values())
    dedicated = {row["uid"] for row in runtime.values()} | required
    denied = {"environ": 0, "cmdline": 0}
    daemon_denied = dict(denied)
    inspected = dict(denied)
    daemon_inspected = dict(denied)
    seen = set()
    clean = True
    others = True
    memory_denied = True
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            uid = entry.stat().st_uid
            if uid == caller():
                continue
            for name in ("environ", "cmdline"):
                try:
                    with (entry / name).open("rb") as stream:
                        data = stream.read(OUTPUT_LIMIT + 1)
                except PermissionError:
                    denied[name] += 1
                    if uid in dedicated:
                        daemon_denied[name] += 1
                    continue
                inspected[name] += 1
                if uid in dedicated:
                    daemon_inspected[name] += 1
                if len(data) > OUTPUT_LIMIT or pattern.search(data):
                    others = False
                    if uid in dedicated:
                        clean = False
            # An entry account able to read another UID's memory can recover
            # keys even when a short sample happens to contain no key pattern.
            try:
                descriptor = os.open(entry / "mem", os.O_RDONLY | os.O_CLOEXEC)
            except PermissionError:
                pass
            else:
                os.close(descriptor)
                memory_denied = False
            if uid in required:
                seen.add(uid)
        except (FileNotFoundError, ProcessLookupError):
            # A disappearing unrelated process is normal; missing required
            # daemons are still rejected by the required UID set below.
            continue
    if report:
        for name, count in denied.items():
            if count:
                report(f"proc-{name} SKIP (permission denied: {count}, dedicated: {daemon_denied[name]}) "
                       f"(read: {inspected[name]}, dedicated: {daemon_inspected[name]})")
    return {"proc-other-uid": others, "daemon-environment": clean and seen == required,
            "proc-memory": memory_denied}


def cli_probe(root, body):
    result = subprocess.run([str(root / "portico")],
                            input=body, capture_output=True, timeout=TIMEOUT,
                            env={"PATH": "/usr/bin:/bin"})
    return result.returncode, result.stdout, result.stderr


def unit_query(unit, *args):
    return subprocess.run([SYSTEMCTL, *args, unit], capture_output=True, text=True,
                          check=True, timeout=TIMEOUT, env={"PATH": "/usr/bin:/bin"}).stdout.strip()


def unit_property(unit, name):
    return unit_query(unit, "show", f"--property={name}", "--value")


def unit_registered(unit):
    return (unit_property(unit, "FragmentPath") == str(UNITS / unit)
            and not unit_property(unit, "DropInPaths"))


def unit_active(unit):
    return unit_registered(unit) and unit_query(unit, "is-active") == "active"


def unit_enabled_and_active(unit):
    return unit_active(unit) and unit_query(unit, "is-enabled") == "enabled"


def check_flush_order(root, report):
    # The entrance can read the approved drop-in tree but not review.json.
    try:
        configured = flush_units([path.name.removesuffix(".d") for path in (root / "systemd").iterdir()
                                  if path.name.endswith(".service.d")])
    except (OSError, ValueError):
        report("nftables-flush-units FAIL")
        return 1
    result = 0
    for unit in sorted(set(configured).union(KNOWN_FLUSH_UNITS)):
        item = unit.removesuffix(".service") + "-order"
        try:
            state = unit_property(unit, "LoadState")
            if unit not in configured and (state in ("not-found", "masked") or
                    (state == "loaded" and unit_property(unit, "UnitFileState") in
                     ("disabled", "masked", "masked-runtime"))):
                report(item + " SKIP")
                continue
            ok = (state == "loaded" and root.name + "-nftables.service" in
                  unit_property(unit, "Before").split())
        except (OSError, subprocess.SubprocessError):
            ok = False
        report(item + (" PASS" if ok else " FAIL"))
        result |= int(not ok)
    return result


def check_sections(root, runtime, report, *, access, registered):
    result = 0
    for _, hooks in registered_sections():
        if hooks.postinstall:
            result |= hooks.postinstall(root, runtime, report, access=access, registered=registered,
                                        unit_property=unit_property, unit_active=unit_active)
    return result


def check_requests(root, runtime, report, *, uid, enabled):
    groups = {os.getegid(), *os.getgroups()}
    failed = False
    for lane, row in sorted(runtime.items()):
        path = root / "run" / (lane + ".sock")
        try:
            gid = reviewed_request_gid(root, lane)
            socket_metadata(path, gid)
            ok = gid in groups
        except (OSError, ValueError):
            ok = False
        report(f"request-socket/{lane}" + (" PASS" if ok else " FAIL"))
        failed |= not ok
        if str(uid) in row["callers"]:
            continue
        # A pending-only non-session lane may have no runnable daemon.
        if "sessions" not in row and lane not in enabled:
            report(f"request-denied/{lane} SKIP")
            continue
        try:
            # An admitted peer waits for a request. Require closure well
            # before its read timeout, with our write side still open.
            closed = ok and key_channel_result(path, timeout=0.75 * ADMISSION_SECONDS) == "closed"
        except OSError:
            closed = False
        report(f"request-denied/{lane}" + (" PASS" if closed else " FAIL"))
        failed |= not closed
    return int(failed)


def check_sessions(root, runtime, report, *, cli, registered, uid):
    settings = {"accounts": runtime}
    first = next(iter(runtime.values()), {})
    for name, hooks in registered_sections():
        if hooks.directories and name + "_roles" in first:
            settings[name] = first[name + "_roles"]
    directories = retained_directories(settings)
    if not directories:
        return 0
    passed = True

    def run(label, probe):
        nonlocal passed
        try:
            ok = bool(probe())
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            ok = False
        report(label + (" PASS" if ok else " FAIL"))
        passed = passed and ok

    def ledger_ok():
        verify_directories(root, directories)
        return True

    def socket_ok(lane, uid, unit):
        socket_metadata(sweep_socket_path(root, lane), uid)
        return registered(unit)

    def list_ok(seat):
        payload = {"operation": "session.list", "model": seat, "input": {"limit": 1}}
        status, output, errors = cli(root, json.dumps(payload).encode())
        if status or errors or len(output) > OUTPUT_LIMIT:
            return False
        result = json.loads(output)
        return (isinstance(result, dict) and result.get("operation") == "session.list"
                and result.get("model") == seat and isinstance(result.get("result"), dict)
                and isinstance(result["result"].get("items"), list))

    run("session-directories", ledger_ok)
    check_lanes(root, runtime, uid, run=run, cli=cli,
                verify_directory=verify_directory, directories=directories)
    for lane, row in sorted(runtime.items()):
        if "sessions" in row:
            name = sweep_unit_name(root.name, lane)
            run(f"sweep-socket/{lane}", lambda: socket_ok(lane, row["uid"], name + ".socket"))
            run(f"sweep-service/{lane}", lambda: unit_registered(name + ".service"))
            run(f"sweep-timer/{lane}", lambda: registered(name + ".timer"))
            for seat in sorted(row["sessions"]["seats"].keys() & set(caller_seats(row, uid))):
                run(f"session.list/{seat}", lambda: list_ok(seat))
    return int(not passed)


def check(root, environment, report, *, access=os.access, caller=os.geteuid,
          probe_key=None, processes=None, docker=docker_denied, http=http_probe, cli=cli_probe,
          registered=unit_enabled_and_active):
    checks = enabled = None
    privileged = False

    def check_denial(label, denied):
        if denied is False and privileged:
            report(label + " ACK (privileged)")
            return 0
        report(label + (" PASS" if denied is True else " FAIL"))
        return int(denied is not True)

    def process_listing():
        nonlocal checks, enabled
        runtime = json.loads((root / "lane-runtime.json").read_bytes())
        enabled = json.loads((root / "enabled-lanes.json").read_bytes())
        if (not isinstance(enabled, list) or len(set(enabled)) != len(enabled)
                or not set(enabled) <= runtime.keys()):
            raise ValueError("invalid enabled lanes")
        if processes is None:
            checks = proc_checks(runtime, caller=caller, enabled=enabled, report=report)
        else:
            checks = processes(runtime)
        return b"linux-proc-checked" if all(checks[label] is True for label in (
            "proc-other-uid", "daemon-environment")) else b""

    def check_tree(path, access):
        # Include adapter configuration and native artifacts in the root write check.
        files = {entry.name for entry in path.iterdir() if entry.is_symlink() or not entry.is_dir()}
        return protected_tree(path, access, fixed=sorted(files.union(FIXED)))

    # Run common checks first; the common UID gate must also guard /proc probes.
    result = _check(root, environment, report, agent_factory=GatewayAgent,
                    tree=check_tree,
                    access=access, caller=caller, http=http, cli=cli,
                    probe_key=probe_key or (lambda path: key_channel_result(path, timeout=0.75)),
                    processes=process_listing)
    try:
        runtime = json.loads((root / "lane-runtime.json").read_bytes())
        if not isinstance(runtime, dict) or not runtime:
            return 1
        uid = caller()
        if os.getuid() != uid or uid == 0 or not is_caller(runtime, uid):
            return 1
        # is_caller guarantees at least one grant. Require agreement on every
        # granted lane, including when the caller has only a subset of seats.
        privileged = all(row["callers"][str(uid)].get("privileged") is True
                         for row in runtime.values() if str(uid) in row["callers"])
        if privileged:
            report("caller-privileged ACK")
        if checks is None:
            raise ValueError("process inspection did not complete")
        result |= check_denial("proc-memory", checks["proc-memory"])
        for label in ("proc-other-uid", "daemon-environment"):
            ok = checks[label] is True
            report(label + (" PASS" if ok else " FAIL"))
            result |= int(not ok)
    except (OSError, ValueError, KeyError, TypeError):
        report("proc-memory FAIL")
        report("proc-other-uid FAIL")
        report("daemon-environment FAIL")
        result = 1
    for path in DOCKER_SOCKETS:
        try:
            denied = docker(path)
        except OSError:
            denied = None
        result |= check_denial("docker/" + str(path), denied)
    if not result:
        service, timer = nftables_check_units(root.name)
        try:
            guard_ok = unit_registered(service) and registered(timer)
        except (OSError, subprocess.SubprocessError):
            guard_ok = False
        report("nftables-check-timer" + (" PASS" if guard_ok else " FAIL"))
        result = int(not guard_ok)
        result |= check_flush_order(root, report)
        result |= check_sections(root, runtime, report, access=access, registered=registered)
        result |= check_requests(root, runtime, report, uid=uid, enabled=enabled)
        for _, hooks in registered_sections():
            if hooks.check_access:
                result |= hooks.check_access(root, runtime, report, cli=cli, uid=uid)
        result |= check_sessions(root, runtime, report, cli=cli, registered=registered, uid=uid)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment_root", type=Path)
    args = parser.parse_args()
    return check(args.deployment_root, os.environ, print)


if __name__ == "__main__":
    raise SystemExit(main())
