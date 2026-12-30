from tests import require_presets
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import ANY, call, patch

from setup.mac import admin, install, session_deployment, uninstall, verify_review
from setup.mac.lane_plist import gateway_plist
from runtime.mac.launcher import launcher
from . import test_lane_deployment


class InstallReviewTests(TestCase):
    def test_stage_signature_check(self):
        with patch.object(install, "run") as run, patch.object(install.sections, "preflight") as tools:
            install.check_stage({}, Path("/private/stage"))
            tools.assert_called_once_with({})
            run.assert_called_once_with("/usr/bin/codesign", "--verify", "--strict",
                                        "/private/stage/release/worker-bridge")

    def test_job_reinstall_requires_free_uid_and_gid(self):
        name = "_portico_sample_job"
        with patch.object(admin.pwd, "getpwnam", side_effect=KeyError), \
                patch.object(admin.grp, "getgrnam", side_effect=KeyError), \
                patch.object(admin.pwd, "getpwuid") as user, patch.object(admin.grp, "getgrgid") as group:
            user.return_value = SimpleNamespace(pw_name="_previous_build")
            group.return_value = SimpleNamespace(gr_name="_previous_build")
            with self.assertRaisesRegex(ValueError, "already exists"):
                admin.check_available(name, 632)
            user.side_effect = KeyError
            with self.assertRaisesRegex(ValueError, "already exists"):
                admin.check_available(name, 632)
            group.side_effect = KeyError
            admin.check_available(name, 632)

    def settings(self):
        settings = test_lane_deployment.LaneDeploymentTests().arguments()
        del settings["snapshot"]
        return settings

    def assert_cli(self, action, path, approved, reason=None):
        with patch("sys.argv", ["verify_review", action, str(path), approved]), \
                patch("sys.stdout", new_callable=StringIO) as stdout, \
                patch("sys.stderr", new_callable=StringIO) as stderr:
            if reason is None:
                verify_review.main()
                self.assertEqual(stdout.getvalue(), "approved deployment verified\n")
                self.assertEqual(stderr.getvalue(), "")
            else:
                with self.assertRaises(SystemExit) as status:
                    verify_review.main()
                self.assertEqual(status.exception.code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.assertEqual(stderr.getvalue(), reason + "\n")

    def test_bootstrap_error_hides_decoder_input(self):
        def decode(data):
            raise ValueError(data.decode())

        adapter = SimpleNamespace(INPUT=SimpleNamespace(maximum=64, decode=decode))
        with TemporaryDirectory() as tmp, patch.object(install, "protected"), patch.object(
                install, "secret_inputs", return_value={"fixture": adapter}):
            path = Path(tmp) / "fixture"
            with self.assertRaisesRegex(ValueError, "fixture: required input is missing"):
                install.bootstrap_files({}, path.parent)
            path.write_bytes(b"synthetic-input-marker")
            path.chmod(0o600)
            info = list(path.lstat())
            info[4] = 0
            with (patch.object(Path, "lstat", side_effect=[path.parent.lstat(), os.stat_result(info)]),
                  self.assertRaises(ValueError) as error):
                install.bootstrap_files({}, path.parent)
            self.assertEqual(str(error.exception), "fixture: invalid input format")

    def test_install_cli_reports_failures(self):
        for error in (OSError, ValueError, subprocess.SubprocessError):
            with self.subTest(error=error), patch("sys.argv", ["install", "stage", "sha", "inputs"]), \
                    patch.object(install.os, "umask"), patch.object(install, "install", side_effect=error("failed")), \
                    patch("sys.stderr", new_callable=StringIO) as stderr, self.assertRaises(SystemExit) as status:
                install.main()
            self.assertEqual(status.exception.code, 1)
            self.assertEqual(stderr.getvalue(), "failed\n")

    def test_installed_cli_filters_errors(self):
        for error, reason in (
            (ValueError("dedicated account configuration mismatch: private"), "dedicated account configuration mismatch"),
            (ValueError("private\nextra"), "invalid deployment configuration or verification data"),
            (ValueError("unexpected deployment file list"), "invalid deployment configuration or verification data"),
            (subprocess.CalledProcessError(1, ["/usr/bin/dscl", "private"]), "directory service query failed"),
            (subprocess.CalledProcessError(1, ["/bin/ls", "private"]), "filesystem ACL inspection failed"),
        ):
            with self.subTest(error=error), patch.object(verify_review, "installed", side_effect=error):
                self.assert_cli("installed", "/private", "sha", reason)
        for error in (KeyError, TypeError, AttributeError):
            with patch.object(verify_review, "installed", side_effect=error), self.assertRaises(error):
                self.assert_cli("installed", "/private", "sha")

    def test_installed_cli_checks_launchd_after_signature(self):
        settings = {"bridge_uid": 502, "accounts": {}, "python": {}, "caller_uid": 501, "caller_gid": 20}
        manifest = {"settings": settings, "files": {"jobs/private.plist": {}}}
        job = {"Label": "private"}
        directory = SimpleNamespace(st_mode=0o40700, st_uid=502, st_gid=502)
        with patch.object(verify_review, "installed", return_value=manifest), \
                patch.object(verify_review, "verify"), patch.object(verify_review, "run") as run, \
                patch.object(verify_review, "verify_bootstrap"), patch.object(Path, "lstat", return_value=directory), \
                patch.object(Path, "read_bytes", side_effect=lambda: verify_review.plistlib.dumps(job)):
            self.assert_cli("installed", "/private", "sha")
            query = ("/bin/launchctl", "print", "system/private")
            run.assert_called_with(*query)
            run.side_effect = ["", subprocess.CalledProcessError(1, query, stderr="/private")]
            self.assert_cli("installed", "/private", "sha", "launchd job query failed")
            run.side_effect = None
            job["Sockets"] = {"listener": {"SockPathName": "/private/socket"}}
            self.assert_cli("installed", "/private", "sha", "invalid launchd socket")
            job["Sockets"] = verify_review.plistlib.loads(
                gateway_plist(Path("/private"), "private", "guest", 18766, "/private/token"))["Sockets"]
            with patch.object(verify_review.socket, "create_connection") as connect:
                self.assert_cli("installed", "/private", "sha")
                self.assertEqual(connect.call_args.args, (("127.0.0.1", 18766),))
                connect.side_effect = ConnectionRefusedError
                self.assert_cli("installed", "/private", "sha", "launchd port not listening")

    def test_bundle_cli_filters_errors(self):
        generic = "invalid deployment configuration or verification data"
        for message, reason in (
            ("unexpected deployment file list", "unexpected deployment file list"),
            ("missing required source payload: /private", "missing required source payload"),
            ("duplicate_sample_uid", generic),
            ("duplicate gateway port", "duplicate gateway port"),
            ("symlink in lane registration", generic),
            ("invalid seat configuration", generic),
            ("expected empty seat parameters", generic),
        ):
            with self.subTest(message=message), patch.object(verify_review, "bundle", side_effect=ValueError(message)):
                self.assert_cli("bundle", "/private", "sha", reason)

    def test_installed_cli_suppresses_child_stderr_and_restores_fd(self):
        # Run the CLI in a separate interpreter so capture includes inherited fd 2.
        script = """
import subprocess, sys
from setup.mac import verify_review as review
review.verify_bootstrap = lambda *args: None
def run(*args):
    assert args[0] == "/usr/bin/codesign"
    subprocess.run([sys.executable, "-B", "-c", "import os; os.write(2, b'/private')"], check=True)
    raise subprocess.CalledProcessError(1, args)
review.run = run
review.installed = lambda *args: {"settings": {"bridge_uid": 502, "accounts": {}, "python": {}, "caller_uid": 501, "caller_gid": 20}}
review.verify = lambda *args, **kwargs: None
try:
    review.main()
finally:
    print("restored", file=sys.stderr)
"""
        result = subprocess.run([sys.executable, "-B", "-c", script, "installed", "/private", "sha"],
                                cwd=verify_review.SOURCE, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "code signature check failed\nrestored\n")

    def test_review_hash_covers_runtime_and_protected_payload(self):
        settings = self.settings()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "bridge"
            binary.write_bytes(b"synthetic bridge binary")
            stage = root / "stage"
            sha = verify_review.build(settings, binary, stage)
            self.assert_cli("bundle", stage, sha)
            self.assert_cli("bundle", stage, "0" * 64, "manifest SHA-256 mismatch")
            manifest, files = verify_review.bundle(stage, sha)
            self.assertEqual(manifest["settings"]["python"], settings["python"])
            self.assertEqual(files["release/worker-bridge"], (0o555, binary.read_bytes()))
            self.assertIn("release/python/runtime/mac/gateway.py", files)
            self.assertIn("release/python/setup/mac/lane_plist.py", files)
            self.assertIn("release/python/runtime/mac/cli_entry.py", files)
            self.assertIn("release/python/setup/mac/postinstall_check.py", files)
            runtime = json.loads(files["release/lane-runtime.json"][1])
            self.assertEqual(set(runtime), set(settings["accounts"]))
            self.assertNotIn("release/python/setup/mac/mac_auth.py", files)
            for lane in settings["accounts"]:
                plist = stage / f"jobs/{settings['label']}.{lane}.plist"
                self.assertIn(str(launcher(settings["python"])).encode(), plist.read_bytes())
            release = stage / "release/python-release.json"
            release.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "mode"):
                verify_review.bundle(stage, sha)
            release.write_text(json.dumps(dict(settings["python"], team_id="WRONG12345")))
            release.chmod(0o444)
            self.assert_cli("bundle", stage, sha, "SHA-256 mismatch")
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                verify_review.bundle(stage, sha)

    def test_approved_bundle_requires_matching_source_bytes(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        binary = base / "bridge"
        binary.write_bytes(b"bridge")
        stage = base / "stage"
        verify_review.build(self.settings(), binary, stage)
        name = "release/python/runtime/mac/gateway.py"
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

    def test_python_failure_precedes_deployment_mutation(self):
        settings = self.settings()
        raw = b"manifest"
        with TemporaryDirectory() as directory:
            stage = Path(directory)
            (stage / verify_review.MANIFEST).write_bytes(raw)
            with patch.object(install, "root_required"), patch.object(
                install, "bundle", return_value=({"settings": settings}, {})
            ), patch.object(install, "validate_destination", return_value=stage / "release"), patch.object(
                install, "verify", side_effect=ValueError("Python Team ID mismatch")
            ), patch.object(install, "create_account") as account, patch.object(install, "run") as run:
                with self.assertRaisesRegex(ValueError, "Team ID"):
                    install.install(stage, verify_review.digest(raw), stage)
                account.assert_not_called()
                run.assert_not_called()
                self.assertFalse((stage / "release").exists())

    def test_install_restricts_keys_and_reads_each_bootstrap_once(self):
        require_presets("openai_compatible", "gemini")
        settings = self.settings()
        raw = b"manifest"
        with TemporaryDirectory() as directory:
            stage = Path(directory)
            root = stage / "release"
            files = {"release/lane-bindings.json": (0o440, b"bindings")}
            (stage / verify_review.MANIFEST).write_bytes(raw)
            for index, row in enumerate(settings["accounts"].values()):
                row["binding"] = dict(kind="file", name="portico-mac" if index else "fixture-secondary")
            tokens = {
                "portico-mac": b"0.00000000-0000-0000-0000-000000000000.synthetic:YWJj",
                "fixture-secondary": b"0.00000000-0000-0000-0000-000000000000.secondary:YWJj",
            }
            for name, token in tokens.items():
                (stage / name).write_bytes(token)
                (stage / name).chmod(0o600)
            lstat = Path.lstat

            def root_lstat(path):
                result = list(lstat(path))
                if path.parent == stage and path.name in tokens:
                    result[4] = 0
                return os.stat_result(result)

            directories = session_deployment.session_directories(settings["accounts"])
            with patch.multiple(
                install, root_required=lambda: None, protected=lambda path: None,
                check_accounts_available=lambda settings: {}, create_account=lambda *args: None,
                verify=lambda *args, **kwargs: None,
                installed=lambda *args: None,
            ), patch.object(install, "bundle", return_value=(
                {"settings": settings, "directories": directories}, files
            )), patch.object(session_deployment, "verify_directory"), patch.object(
                install, "validate_destination", return_value=root
            ), patch.object(Path, "lstat", root_lstat), patch.object(
                Path, "open", autospec=True, side_effect=Path.open
            ) as reads, patch.object(
                install, "run"
            ) as run, patch.object(install, "write_file", wraps=install.write_file) as write_file, patch.object(
                install.os, "chown"
            ), patch.object(install.os, "fchown"):
                install.install(stage, verify_review.digest(raw), stage)
            self.assertCountEqual([entry.args[0] for entry in reads.call_args_list
                                   if entry.args[0].name in tokens and entry.args[1] == "rb"],
                                  [stage / name for name in tokens])
            self.assertCountEqual([entry for entry in write_file.call_args_list
                                   if entry.args[0].parent == root / "secrets"],
                                  [call(root / "secrets" / name, token, 0o600,
                                        settings["bridge_uid"], settings["bridge_uid"])
                                   for name, token in tokens.items()])
            self.assertEqual({path.name: path.read_bytes() for path in (root / "secrets").iterdir()}, tokens)
            keys = root / "run/keys"
            self.assertEqual(keys.stat().st_mode & 0o777, 0o700)
            self.assertEqual([entry for entry in run.call_args_list if entry.args[0] == "/bin/chmod"], [
                call("/bin/chmod", "+a", f'user:{row["user"]} allow search', str(keys))
                for row in settings["accounts"].values()
            ])
            write_file.assert_any_call(root / "lane-bindings.json", b"bindings", 0o440,
                                       gid=settings["bridge_uid"])
            write_file.assert_any_call(root / verify_review.MANIFEST, raw, 0o400)

    def test_uninstall_defaults_to_dry_run(self):
        settings = self.settings()
        root = Path(settings["root"])
        manifest = {"settings": settings, "files": verify_review.approved_files(settings)}
        with patch.object(uninstall, "installed", return_value=manifest), patch.object(
            uninstall, "validate_destination"
        ), patch.object(uninstall, "run") as run, patch.object(
            uninstall, "remove_release"
        ) as remove, patch("builtins.print") as output:
            uninstall.uninstall(root, "b" * 64)
            output.assert_any_call(root)
            run.assert_not_called()
            remove.assert_not_called()

    def test_swift_sources_do_not_send_upstream(self):
        forbidden = ("URLSession", "URLRequest", "upstreamRequest", "checkedGoReply")
        for source in verify_review.SOURCE.rglob("*.swift"):
            if any(part.startswith(".") for part in source.relative_to(verify_review.SOURCE).parts):
                continue
            with self.subTest(source=source):
                text = source.read_text()
                self.assertFalse(any(marker in text for marker in forbidden))

    def test_caller_group_lifecycle_and_job_order(self):
        settings = self.settings()
        settings.update(caller_group="portico_callers", caller_group_gid=507, accounts={}, callers={
            "alice": {"uid": settings.pop("caller_uid"), "gid": settings.pop("caller_gid")},
            "guest": {"uid": 506, "gid": 506, "gateway": {"port": 18767, "home": "/Users/guest"}},
        })
        flush = [call("/usr/bin/dscacheutil", "-flushcache"), call("/usr/bin/dsmemberutil", "flushcache")]
        group = "/Groups/portico_callers"
        jobs = ["local.portico.review." + name + ".plist" for name in ("worker-bridge", "lane", "gateway.guest")]
        files = {"jobs/" + job: (0o644, b"job") for job in reversed(jobs)}
        manifest = {"settings": settings, "files": files}
        with TemporaryDirectory() as directory:
            stage = Path(directory)
            root = stage / "release"
            (stage / verify_review.MANIFEST).write_bytes(b"manifest")
            approved = verify_review.digest(b"manifest")
            with patch.multiple(
                install, JOBS=stage, root_required=lambda: None, protected=lambda path: None,
                verify=lambda *args, **kwargs: None, validate_destination=lambda settings: root,
                bundle=lambda *args: (manifest, files), bootstrap_files=lambda *args: {},
                create_account=lambda *args: None, installed=lambda *args: None, stop_processes=lambda _: None,
            ), patch.object(install, "check_accounts_available") as check, \
                    patch.object(install.os, "chown"), patch.object(install.os, "fchown"), \
                    patch.object(admin, "run") as dscl, patch.object(install, "run") as run:
                check.side_effect = ValueError("caller account missing")
                with self.assertRaisesRegex(ValueError, "caller account missing"):
                    install.install(stage, approved, stage)
                self.assertFalse(root.exists())
                dscl.assert_not_called()
                run.assert_not_called()
                check.side_effect = None
                check.return_value = {"guest": [], "alice": []}
                dscl.side_effect = [None] * 5 + [ValueError("append failed"), None, None]
                with self.assertRaisesRegex(ValueError, "append failed"):
                    install.install(stage, approved, stage)
                run.assert_called_with(admin.DSCL, ".", "-delete", group)
                self.assertFalse(root.exists())
                self.assertEqual(dscl.call_args_list[-2:], flush)
                dscl.reset_mock()
                dscl.side_effect = None
                dscl.return_value = "GeneratedUID: GUID"
                install.install(stage, approved, stage)
                self.assertEqual(json.loads((root / "accounts.json").read_bytes()), {group: "GUID"})
                self.assertEqual(dscl.call_args_list[6:8], flush)
                self.assertEqual([c.args[2:] for c in dscl.call_args_list if c.args[0] == admin.DSCL], [
                    ("-create", group), ("-create", group, "GeneratedUID", ANY),
                    ("-create", group, "PrimaryGroupID", "507"), ("-create", group, "Password", "*"),
                    ("-append", group, "GroupMembership", "alice"), ("-append", group, "GroupMembership", "guest"),
                    ("-read", group, "GeneratedUID"),
                ])
                self.assertEqual([c.args[-1] for c in run.call_args_list if c.args[1] == "bootstrap"],
                                 [str(stage / job) for job in jobs])
            manifest["files"].update(verify_review.describe(verify_review.presets.generated("release/python/")))
            with patch.multiple(verify_review, read_review=lambda *args: manifest,
                                inspect_installed=lambda *args, **kwargs: manifest,
                                protected=lambda path: None, accounts=lambda settings: [],
                                verify_callers=lambda settings: None), patch.object(verify_review, "account_identity") as guid:
                guid.return_value = "GUID"
                verify_review.installed(root, approved)
                guid.return_value = "replacement"
                with self.assertRaisesRegex(ValueError, "installed account identity mismatch"):
                    verify_review.installed(root, approved)
            with patch.object(uninstall, "JOBS", stage), patch.object(uninstall, "run") as run, \
                    patch.object(admin, "run") as cache, patch.object(uninstall, "stop_processes") as stop, \
                    patch.object(uninstall, "clear_release_flags"):
                targets, remove = uninstall._plan(root, manifest)
                self.assertIn("group portico_callers", targets)
                run.assert_not_called()
                remove()
                self.assertEqual([c.args[-1] for c in run.call_args_list if c.args[1] == "bootout"],
                                 [str(stage / job) for job in reversed(jobs)])
                stop.assert_called_once_with(settings)
                run.assert_called_with(admin.DSCL, ".", "-delete", group)
                self.assertEqual(cache.call_args_list, flush)

    def test_rollback_cache_failure_preserves_install_error(self):
        settings = self.settings()
        settings.update(caller_group="portico_callers", caller_group_gid=507, accounts={})
        original = subprocess.CalledProcessError(1, "dsmemberutil")
        with TemporaryDirectory() as directory:
            stage = Path(directory)
            (stage / verify_review.MANIFEST).write_bytes(b"manifest")
            with patch.multiple(
                install, JOBS=stage, root_required=lambda: None, protected=lambda path: None,
                verify=lambda *args, **kwargs: None, validate_destination=lambda settings: stage / "release",
                bundle=lambda *args: ({"settings": settings}, {}), bootstrap_files=lambda *args: {},
                check_accounts_available=lambda settings: {}, create_account=lambda *args: None,
            ), patch.object(install, "run"), patch.object(admin, "run"), \
                    patch.object(admin, "flush_group_cache", side_effect=original), \
                    patch.object(install, "flush_group_cache", side_effect=OSError("rollback failed")) as flush:
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    install.install(stage, verify_review.digest(b"manifest"), stage)
                flush.assert_called_once_with()
                self.assertIs(caught.exception, original)

    def test_installed_shared_request_socket_gid(self):
        require_presets("openai_compatible", "gemini")
        settings = self.settings()
        settings.update(caller_group="portico_callers", caller_group_gid=507)
        files = verify_review.approved_files(settings)
        name = next(key for key in files if key.endswith("." + next(iter(settings["accounts"])) + ".plist"))
        manifest = {"settings": settings, "files": {name: {}}}
        sock = SimpleNamespace(st_mode=0o140660, st_uid=0, st_gid=507)
        with patch.object(verify_review, "installed", return_value=manifest), \
                patch.object(verify_review, "verify"), patch.object(verify_review, "run"), \
                patch.object(verify_review, "verify_bootstrap"), \
                patch.object(Path, "lstat", return_value=sock), \
                patch.object(Path, "read_bytes", return_value=files[name][1]):
            self.assert_cli("installed", "/private", "sha")
            sock.st_gid = settings["caller_gid"]
            self.assert_cli("installed", "/private", "sha", "invalid launchd socket")


class ProtectionTests(TestCase):
    def test_primary_gid_in_use_without_group_record(self):
        settings = dict(bridge_user="_fixture", bridge_uid=701, accounts={})
        with patch.object(admin, "check_available"), patch.object(admin.pwd, "getpwall", return_value=[
                SimpleNamespace(pw_gid=701)]), self.assertRaisesRegex(ValueError, "primary GID"):
            admin.check_accounts_available(settings)

    def test_retained_owner_cannot_be_reassigned(self):
        settings = dict(bridge_user="_fixture", bridge_uid=701, accounts={})
        with TemporaryDirectory() as tmp, patch.object(session_deployment, "protected"), \
                patch.object(session_deployment, "directory_matches", return_value=True), \
                patch.object(session_deployment, "verify_directory"), \
                patch.object(session_deployment, "deployment_directories", return_value={}) as policies:
            root = Path(tmp)
            path = root / "state/sessions/old"
            path.mkdir(parents=True)
            info = SimpleNamespace(st_mode=0o40700, st_uid=701, st_gid=701)
            with patch.object(Path, "lstat", return_value=info):
                with self.assertRaisesRegex(ValueError, "identity conflict: .*/state/sessions/old"):
                    session_deployment.check_retained_root(root, settings)
                # The same conflict must be found while the old release is still installed.
                (root / "review.json").touch()
                with self.assertRaisesRegex(ValueError, "identity conflict"):
                    session_deployment.check_retained_state(root, settings)
                (root / "review.json").unlink()
                settings["bridge_uid"] = 702
                session_deployment.check_retained_root(root, settings)
                policies.return_value = {"state/sessions/old": {"uid": 701}}
                session_deployment.check_retained_root(root, settings)

    def test_rejects_unprotected_input_ancestors_before_opening(self):
        directory = Path("/private/fixture/inputs")
        for owner, mode, listing in ((1, 0o40755, "info"), (0, 0o40775, "info"),
                                     (0, 0o120755, "info"), (0, 0o40755, "info\nACL")):
            def metadata(path):
                if path == directory.parent:
                    return SimpleNamespace(st_uid=owner, st_mode=mode)
                return SimpleNamespace(st_uid=0, st_mode=0o40700)

            with (patch.object(Path, "lstat", metadata),
                  patch.object(admin, "run", side_effect=lambda *args: listing if args[-1] == str(directory.parent) else "info"),
                  patch.object(install, "secret_inputs", return_value={}),
                  self.assertRaisesRegex(ValueError, "protected path")):
                install.bootstrap_files({}, directory)

    def test_input_directory_mode_and_file_mode(self):
        with TemporaryDirectory() as tmp, patch.object(install, "protected") as protected, \
                patch.object(install, "secret_inputs", return_value={"secrets/input": None}):
            directory = Path(tmp)
            directory.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "0700"):
                install.bootstrap_files({}, directory)
            protected.assert_called_once_with(directory)
            directory.chmod(0o700)
            path = directory / "input"
            path.touch(mode=0o400)
            with self.assertRaisesRegex(ValueError, "0600"):
                install.bootstrap_files({}, directory)
            protected.assert_called_with(path)

    def test_installed_input_acl_size_and_format(self):
        adapter = SimpleNamespace(INPUT=SimpleNamespace(maximum=4, decode=bytes.decode))
        with TemporaryDirectory() as tmp, patch.object(verify_review.sections, "secret_inputs",
                return_value={"secrets/input": adapter}), patch.object(verify_review, "run", return_value="info") as ls:
            root = Path(tmp)
            directory = root / "secrets"
            directory.mkdir(mode=0o700)
            path = directory / "input"
            path.touch(mode=0o600)
            uid = directory.stat().st_uid
            original = os.fstat

            def same_group(fd):
                values = list(original(fd))
                values[5] = uid
                return os.stat_result(values)

            with patch.object(os, "fstat", same_group):
                for data in (b"", b"12345", b"\xff"):
                    path.write_bytes(data)
                    with self.assertRaises(ValueError):
                        verify_review.verify_bootstrap(root, {"bridge_uid": uid})
                path.write_bytes(b"test")
                verify_review.verify_bootstrap(root, {"bridge_uid": uid})
                for output in (["info\nACL"], ["info", "info\nACL"]):
                    ls.side_effect = output
                    with self.assertRaisesRegex(ValueError, "metadata mismatch"):
                        verify_review.verify_bootstrap(root, {"bridge_uid": uid})
