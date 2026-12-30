"""Manage the loopback gateway for a configured macOS caller."""

import argparse
import errno
import json
import os
from pathlib import Path
import plistlib
import pwd
import re
from runpy import run_path
import secrets
import signal
import socket
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile

SOURCE = Path(__file__).resolve().parents[2]
if __package__ in (None, ""):
    run_path(str(SOURCE / "runtime/common/isolated.py"))["load_packages"](SOURCE)

from portico.broker import read_local_token
from portico.callers import is_caller
from lanes.presets import empty_deployment
from portico.wire import TCP_HOST, TCP_PORT


class AgentError(ValueError):
    """An operational error whose message can be shown to the caller."""


def launchctl(*args):
    try:
        result = subprocess.run(["/bin/launchctl", *args], stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def service_pid(service):
    result = subprocess.run(["/bin/launchctl", "print", service], capture_output=True,
                            timeout=30, check=True)
    match = re.search(rb"^[ \t]*pid = ([0-9]+)[ \t]*$", result.stdout, re.MULTILINE)
    if not match:
        return None
    pid = int(match[1])
    if pid <= 1:
        raise AgentError("invalid gateway pid")
    return pid


def listening(port):
    try:
        with socket.create_connection((TCP_HOST, port), timeout=1):
            return True
    except OSError:
        return False


def write_atomic(path, data, *, replace=True):
    # Publish only a complete 0600 file. A hard link provides exclusive creation.
    with NamedTemporaryFile(dir=path.parent, prefix=".gateway-", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            if replace:
                temporary.replace(path)
            else:
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def port_number(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError("invalid gateway port")
    return port


class GatewayAgent:
    def __init__(self, root, *, control=launchctl, probe=listening, home=None):
        settings = json.loads((root / "gateway-settings.json").read_bytes())
        uid = os.geteuid()
        runtime = json.loads((root / "lane-runtime.json").read_bytes())
        if uid == 0 or os.getuid() != uid or (not is_caller(runtime, uid) and not empty_deployment(runtime)):
            raise AgentError("run as a configured deployment caller")
        label = settings["label"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", label):
            raise ValueError("invalid deployment label")
        self.label = label + ".gateway"
        self.domain = f"gui/{uid}"
        self.service = f"{self.domain}/{self.label}"
        self.root = root
        self.uid = uid
        self.control = control
        self.probe = probe
        home = Path(pwd.getpwuid(uid).pw_dir) if home is None else home
        self.plist = home / "Library/LaunchAgents" / (self.label + ".plist")
        self.log = home / "Library/Logs/portico-gateway.log"
        self.token = home / ".config/portico/local-token"

        self.daemon = settings.get("daemon_gateways", {}).get(str(uid))
        if self.daemon is not None:
            self.service = "system/" + self.daemon["label"]
            self.token = Path(self.daemon["token"])
            if (home not in self.token.parents or ".." in self.token.parts
                    or home.resolve() not in self.token.resolve().parents):
                raise AgentError("gateway token must be under the caller's home")

    def _require_control(self, command, *args):
        if not self.control(command, *args):
            raise AgentError(f"launchctl {command} failed")

    def _loaded(self):
        if self.control("print", self.service):
            return True
        self._require_control("print", self.domain)
        return False

    def _new_token(self, *, replace):
        directory = self.token.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != self.uid
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise AgentError("local token directory must be caller-owned with mode 0700")
        write_atomic(self.token, (secrets.token_urlsafe(32) + "\n").encode("ascii"), replace=replace)

    def _plist_data(self, port):
        return plistlib.dumps({
            "Label": self.label,
            "ProgramArguments": [str(self.root / "portico-gateway")],
            "EnvironmentVariables": {"PORTICO_PORT": str(port), "PORTICO_LOCAL_TOKEN_FILE": str(self.token),
                                     "PORTICO_GATEWAY_SOCKET": "1"},
            "Sockets": {"Gateway": {"SockFamily": "IPv4", "SockType": "stream", "SockProtocol": "TCP",
                                    "SockNodeName": TCP_HOST, "SockServiceName": port}},
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 10,
            "Umask": 0o077,
            "StandardOutPath": str(self.log),
            "StandardErrorPath": str(self.log),
        })

    def _configured_port(self):
        with self.plist.open("rb") as source:
            return port_number(plistlib.load(source)["EnvironmentVariables"]["PORTICO_PORT"])

    def _check_port(self, port, loaded):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((TCP_HOST, port))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                if (loaded and self.plist.is_file() and self._configured_port() == port
                        and service_pid(self.service) is not None):
                    return
                raise AgentError("gateway port already in use. Choose a different port for each caller") from None

    def ensure_token(self):
        try:
            read_local_token(self.token)
        except FileNotFoundError:
            try:
                self._new_token(replace=False)
            except FileExistsError:
                read_local_token(self.token)

    def install(self, port):
        if self.daemon is not None:
            raise AgentError("gateway is managed by the deployment")
        port = port_number(port)
        data = self._plist_data(port)
        current = None
        try:
            info = self.plist.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise AgentError("unexpected gateway plist")
            current = self.plist.read_bytes()
            if current != self._plist_data(self._configured_port()):
                raise AgentError("unexpected gateway plist")
        loaded = self._loaded()
        self._check_port(port, loaded)
        self.ensure_token()
        self.plist.parent.mkdir(parents=True, exist_ok=True)
        self.log.parent.mkdir(parents=True, exist_ok=True)
        if loaded and current == data:
            self._require_control("kickstart", "-k", self.service)
            return
        if loaded:
            self._require_control("bootout", self.service)
        write_atomic(self.plist, data)
        self._require_control("bootstrap", self.domain, str(self.plist))

    def uninstall(self, *, remove_token=False):
        if self.daemon is not None:
            raise AgentError("gateway is managed by the deployment")
        if self._loaded():
            self._require_control("bootout", self.service)
        self.plist.unlink(missing_ok=True)
        if remove_token:
            self.token.unlink(missing_ok=True)

    def status(self):
        if self.daemon is not None:
            loaded = self.control("print", self.service)
            port = port_number(self.daemon["port"])
        else:
            loaded = self._loaded()
            try:
                port = self._configured_port()
            except FileNotFoundError:
                port = TCP_PORT
        return loaded, loaded and service_pid(self.service) is not None, self.probe(port)

    def ready(self, port):
        if self.daemon is not None:
            if port != port_number(self.daemon["port"]):
                return False
        elif self.plist.read_bytes() != self._plist_data(port):
            return False
        return service_pid(self.service) is not None

    def rotate_token(self):
        if self.daemon is not None:
            pid = service_pid(self.service)
            if pid is not None:
                owner = subprocess.run(["/bin/ps", "-o", "uid=", "-p", str(pid)],
                                       capture_output=True, check=True, timeout=10)
                if int(owner.stdout) != self.uid:
                    raise AgentError("gateway pid does not belong to the caller")
            self._new_token(replace=True)
            if pid is None:
                print("Token rotated. No running gateway pid found")
            else:
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    raise AgentError("Token rotated. Gateway stop failed. The old token may still work") from None
            return
        if not self._loaded():
            raise AgentError("install the gateway agent before rotating its token")
        self._new_token(replace=True)
        if not self.control("kickstart", "-k", self.service):
            # Stop the old process if launchd could not restart it.
            if not self.control("bootout", self.service):
                raise AgentError("gateway restart and stop failed. The old token may still work")
            raise AgentError("gateway restart failed. The gateway stopped and can be reinstalled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install").add_argument("--port", type=port_number, default=TCP_PORT)
    commands.add_parser("uninstall").add_argument("--remove-token", action="store_true")
    commands.add_parser("status")
    commands.add_parser("token")
    commands.add_parser("rotate-token")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.exit(1, "gateway agent requires macOS\n")
    try:
        agent = GatewayAgent(SOURCE.parent)
        if args.command == "install":
            agent.install(args.port)
        elif args.command == "uninstall":
            agent.uninstall(remove_token=args.remove_token)
        elif args.command == "token":
            agent.ensure_token()
        elif args.command == "rotate-token":
            agent.rotate_token()
        else:
            loaded, running, bound = agent.status()
            print("LaunchDaemon" if agent.daemon is not None else "LaunchAgent", "loaded" if loaded else "unloaded")
            print("Gateway process", "running" if running else "stopped")
            print("Loopback port", "listening" if bound else "not listening")
    except AgentError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # Never relay launchctl output or parsing exceptions to the terminal.
        parser.exit(1, f"gateway agent {args.command} failed\n")


if __name__ == "__main__":
    main()
