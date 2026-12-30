"""Offline deployment snapshots. Review the diff after updating with
PORTICO_UPDATE_SNAPSHOTS=1 TMPDIR=$PWD/.tmp python3 -m unittest tests.test_deploy_snapshots

Replace generation, policy, Python, Git and other artifact
SHA-256 values with <sha256>. Keep synthetic certificate fingerprints.
Fixed install, request and interpreter paths, caller IDs and ports avoid
host and temporary paths. These renderers emit no timestamps.
"""
from contextlib import ExitStack
from difflib import unified_diff
import json
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

from tests import require_presets
from lanes.presets import using
from runtime.linux import gateway_agent as linux_agent
from setup.linux import verify_review as linux
from runtime.mac import gateway_agent as mac_agent
from runtime.mac.launcher import launcher
from setup.mac import verify_review as mac

HERE = Path(__file__).with_name("deploy_snapshots")


def formatted(value):
    return json.dumps(value, indent=2, sort_keys=True, default=str) + "\n"


def gateway(settings, review, files):
    root = Path(settings["root"])
    name = "bob" if "bob" in settings["callers"] else "default"
    uid = settings["callers"][name]["uid"]
    home = Path("/Users" if review is mac else "/home") / name
    module = mac_agent if review is mac else linux_agent

    def read(path):
        return files[str(path.relative_to(root))][1]

    with patch.object(Path, "read_bytes", read), patch.object(os, "getuid", return_value=uid), \
            patch.object(os, "geteuid", return_value=uid):
        agent = module.GatewayAgent(root, home=home)
        if review is mac:
            return {"LaunchAgents/" + agent.plist.name: agent._plist_data(18081).decode()}
        return {"systemd/user/" + agent.unit.name: agent._unit_data(18081).decode(),
                "systemd/user/" + agent.socket_unit.name: agent._socket_data(18081).decode()}


def seatbelts(settings, files):
    from runtime.common.paths import KEY_SOCKET
    from runtime.mac import worker_seatbelt as sandbox

    root = Path(settings["root"])
    profiles = {}
    parameters = {}
    for lane in settings["accounts"]:
        with patch.object(sandbox, "_apply") as install:
            sandbox.apply_worker_seatbelt(root / "jobs" / lane / "request", root / KEY_SOCKET, root / "state/sessions")
        install.assert_called_once()
        profiles["seatbelt/" + lane + ".sb"] = install.call_args.args[0]
        parameters[lane] = install.call_args.kwargs
    profiles["seatbelt/parameters.json"] = formatted(parameters)
    return profiles


def render(settings, review, policy, profiles):
    files = {}
    with ExitStack() as stack:
        if policy:
            policy(stack, settings, review)
        if review is mac:
            # Keep every render output, including non-code assets, without copying packaged sources.
            original = mac.render

            def collect(*args, **kwargs):
                generated, manifest = original(*args, **kwargs)
                files.update(generated)
                return generated, manifest

            stack.enter_context(patch.object(mac, "render", collect))
            approved = mac.approved_files(settings, read_input=lambda path, limit: (Path(path).stem + "\n").encode())
            directories = mac.deployment_directories(settings)
        else:
            # Includes the final nftables dependencies and units added after render_units.
            approved = files = linux.approved_files(settings)
            directories = linux.retained_directories(settings)

    # Both stages carry declarations even for presets outside this selection.
    def compare(path):
        parts = Path(path).parts
        return not (parts[-1] == "preset.json" and parts[-2] not in settings["presets"])

    files = {k: v for k, v in files.items() if compare(k)}
    approved = {k: v for k, v in approved.items() if compare(k)}
    outputs = {name: data.decode() for name, (_, data) in files.items()
               if not name.endswith("/preset.json")}
    outputs["approved-files.txt"] = "".join(name + "\n" for name in sorted(approved))
    with using(settings["presets"]):
        packages = list(linux.package_files(settings=settings) if review is linux else mac.package_files(mac.SOURCE))
    outputs["package-files.txt"] = "".join(f"{path}\n" for path, _ in sorted(packages) if compare(path))
    outputs["modes.json"] = formatted({name: oct(mode) for name, (mode, _) in approved.items()})
    outputs["directories.json"] = formatted(directories)
    outputs.update(gateway(settings, review, files))
    if review is mac:
        prefix = launcher(settings["python"]).parent.parent
        with patch.object(sys, "base_prefix", str(prefix)), patch.object(Path, "resolve", lambda path: path):
            outputs.update(profiles(settings, files))
    # modes.json also covers approved files whose contents are not captured.
    modes = {name: mode for name, (mode, _) in files.items()}
    return snapshot(outputs, modes)


def snapshot(outputs, modes):
    sections = []
    for name, data in sorted(outputs.items()):
        if name.endswith(".json"):
            data = normalize(data)
        if "\n" in name or "\r" in name or " (mode=" in name:
            raise ValueError(f"Ambiguous snapshot path: {name!r}")
        if re.search(r"^===== .* =====$", data, re.MULTILINE):
            raise ValueError(f"Snapshot header in body of {name}")
        mode = f" (mode={oct(modes[name])})" if name in modes else ""
        sections.append(f"===== {name}{mode} =====\n{data}")
    # Separate sections without normalizing the body's final newline.
    return "\n".join(sections)


def normalize(data):
    # Includes digest maps keyed by bundle ID or executable path.
    return re.sub(r'(?<!"certificate_sha256": )"[a-f0-9]{64}"', '"<sha256>"', data)


class SnapshotChecks:
    directory = HERE
    policy = None
    profiles = staticmethod(seatbelts)

    def check_snapshot(self, name, review):
        settings = json.loads((self.directory / "fixtures" / (name + ".json")).read_bytes())
        require_presets(*settings["presets"])
        actual = render(settings, review, self.policy, self.profiles)
        path = self.directory / "expected" / (name + ".txt")
        if os.environ.get("PORTICO_UPDATE_SNAPSHOTS") == "1":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(actual.encode())
            return

        expected = path.read_bytes().decode() if path.exists() else ""
        if expected != actual:
            diff = unified_diff(expected.splitlines(True), actual.splitlines(True),
                                "expected/" + path.name, "actual/" + path.name)
            self.fail("".join(diff))


class DeploySnapshots(SnapshotChecks, unittest.TestCase):
    def test_mac_api(self):
        self.check_snapshot("mac-api", mac)

    def test_mac_file(self):
        self.check_snapshot("mac-file", mac)

    def test_mac_public(self):
        self.check_snapshot("mac-public", mac)

    def test_linux_api(self):
        self.check_snapshot("linux-api", linux)

    def test_linux_file(self):
        self.check_snapshot("linux-file", linux)

    def test_linux_public(self):
        self.check_snapshot("linux-public", linux)
