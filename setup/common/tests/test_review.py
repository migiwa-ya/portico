import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from setup.common import verify_review as review
from setup.common.uninstall import uninstall


class ReviewTests(TestCase):
    def generated(self, settings):
        return {"release/runtime.json": (0o444, b"fixture settings")}

    def build(self, folder):
        source = folder / "shared.py"
        source.write_bytes(b"fixture code")
        binary = folder / "bridge"
        binary.write_bytes(b"fixture bridge")
        stage = folder / "stage"
        packages = [(Path("setup/common/shared.py"), source)]
        digest = review.build({}, binary, stage, approved_files=self.generated, package_files=packages)
        return stage, digest, packages

    def test_bundle_checks_shared_code_bytes_and_modes(self):
        with TemporaryDirectory() as directory:
            stage, digest, packages = self.build(Path(directory))
            manifest, files = review.bundle(stage, digest, approved_files=self.generated, package_files=packages)
            self.assertEqual(files["release/python/setup/common/shared.py"], (0o444, b"fixture code"))
            self.assertEqual(set(manifest["files"]), set(files))
            code = stage / "release/python/setup/common/shared.py"
            code.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "mode"):
                review.bundle(stage, digest, approved_files=self.generated, package_files=packages)
            code.write_bytes(b"changed code")
            code.chmod(0o444)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                review.bundle(stage, digest, approved_files=self.generated, package_files=packages)

    def test_bundle_rejects_missing_or_extra_reviewed_files_and_wrong_approval(self):
        for change in ("missing", "extra"):
            with self.subTest(change=change), TemporaryDirectory() as directory:
                stage, digest, packages = self.build(Path(directory))
                path = stage / review.MANIFEST
                manifest = json.loads(path.read_bytes())
                if change == "missing":
                    del manifest["files"]["release/python/setup/common/shared.py"]
                else:
                    manifest["files"]["release/unexpected"] = {"mode": 0o444, "sha256": "0" * 64}
                raw = json.dumps(manifest).encode()
                path.chmod(0o644)
                path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, "manifest SHA-256"):
                    review.bundle(stage, digest, approved_files=self.generated, package_files=packages)
                with self.assertRaisesRegex(ValueError, "file list"):
                    review.bundle(stage, review.digest(raw), approved_files=self.generated, package_files=packages)

    def test_installed_checks_all_targets_with_injected_ownership_policy(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            jobs = root / "service-jobs"
            jobs.mkdir()
            (root / "runtime").write_bytes(b"runtime")
            (jobs / "service").write_bytes(b"service")
            for path in (root / "runtime", jobs / "service"):
                path.chmod(0o444)
            manifest = {"settings": {"root": str(root)}, "files": review.describe({
                "release/runtime": (0o444, b"runtime"), "jobs/service": (0o444, b"service"),
            })}
            raw = json.dumps(manifest).encode()
            (root / review.MANIFEST).write_bytes(raw)
            ownership, extra = Mock(), Mock()
            result = review.inspect_installed(root, review.digest(raw), directories={"jobs": jobs},
                                              check_path=ownership, check_file=extra)
            self.assertEqual(result, manifest)
            self.assertEqual([call.args[0] for call in ownership.call_args_list],
                             [root / review.MANIFEST, root / "runtime", jobs / "service"])
            self.assertEqual(extra.call_count, 2)
            ownership.side_effect = ValueError("unprotected target")
            with self.assertRaisesRegex(ValueError, "unprotected target"):
                review.inspect_installed(root, review.digest(raw), directories={"jobs": jobs},
                                         check_path=ownership, check_file=extra)


class UninstallTests(TestCase):
    def test_dry_run_verifies_then_lists_without_root_or_removal(self):
        manifest = {"settings": {"root": "/fixture", "presets": {}}}
        verify, validate, require_root, remove = Mock(return_value=manifest), Mock(), Mock(), Mock()
        plan = Mock(return_value=(("service", Path("/fixture"), "account"), remove))
        from unittest.mock import patch

        with patch("builtins.print") as output:
            uninstall(Path("/fixture"), "approval", verify=verify, validate=validate,
                      plan=plan, require_root=require_root)
        verify.assert_called_once_with(Path("/fixture"), "approval")
        validate.assert_called_once_with(manifest["settings"])
        self.assertEqual([call.args[0] for call in output.call_args_list], ["service", Path("/fixture"), "account"])
        require_root.assert_not_called()
        remove.assert_not_called()

    def test_apply_requires_root_and_verification_before_removal(self):
        events = []
        remove = Mock(side_effect=lambda: events.append("remove"))
        require_root = Mock(side_effect=lambda: events.append("root"))
        verify = Mock(side_effect=lambda *_: events.append("verify") or {"settings": {"presets": {}}})
        from unittest.mock import patch

        with patch("builtins.print"):
            uninstall(Path("/fixture"), "approval", apply=True, verify=verify,
                      validate=Mock(), plan=lambda *_: ((), remove), require_root=require_root)
        self.assertEqual(events, ["root", "verify", "remove"])
        remove.reset_mock()
        verify.side_effect = ValueError("invalid review")
        with self.assertRaisesRegex(ValueError, "invalid review"):
            uninstall(Path("/fixture"), "approval", apply=True, verify=verify,
                      validate=Mock(), plan=lambda *_: ((), remove), require_root=require_root)
        remove.assert_not_called()


class PackageFilesBytecodeTests(TestCase):
    """Bytecode caches never enter an approved bundle, even when present in the checkout."""

    def test_pycache_and_pyc_are_not_packaged(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from setup.common.verify_review import package_files
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("lanes/__init__.py", "lanes/__pycache__/__init__.cpython-314.pyc",
                         "lanes/stray.pyc", "setup/__init__.py", "setup/mac/__pycache__/admin.cpython-314.pyc",
                         "setup/mac/admin.py"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_bytes(b"")
            packaged = {relative.as_posix() for relative, _ in
                        package_files(root, packages=("lanes", "setup"), required_files={"lanes/__init__.py"},
                                      setup_files={"setup/mac/admin.py"})}
        self.assertEqual(packaged, {"lanes/__init__.py", "setup/__init__.py", "setup/mac/admin.py"})
