"""Manage a caller's loopback gateway in their systemd user manager."""

import argparse
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import pwd
import re
from runpy import run_path
import secrets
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
from runtime.linux.identity import absolute_path, validate_python

PORT_SETTING = "Environment=PORTICO_PORT="


class AgentError(ValueError):
    """An operational error whose message can be shown to the caller."""


@dataclass(frozen=True)
class UnitStatus:
    registered: bool
    enabled: bool
    active: bool
    running: bool


@dataclass(frozen=True)
class Status:
    service: UnitStatus
    socket: UnitStatus
    port: int
    listening: bool
    linger: str
    token: os.stat_result | None


def _command(*args):
    try:
        result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False, ""
    return result.returncode == 0, result.stdout


def systemctl(*args):
    return _command("/usr/bin/systemctl", "--user", *args)


def linger(uid):
    ok, value = _command("/usr/bin/loginctl", "show-user", str(uid), "--property=Linger", "--value")
    value = value.strip()
    return value if ok and value in {"yes", "no"} else "unknown"


def listening(port):
    try:
        with socket.create_connection((TCP_HOST, port), timeout=1):
            return True
    except OSError:
        return False


def write_atomic(path, data, *, replace=True):
    # Publish a complete private file. A hard link provides exclusive creation.
    with NamedTemporaryFile(dir=path.parent, prefix=".gateway-", delete=False) as output:
        temporary = Path(output.name)
        try:
            os.fchmod(output.fileno(), 0o600)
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
    def __init__(self, root, *, control=systemctl, probe=listening, query_linger=linger, home=None):
        uid = os.geteuid()
        if uid == 0 or os.getuid() != uid:
            raise AgentError("run as a configured deployment caller")
        root = absolute_path(str(root))
        runtime = json.loads((root / "lane-runtime.json").read_bytes())
        if not is_caller(runtime, uid) and not empty_deployment(runtime):
            raise AgentError("run as a configured deployment caller")
        label = root.name  # The Linux review requires the root basename to equal the label.
        if not re.fullmatch(r"portico-[a-z0-9][a-z0-9-]{0,22}", label):
            raise AgentError("invalid deployment label")
        self.root = root
        self.uid = uid
        self.control = control
        self.probe = probe
        self.query_linger = query_linger
        self.service = label + "-gateway.service"
        home = Path(pwd.getpwuid(uid).pw_dir) if home is None else home
        self.unit = home / ".config/systemd/user" / self.service
        self.socket_unit = self.unit.with_suffix(".socket")
        self.token = home / ".config/portico/local-token"

    def _require_control(self, command, *args):
        ok, _ = self.control(command, *args)
        if not ok:
            raise AgentError(f"systemctl --user {command} failed")

    def _unit_status(self, unit):
        ok, output = self.control("show", "--property=LoadState,UnitFileState,ActiveState,MainPID", unit)
        fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if "LoadState" not in fields or (not ok and fields["LoadState"] != "not-found"):
            raise AgentError("systemctl --user show failed")
        active = fields.get("ActiveState") == "active"
        return UnitStatus(fields["LoadState"] == "loaded", fields.get("UnitFileState") == "enabled",
                          active, active and int(fields.get("MainPID", "0")) > 1)

    def _token_directory(self, *, create=False):
        directory = self.token.parent
        if create:
            try:
                directory.mkdir(mode=0o700, parents=True)
            except FileExistsError:
                pass
            else:
                directory.chmod(0o700)
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != self.uid
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise AgentError("local token directory must be caller-owned with mode 0700")

    def _write_token(self, *, replace):
        write_atomic(self.token, (secrets.token_urlsafe(32) + "\n").encode("ascii"), replace=replace)

    def _check_token(self):
        if stat.S_IMODE(self.token.lstat().st_mode) != 0o600:
            raise AgentError("local token file must have mode 0600")
        read_local_token(self.token)

    def _unit_data(self, port):
        release = json.loads((self.root / "python-release.json").read_bytes())
        validate_python(release)
        token = str(self.token)
        if not self.token.is_absolute() or re.search(r"[\x00-\x1f\x7f]", token):
            raise AgentError("invalid local token file path")
        # Environment uses systemd quoting and expands percent specifiers.
        token_setting = json.dumps("PORTICO_LOCAL_TOKEN_FILE=" + token.replace("%", "%%"), ensure_ascii=False)
        return (
            "[Unit]\n"
            "Description=Portico loopback gateway\n"
            f"Requires={self.socket_unit.name}\n"
            f"After={self.socket_unit.name}\n"
            "\n[Service]\n"
            "Type=exec\n"
            f"ExecStart={self.root}/portico-gateway\n"
            f"{PORT_SETTING}{port}\n"
            "Environment=PORTICO_GATEWAY_SOCKET=1\n"
            f"Environment={token_setting}\n"
            "UnsetEnvironment=PORTICO_LOCAL_TOKEN\n"
            "Restart=on-failure\n"
            "RestartSec=2s\n"
            "UMask=0077\n"
            "NoNewPrivileges=yes\n"
            "RestrictAddressFamilies=AF_UNIX AF_INET\n"
            "LockPersonality=yes\n"
            "SystemCallArchitectures=native\n"
            "LimitCORE=0\n"
            "\n[Install]\n"
            "WantedBy=default.target\n"
        ).encode("utf-8")

    def _socket_data(self, port):
        return (
            "[Unit]\n"
            "Description=Portico loopback listener\n"
            "\n[Socket]\n"
            f"ListenStream={TCP_HOST}:{port}\n"
            "FileDescriptorName=gateway\n"
            "\n[Install]\n"
            "WantedBy=sockets.target\n"
        ).encode("ascii")

    def _configured_port(self):
        try:
            data = self.unit.read_text(encoding="utf-8")
        except FileNotFoundError:
            return TCP_PORT
        ports = [line.removeprefix(PORT_SETTING) for line in data.splitlines() if line.startswith(PORT_SETTING)]
        if len(ports) != 1:
            raise AgentError("gateway unit has an invalid port setting")
        return port_number(ports[0])

    def _restart(self):
        ok, _ = self.control("restart", self.service)
        if ok:
            ok, _ = self.control("is-active", self.service)
        if not ok:
            stopped, _ = self.control("stop", self.service)
            if not stopped:
                raise AgentError("gateway restart and stop failed. The previous process may still be running")
            raise AgentError("gateway restart failed. The gateway stopped and can be reinstalled")

    def _check_port(self, port):
        # Probe without sending traffic to another user's listener.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((TCP_HOST, port))
            except OSError as error:
                if error.errno != errno.EADDRINUSE:
                    raise
                if (self.socket_unit.is_file() and self._configured_port() == port
                        and self._unit_status(self.socket_unit.name).active):
                    return
                raise AgentError("gateway port already in use. Choose a different port for each caller") from None

    def install(self, port):
        port = port_number(port)
        data = self._unit_data(port)
        current_port = None
        if self.unit.is_symlink() or self.socket_unit.is_symlink():
            raise AgentError("unexpected gateway unit")
        if self.unit.exists() or self.socket_unit.exists():
            if not self.unit.is_file() or not self.socket_unit.is_file():
                raise AgentError("incomplete gateway units")
            current_port = self._configured_port()
            if (self.unit.read_bytes() != self._unit_data(current_port)
                    or self.socket_unit.read_bytes() != self._socket_data(current_port)):
                raise AgentError("unexpected gateway unit")
        self._check_port(port)
        self._token_directory(create=True)
        try:
            self._check_token()
        except FileNotFoundError:
            try:
                self._write_token(replace=False)
            except FileExistsError:
                self._check_token()
        self.unit.parent.mkdir(parents=True, exist_ok=True)
        if current_port is not None and current_port != port:
            self._require_control("stop", self.socket_unit.name, self.service)
        write_atomic(self.unit, data)
        write_atomic(self.socket_unit, self._socket_data(port))
        self._require_control("daemon-reload")
        self._require_control("enable", self.socket_unit.name, self.service)
        self._require_control("start", self.socket_unit.name)
        self._restart()

    def uninstall(self, *, remove_token=False):
        units = [path.name for path in (self.socket_unit, self.unit) if path.exists() or path.is_symlink()]
        if units:
            self._require_control("stop", *units)
            self._require_control("disable", *units)
            self.socket_unit.unlink(missing_ok=True)
            self.unit.unlink(missing_ok=True)
        self._require_control("daemon-reload")
        if remove_token:
            try:
                self._token_directory()
            except FileNotFoundError:
                return
            self.token.unlink(missing_ok=True)

    def status(self):
        service = self._unit_status(self.service)
        listener = self._unit_status(self.socket_unit.name)
        port = self._configured_port()
        try:
            self._token_directory()
            token = self.token.lstat()
        except FileNotFoundError:
            token = None
        return Status(service, listener, port, self.probe(port), self.query_linger(self.uid), token)

    def ready(self, port):
        service = self._unit_status(self.service)
        listener = self._unit_status(self.socket_unit.name)
        return (service.registered and service.enabled and service.running
                and listener.registered and listener.enabled and listener.active
                and self.unit.read_bytes() == self._unit_data(port)
                and self.socket_unit.read_bytes() == self._socket_data(port))

    def rotate_token(self):
        if (not self.unit.is_file() or not self.socket_unit.is_file()
                or not self._unit_status(self.service).registered
                or not self._unit_status(self.socket_unit.name).registered):
            raise AgentError("install the gateway agent before rotating its token")
        self._token_directory(create=True)
        self._write_token(replace=True)
        self._restart()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install").add_argument("port", nargs="?", default=TCP_PORT, type=port_number)
    commands.add_parser("uninstall").add_argument("--remove-token", action="store_true")
    commands.add_parser("status")
    commands.add_parser("rotate-token")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.exit(1, "gateway agent requires Linux\n")
    try:
        agent = GatewayAgent(SOURCE.parent)
        if args.command == "install":
            agent.install(args.port)
        elif args.command == "uninstall":
            agent.uninstall(remove_token=args.remove_token)
        elif args.command == "rotate-token":
            agent.rotate_token()
        else:
            status = agent.status()
            for name, unit in (("User service", status.service), ("User socket", status.socket)):
                print(name, "registered" if unit.registered else "unregistered",
                      "enabled" if unit.enabled else "disabled", "active" if unit.active else "inactive")
            print("Gateway process", "running" if status.service.running else "stopped")
            print(f"Loopback {TCP_HOST}:{status.port}", "listening" if status.listening else "not listening")
            print("Linger", status.linger)
            print("Local token file", agent.token)
            if status.token is None:
                print("Local token metadata missing")
            else:
                info = status.token
                print(f"Local token metadata {stat.filemode(info.st_mode)} "
                      f"mode={stat.S_IMODE(info.st_mode):04o} uid={info.st_uid} gid={info.st_gid}")
    except AgentError as error:
        parser.exit(1, f"{error}\n")
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(1, f"gateway agent {args.command} failed\n")


if __name__ == "__main__":
    main()
