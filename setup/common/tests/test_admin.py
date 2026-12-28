from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from setup.common import admin


class AdminTests(TestCase):
    def test_root_is_required(self):
        with patch.object(admin.os, "geteuid", return_value=1):
            with self.assertRaisesRegex(ValueError, "root"):
                admin.root_required()
        with patch.object(admin.os, "geteuid", return_value=0):
            self.assertIsNone(admin.root_required())

    def test_each_user_or_group_collision_is_rejected(self):
        lookups = ((admin.pwd, "getpwnam"), (admin.pwd, "getpwuid"),
                   (admin.grp, "getgrnam"), (admin.grp, "getgrgid"))
        for collision in range(5):
            mocks = [Mock(side_effect=None if index == collision else KeyError()) for index in range(4)]
            with patch.object(lookups[0][0], lookups[0][1], mocks[0]), \
                 patch.object(lookups[1][0], lookups[1][1], mocks[1]), \
                 patch.object(lookups[2][0], lookups[2][1], mocks[2]), \
                 patch.object(lookups[3][0], lookups[3][1], mocks[3]):
                if collision < 4:
                    with self.assertRaisesRegex(ValueError, "already exists"):
                        admin.check_available("fixture", 1200)
                else:
                    self.assertIsNone(admin.check_available("fixture", 1200))

    def test_ownership_modes_types_and_platform_extra_checks_are_all_required(self):
        for uid, mode, extra, accepted in (
                (0, stat.S_IFREG | 0o444, True, True),
                (0, stat.S_IFDIR | 0o755, True, True),
                (1, stat.S_IFREG | 0o444, True, False),
                (0, stat.S_IFREG | 0o464, True, False),
                (0, stat.S_IFREG | 0o446, True, False),
                (0, stat.S_IFLNK | 0o444, True, False),
                (0, stat.S_IFREG | 0o444, False, False)):
            with self.subTest(uid=uid, mode=mode, extra=extra):
                path = Mock(parents=())
                path.lstat.return_value = SimpleNamespace(st_uid=uid, st_mode=mode)
                if accepted:
                    self.assertIsNone(admin.protected(path, extra_check=lambda _: extra))
                else:
                    with self.assertRaisesRegex(ValueError, "unprotected path"):
                        admin.protected(path, extra_check=lambda _: extra)

    def test_exclusive_write_preserves_existing_files_and_cleans_failed_new_files(self):
        with TemporaryDirectory() as directory, patch.object(admin.os, "fchown") as ownership:
            path = Path(directory) / "payload"
            admin.write_file(path, b"fixture", 0o440, 1200, 1300)
            self.assertEqual(path.read_bytes(), b"fixture")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o440)
            self.assertEqual(ownership.call_args.args[1:], (1200, 1300))
            with self.assertRaises(FileExistsError):
                admin.write_file(path, b"replacement", 0o444)
            self.assertEqual(path.read_bytes(), b"fixture")
            broken = Path(directory) / "broken"
            ownership.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                admin.write_file(broken, b"fixture", 0o444)
            self.assertFalse(broken.exists())
