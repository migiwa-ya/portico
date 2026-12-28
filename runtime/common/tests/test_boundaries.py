import ast
from pathlib import Path
from unittest import TestCase


COMMON = Path(__file__).resolve().parents[1]


def shared_sources():
    for root in (COMMON, COMMON.parents[1] / "setup/common"):
        for path in root.rglob("*.py"):
            if "tests" not in path.relative_to(root).parts:
                yield path


class CommonBoundaryTests(TestCase):
    def test_credential_character_class_has_one_definition(self):
        character_class = "[A-Za-z0-9._-]"
        definitions = []
        for directory in (COMMON, COMMON.with_name("linux")):
            for path in directory.glob("*.py"):
                for node in ast.walk(ast.parse(path.read_text())):
                    if (isinstance(node, ast.Constant)
                            and ((isinstance(node.value, str) and character_class in node.value)
                                 or (isinstance(node.value, bytes) and character_class.encode() in node.value))):
                        definitions.append(path)
        self.assertEqual(definitions, [COMMON / "__init__.py"])

    def test_shared_sources_do_not_import_platform_adapters(self):
        forbidden = {"mac", "linux", "darwin", "plistlib", "syslog", "ctypes",
                     "lane_plist", "worker_seatbelt", "python_release"}
        for path in shared_sources():
            with self.subTest(file=path.name):
                for node in ast.walk(ast.parse(path.read_text())):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        names = [node.module or "", *(alias.name for alias in node.names)]
                    else:
                        continue
                    self.assertFalse({part for name in names for part in name.split(".")} & forbidden)

    def test_shared_sources_do_not_embed_platform_paths_or_mechanisms(self):
        forbidden = ("/Library", "/System", "launchd", "launchctl", "dscl", "codesign",
                     "Seatbelt", "AUDIT_TOKEN", "LOCAL_PEERTOKEN", "SO_PEERCRED", "systemd",
                     "/proc/", "nftables", "bubblewrap", "seccomp", "darwin", "setup/mac", "setup/linux", "runtime/mac", "runtime/linux")
        for path in shared_sources():
            with self.subTest(file=path.name):
                tree = ast.parse(path.read_text())
                for node in ast.walk(tree):
                    if isinstance(node, ast.Constant) and isinstance(node.value, str):
                        for value in forbidden:
                            self.assertNotIn(value, node.value)
                    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                        self.assertNotEqual((node.value.id, node.attr), ("sys", "platform"))
