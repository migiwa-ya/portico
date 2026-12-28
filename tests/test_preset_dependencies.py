"""Check static package boundaries, including imports inside functions."""

import ast
import json
from importlib.util import resolve_name
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1]
CORE = {"adapters", "portico", "lanes", "setup", "runtime"}
EXCEPTIONS = set()


def imports(path):
    package = ".".join(path.parent.parts)
    for node in ast.walk(ast.parse((ROOT / path).read_bytes(), filename=str(path))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            name = resolve_name("." * node.level + (node.module or ""), package)
            for alias in node.names:
                yield name + "." + alias.name


class PresetDependencies(TestCase):
    def test_runtime_does_not_import_setup(self):
        for path in (ROOT / "runtime").rglob("*.py"):
            relative = path.relative_to(ROOT)
            if "tests" not in relative.parts:
                for name in imports(relative):
                    self.assertNotEqual(name.partition(".")[0], "setup", (relative, name))

    def test_imports(self):
        allowed = {}
        for manifest in (ROOT / "presets").glob("*/preset.json"):
            data = json.loads(manifest.read_bytes())
            allowed[data["name"]] = {data["name"]}.union(*data.get("requires", {}).values())
        violations = set()
        for path in ROOT.rglob("*.py"):
            path = path.relative_to(ROOT)
            if {".git", ".tmp", "__pycache__"}.intersection(path.parts):
                continue
            owner = path.parts[0]
            test = "tests" in path.parts or path.name.startswith("test_")
            for name in imports(path):
                target, _, rest = name.partition(".")
                if owner == "presets":
                    if target == "presets" and rest.partition(".")[0] not in allowed.get(path.parts[1], ()):
                        violations.add((str(path), name))
                    if not test and target not in CORE | {"presets"} and (ROOT / target).is_dir():
                        violations.add((str(path), name))
                elif owner in CORE and not test and target == "presets":
                    violations.add((str(path), name))
        self.assertEqual(violations, set(EXCEPTIONS))
