import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from setup.common.verify_review import describe, digest
from setup.mac import admin, session_deployment, uninstall

processes = admin.processes


class DomainTests(TestCase):
    def test_only_dedicated_domains_close_before_the_process_check(self):
        settings = dict(caller_uid=503)
        for rows in ([("lane", 65001), ("caller", 503)], [("lane", 65001), ("root", 0)]):
            with patch.object(admin, "accounts", return_value=rows), \
                    patch.object(admin.subprocess, "run") as run, self.assertRaises(ValueError):
                admin.stop_processes(settings)
            run.assert_not_called()
        events = []
        with patch.object(admin, "accounts", return_value=[("lane", 65001)]), \
                patch.object(admin.subprocess, "run", side_effect=lambda command, **_: events.append(command)), \
                patch.object(admin, "check_processes", side_effect=lambda *_, **options: events.append(options)):
            admin.stop_processes(settings)
        self.assertEqual(events, [["/bin/launchctl", "bootout", "user/65001"], {"terminate": True}])


@skipUnless(sys.platform == "darwin", "requires Darwin file flags")
class FlagsTests(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.base / "root"
        self.folder = self.root / "jobs/lane"
        self.folder.mkdir(parents=True)
        self.outside = self.base / "outside"
        self.outside.mkdir()
        self.flag(self.outside / "file", stat.UF_IMMUTABLE)

    def flag(self, path, flags):
        if not path.exists():
            path.touch()
        os.chflags(path, flags, follow_symlinks=False)
        self.addCleanup(lambda: path.exists() and os.chflags(path, 0, follow_symlinks=False))

    def test_clear_files_directories_and_link_itself_only(self):
        link = self.folder / "link"
        link.symlink_to(self.outside)
        self.flag(link, stat.UF_IMMUTABLE)
        self.flag(self.folder / "locked", stat.UF_IMMUTABLE | stat.UF_HIDDEN)
        self.flag(self.folder / "append", stat.UF_APPEND)
        self.flag(self.folder, stat.UF_IMMUTABLE)
        state = self.root / "state"
        state.mkdir()
        self.flag(state / "ledger", stat.UF_IMMUTABLE)
        session_deployment.clear_release_flags(self.root)
        self.assertEqual((self.folder / "locked").stat().st_flags, stat.UF_HIDDEN)
        session_deployment.remove_release(self.root)
        for path in (state / "ledger", self.outside / "file"):
            self.assertTrue(path.stat().st_flags & stat.UF_IMMUTABLE)

    def test_external_hardlink_flags_are_untouched(self):
        shared = self.outside / "shared"
        shared.touch()
        (self.folder / "shared").hardlink_to(shared)
        self.flag(shared, stat.UF_IMMUTABLE)
        with self.assertRaisesRegex(ValueError, "outside"):
            session_deployment.clear_release_flags(self.root)
        self.assertTrue(shared.stat().st_flags & stat.UF_IMMUTABLE)

    def test_substituted_directory_is_not_followed(self):
        original = os.open

        def swap(name, flags, **kwargs):
            if name == "lane":
                self.folder.rmdir()
                self.folder.symlink_to(self.outside)
            return original(name, flags, **kwargs)

        with patch.object(os, "open", swap), self.assertRaises(OSError):
            session_deployment.clear_release_flags(self.root)
        self.assertTrue((self.outside / "file").stat().st_flags & stat.UF_IMMUTABLE)


class RemovalTests(TestCase):
    def setUp(self):
        base = Path(self.enterContext(TemporaryDirectory()))
        self.root = base / "root"
        self.root.mkdir()
        self.job = base / "fixture.plist"
        self.job.write_bytes(b"fixture")
        self.job.chmod(0o644)
        self.settings = dict(root=str(self.root), label="fixture", presets={}, accounts={}, bridge_uid=65001,
                             bridge_user="_bridge", caller_uid=503, caller_gid=20)
        self.manifest = dict(settings=self.settings, files=describe({"jobs/fixture.plist": (0o644, b"fixture")}))
        review = self.root / "review.json"
        review.write_text(json.dumps(self.manifest))
        review.chmod(0o400)
        self.approved = digest(review.read_bytes())
        (self.root / "accounts.json").write_text(json.dumps({"/Users/_bridge": "U", "/Groups/_bridge": "G"}))
        self.enterContext(patch.multiple(uninstall, JOBS=base, root_required=lambda: None, protected=lambda path: None,
                                         validate_destination=lambda _: self.root, clear_release_flags=lambda _: None))
        self.enterContext(patch("builtins.print"))
        self.installed = self.enterContext(patch.object(uninstall, "installed", return_value=self.manifest))
        self.scan = self.enterContext(patch.object(admin, "processes", return_value=[]))
        self.enterContext(patch.object(uninstall, "processes", self.scan))
        self.enterContext(patch.object(admin.subprocess, "run"))
        self.run = self.enterContext(patch.object(uninstall, "run"))

    def remove(self):
        uninstall.uninstall(self.root, self.approved, apply=True)

    def test_install_rejects_process_without_account(self):
        with (patch.object(admin, "check_available"), patch.object(admin.pwd, "getpwall", return_value=[]),
              patch.object(admin, "caller_users"), patch.object(admin, "processes", processes),
              patch.object(admin, "run", return_value="42 65001 65001 65001"),
              patch("setup.common.admin.time.monotonic", side_effect=[0, 0, 5]), patch("setup.common.admin.time.sleep"),
              self.assertRaisesRegex(ValueError, "65001")):
            admin.check_accounts_available(self.settings)

    def test_already_stopped_requires_missing_label(self):
        failure = subprocess.CalledProcessError
        for code in (1, 113):
            self.run.side_effect = [failure(5, "bootout"), failure(code, "print")]
            if code == 113:
                uninstall._bootout(self.job)
            else:
                with self.assertRaises(failure):
                    uninstall._bootout(self.job)

    def test_timeout_keeps_registrations_and_accounts(self):
        self.scan.return_value = [(42, {65001})]
        with patch("setup.common.admin.time.monotonic", side_effect=[0, 5]), self.assertRaisesRegex(ValueError, "65001"):
            self.remove()
        self.run.assert_called_once_with(admin.LAUNCHCTL, "bootout", "system", str(self.job))
        self.assertTrue(self.job.exists())
        self.assertTrue((self.root / "review.json").exists())

    def test_retry_after_user_and_plist_removal_checks_remaining_guid(self):
        self.run.side_effect = [None, None, PermissionError()]
        with self.assertRaises(PermissionError):
            self.remove()
        self.assertFalse(self.job.exists())
        self.run.side_effect = lambda *args: "_bridge" if args[-1] == "/Groups" else ""
        with patch.object(uninstall, "account_identity", return_value="other"), self.assertRaisesRegex(ValueError, "identity"):
            self.remove()
        with (patch.object(uninstall, "account_identity", return_value="G"),
              patch.object(uninstall.grp, "getgrnam") as group):
            group.return_value.gr_gid = 65001
            self.remove()
        self.run.assert_called_with(admin.DSCL, ".", "-delete", "/Groups/_bridge")
        self.assertEqual(self.installed.call_count, 1)
        self.assertFalse(self.root.exists())

    def test_retry_partial_tree_rechecks_approval_before_cleanup(self):
        with patch.object(uninstall, "remove_release", side_effect=PermissionError()), self.assertRaises(PermissionError):
            self.remove()
        self.run.reset_mock()
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            uninstall.uninstall(self.root, "0" * 64, apply=True)
        self.remove()
        self.run.assert_not_called()
        self.assertFalse(self.root.exists())
