"""Offline checks for preset selection and the installed payload."""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lanes import discovery, presets, source
from lanes.registration import source_snapshot
from portico.broker import Config
from runtime.common import cli_entry, lane_gateway
from setup.linux import verify_review as linux
from setup.mac import verify_review as mac
from setup.linux.nftables import scoped_authorities
from tests import require_presets
from tests.test_deploy_snapshots import HERE


def fixture(platform, remove=None, *, only=None):
    settings = json.loads((HERE / "fixtures" / (platform + "-file.json")).read_bytes())
    require_presets(*settings["presets"])
    if platform == "mac" and only == "openai_image":
        from setup.mac.tests.test_lane_deployment import image_settings
        settings = image_settings()
    elif only == "colab":
        full = json.loads((HERE / "fixtures" / (platform + "-public.json")).read_bytes())
        settings["accounts"] = full["accounts"]
        settings["callers"]["default"]["sessions"] = {"max_active": 2}
        if platform == "linux":
            settings["lane_addresses"] = full["lane_addresses"]
            settings["colab_egress"] = full["colab_egress"]
    return restrict(settings, platform, remove, only)


def restrict(settings, platform, remove, only):
    if only:
        settings["presets"] = {only: settings["presets"][only]}
    elif remove == "*":
        settings["presets"].clear()
    elif remove:
        del settings["presets"][remove]
    with presets.using(settings["presets"]):
        snapshot = source_snapshot()
    lanes = {seat.preset.id for seat in snapshot.seats.values()}
    accounts = settings["accounts"]
    for lane in accounts.keys() - lanes:
        del accounts[lane]
    for caller in settings.get("callers", {}).values():
        if caller.get("credentials", {}).keys() - lanes:
            del caller["credentials"]
    if platform == "linux":
        hosts = {host for s in snapshot.seats.values() if s.preset.id in accounts
                 for host in scoped_authorities(s.preset.id, snapshot.bindings[s.preset.binding].egress)}
        settings["lane_addresses"] = {k: v for k, v in settings["lane_addresses"].items() if k in hosts}
    return settings


def stage_bundle(root, platform, settings):
    stage = root / "stage"
    if platform == "mac":
        binary = root / "bridge"
        binary.write_bytes(b"fixture")
        approval = mac.build(settings, binary, stage)
        release = stage / "release"
        mac.bundle(stage, approval)
    else:
        release = stage
        approval = linux.build(settings, None, None, stage)
        linux.bundle(stage, approval)
    return release


class SelectionTests(TestCase):
    def test_missing_unknown_and_injected_fields(self):
        for os, review in (("mac", mac), ("linux", linux)):
            data = fixture(os)
            del data["presets"]
            with self.assertRaises(ValueError):
                review.approved_files(data)
            for value in (None, [], {"unknown": {}}, {"github": []}, {"github": {"module": "lanes.source"}},
                          {"github": {"lanes": {"github-repo-ops": "other"}}}):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    review.approved_files(dict(data, presets=value))

    def test_one_unowned_grant_or_section(self):
        for os, review in (("mac", mac), ("linux", linux)):
            data = fixture(os, "gemini")
            review.approved_files(data)
            for path, key, value in (
                    ([], "unknown_section", {}),
                    (["accounts"], "gemini-api", fixture(os)["accounts"]["gemini-api"]),
                    (["callers", "default"], "seats", ["unknown"]),
                    (["callers", "default"], "credentials", {"gemini-api": {"item": "alternate"}})):
                invalid = deepcopy(data)
                target = invalid
                for part in path:
                    target = target[part]
                target[key] = value
                with self.subTest(os=os, key=key), self.assertRaises(ValueError):
                    review.approved_files(invalid)

    def test_unowned_account_names_the_lane(self):
        for os, review in (("mac", mac), ("linux", linux)):
            data = fixture(os)
            del data["presets"]["jev"]
            with self.subTest(os=os), self.assertRaisesRegex(ValueError, "accounts: jev-api$"):
                review.approved_files(data)

    def test_unknown_account_is_named_in_error(self):
        for os, review in (("mac", mac), ("linux", linux)):
            data = fixture(os)
            accounts = data["accounts"]
            accounts["unknown-api"] = accounts.pop("openai-api")
            with self.subTest(os=os), self.assertRaisesRegex(ValueError, "accounts: unknown-api$"):
                review.approved_files(data)

    def test_unknown_names_are_rejected(self):
        for review in (mac, linux):
            with self.assertRaisesRegex(ValueError, "unknown preset"):
                review.approved_files({"presets": {"unknown": {}}})
        data = fixture("mac")
        data["unknown"] = {}
        with self.assertRaisesRegex(ValueError, "invalid Mac caller fields"):
            mac.approved_files(data)

    def test_empty_entry_points(self):
        with presets.using({}), TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "lane-runtime.json").write_bytes(b"{}")
            def serve(**kw):
                service = kw["service_factory"](Config("synthetic-local-token"))
                self.assertEqual(json.loads(service.models().body)["data"], [])
                return 0
            with patch("portico.broker.main", side_effect=serve):
                self.assertEqual(lane_gateway.gateway(base, socket_path=self.fail, lane_owners=self.fail,
                                                     build_service=lambda *a, **kw: lane_gateway.build_lane_service(
                                                         *a, **kw, exchange=self.fail)), 0)
            result = cli_entry.invoke(base, dict(operation=discovery.LIST, model="portico", input={}), None,
                                      socket_path=self.fail, lane_owners=self.fail, exchange=self.fail)
            self.assertEqual(result.result, {"seats": []})

    def test_each_omission(self):
        for os in ("mac", "linux"):
            baseline = None
            for name in (None, "*", *fixture(os)["presets"]):
                with self.subTest(platform=os, remove=name), TemporaryDirectory() as folder:
                    data = fixture(os, name)
                    release = stage_bundle(Path(folder), os, data)
                    python = release / "python"
                    runtime = json.loads((release / "lane-runtime.json").read_bytes())
                    bindings = json.loads((release / "lane-bindings.json").read_bytes())
                    units = {str(path.relative_to(folder)): path.read_bytes()
                             for path in Path(folder).rglob("*")
                             if path.suffix in (".plist", ".service", ".socket", ".timer")
                             and not path.name.endswith("-bridge.service")}
                    if baseline is None:
                        baseline, original, jobs = runtime, bindings, units
                    self.assertEqual(bindings, [b for b in original if b["lane"] in data["accounts"]])
                    for path, contents in units.items():
                        self.assertEqual(contents, jobs[path])
                    self.assertEqual(runtime, {k: v for k, v in baseline.items() if k in data["accounts"]})
                    self.assertEqual(json.loads((python / presets.ENABLED).read_bytes()), data["presets"])
                    if name == "*":
                        self.assertFalse(list((python / "lanes").rglob("*.json")))
                        self.assertFalse((python / "presets/jev/codec.py").exists())
                    self.check_payload(python, os, data["presets"])

    def test_single_chat_lane_from_template(self):
        from contextlib import redirect_stderr
        from io import StringIO
        from lanes.registration import configured_snapshot
        from setup.linux.settings import template as linux_template
        from setup.mac.settings import template as mac_template
        from setup.mac.tests.test_lane_deployment import PYTHON

        require_presets("openai_compatible", "gemini")
        with presets.using({"openai_compatible": {}, "gemini": {}}):
            source = source_snapshot()
            for os, review in (("mac", mac), ("linux", linux)):
                for lane in ("openai-api", "gemini-api", "opencode-go-api"):
                    with self.subTest(os=os, lane=lane), TemporaryDirectory() as folder:
                        data = dict(mac_template({}), python=PYTHON) if os == "mac" else linux_template()
                        data["accounts"] = {lane: data["accounts"][lane]}
                        data["accounts"][lane]["prefix"] = "example-"
                        with redirect_stderr(StringIO()) as output:
                            release = stage_bundle(Path(folder), os, data)
                        runtime = json.loads((release / "lane-runtime.json").read_bytes())
                        self.assertEqual(set(runtime), {lane})
                        uid = data["callers"]["default"]["uid"]
                        snapshot = configured_snapshot(source, runtime)
                        seats = {s.id for s in source.enabled.values() if s.preset.id == lane}
                        self.assertEqual(set(snapshot.enabled), seats)
                        visible = lane_gateway.caller_snapshot(snapshot, runtime, uid)
                        service = lane_gateway.build_lane_service(Config("synthetic-local-token"), visible,
                                                                  {lane: release}, {lane: ()}, exchange=self.fail)
                        models = {m["id"] for m in json.loads(service.models().body)["data"]}
                        self.assertTrue(models and models <= seats)
                        listed = discovery.invoke({"operation": discovery.LIST}, snapshot, runtime, uid)
                        self.assertEqual({s["id"] for s in listed.result["seats"]}, seats)
                        help_request = {"operation": discovery.HELP, "input": {"operation": "chat.generate"}}
                        self.assertEqual(discovery.invoke(help_request, snapshot, runtime, uid).result["models"],
                                         sorted(seats))
                        for other in source.enabled.values():
                            if other.preset.id != lane:
                                self.assertIn(other.preset.id, output.getvalue())
                                body = json.dumps({"model": other.id, "messages": [
                                    {"role": "user", "content": "test"}]}).encode()
                                self.assertIn(b"unknown_model", service.chat(body, 1).body)
                                data["callers"]["default"]["seats"] = [other.id]
                                with self.assertRaisesRegex(ValueError, "caller seat"):
                                    review.approved_files(data)
                        del data["callers"]["default"]["seats"]
                        with self.assertRaises(ValueError):
                            review.approved_files(dict(data, accounts={}))

    def test_each_api_alone(self):
        require_presets("anthropic", "gemini", "openai_compatible", "jev", "github", "colab", "openai_image")
        for os in ("mac", "linux"):
            names = ["anthropic", "gemini", "openai_compatible", "jev", "github", "colab"]
            if os == "mac":
                names.append("openai_image")
            for name in names:
                with self.subTest(platform=os, only=name), TemporaryDirectory() as folder:
                    data = fixture(os, only=name)
                    release = stage_bundle(Path(folder), os, data)
                    self.check_payload(release / "python", os, data["presets"])

    def check_payload(self, python, os, options):
        self.assertFalse(list(python.rglob("tests")))
        self.assertFalse(list((python / "presets").glob("*/tools")))
        for preset, module in (("colab", "relay"), ("colab", "colab_policy"), ("github", "github_logs")):
            self.assertEqual((python / "presets" / preset / (module + ".py")).exists(), preset in options)
        for folder in (python / "presets").iterdir():
            if folder.is_dir() and folder.name not in options:
                self.assertEqual(list(folder.iterdir()), [folder / "preset.json"])
        subprocess.run([sys.executable, "-IB", "-c", f"""
from pathlib import Path
from runpy import run_path
run_path("runtime/common/isolated.py")["load_packages"](Path.cwd(), ("portico", "lanes", "runtime", "setup"))
from lanes.registration import source_snapshot
from lanes.hooks import deploy_hooks, runtime_hooks, section_hooks
import runtime.{os}.lane_gateway, setup.{os}.postinstall_check
snapshot = source_snapshot()
for lane in {{s.preset.id for s in snapshot.seats.values()}}:
    runtime_hooks(lane)
list(deploy_hooks())
list(section_hooks(platform='{os}'))
"""], cwd=python, check=True)

    def test_preset_names(self):
        for name in ("openai-compatible", "openai-image"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    presets.Selection({name: {}})
                with self.assertRaises(ValueError):
                    presets.Preset(name, json.dumps(dict(name=name, plugins=["lanes.plugins"])).encode())
                self.assertFalse(presets.valid_module(f"presets.{name}.driver"))

    def test_stage_tampering_and_process_snapshot(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            data = fixture("linux")
            release = stage_bundle(root, "linux", data)
            path = release / "python" / presets.ENABLED
            manifest = release / "review.json"
            original = json.loads(manifest.read_bytes())
            for name in (presets.ENABLED, "adapters/selected.json", "presets/jev/codec.py", "presets/jev/definition.json",
                         "presets/jev/help.json"):
                changed = deepcopy(original)
                target = release / "python" / name
                raw = target.read_bytes()
                if name in (presets.ENABLED, "adapters/selected.json"):
                    target.chmod(0o644)
                    target.write_bytes(raw + b" ")
                    target.chmod(0o444)
                    changed["files"]["python/" + name]["sha256"] = linux.digest(target.read_bytes())
                else:
                    target.unlink()
                    del changed["files"]["python/" + name]
                manifest.chmod(0o600)
                manifest.write_text(json.dumps(changed))
                with self.subTest(name=name), self.assertRaises(ValueError):
                    linux.bundle(release, linux.digest(manifest.read_bytes()))
                target.touch()
                target.chmod(0o644)
                target.write_bytes(raw)
                target.chmod(0o444)
            subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
from lanes.presets import current, ENABLED
first = current()
Path(ENABLED).unlink()
assert current() is first
"""], cwd=path.parents[1], check=True)
            for raw in (None, b"{", b'{"missing":{}}'):
                if raw:
                    path.write_bytes(raw)
                result = subprocess.run([sys.executable, "-B", "-c", "from lanes.presets import current;current()"],
                                        cwd=path.parents[1], capture_output=True)
                self.assertNotEqual(result.returncode, 0)

    def test_new_preset_only(self):
        require_presets("jev", "gemini", "github", "anthropic", "openai_compatible")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for package in (*mac.PACKAGES, "adapters"):
                shutil.copytree(source.ROOT / package, root / package, ignore=shutil.ignore_patterns("tests", "__pycache__"))
            folder = root / "presets/selftest"
            folder.mkdir()
            original = json.loads((root / "presets/jev/preset.json").read_bytes())["lanes"][0]
            row = dict(original, id="selftest", definition="presets/selftest/definition.json", binding="selftest.ask")
            definition = json.loads((root / original["definition"]).read_bytes())
            definition["id"] = "selftest"
            definition["credential"]["binding"] = row["binding"]
            definition["seats"][0].update(id="selftest", state="enabled")
            (folder / "definition.json").write_text(json.dumps(definition))
            shutil.copyfile(root / "presets/jev/help.json", folder / "help.json")
            shutil.copyfile(root / "presets/jev/codec.py", folder / "driver.py")
            (folder / "preset.json").write_text(json.dumps(dict(name="selftest", lanes=[row],
                                                               plugins=["presets.selftest.driver"])))
            data = fixture("mac", "*")
            data["presets"]["selftest"] = {}
            account = deepcopy(fixture("mac")["accounts"]["jev-api"])
            account.update(user="_portico_selftest", seats={"selftest": dict(state="enabled", parameters={})},
                           binding=dict(kind="file", name="selftest"))
            data["accounts"]["selftest"] = account
            (root / presets.ENABLED).unlink()
            script = """
import json, sys
from pathlib import Path
from setup.mac import verify_review as review
binary = Path('binary')
binary.write_bytes(b'test')
stage = Path('stage')
approval = review.build(json.load(sys.stdin), binary, stage)
review.bundle(stage, approval)
"""
            subprocess.run([sys.executable, "-B", "-c", script], input=json.dumps(data).encode(), cwd=root, check=True)
            subprocess.run([sys.executable, "-IB", "-c", """
from pathlib import Path
from runpy import run_path
run_path("runtime/common/isolated.py")["load_packages"](Path.cwd(), ("portico", "lanes", "runtime", "setup"))
from lanes.registration import source_snapshot
assert list(source_snapshot().seats) == ["selftest"]
"""], cwd=root / "stage/release/python", check=True)
