from tests import require_presets

require_presets("gemini", "github", "jev", "anthropic", "openai_compatible")

from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from adapters import ENABLED, by_kind, file
from adapters.mac import compiler_inputs, source_table
from setup.mac.verify_review import PACKAGES
from lanes.presets import using
from lanes.registration import source_snapshot
from setup.mac.sections import secret_inputs
from setup.mac.lane_deployment import binding_bytes, render
from runtime.mac.tests.swift import compile_test

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/deploy_snapshots/fixtures"


class MacSources(TestCase):
    def setUp(self):
        self.file = json.loads((FIXTURES / "mac-file.json").read_bytes())
        self.enterContext(using(self.file["presets"]))
        self.data = render(**self.file, snapshot=source_snapshot())[0]["lane-bindings.json"][1]

    def test_selected_inputs(self):
        self.assertIn("secrets/alternate", secret_inputs(self.file))
        with TemporaryDirectory() as tmp:
            args = compiler_inputs(self.file, Path(tmp), "-", "-")
            self.assertIn(ROOT / "adapters/file/FileSource.swift", args)
            self.assertNotIn("-D", args)
            for kind in ENABLED.keys() - {file.kind}:
                self.assertNotIn(getattr(by_kind(kind), "mac_flag", None), args)
            with self.assertRaises(ValueError):
                compiler_inputs(self.file, Path(tmp), "archive", "0" * 64)

    def test_source_table(self):
        local = SimpleNamespace(kind="local", mac_type="LocalStore")
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            first = source_table(work, [local, file]).read_bytes()
            self.assertEqual(first, source_table(work, [file, local]).read_bytes())
            for field in ("kind", "mac_type"):
                for value in ('a"b', "a\n", "a\nb", "", "1a", "a.b", "a()", "é", "_", None):
                    with self.subTest(field=field, value=value), patch.object(local, field, value):
                        with self.assertRaises(ValueError):
                            source_table(work, [local])
            self.assertEqual(first, (work / "SourceTable.swift").read_bytes())

    def local_checkout(self, work):
        root = work / "checkout"
        for package in (*PACKAGES, "adapters"):
            shutil.copytree(ROOT / package, root / package, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        (root / "site").mkdir()
        (root / "site/adapters.json").write_text('{"local":"selftest_store"}')
        store = root / "adapters/selftest_store"
        store.mkdir()
        (store / "__init__.py").write_text("""
from adapters import Deployment, Input

kind = "local"
fixed_item = True
fields = set()
modules = ("__init__.py",)
mac_swift = "LocalStore.swift"
mac_type = "LocalStore"

def template_ref(lane, index, bootstrap):
    return {"kind": kind, "name": lane}

def identity(ref):
    return ref["name"]

def deployment(settings, refs):
    return Deployment({relative(ref): Input(1024, bytes.decode) for ref in refs})

def validate_ref(ref):
    if ref.keys() != {"kind", "name"} or ref["kind"] != kind or not ref["name"]:
        raise ValueError()

def relative(ref):
    return "secrets/" + ref["name"]
""")
        (store / "LocalStore.swift").write_text("""
import Foundation

struct LocalStore: SecretSource {
    let kind = "local"
    let identity: String
    var input: String { "secrets/" + identity }
    static func decode(_ record: [String: String]) throws -> Self {
        guard let name = record["name"] else { throw WireError.malformed }
        return Self(identity: name)
    }
    func caller(_ value: String) throws -> SecretReference { throw WireError.malformed }
    func resolve(uid: uid_t, gid: gid_t, budget: Budget, maximum: Int) -> Secret? { nil }
}
""")
        return root

    def test_local_deployment(self):
        require_presets("openai_image", "colab")
        from setup.mac.tests.test_lane_deployment import PYTHON

        work = Path(self.enterContext(TemporaryDirectory()))
        root = self.local_checkout(work)
        for platform in ("mac", "linux"):
            command = [sys.executable, "-B", "-m", f"setup.{platform}.settings", "template", "--source", "local"]
            if platform == "linux":
                command.append("--with-openai-image")
            colab = json.loads(subprocess.check_output([*command, "--with-colab"], cwd=root))
            self.assertEqual(colab["accounts"]["colab-gpu"]["binding"], {"kind": "local", "name": "colab-gpu"})
            settings = json.loads(subprocess.check_output(command, cwd=root))
            for lane, account in settings["accounts"].items():
                name = "openai-api" if lane == "openai-image" else lane
                self.assertEqual(account["binding"], {"kind": "local", "name": name})
                if account.get("prefix") == "REPLACE":
                    account["prefix"] = "example-"
            if platform == "mac":
                settings["python"] = PYTHON
            else:
                pricing = settings["accounts"]["openai-image"]["image_budget"]["pricing"]
                pricing.update(usd_per_million_tokens={"text_input": "1", "image_input": "2", "image_output": "3"},
                               max_output_image_tokens={"1024x1024": {"low": 20}}, max_reference_image_tokens=100)
            script = """
import json, sys
from pathlib import Path
from adapters.mac import compiler_inputs
from setup.mac import verify_review as mac
from setup.linux import verify_review as linux

settings = json.load(sys.stdin)
work = Path.cwd().parent
stage = work / sys.argv[1]
if sys.argv[1] == "mac":
    args = compiler_inputs(settings, work, "-", "-")
    assert Path.cwd() / "adapters/selftest_store/LocalStore.swift" in args
    assert Path.cwd() / "adapters/file/FileSource.swift" not in args
    binary = work / "bridge"
    binary.write_bytes(b"synthetic")
    approval = mac.build(settings, binary, stage)
    mac.bundle(stage, approval)
else:
    approval = linux.build(settings, None, None, stage)
    linux.bundle(stage, approval)
    settings["accounts"]["openai-image"]["binding"]["name"] = "other"
    files = linux.approved_files(settings)
    assert any("other" in row["binding"].values() for row in json.loads(files["lane-bindings.json"][1]))
"""
            subprocess.run([sys.executable, "-B", "-c", script, platform], cwd=root,
                           input=json.dumps(settings).encode(), check=True, timeout=60)
            release = work / platform / "release" if platform == "mac" else work / platform
            rows = json.loads((release / "lane-bindings.json").read_bytes())
            self.assertEqual({row["lane"]: row["binding"] for row in rows},
                             {lane: account["binding"] for lane, account in settings["accounts"].items()})
            self.assertFalse((release / "python/adapters/file").exists())
            if platform == "linux":
                self.assertTrue((release / "python/adapters/selftest_store/__init__.py").is_file())
                self.assertEqual(json.loads((release / "python/adapters/selected.json").read_bytes()),
                                 {"local": "selftest_store"})

    @skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "requires Darwin Swift")
    def test_local_source(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = self.local_checkout(work)
            (work / "main.swift").write_text("""
import Foundation

func reference(_ kind: String) throws -> SecretReference {
    try SecretReference.decode([Data("kind".utf8): kind, Data("name".utf8): "example"])
}
let source = try reference("local").source
precondition(source is LocalStore && source.identity == "example")
do {
    _ = try reference("file")
    fatalError("unselected source")
} catch WireError.malformed {}
""")
            script = """
import subprocess
from pathlib import Path
from adapters.mac import compiler_inputs
work = Path.cwd().parent
settings = {"accounts": {"lane": {"binding": {"kind": "local", "name": "example"}}}, "presets": {}}
args = compiler_inputs(settings, work, "-", "-")
assert all(Path(arg).name != "FileSource.swift" for arg in args)
args.remove(Path.cwd() / "runtime/mac/BridgeMain.swift")
subprocess.run(["swiftc", "-swift-version", "5", "-module-cache-path", work / "cache",
                *args, work / "main.swift", "-o", work / "check"], check=True)
"""
            subprocess.run([sys.executable, "-B", "-c", script], cwd=root, check=True, timeout=90)
            subprocess.run([work / "check"], check=True, timeout=10)

    def test_bindings(self):
        with patch("setup.mac.lane_deployment.binding_bytes", wraps=binding_bytes) as encode:
            render(**self.file, snapshot=source_snapshot())
        original, = encode.call_args.args
        self.assertEqual(binding_bytes(original), self.data)
        for key, value in [("max", 1), ("other", True), ("trim", 1)]:
            rows = deepcopy(original)
            rows[0]["credential_shape"][key] = value
            with self.assertRaises(ValueError):
                binding_bytes(rows)
        rows = deepcopy(original)
        with self.assertRaisesRegex(ValueError, "oversized"):
            binding_bytes(rows * 25)
        del rows[0]["credential_shape"]
        with self.assertRaises(ValueError):
            binding_bytes(rows)

    @skipUnless(sys.platform == "darwin", "requires Darwin Swift")
    def test_protected_inputs_and_decode(self):
        with TemporaryDirectory() as tmp:
            executable = Path(tmp, "file-checks")
            compile_test(executable, "FileChecks")
            subprocess.run([executable], input=self.data, check=True, timeout=10)

    @skipUnless(sys.platform == "darwin", "requires Darwin Swift")
    def test_signed_file_only_build(self):
        with TemporaryDirectory() as tmp:
            manifests = []
            for name in ("one", "two"):
                stage = Path(tmp, name)
                subprocess.run(["sh", "setup/mac/build.sh", FIXTURES / "mac-file.json", stage, "-", "-"],
                               env={**os.environ, "PYTHON_BIN": sys.executable, "TMPDIR": tmp}, cwd=ROOT,
                               check=True, timeout=120, stdout=subprocess.PIPE)
                symbols = subprocess.check_output(["nm", stage / "release/worker-bridge"])
                for symbol in (b"run_command_async", b"free_mem", b"abort_and_free_handle"):
                    self.assertNotIn(symbol, symbols)
                for kind in ENABLED.keys() - {file.kind}:
                    if source_type := getattr(by_kind(kind), "mac_type", None):
                        self.assertNotIn(source_type.encode(), symbols)
                manifests.append((stage / "review.json").read_bytes())
            self.assertEqual(*manifests)
