"""Recording OS adapter; never touches real system state."""

from contextlib import ExitStack
import grp
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import patch
from uuid import UUID

from lanes.presets import current
from setup.linux import admin, session_deployment, verify_review
from setup.linux.settings import template
from .support import python_approval


def settings(directory, *, with_colab=False):
    value = template(extra_lanes=("colab-gpu",) if with_colab else ())
    value["presets"] = json.loads(current().encoded)
    for account in value["accounts"].values():
        if "account_id" in account:
            account["account_id"] = str(UUID(int=200))
    value["python"] = python_approval()
    value["root"] = str(directory / value["label"])
    return value


def session_settings(directory):
    value = settings(directory)
    seats = ("colab-cpu", "colab-t4", "colab-l4", "colab-a100")
    value["accounts"]["colab-gpu"] = {
        "uid": 63003, "user": "portico_colab_gpu", "credential_format": "oauth-refresh",
        "binding": {"kind": "file", "name": "colab-gpu"},
        "credential_headers": {"x-goog-user-project": "synthetic-project"},
        "seats": {seat: {"state": "disabled" if seat == "colab-l4" else "pending-verification",
                         "parameters": {}} for seat in seats},
        "sessions": {"deployment_id": str(UUID(int=101)), "subject_id": str(UUID(int=102)),
                     "seats": {seat: {"scope_id": str(UUID(int=103 + i)), "max_age_s": 120,
                                      "idle_timeout_s": 60, "create_enabled": False}
                               for i, seat in enumerate(seats)}},
    }
    value["lane_addresses"].update({"colaboratory.googleapis.com:443": ["192.0.2.100"],
                                    "oauth2.googleapis.com:443": ["192.0.2.101"]})
    return value


def colab_settings(directory, *, enabled):
    value = settings(directory, with_colab=True)
    account = value["accounts"]["colab-gpu"]
    account["credential_headers"]["x-goog-user-project"] = "synthetic-project"
    sessions = account["sessions"]
    sessions.update(deployment_id=str(UUID(int=101)), subject_id=str(UUID(int=102)))
    for number, seat in enumerate(sessions["seats"], 103):
        sessions["seats"][seat]["scope_id"] = str(UUID(int=number))
    if enabled:
        account["seats"]["colab-cpu"]["state"] = "enabled"
        sessions["seats"]["colab-cpu"]["create_enabled"] = True
    return value


class FakeSystem:
    """Keep real payload bytes/modes, simulate ownership and external commands."""

    def __init__(self, directory):
        self.directory = directory
        self.units = directory / "systemd"
        self.units.mkdir()
        self.owners = {}
        self.commands = []
        self.users, self.groups, self.active, self.enabled = set(), {}, set(), set()
        self.userdel_removes_group = False
        self.table = False
        self.fail = lambda args: False

    def run(self, *arguments):
        args = tuple(map(str, arguments))
        self.commands.append(args)
        if self.fail(args):
            raise subprocess.CalledProcessError(1, args)
        if args[0] == admin.NFT:
            if args[1:] == ("-j", "list", "tables"):
                return json.dumps({"nftables": [{"table": {"family": "inet", "name": "portico_main"}}]
                                  if self.table else []})
            if args[1:4] == ("delete", "table", "inet"):
                self.table = False
        elif args[0] == admin.SYSTEMCTL:
            if args[1] == "show":
                return "not-found\n"
            if args[1] == "enable":
                self.enabled.add(args[-1])
                self.active.add(args[-1])
                if args[-1].endswith("-nftables.service"):
                    self.table = True
            if args[1] == "start":
                self.active.update(args[2:])
            if args[1] == "stop":
                self.active.difference_update(args[2:])
                if any(arg.endswith("-nftables.service") for arg in args[2:]):
                    self.table = False
            if args[1] == "disable":
                units = tuple(unit for unit in args[2:] if unit != "--now")
                self.enabled.difference_update(units)
                if "--now" in args:
                    self.active.difference_update(units)
        elif args[0].endswith("/groupadd"):
            self.groups[args[-1]] = int(args[args.index("--gid") + 1])
        elif args[0].endswith("/useradd"):
            self.users.add(args[-1])
        elif args[0].endswith("/groupdel"):
            del self.groups[args[-1]]
        elif args[0].endswith("/userdel"):
            self.users.remove(args[-1])
            if self.userdel_removes_group:
                del self.groups[args[-1]]
        return ""

    def getgrnam(self, name):
        return grp.struct_group((name, "x", self.groups[name], []))

    def chown(self, path, uid, gid):
        self.owners[Path(path)] = uid, gid

    def write_file(self, path, data, mode, uid=0, gid=0):
        with path.open("xb") as stream:
            stream.write(data)
        path.chmod(mode)
        self.chown(path, uid, gid)

    def context(self):
        stack = ExitStack()
        resolv = self.directory / "resolv.conf"
        resolv.write_text("nameserver 192.0.2.53\n")
        stack.enter_context(patch("setup.linux.install.RESOLV_CONF", (resolv,)))
        original_stat = Path.stat

        def fake_stat(path, *args, **kwargs):
            if kwargs.get("follow_symlinks") is False:
                info = os.lstat(path)
            else:
                info = original_stat(path, *args, **kwargs)
            if path.is_relative_to(self.directory):
                values = list(info)
                values[4:6] = self.owners.get(path, (0, 0))
                return os.stat_result(values)
            return info

        for name, value in dict(UNITS=self.units, processes=lambda: (), root_required=lambda: None,
                                preflight=lambda value: Path(value["root"]), run=self.run,
                                protected=lambda *args, **kwargs: None,
                                verify_runtime=lambda value: None, verify_units=lambda files: None,
                                verify_accounts=lambda value: None, dependencies=lambda *args, **kwargs: [],
                                write_file=self.write_file).items():
            stack.enter_context(patch.object(admin, name, value))
        stack.enter_context(patch.object(os, "chown", self.chown))
        stack.enter_context(patch.object(grp, "getgrnam", self.getgrnam))
        stack.enter_context(patch.object(Path, "stat", fake_stat))
        # Python 3.14 Path.lstat calls os.lstat directly.
        stack.enter_context(patch.object(Path, "lstat", lambda path: fake_stat(path, follow_symlinks=False)))
        # System-directory operations are simulated under TemporaryDirectory.
        stack.enter_context(patch.object(session_deployment, "LOCAL_FILESYSTEMS",
                                        session_deployment.LOCAL_FILESYSTEMS | {"tmpfs", "overlay"}))
        stack.enter_context(patch.object(verify_review, "verify_live", lambda *args: None))
        return stack
