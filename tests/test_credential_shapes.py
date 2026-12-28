from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]


def invalid_descriptions():
    from portico.credential_shapes import API_KEY_SHAPE
    obj = dict(type="json", max=42, fields={})
    invalid = [None, {}, {"type": "text", "raw": "a"}, dict(obj, max=False), dict(obj, max=0),
               dict(obj, max=1.5), dict(obj, trim=1), dict(obj, reserved=None), dict(obj, unknown=True),
               dict(obj, fields=[]), dict(obj, any_fields=True), dict(type="json", max=1, any_fields=False),
               dict(obj, fields={"a": {"integer": 1}}, optional={"a": {"integer": 1}}),
               dict(API_KEY_SHAPE, prefix={"row": "x", "other": 1}), dict(API_KEY_SHAPE, suffix_min=257),
               dict(API_KEY_SHAPE, suffix_max=None), dict(API_KEY_SHAPE, fields={})]
    for rule in ({}, {"integer": True}, {"integer": 2}, {"pattern": "a", "equals": "a"},
                 {"row": "x"}, {"equals": 1}, {"base64": {}}, {"base64": {"max": True}},
                 {"text": {"max": 10, "forbid": [256]}}, {"text": {"forbid": []}}, {"unknown": "x"}):
        invalid.append(dict(obj, fields={"k": rule}))
    invalid.extend([dict(obj, max=1.0), dict(obj, max=2**31), dict(obj, fields={"v": {"integer": 1.0}})])
    return invalid


def invalid_patterns():
    invalid = []
    for pattern in (r"^x", "x$", r"x\z", r"\d", r"\w", r"\s", r"\b", r"(x)\1", "é", ".",
                    "(?=x)", "(?!x)", "(?<=x)", "(?<!x)", "(?i)x", "(?i:x)", "x*?", "x++",
                    "x??", "x{1,2}+", "x{2}?", "(?>x)", "[a&&b]", "[a--b]", "[", "(", "a{3,2}"):
        invalid.extend([dict(type="text", max=10, raw=pattern),
                        dict(type="json", max=10, fields={}, optional={"x": {"pattern": pattern}})])
    return invalid


class CredentialShapes(unittest.TestCase):
    def test_reject_descriptions(self):
        from portico.credential_shapes import compile_shape

        for shape in invalid_descriptions():
            with self.subTest(shape=shape), self.assertRaises(ValueError):
                compile_shape(shape)

    def test_pattern_subset(self):
        from portico.credential_shapes import compile_shape

        for shape in invalid_patterns():
            with self.subTest(shape=shape), self.assertRaises(ValueError):
                compile_shape(shape)

    def test_deep_and_malformed_values(self):
        from portico.credential_shapes import compile_shape

        shape = compile_shape(dict(type="json", max=65536, any_fields=True))
        for value in ("[" * 5000 + "]" * 5000, '{"\\ud800":"test"}', '{"x":"\ud800"}',
                      '{"\\u0061bc":"test"}', '{"test":"abc"}'):
            with self.assertRaisesRegex(ValueError, "^invalid credential$"):
                shape.validate(value, bootstrap="abc")

    def test_registration(self):
        from portico.plugins import LanePlugin, build_drivers

        for kinds, shapes in (({"x": str}, {}), ({}, {"x": {}}), ({"x": str}, {"x": {"type": "text"}})):
            with self.assertRaises(ValueError):
                build_drivers([LanePlugin("fixture", {}, credential_kinds=kinds, credential_shapes=shapes)])

    def test_bridge_imports(self):
        modules = {"lanes", "lanes.hook_index", "lanes.presets", "lanes.source", "lanes.passthrough",
                   "presets"}
        from lanes.presets import current
        for module in current().route_plugins:
            modules.update((module, module.rpartition(".")[0]))
        for module in ("adapters.file", "runtime.linux.bridge"):
            prepare = "runtime.linux.bridge.route_index(); " if module == "runtime.linux.bridge" else ""
            output = subprocess.check_output([
                sys.executable, "-c", f"import sys, {module}; {prepare}"
                "print(*[m for m in sys.modules if m.startswith(('lanes', 'presets')) or m.endswith('.deployment_shapes')])",
            ], cwd=ROOT, text=True)
            self.assertLessEqual(set(output.split()), modules)
