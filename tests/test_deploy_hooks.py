"""Deployment extension contract, including the protected runtime import boundary."""

from tests import require_presets
from dataclasses import replace
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from lanes import hooks, presets
from lanes.registration import ROOT, source_snapshot
from portico.managed import load_snapshot
from runtime.common.lane_daemon import LaneDaemon
from setup.common.verify_review import package_files
from setup.linux import postinstall_check as linux_check, settings, verify_review as linux
from setup.mac import postinstall_check as mac_check, verify_review as mac


class HookTests(TestCase):
    def test_registration(self):
        entry = hooks.Registration("example", "demo", deploy="lanes.demo.deploy")
        for entries in ((entry, replace(entry, lane="other")), (entry, replace(entry, name="other")),
                        (replace(entry, lane="unknown"),), (replace(entry, name=""),), (replace(entry, deploy=""),)):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                hooks.build_registry(entries, {"demo", "other"})
        for impl in (None, hooks.RuntimeHooks(), hooks.DeployHooks(), hooks.DeployHooks(account_fields=("limit",))):
            with (patch.object(hooks, "REGISTRY", {"demo": entry}),
                  patch.dict(sys.modules, {entry.deploy: SimpleNamespace(HOOKS=impl)}),
                  self.assertRaises(ValueError)):
                list(hooks.deploy_hooks())

    def test_no_registration_and_no_lanes(self):
        full = source_snapshot()
        empty = load_snapshot(b'{"schema_version":1,"lanes":[]}', self.fail, {})
        with presets.using({}):
            self.assertEqual(list(hooks.deploy_hooks()), [])
            for os, review in (("mac", mac), ("linux", linux)):
                with (self.subTest(os=os), TemporaryDirectory() as folder,
                      patch.object(review, "source_snapshot", return_value=empty)):
                    root = Path(folder)
                    stage = root / "stage"
                    data = json.loads((ROOT / "tests/deploy_snapshots/fixtures" / (os + "-file.json")).read_bytes())
                    data.update(presets={}, accounts={}, callers={"default": {"uid": 501, "gid": 20}})
                    if os == "mac":
                        binary = root / "bridge"
                        binary.write_bytes(b"fixture")
                        approval = mac.build(data, binary, stage)
                        release = stage / "release"
                    else:
                        data["lane_addresses"] = {}
                        approval = linux.build(data, None, None, stage)
                        release = stage
                    manifest, files = review.bundle(stage, approval)
                    self.assertFalse(manifest.get("directories"))
                    self.assertFalse(any(name.endswith(("/deploy.py", "/runtime.py")) for name in files))
                    runtime = json.loads((release / "lane-runtime.json").read_bytes())
                    self.assertEqual(runtime, {})
                    self.assertEqual(json.loads((release / "lane-bindings.json").read_bytes()), [])
                    if os == "mac":
                        status = mac_check.check_sessions(release, self.fail, cli=self.fail, loaded=self.fail, uid=501)
                    else:
                        status = linux_check.check_sessions(release, runtime, self.fail, cli=self.fail,
                                                            registered=self.fail, uid=501)
                    self.assertEqual(status, 0)
                    with patch.dict(data, presets={"gemini": {}}), patch.object(review, "source_snapshot", return_value=full), self.assertRaises(ValueError):
                        review.approved_files(data)

    def test_synthetic_lane(self):
        require_presets("openai_compatible", "gemini")
        entry = hooks.Registration("example", "demo", "lanes.demo.deploy", "lanes.demo.runtime")
        source = source_snapshot()
        seat = next(seat for seat in source.enabled.values() if seat.preset.validate_parameters is None)
        seat = replace(seat, preset=replace(seat.preset, id="demo"), state="pending-verification")
        snapshot = replace(source, seats={seat.id: seat})
        calls = []

        def template(result, snapshot, options, source):
            calls.append("template")
            result["accounts"]["demo"] = dict(uid=12345, user="demo", prefix="demo-", limit=7,
                                                binding=options["template_ref"]("demo", None))

        def fields(account):
            calls.append("account")
            return {"quota": account["limit"]}

        def probe(row, uid, *, run, **kwargs):
            run("demo", lambda: row["quota"] == 7)

        deploy = hooks.DeployHooks(account_fields=("limit",), runtime_fields=fields,
                                   validate_sources=lambda *_: calls.append("sources"),
                                   validate_runtime=lambda *_: calls.append("runtime"),
                                   linux_template=template, retain_ledger=True, postinstall=probe)
        factory = Mock()
        modules = {entry.deploy: SimpleNamespace(HOOKS=deploy),
                   entry.runtime: SimpleNamespace(HOOKS=hooks.RuntimeHooks(completion=factory))}
        with (patch.object(hooks, "REGISTRY", hooks.build_registry((entry,), {"demo"})),
              patch.dict(sys.modules, modules), patch.object(settings, "source_snapshot", return_value=snapshot),
              patch.object(linux, "source_snapshot", return_value=snapshot), TemporaryDirectory() as folder):
            root = Path(folder)
            data = settings.template(source="file", extra_lanes=("demo",))
            files = linux.approved_files(data)
            self.assertEqual(calls, ["template", "sources", "account", "runtime", "sources"])
            runtime = json.loads(files["lane-runtime.json"][1])
            self.assertEqual(runtime["demo"]["quota"], 7)
            self.assertIn("state/sessions/demo", linux.retained_directories(data))
            self.assertIn(b"state/sessions/demo", files["systemd/portico-main-lane-demo.service"][1])
            report = []
            with patch.object(linux_check, "verify_directories"):
                status = linux_check.check_sessions(root, runtime, report.append, uid=1000,
                                                    cli=self.fail, registered=self.fail)
            self.assertEqual(status, 0)
            self.assertEqual(report, ["session-directories PASS", "demo PASS"])
            LaneDaemon("demo", 12345, {}, launch=self.fail, validate=self.fail, maximum_seconds=1,
                       peer_uid=self.fail, runtime=runtime["demo"], base=root)
            factory.assert_called_once()
            required = set(hooks.required_files())
            self.assertIn("lanes/demo/deploy.py", required)
            self.assertIn("lanes/demo/runtime.py", required)
            for path in required | {"lanes/extra/deploy.py"}:
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).touch()
            def payload():
                return {str(key) for key, _ in package_files(root, packages=("lanes",), setup_files=set(),
                                                            required_files=required)}
            self.assertEqual(payload(), required)
            (root / "lanes/demo/runtime.py").unlink()
            with self.assertRaisesRegex(ValueError, "missing required source payload"):
                payload()

    def test_gateway_and_daemon_imports(self):
        script = """
import sys
from runtime.mac import lane_gateway, lane_entry
from runtime.linux import lane_gateway, lane_entry
from runtime.common.lane_daemon import LaneDaemon
from lanes import hooks, presets
from lanes.registration import source_snapshot
source_snapshot()
assert not any(e.deploy in sys.modules or e.runtime in sys.modules for e in presets.current().hooks)
lane = sys.argv[1]
LaneDaemon(lane, 1234, {}, launch=None, validate=None, maximum_seconds=1, peer_uid=None)
for entry in presets.current().hooks:
    assert entry.deploy not in sys.modules
    assert (entry.runtime in sys.modules) == bool(entry.runtime and lane == entry.lane)
"""
        for lane in ("demo", *hooks.REGISTRY):
            with self.subTest(lane=lane):
                subprocess.run([sys.executable, "-B", "-c", script, lane], cwd=ROOT, check=True)

    def test_setup_has_no_image_branch(self):
        for package in ("setup", "runtime"):
            for path in (ROOT / package).rglob("*.py"):
                if "tests" in path.parts:
                    continue
                code = path.read_text()
                self.assertNotRegex(code, re.compile(r"openai[-_ ]image|image_lane|image_budget", re.I), str(path))
