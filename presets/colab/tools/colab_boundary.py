"""Check Colab UID networking with local sinks and the reviewed nftables table."""

import argparse
from contextlib import ExitStack, contextmanager
import errno
from ipaddress import ip_address, ip_network
import os
from pathlib import Path
import socket
import subprocess
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from setup.linux import admin, verify_review
from presets.colab.colab_policy import LISTEN, colab_policy

IP = "/usr/sbin/ip"
TIMEOUT = 0.5
DENIED = {errno.EACCES, errno.EPERM}


def as_uid(uid, probe):
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
            status = int(not probe())
        finally:
            os._exit(status)
    return os.waitpid(pid, 0)[1] == 0


def tcp(family, address, port, *, allowed):
    with socket.socket(family, socket.SOCK_STREAM) as peer:
        peer.settimeout(TIMEOUT)
        try:
            peer.connect((address, port))
        except TimeoutError:
            return not allowed
        except OSError as error:
            return not allowed and error.errno in DENIED
    return allowed


@contextmanager
def sink(family, protocol, address, port):
    with socket.socket(family, protocol) as listener:
        listener.settimeout(TIMEOUT)
        listener.bind((address, port))
        if protocol == socket.SOCK_STREAM:
            listener.listen(4)
        yield listener


def udp(uid, family, address, listener, *, allowed):
    def send():
        with socket.socket(family, socket.SOCK_DGRAM) as peer:
            try:
                return peer.sendto(b"\0", (address, 53)) == 1
            except OSError as error:
                return not allowed and error.errno in DENIED

    if not as_uid(uid, send):
        return False
    try:
        return listener.recv(1) == b"\0" and allowed
    except TimeoutError:
        return not allowed


def isolated(uid, fixed, rule_path, report):
    # unshare happens before creating routes, listeners or loading the table.
    os.unshare(os.CLONE_NEWNET)
    admin.run(IP, "link", "set", "lo", "up")
    cases = []
    with ExitStack() as listeners:
        for family, network in ((socket.AF_INET, "198.51.100.0/24"), (socket.AF_INET6, "2001:db8::/120")):
            subnet = ip_network(network)
            address = str(next(host for host in subnet.hosts() if host not in fixed))
            flags = ("nodad",) if family == socket.AF_INET6 else ()
            admin.run(IP, "address", "add", f"{address}/{subnet.max_prefixlen}", "dev", "lo", *flags)
            version = subnet.version
            for port, name in ((53, "dns-tcp"), (443, "other-https")):
                listeners.enter_context(sink(family, socket.SOCK_STREAM, address, port))
                cases.append((f"{name}-v{version}", lambda allowed, f=family, a=address, p=port:
                              as_uid(uid, lambda: tcp(f, a, p, allowed=allowed))))
            listener = listeners.enter_context(sink(family, socket.SOCK_DGRAM, address, 53))
            cases.append((f"dns-udp-v{version}", lambda allowed, f=family, a=address, s=listener:
                          udp(uid, f, a, s, allowed=allowed)))
        listeners.enter_context(sink(socket.AF_INET, socket.SOCK_STREAM, *LISTEN))
        controls = [report(name + "-control", lambda: probe(True)) for name, probe in cases]
        if not all(controls):
            return False
        admin.run(admin.NFT, "-f", rule_path)
        results = [report(name, lambda: probe(False)) for name, probe in cases]
        results.append(report("isolated-loopback-443", lambda: as_uid(uid, lambda:
                              tcp(socket.AF_INET, *LISTEN, allowed=True))))
        return all(results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment_root", type=Path)
    parser.add_argument("sha256")
    args = parser.parse_args()

    def report(label, check):
        ok = check()
        print(f"{label} {'PASS' if ok else 'FAIL'}", flush=True)
        return ok

    label = "installed-review"
    try:
        admin.root_required()
        manifest = verify_review.installed(args.deployment_root, args.sha256)
        settings = manifest["settings"]
        uid = settings["accounts"][colab_policy().lane]["uid"]
        if "colab_egress" not in settings:
            raise ValueError("missing reviewed proxy settings")
        fixed = {ip_address(addr) for group in settings["lane_addresses"].values() for addr in group}
        print("installed-review PASS", flush=True)
        label = "live-loopback-443"
        live = report(label, lambda: as_uid(uid, lambda: tcp(socket.AF_INET, *LISTEN, allowed=True)))
        label = "isolated-network"
        offline = isolated(uid, fixed, args.deployment_root / "portico.nft", report)
        return int(not (live and offline))
    except (OSError, ValueError, KeyError, TypeError, StopIteration, subprocess.SubprocessError):
        print(f"{label} FAIL", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
