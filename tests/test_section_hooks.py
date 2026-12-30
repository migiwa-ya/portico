"""Offline coverage for section registration, identity checks and network policy."""

from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import struct
import subprocess
from tempfile import TemporaryDirectory
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from tests import require_presets
from lanes import hooks
from lanes.registration import ROOT
from runtime.linux import bridge, identity
from setup.linux import admin, install, nftables, postinstall_check, sections, uninstall, verify_review


def fixture():
    return json.loads((ROOT / "tests/deploy_snapshots/fixtures/linux-file.json").read_bytes())


class SectionTests(TestCase):
    def setUp(self):
        self.entry = hooks.SectionRegistration("fixture", "linux", "lanes.demo.deploy")
        self.data = fixture()
        self.data["fixture"] = dict(uid=23456, user="fixture_user")

    def register(self, section, *entries):
        registry = hooks.build_sections((self.entry, *entries))
        self.enterContext(patch.object(hooks, "SECTION_REGISTRY", registry))
        module = SimpleNamespace(SECTION=section)
        self.enterContext(patch.dict(sys.modules, {entry.module: module for entry in registry.values()}))

    def test_registration_and_unknown_sections(self):
        other = replace(self.entry, module="other")
        with self.assertRaises(ValueError):
            hooks.build_sections((self.entry, other))
        with self.assertRaises(ValueError):
            verify_review.validate(self.data)
        with patch.object(hooks, "SECTION_REGISTRY", {}), self.assertRaises(ValueError):
            verify_review.validate(dict(fixture(), colab_egress={}))
        self.register(hooks.SectionHooks(accounts=True))
        with self.assertRaises(ValueError):
            verify_review.validate(self.data)

    def test_dedicated_identities(self):
        require_presets(*self.data["presets"])
        self.register(hooks.SectionHooks(accounts=lambda config: (config,)),
                      replace(self.entry, name="other"))
        data = self.data
        data.update(caller_group="test_group", caller_group_gid=23457,
                    other=dict(uid=23458, user="second_user"))
        verify_review.validate(data)
        caller = data["callers"]["default"]
        lane = next(iter(data["accounts"].values()))
        for field, values in (
                ("uid", [True, 0, 2**32, caller["uid"], caller["gid"], lane["uid"], data["bridge_uid"],
                         data["bridge_gid"], data["caller_group_gid"], data["other"]["uid"]]),
                ("user", ["default", "bad name", lane["user"], data["bridge_user"], data["bridge_group"],
                          data["caller_group"], data["other"]["user"]])):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    verify_review.validate(dict(data, fixture=dict(data["fixture"], **{field: value})))

    def test_synthetic_section(self):
        require_presets(*self.data["presets"])
        lane = "github-repo-ops"
        endpoint = ("127.0.0.1", 12345)
        service = "fixture.service"
        validate = Mock()

        def configure(config, runtime, scoped, addresses):
            runtime[lane]["example"] = True
            return {"fixture.json": (0o444, b"{}")}

        def network(config, runtime):
            return (nftables.RelayIntent(config["uid"], ["192.0.2.53"], runtime[lane]["uid"], endpoint),)

        def check(root, runtime, report, **kwargs):
            report("fixture PASS")
            return 0

        self.register(hooks.SectionHooks(
            validate=validate, accounts=lambda config: (config,), configure=configure, network=network,
            units=lambda *_: ({service: "[Service]\n"}, {lane: (service,)}),
            activation=lambda *_: [((), service)], shutdown=lambda *_: [(service,)],
            listeners=lambda _: (endpoint,), postinstall=check))
        files = verify_review.approved_files(self.data)
        config, accounts, callers, bridge = validate.call_args.args
        self.assertEqual((config, accounts, bridge["uid"]), (self.data["fixture"], self.data["accounts"],
                                                             self.data["bridge_uid"]))
        self.assertIn("default", callers)
        self.assertIn(("fixture_user", 23456), admin.accounts(self.data))
        self.assertNotIn("fixture_user", admin.bridge_members(self.data))
        self.assertEqual(files["fixture.json"], (0o444, b"{}"))
        runtime = json.loads(files["lane-runtime.json"][1])
        self.assertTrue(runtime[lane]["example"])
        self.assertIn("systemd/" + service, files)
        self.assertIn(b"Wants=fixture.service\nAfter=fixture.service", files[
            f'systemd/{self.data["label"]}-lane-{lane}.service'][1])
        self.assertEqual(hooks.activation_order(self.data), [((), service)])
        rules = files["portico.nft"][1].decode()
        self.assertIn(f'meta skuid {runtime[lane]["uid"]} oifname "lo" ip daddr 127.0.0.1 tcp dport 12345 accept', rules)
        self.assertIn("meta skuid 23456 drop", rules)
        self.assertNotIn("meta skuid 23456 tcp dport 443 accept", rules)
        reports = []
        root = Path(self.data["root"])
        self.assertEqual(postinstall_check.check_sections(root, runtime, reports.append,
                                                         access=self.fail, registered=self.fail), 0)
        self.assertEqual(reports, ["fixture PASS"])
        with patch.object(admin, "run") as run, patch.object(admin, "processes", return_value=[]):
            admin.stop_services(root, self.data, ["other.socket"], [service], [])
            self.assertEqual([c.args[2:] for c in run.call_args_list], [(service,), ("other.socket",)])

    def test_linux_peer_credentials_preserve_unsigned_ids(self):
        channel = Mock()
        channel.getsockopt.return_value = struct.pack("iII", -1, 2**31, 2**32 - 2)
        with patch.object(identity.socket, "SO_PEERCRED", 17, create=True):
            self.assertEqual(identity.peer_credentials(channel), (-1, 2**31, 2**32 - 2))

    def test_dns_loopback_is_scoped_and_precedes_local_drop(self):
        servers = ["127.0.0.53", "::1"]
        relay = nftables.RelayIntent(3, servers, 1, ("127.0.0.1", 443))
        scoped = {1: {"fixture.example:443": ["192.0.2.1"]}}
        rules = nftables.render_rules([1, 2], 4, servers, [], lane_destinations=scoped, intents=[relay])
        for uid in (2, 3):
            drop = rules.index(f"meta skuid {uid} fib daddr type local drop")
            for family, host in zip(("ip", "ip6"), servers):
                for protocol in ("tcp", "udp"):
                    rule = f"meta skuid {uid} {family} daddr {{ {host} }} {protocol} dport 53 accept"
                    self.assertLess(rules.index(rule), drop)
        self.assertEqual(rules.count("dport 53 accept"), 8)
        for supplemental in (True, False):
            intent = replace(relay, exclusive=True, supplemental=supplemental)
            policy = nftables.render_rules([1, 2], 4, servers, [], lane_destinations=scoped, intents=[intent])
            self.assertIn('oifname "lo" ip daddr 127.0.0.1 tcp dport 443 drop', policy)
            self.assertEqual("meta skuid 1 ip daddr { 127.0.0.53 } udp dport 53 accept" in policy, supplemental)
        self.assertLess(rules.index("meta skuid 2 fib daddr type local drop"),
                        rules.index("meta skuid 2 tcp dport 443 accept"))
        for host in ("0.0.0.0", "::", "224.0.0.1", "ff02::1", "fe80::1%lo", "::ffff:127.0.0.1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                nftables.render_rules([1], 4, [host], [])
        for host in servers:
            with self.assertRaises(ValueError):
                nftables.render_rules([1], 4, servers, [[host]])
            with self.assertRaises(ValueError):
                nftables.render_rules([1], 4, servers, [], lane_destinations={1: {"a:443": [host]}})

    def test_direct_dns_uses_first_existing_resolver_file(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        paths = (directory / "admin", directory / "vendor")
        settings = dict(accounts={"lane": {"uid": 2}}, resolvers=["127.0.0.53"])
        rules = nftables.render_rules([2], 4, settings["resolvers"], []).encode()
        with self.assertRaisesRegex(install.ResolverMismatch, "none"):
            install.check_resolvers(settings, rules, paths)
        paths[1].write_text("nameserver 127.0.0.53\n")
        install.check_resolvers(settings, rules, paths)
        paths[0].write_text("# nameserver 127.0.0.53\nnameserver invalid\nnameserver 192.0.2.1\n")
        with self.assertRaisesRegex(install.ResolverMismatch, r"192\.0\.2\.1.*resolvers.*rebuild"):
            install.check_resolvers(settings, rules, paths)
        relay = nftables.RelayIntent(3, ["::1"], 2, ("127.0.0.1", 443))
        rules = nftables.render_rules([2], 4, settings["resolvers"], [["192.0.2.2"]],
                                     lane_destinations={2: {"a:443": ["192.0.2.1"]}}, intents=[relay])
        install.check_resolvers(settings, rules.encode(), paths)

    def test_flush_units_and_live_order(self):
        settings = fixture()
        require_presets(*settings["presets"])
        self.assertFalse(any(".service.d/" in name for name in verify_review.approved_files(settings)))
        for bad in (None, "a.service", [1], ["a.service"] * 2, ["a.socket"], ["../a.service"],
                    ["a@.service"], ["a\n.service"], ["-a.service"], ["portico-main-nftables.service"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "nftables_flush_units"):
                verify_review.approved_files(dict(settings, nftables_flush_units=bad))
        root = Path(self.enterContext(TemporaryDirectory())) / settings["label"]
        settings["nftables_flush_units"] = ["custom.service"]
        files = verify_review.approved_files(settings)
        name = f"systemd/custom.service.d/{root.name}-nftables-order.conf"
        self.assertEqual([key for key in files if ".service.d/" in key], [name])
        (root / name).parent.mkdir(parents=True)
        (root / name).write_bytes(files[name][1])
        for failed in ("custom.service", "soft-reboot-cleanup.service", "nftables.service", None):
            def query(unit, key):
                return {"LoadState": "loaded", "UnitFileState": "enabled",
                        "Before": "" if unit == failed else root.name + "-nftables.service"}[key]

            reports = []
            with patch.object(postinstall_check, "unit_property", query):
                self.assertEqual(postinstall_check.check_flush_order(root, reports.append), int(bool(failed)))
            if failed:
                self.assertIn(failed.removesuffix(".service") + "-order FAIL", reports)
        with patch.object(postinstall_check, "unit_property", side_effect=["not-found", "loaded", "disabled", "not-found"]):
            reports = []
            self.assertEqual(postinstall_check.check_flush_order(root, reports.append), 1)
            self.assertEqual(reports, ["custom-order FAIL", "nftables-order SKIP", "soft-reboot-cleanup-order SKIP"])

    def test_relay_rejects_invalid_intents(self):
        address = ("127.0.0.1", 443)
        valid = nftables.RelayIntent(3, ["192.0.2.53"], 1, address)
        scoped = {1: {"fixture.example:443": ["192.0.2.1"]}, 2: {"other.example:443": ["192.0.2.2"]}}

        def render(*intents, destinations=scoped):
            return nftables.render_rules([1, 2], 4, ["192.0.2.53"], [], lane_destinations=destinations,
                                         intents=intents)

        render(valid)
        for raw in ("accept", replace(valid, exclusive=(None,)), replace(valid, exclusive=((2, address),))):
            with self.assertRaises(ValueError):
                render(raw)
        for changes in (dict(uid=1), dict(uid=4), dict(uid=0), dict(uid=True), dict(uid=2**32),
                        dict(client=True), dict(client=5), dict(supplemental=1), dict(exclusive=((1, address),)),
                        dict(exclusive=((2, address),)), dict(listen=("0.0.0.0", 443)),
                        dict(listen=("127.0.0.1", 65536)), dict(resolvers=[]), dict(public_https=1),
                        dict(allow=("127.0.0.1",)), dict(allow=("10.0.0.1",)), dict(allow=("broken",)),
                        dict(block=("::1%zone",)), dict(block=("192.0.2.2", "192.0.2.2"))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                render(replace(valid, **changes))
        for other in (replace(valid, client=2, listen=("127.0.0.1", 444)), replace(valid, uid=5)):
            with self.assertRaises(ValueError):
                render(valid, other)
        for missing in ({}, {1: {}}, {1: {"fixture.example:443": []}}):
            with self.assertRaises(ValueError):
                render(valid, destinations=missing)

    def test_worker_authorization(self):
        require_presets(*self.data["presets"])
        runtime = hooks.runtime_hooks("colab-gpu")
        self.assertTrue(hooks.request_hooks("colab-gpu").issued_at)
        self.assertTrue(runtime.separate_sweep)
        job = SimpleNamespace(lane_id="colab-gpu", operation="colab.worker-upload", issued_at=1)
        config = {"fixed_addresses": {}}
        with self.assertRaises(ValueError):
            runtime.prepare_worker(job, config, False, None)
        with self.assertRaises(ValueError):
            runtime.prepare_worker(job, {}, True, None)
        lookup, options = runtime.prepare_worker(job, config, True, None)
        self.assertTrue(callable(lookup))
        self.assertIsNone(options["origin_token"])
        for token in (b"bad", b"a" * 64):
            reader, writer = os.pipe()
            with os.fdopen(writer, "wb") as pipe:
                pipe.write(token)
            if len(token) == 64:
                _, options = runtime.prepare_worker(job, config, False, reader)
                self.assertEqual(options["origin_token"], token.decode())
            else:
                with self.assertRaises(ValueError):
                    runtime.prepare_worker(job, config, False, reader)
            with self.assertRaises(OSError):
                os.fstat(reader)
        observe = Mock()
        runtime.started(job, 2, 3, observe)
        observe.assert_called_once_with("daemon_session_started", lane=job.lane_id, details="queued_ms=2000")
        self.assertEqual(hooks.runtime_hooks("github-repo-ops").transport_options({}), {"github_log_proxy": False})

    def test_linux_group_network_and_retained_state(self):
        require_presets(*self.data["presets"])
        uid = self.data["callers"]["default"]["uid"]
        group = sections.CallerGroup("fixed_clients", 23457, (("default", uid),), "wrong caller")
        config = self.data["fixture"]
        config.update(lane="sample")
        service = "sample.service"
        self.enterContext(patch.object(nftables, "_public_address", side_effect=lambda ip: ip == "192.0.2.87"))
        authority = "sample.example:443"
        self.data["lane_addresses"][authority] = ["192.0.2.87"]
        section = sections.LinuxSection(
            accounts=lambda cfg: (cfg,), caller_group=lambda cfg: group,
            discovery=lambda cfg: {uid: {"sample": {}}},
            roles=lambda cfg: {"worker": {"uid": cfg["uid"]}},
            network=lambda cfg, _: (nftables.FixedIntent(cfg["uid"], authority, 12345, "sample_input",
                                                         ("192.0.2.87",)),),
            files=lambda *_: {"sample.json": (0o440, b"{}")},
            file_groups=lambda cfg: {"sample.json": cfg["uid"]}, scratch=lambda cfg: (cfg,),
            directories=lambda cfg: {"state/sample": dict(uid=cfg["uid"], gid=cfg["uid"], mode=0o700)},
            units=lambda *_: ({service: "[Service]\n"}, {}), activation=lambda *_: [((), service)],
            boot_services=lambda *_: (service,))
        self.register(section)
        files = verify_review.approved_files(self.data)
        self.assertEqual(sections.boot_services(self.data), [service])
        self.assertIn((group.name, group.gid), admin.connection_groups(self.data))
        with patch.object(admin, "run") as run:
            admin.create_connection_groups(self.data, [])
            self.assertEqual(run.call_args.args[1:], ("--add", "default", group.name))
        with (patch.object(admin.grp, "getgrnam", side_effect=KeyError),
              patch.object(admin.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="other")),
              self.assertRaisesRegex(ValueError, group.invalid)):
            admin.caller_users(self.data)
        self.assertNotIn(config["user"], admin.bridge_members(self.data))
        self.assertEqual(admin.file_gid(self.data, "sample.json", {}), config["uid"])
        self.assertEqual(admin.scratch_accounts(self.data)["sample"], config)
        self.assertEqual(verify_review.retained_directories(self.data)["state/sample"]["uid"], config["uid"])
        for extra in ({"state/../bad": dict(uid=config["uid"], gid=config["uid"], mode=0o700)},
                      {"state/other": dict(uid=uid, gid=uid, mode=0o700)}):
            bad = replace(section, directories=lambda _: extra)
            with patch.object(sys.modules[self.entry.module], "SECTION", bad), self.assertRaises(ValueError):
                verify_review.retained_directories(self.data)
        runtime = json.loads(files["lane-runtime.json"][1])
        self.assertTrue(any("fixture_operations" in row["callers"].get(str(uid), {}) for row in runtime.values()))
        rules = files["portico.nft"][1].decode()
        self.assertIn("meta skuid 23456 fib daddr type local drop", rules)
        self.assertIn("chain sample_input", rules)
        for bad in (replace(section, drain=True), replace(section, caller_group=lambda _: replace(group, gid=True)),
                    replace(section, caller_group=lambda _: replace(group, members=group.members * 2)),
                    replace(section, caller_group=lambda _: replace(group, gid=config["uid"])),
                    replace(section, discovery=lambda _: {uid + 1: {}}),
                    replace(section, network=lambda *_: ()), replace(section, network=lambda *_: ("accept",)),
                    replace(section, network=lambda *_: (nftables.FixedIntent(uid),)),
                    replace(section, finalize=lambda *args: dict(config, uid=uid))):
            with patch.object(sys.modules[self.entry.module], "SECTION", bad), self.assertRaises(ValueError):
                verify_review.approved_files(self.data)

    def test_fixed_network_rejects_widening(self):
        self.enterContext(patch.object(nftables, "_public_address", side_effect=lambda ip: ip == "192.0.2.87"))
        host = "example.test:443"
        fixed = nftables.FixedIntent(2, host, 12345, "fixture_input", ("192.0.2.87",))
        offline = nftables.FixedIntent(3)

        def render(*intents, ips=None):
            return nftables.render_rules([1], 4, ["192.0.2.53"], [], intents=intents,
                                         lane_addresses={host: ips if ips is not None else ["192.0.2.87"]})

        rules = render(fixed, offline)
        self.assertEqual([line.strip() for line in rules.splitlines() if "skuid 3 " in line], ["meta skuid 3 drop"])
        with self.assertRaisesRegex(ValueError, "differ"):
            render(replace(fixed, pins=("192.0.2.88",)))
        for other in (fixed, replace(fixed, uid=5), replace(fixed, uid=5, port=12346),
                      replace(offline, uid=True), replace(offline, uid=4), replace(offline, port=12346),
                      replace(fixed, uid=6, port=12346, chain="inject { accept }")):
            with self.assertRaises(ValueError):
                render(fixed, other)
        for ips in ([], [False], ["::1"], ["10.0.0.1"], ["192.0.2.87"] * 2):
            with self.assertRaises(ValueError):
                render(fixed, ips=ips)

    def test_drain_failure_stops_removal(self):
        events = []

        @contextmanager
        def guard(root, config):
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        self.register(sections.LinuxSection(drain=guard, accounts=lambda config: (config,)))
        root = Path(self.data["root"])
        with (patch.object(admin, "run", side_effect=lambda *args: events.append(args[1])),
              patch.object(admin, "processes", return_value=[])):
            admin.stop_services(root, self.data, ["sample.socket"], [], ["sample.timer"])
        self.assertEqual(events, ["enter", "disable", "stop", "exit"])
        manifest = {"settings": self.data, "files": {"systemd/sample.socket": {}}}
        _, remove = uninstall.plan(root, manifest)
        failed = sections.LinuxSection(drain=Mock(side_effect=OSError))
        with (patch.object(sys.modules[self.entry.module], "SECTION", failed),
              patch.object(admin, "run") as run, self.assertRaises(OSError)):
            remove()
        run.assert_not_called()
        process = (42, {self.data["fixture"]["uid"]})
        with (patch.object(admin, "processes", return_value=[process]), patch.object(admin, "run") as run,
              patch("setup.common.admin.time.monotonic", side_effect=[0, 5]),
              self.assertRaisesRegex(ValueError, "dedicated process still running")):
            remove()
        run.assert_called_once_with(admin.SYSTEMCTL, "stop", "sample.socket")

    def test_platform_registration_and_runtime_imports(self):
        self.assertEqual(len(hooks.build_sections((self.entry, replace(self.entry, platform="mac")))), 2)
        script = """
import sys
from lanes.presets import current
SECTIONS = current().sections
from runtime.linux import bridge, identity, bridge_entry, lane_daemon, lane_entry, egress_proxy_entry
from runtime.linux import session_sweep, lane_gateway
assert not {entry.module for entry in SECTIONS}.intersection(sys.modules)
assert 'setup.linux.sections' not in sys.modules
"""
        subprocess.run([sys.executable, "-B", "-c", script], check=True, cwd=ROOT)

    def test_service_entry(self):
        from setup.linux.systemd import _service

        def service(entry):
            return _service(Path("/release"), "worker", "/bin/python", entry, ())

        for entry in ("runtime/linux/worker.py", "presets/demo/linux/worker.py"):
            unit = service(entry)
            self.assertIn("ExecStart=/bin/python -I -B /release/python/" + entry + "\n", unit)
            self.assertIn("Description=Portico worker\n", unit)
        for entry in ("worker", "setup/job.py", "/runtime/job.py", "runtime/../job.py", "runtime//job.py", "runtime/Job.py",
                      "runtime/job.py\n", "runtime/job.py --extra", "presets/job-name.py", None):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                service(entry)

    def test_setup_names(self):
        for setup in (ROOT / "setup", ROOT / "runtime"):
            for path in setup.rglob("*.py"):
                if "tests" in path.parts:
                    continue
                for line in path.read_text().splitlines():
                    if re.search(r"colab|github[. _-]*(?:job[._-])?log|github_fd", line, re.I):
                        self.fail((path, line))
