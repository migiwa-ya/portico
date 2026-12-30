"""Portable Linux credential-source and release tests with synthetic inputs."""

from tests import require_presets
from contextlib import contextmanager
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import patch

import adapters
from adapters import file
from setup.linux import admin, install, postinstall_check, settings, uninstall, verify_review
from runtime.linux.bridge import validate_bindings
from setup.linux.lane_deployment import validate_registered
from .install_support import FakeSystem
from .support import ROOT


def fixture(name="linux-file"):
    return json.loads((ROOT / "tests/deploy_snapshots/fixtures" / (name + ".json")).read_bytes())


class SecretSources(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory(prefix="")))
        self.value = dict(fixture(), label="portico-t")
        self.root = self.base / self.value["label"]
        self.value["root"] = str(self.root)
        self.stage = self.base / "stage"

    def test_templates(self):
        for kind in adapters.ENABLED:
            config = settings.template(enabled_only=True, source=kind)
            files = verify_review.approved_files(config)
            self.assertTrue(all(row["binding"]["kind"] == kind
                                for row in json.loads(files["lane-bindings.json"][1])))

    def test_names_and_kinds(self):
        for name in ("", "../key", "a/b", "a..b", "bootstrap", "delete-witness", "Upper", "a"*64, None):
            with self.subTest(name=name), self.assertRaises(ValueError):
                adapters.source(dict(kind="file", name=name))
        for ref in ({"kind": "other"}, {}, {"kind": "file", "name": "key", "extra": 1}):
            with self.assertRaises(ValueError):
                adapters.source(ref)
        with self.assertRaises(ValueError):
            verify_review.approved_files(dict(self.value, unknown_addresses={}))

    def test_review_and_shape(self):
        require_presets(*self.value["presets"])
        approved = verify_review.build(self.value, None, None, self.stage)
        _, files = verify_review.bundle(self.stage, approved)
        self.assertFalse(any(name.startswith("python/adapters/") and "/" in name.removeprefix("python/adapters/")
                             and not name.startswith("python/adapters/file/") for name in files))
        uid = self.value["bridge_uid"]
        self.assertEqual([line.strip() for line in files["portico.nft"][1].decode().splitlines()
                          if f"skuid {uid} " in line], [f"meta skuid {uid} drop"])
        unit = files["systemd/portico-t-bridge.service"][1]
        self.assertIn(b"LoadCredential=second-key:", unit)
        self.assertIn(b"RestrictAddressFamilies=AF_UNIX\n", unit)
        rows = json.loads(files["lane-bindings.json"][1])
        for ref in (dict(kind="unknown"), dict(kind="file", name="../key")):
            with self.assertRaises(ValueError):
                validate_bindings([dict(rows[0], binding=ref)])
        bad = deepcopy(rows)
        del bad[0]["credential_shape"]
        with self.assertRaises(ValueError):
            validate_bindings(bad)
        rows[0]["credential_shape"]["max"] += 1
        with self.assertRaisesRegex(ValueError, "registration"):
            validate_registered(rows)
        extra = self.stage / "python/adapters/sample/__init__.py"
        extra.parent.mkdir()
        extra.touch()
        with self.assertRaisesRegex(ValueError, "unreviewed"):
            verify_review.bundle(self.stage, approved)

    def test_system_services_hide_wsl_and_set_bridge_backlogs(self):
        settings = fixture("linux-public")
        require_presets(*settings["presets"])
        files = verify_review.approved_files(settings)
        root = settings["root"]
        label = settings["label"]
        for name, (_, data) in files.items():
            if name.endswith(".service") and b"NoNewPrivileges=yes" in data:
                self.assertIn(b"InaccessiblePaths=-/run/WSL\n", data, name)
        relay = files[f"systemd/{label}-colab-egress.service"][1].decode()
        paths = [path for line in relay.splitlines() if line.startswith("InaccessiblePaths=")
                 for path in line.split("=")[1].split()]
        private = [f"-{root}/{part}" for part in ("state", "jobs", "secrets", "run/keys")]
        self.assertCountEqual(paths, ["-/run/WSL", *private])
        for endpoint in ("control", "key"):
            self.assertIn(b"Backlog=4096\n", files[f"systemd/{label}-{endpoint}.socket"][1])

    def test_only_colab_lane_can_reach_the_proxy(self):
        settings = fixture("linux-public")
        require_presets(*settings["presets"])
        files = verify_review.approved_files(settings)
        rules = files["portico.nft"][1].decode()
        lane = settings["accounts"]["colab-gpu"]["uid"]
        listener = 'oifname "lo" ip daddr 127.0.0.1 tcp dport 443'
        self.assertIn(f"    meta skuid {lane} {listener} accept\n    {listener} drop\n", rules)
        self.assertLess(rules.index(listener + " drop"), rules.index("tcp dport 443 accept comment"))
        self.assertFalse(any(f"meta skuid {lane} " in line and "dport 53 " in line for line in rules.splitlines()))
        self.assertIn("colaboratory.googleapis.com:443", rules)
        self.assertIn("oauth2.googleapis.com:443", rules)

    def test_installed_checks_loaded_paths_even_for_idle_services(self):
        name = "portico-t-sweep-fixture.service"
        manifest = dict(settings=self.value, files=["systemd/" + name])
        self.root.mkdir()
        (self.root / "enabled-lanes.json").write_text("[]")
        with patch.object(admin, "run", side_effect=[str(admin.UNITS / name), "", "-/other"]), \
                self.assertRaisesRegex(verify_review.UnitStateError, "InaccessiblePaths"):
            verify_review.verify_live(self.root, manifest)

    def test_approved_bundle_requires_matching_source_bytes(self):
        require_presets(*self.value["presets"])
        stage = self.stage
        verify_review.build(self.value, None, None, stage)
        name = "python/adapters/file/__init__.py"
        code = stage / name
        code.chmod(0o644)
        code.write_bytes(b"other source")
        code.chmod(0o444)
        review = stage / "review.json"
        manifest = json.loads(review.read_bytes())
        manifest["files"][name]["sha256"] = verify_review.digest(code.read_bytes())
        review.chmod(0o600)
        review.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, "source"):
            verify_review.bundle(stage, verify_review.digest(review.read_bytes()))

    def test_protected_copy(self):
        self.enterContext(patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(self.base)))
        row = {"binding": dict(kind="file", name="fixture")}
        path = self.base / "fixture"

        def read():
            return file.open(None).resolve(row, monotonic() + 2)
        for data in (b"", b"x"*65537, b"\xff"):
            path.write_bytes(data)
            path.chmod(0o400)
            with self.assertRaises(ValueError):
                read()
            path.chmod(0o600)
        path.write_bytes(b"x"*65536)
        with self.assertRaises(ValueError):
            read()
        path.chmod(0o400)
        self.assertEqual(read(), ("x"*65536, None))
        with patch("adapters.credentials.os.read", return_value=b"x"), self.assertRaises(ValueError):
            read()
        (self.base / "link").hardlink_to(path)
        with self.assertRaises(ValueError):
            read()
        path.unlink()
        path.symlink_to("link")
        with self.assertRaises(OSError):
            read()
        path.unlink()
        os.mkfifo(path, 0o400)
        with self.assertRaises(ValueError):
            read()
        path.unlink()
        path.mkdir()
        with self.assertRaises(ValueError):
            read()

    def test_install_input(self):
        source = self.base / "inputs"
        source.mkdir(mode=0o700)
        path = source / "fixture"
        value = {"accounts": {"test": {"binding": dict(kind="file", name="fixture")}}}

        @contextmanager
        def checked(path):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                yield fd
            finally:
                os.close(fd)
        original = os.fstat

        def owned(fd):
            info = list(original(fd))
            info[4:6] = [0, 0]
            return os.stat_result(info)
        self.enterContext(patch.object(admin, "protected"))
        self.enterContext(patch.object(admin, "protected_file", checked))
        self.enterContext(patch.object(os, "fstat", owned))
        stat = list(source.stat())
        stat[4:6] = [0, 0]

        def read():
            with patch.object(Path, "stat", return_value=os.stat_result(stat)):
                return install.bootstrap_files(value, source)
        for data, reason in ((b"", "expected 1 to"), (b"x"*65537, "expected 1 to"), (b"\xff", "invalid input format")):
            path.write_bytes(data)
            path.chmod(0o600)
            with self.assertRaisesRegex(ValueError, f"fixture: {reason}"):
                read()
        path.write_bytes(b"synthetic")
        self.assertEqual(read(), {"fixture": b"synthetic"})
        with (patch.object(install, "read_value", side_effect=ValueError(path.read_text())),
              self.assertRaises(ValueError) as error):
            read()
        self.assertIn("fixture:", str(error.exception))
        self.assertNotIn(path.read_text(), str(error.exception))
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            read()
        path.chmod(0o600)
        (source / "link").hardlink_to(path)
        with self.assertRaises(ValueError):
            read()
        path.unlink()
        path.symlink_to("link")
        with self.assertRaisesRegex(ValueError, "fixture: .*without symlinks"):
            read()
        path.unlink()
        os.mkfifo(path, 0o600)
        with self.assertRaises(ValueError):
            read()
        path.unlink()
        path.mkdir()
        with self.assertRaises(ValueError):
            read()

    def test_install_cli_rejects_dns_mismatch_before_changes(self):
        require_presets(*self.value["presets"])
        approved = verify_review.build(self.value, None, None, self.stage)
        system = FakeSystem(self.base)
        argv = ["install", str(self.stage), approved, str(self.base / "inputs")]
        with (system.context(), patch.object(sys, "argv", argv), patch.object(os, "umask"),
              patch.object(sys, "stderr", new_callable=StringIO) as errors,
              patch.object(install, "bootstrap_files") as bootstrap):
            (self.base / "resolv.conf").write_text("nameserver 127.0.0.53\nnameserver invalid-text\n")
            with self.assertRaises(SystemExit) as stopped:
                install.main()
            self.assertEqual(stopped.exception.code, 1)
            self.assertRegex(errors.getvalue(), r"127\.0\.0\.53.*resolvers.*rebuild")
            self.assertNotIn("invalid-text", errors.getvalue())
            bootstrap.assert_not_called()
            self.assertFalse(self.root.exists())
            self.assertEqual(system.commands, [])

    def test_release_cycle(self):
        require_presets(*self.value["presets"])
        approved = verify_review.build(self.value, None, None, self.stage)
        system = FakeSystem(self.base)
        inputs = {Path(key).name: b"synthetic-secret" for key in adapters.deployment(self.value).inputs}
        with (system.context(), patch.object(install, "bootstrap_files", return_value=dict(inputs)),
              patch.object(Path, "lstat", lambda path: path.stat(follow_symlinks=False)), patch("builtins.print")):
            install.install(self.stage, approved, self.base / "inputs")
            verify_review.installed(self.root, approved)
            self.assertNotIn(b"synthetic-secret", (self.root / "review.json").read_bytes())
            for name, data in inputs.items():
                path = self.root / "secrets" / name
                self.assertEqual(path.read_bytes(), data)
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.check_as_caller()
            registry = self.root / "python/adapters/selected.json"
            self.assertEqual((registry.stat().st_uid, registry.stat().st_mode & 0o777), (0, 0o444))
            original = registry.read_bytes()
            registry.chmod(0o644)
            registry.write_bytes(b"{}\n")
            registry.chmod(0o444)
            with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
                verify_review.installed(self.root, approved)
            registry.chmod(0o644)
            registry.write_bytes(original)
            registry.chmod(0o444)
            uninstall.uninstall(self.root, approved, apply=False)
            uninstall.uninstall(self.root, approved, apply=True)
            self.assertFalse(self.root.exists())

    def test_resume_user_removal_after_unit_files_are_gone(self):
        require_presets(*self.value["presets"])
        approved = verify_review.build(self.value, None, None, self.stage)
        system = FakeSystem(self.base)
        inputs = {Path(key).name: b"synthetic" for key in adapters.deployment(self.value).inputs}
        with (system.context(), patch.object(install, "bootstrap_files", return_value=inputs),
              patch("builtins.print")):
            install.install(self.stage, approved, self.base / "inputs")
            users = set(system.users)
            system.fail = lambda args: args[0].endswith("/userdel") and users != system.users
            with self.assertRaises(subprocess.CalledProcessError):
                uninstall.uninstall(self.root, approved, apply=True)
            self.assertEqual(len(users - system.users), 1)
            system.fail = lambda args: False
            with patch.object(admin, "verify_accounts", return_value=(users - system.users, set())):
                uninstall.uninstall(self.root, approved, apply=True)
            self.assertFalse(system.users or system.groups or self.root.exists())

    def test_install_rejects_process_without_account(self):
        uid = self.value["bridge_uid"]
        with (patch.object(admin, "check_available"), patch.object(admin.pwd, "getpwall", return_value=[]),
              patch.object(admin, "caller_users"), patch.object(admin, "connection_groups", return_value=[]),
              patch.object(admin, "processes", return_value=[(42, {uid})]),
              self.assertRaisesRegex(ValueError, str(uid))):
            admin.check_accounts_available(self.value)

    def test_process_status_includes_saved_uid(self):
        entry = self.base / "42"
        entry.mkdir()
        (entry / "status").write_bytes(b"Name: worker\nUid:\t503\t503\t65001\t503\n")
        with patch.object(Path, "iterdir", return_value=[entry, self.base / "43"]):
            self.assertEqual(list(admin.processes()), [(42, {503, 65001})])

    def test_nft_and_native_checks_use_stage(self):
        with (patch.object(admin, "run") as run, patch.object(adapters, "deployment") as plan):
            install.check_stage(self.value, self.stage)
            run.assert_called_once_with(admin.NFT, "--check", "-f", self.stage / "portico.nft")
            plan.return_value.native.preflight.assert_called_once_with(self.stage)

    def check_as_caller(self):
        checks = {"proc-other-uid": True, "daemon-environment": True, "proc-memory": True}
        env = {"PORTICO_PORT": "18765", "PORTICO_LOCAL_TOKEN": "synthetic-local-token"}
        failure = b'{"error":{"code":"invalid_request"}}'
        reports = []
        with (patch.object(os, "getuid", return_value=1000),
              patch.object(postinstall_check, "unit_registered", return_value=True),
              patch.object(postinstall_check, "unit_property", return_value="not-found"),
              patch.object(postinstall_check, "GatewayAgent"),
              patch.object(postinstall_check, "check_requests", return_value=0)):
            status = postinstall_check.check(
                self.root, env, reports.append, access=lambda path, mode: path.name in ("portico", "portico-gateway") and mode == os.X_OK,
                caller=lambda: 1000,
                probe_key=lambda _: "denied", processes=lambda _: checks, docker=lambda _: True,
                http=lambda *_: (400, b"Content-Type: application/json", failure),
                cli=lambda *_: (1, b'{"status":"error","error_code":"invalid_request"}', b""),
                registered=lambda _: True)
        self.assertEqual(status, 0, reports)

    def test_isolated_file_bridge(self):
        require_presets(*self.value["presets"])
        verify_review.build(self.value, None, None, self.stage)
        copies = self.base / "copies"
        copies.mkdir(mode=0o700)
        row = next(row for row in json.loads((self.stage / "lane-bindings.json").read_bytes())
                   if row["lane"] == "gemini-api")
        key = (row["prefix"] + "x"*32).encode()
        path = copies / "second-key"
        path.write_bytes(key)
        path.chmod(0o400)
        code = r"""
import json, socket, sys
from pathlib import Path
from runpy import run_path
from time import monotonic
base = Path.cwd()
root = base / 'python'
run_path(str(root / 'runtime/common/isolated.py'))['load_packages'](root, ('portico','lanes','runtime','adapters'))
from adapters import resolver
from runtime.linux.bridge import Bridge, send_request
from portico.worker_exchange import WorkerAssignment
rows = json.loads((base / 'lane-bindings.json').read_bytes())
class Peer:
    def authenticate(self, channel):
        return row["uid"]
service = Bridge(rows, Peer(), resolver(base, rows))
row = next(r for r in rows if r['lane'] == 'gemini-api')
job = WorkerAssignment('generation','test',row['lane'],'driver','chat.generate','seat',
                       monotonic()+5,4096,2048,'lease',caller_uid=1000)
def exchange(endpoint, operation):
    caller, peer = socket.socketpair()
    with caller, peer:
        send_request(caller, operation, job, 2)
        service.handle(peer, endpoint)
        with caller.makefile("rb") as stream:
            return stream.read()
assert exchange("control", b"G") == b"\x01"
frame = exchange("key", b"K")
assert 'ctypes' not in sys.modules
assert not set(m.split('.')[1] for m in sys.modules if m.startswith('adapters.')) - {'enabled', 'file', 'credentials'}
assert not any(m.endswith(('_credentials', '.google_oauth', '.deployment_shapes')) for m in sys.modules)
sys.stdout.buffer.write(frame)
"""
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=self.stage,
                                env=dict(os.environ, CREDENTIALS_DIRECTORY=str(copies)),
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, len(key).to_bytes(4, "big") + key)
        self.assertNotIn(key, result.stderr)


class PreflightChecks(TestCase):
    def test_reviewed_units_reject_parser_warnings_even_on_success(self):
        files = {"systemd/test.service": (0o644, b"[Service]\nProtectSystem=strict\n"),
                 "systemd/test.socket": (0o644, b"[Socket]\nFileDescriptorName=Key\n")}
        with (patch.object(admin, "protected"), patch.object(admin, "protected_resolve"),
              patch.object(admin, "TemporaryDirectory", side_effect=lambda **kw: TemporaryDirectory()),
              patch.object(subprocess, "run") as verify):
            verify.return_value.returncode = 0
            verify.return_value.stderr = "/etc/systemd/system/other.service:2: Unknown key"
            admin.verify_units(files)
            for path in verify.call_args.args[0][-2:]:
                verify.return_value.stderr = f"{path}:2: Unknown key"
                with self.assertRaisesRegex(ValueError, "systemd unit"):
                    admin.verify_units(files)
            verify.return_value.stderr = ""
            verify.return_value.returncode = 1
            with self.assertRaisesRegex(ValueError, "systemd unit"):
                admin.verify_units(files)

    def test_all_matching_library_candidates_are_inspected(self):
        cache = "lib.so (libc6,x86-64) => /a/lib.so\nlib.so (libc6,x86-64) => /b/lib.so"
        with (patch.object(admin, "run", return_value=cache), patch.object(admin, "protected"),
              patch.object(admin, "protected_resolve", side_effect=lambda path: path),
              patch.object(admin, "inspect_elf", side_effect=lambda path: {"needed": ["lib.so"]})):
            self.assertEqual(admin.dependencies("/app"), ["/a/lib.so", "/app", "/b/lib.so"])

    def test_reserved_groups_and_primary_gid_collisions(self):
        value = fixture()
        for field in ("caller_group", "bridge_group"):
            with patch.dict(value, {field: "docker", "caller_group_gid": 62997}), patch.object(admin, "run") as run:
                with self.assertRaisesRegex(ValueError, "privileged group"):
                    admin.create_connection_groups(value, [])
                run.assert_not_called()
        with patch.object(admin, "check_available"), patch.object(admin.pwd, "getpwall") as users:
            users.return_value = [admin.pwd.struct_passwd(("other", "", 123, value["bridge_uid"], "", "", ""))]
            with self.assertRaisesRegex(ValueError, "primary GID"):
                admin.check_accounts_available(value)

    def test_proc_denials_report_each_unreadable_source(self):
        runtime = {"sample": dict(uid=os.getuid(), bridge_uid=11, credential_prefix="fixture-")}
        messages = []
        with TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "1").mkdir()
            with (patch.object(postinstall_check, "registered_sections", return_value=[]),
                  patch.object(Path, "open", side_effect=PermissionError), patch.object(os, "open", side_effect=PermissionError)):
                postinstall_check.proc_checks(runtime, proc=proc, caller=lambda: -1, report=messages.append)
        self.assertEqual(messages, ["proc-environ SKIP (permission denied: 1, dedicated: 1) (read: 0, dedicated: 0)",
                                    "proc-cmdline SKIP (permission denied: 1, dedicated: 1) (read: 0, dedicated: 0)"])
