from base64 import b64decode, b64encode
from dataclasses import replace
from io import BytesIO
from random import Random
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from lanes.api import http_transport
from presets.github import smart_http
from presets.github.tests import test_github
from presets.github.tests.test_github import SECRET, SETTINGS
from lanes.registration import configured_snapshot, source_snapshot
from portico.contracts import ProviderFailure
from runtime.common.inference_worker import _complete
from runtime.common.worker_auth import WorkerAuth

ROOT = Path(__file__).resolve().parents[3]
CLIENTS = ROOT / "clients" / "github"


def packet(body):
    return f"{len(body) + 4:04x}".encode("ascii") + body


AD = packet(b"version 2\n") + b"0000"
FETCH = packet(b"command=fetch\n") + b"00010000"


class SmartHttpTests(TestCase):
    def setUp(self):
        self.fixture = test_github.GitHubTests()
        self.fixture.setUp()

    def job(self, name, body, *, inputs=None, response=None, output=None, expires=None):
        fixture = self.fixture
        payload = fixture.payload(name, inputs or {})
        job = fixture.job(payload)
        job = replace(job, response_limit_bytes=response or job.response_limit_bytes,
                      output_limit_bytes=output or job.output_limit_bytes, expires_at=expires or job.expires_at)
        fixture.transport.send.reset_mock()
        fixture.transport.send.side_effect = body if isinstance(body, Exception) else None
        fixture.transport.send.return_value = body
        auth = WorkerAuth(None, job, fixture.snapshot, transport=fixture.transport, claim=fixture.claim)
        return _complete(job, payload, snapshot=fixture.snapshot, image_limit=1, auth=auth)

    def test_fixed_upload_pack_paths_and_basic_header(self):
        for name, method, path, request in (
            ("git.advertise", "GET", "/info/refs?service=git-upload-pack", b""),
            ("git.upload_pack", "POST", "/git-upload-pack", FETCH),
        ):
            with self.subTest(name=name):
                inputs = {"request": b64encode(request).decode()} if request else {}
                self.assertEqual(b64decode(self.job(name, AD, inputs=inputs).result["body"]), AD)
                sealed = self.fixture.transport.send.call_args.args[0].request
                self.assertEqual((sealed.method, sealed.url, sealed.body),
                                 (method, "https://github.com/Acme/widgets.git" + path, request))
                headers = dict(sealed.headers)
                self.assertEqual(headers["git-protocol"], "version=2")
                self.assertEqual(headers["authorization"], "Basic " + b64encode(
                    ("x-access-token:" + SECRET).encode()).decode())
                if method == "POST":
                    self.assertEqual(headers["content-type"], "application/x-git-upload-pack-request")
                    self.assertEqual(headers["accept"], "application/x-git-upload-pack-result")
                else:
                    self.assertNotIn("content-type", headers)
                contract = self.fixture.snapshot.operations["github." + name].operations["github." + name]
                self.assertFalse(contract.mutation)

    def test_entry_and_worker_reject_scope_and_malformed_requests(self):
        for value in (b"0000", b"0002", b"zzzz", b"ffff", FETCH[:-1], FETCH + b"0000",
                      packet(b"command=fetch\n") + b"0000",
                      packet(b"command=receive-pack\n") + b"00010000",
                      packet(b"want " + b"a" * 40 + b"\n") + b"0000"):
            self.check_rejection("git.upload_pack", {"request": b64encode(value).decode()})
        self.check_rejection("git.upload_pack", {"request": "%%%="})
        self.check_rejection("git.advertise", {"repo": "outside"})
        self.check_rejection("git.advertise", {"repo": "../receive-pack"})

    def check_rejection(self, name, inputs):
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            self.job(name, AD, inputs=inputs)
        self.fixture.transport.send.assert_not_called()
        dispatch = Mock()
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            self.fixture.entry(self.fixture.payload(name, inputs), SETTINGS, dispatch)
        dispatch.assert_not_called()

    def test_fixed_errors_and_reflection(self):
        v0 = packet(b"# service=git-upload-pack\n") + b"0000" + packet(b"v0\n") + b"0000"
        for body, options, error in (
            (v0, {}, "protocol_unsupported"),
            (AD[:-1], {}, "upstream_failure"),
            (AD, {"response": 5}, "response_too_large"),
            (AD, {"output": 5}, "response_too_large"),
            (AD, {"expires": monotonic() - 1}, "request_timeout"),
            (TimeoutError(), {}, "request_timeout"),
            (AD[:-4] + packet(SECRET.encode()) + b"0000", {}, "upstream_failure"),
            (AD[:-4] + packet(b64encode(b"x" + SECRET.encode() + b"yz")) + b"0000", {}, "upstream_failure"),
            (AD[:-4] + packet(b64encode(("x-access-token:" + SECRET).encode())) + b"0000", {}, "upstream_failure"),
            (AD[:-4] + packet(SECRET.encode("utf-16-le")) + b"0000", {}, "upstream_failure"),
        ):
            with self.subTest(error=error, options=options), self.assertRaisesRegex(ProviderFailure, error):
                self.job("git.advertise", body, **options)

    def test_transport_does_not_follow_redirect_and_limits_binary_read(self):
        self.job("git.advertise", AD)
        authorized = self.fixture.transport.send.call_args.args[0]
        outbound = http_transport._urllib_request(authorized.request)
        handler = http_transport._NoRedirect()
        self.assertIsNone(handler.redirect_request(outbound, None, 302, "redirect", {},
                                                  "https://elsewhere.invalid"))
        with patch.object(http_transport, "build_opener") as factory:
            factory.return_value.open.side_effect = HTTPError(outbound.full_url, 302, "redirect", {}, BytesIO())
            with self.assertRaises(ProviderFailure) as failure:
                http_transport.UrllibTransport().send(authorized)
            self.assertEqual(failure.exception.status, 302)
            factory.return_value.open.assert_called_once()
        with self.assertRaisesRegex(ProviderFailure, "response_too_large"):
            http_transport._read_body(BytesIO(AD), 5, authorized.request)

    def test_entry_uses_deployed_operation_limits(self):
        payload = self.fixture.payload("git.upload_pack", {"request": b64encode(FETCH).decode()})
        dispatch = Mock()
        self.fixture.entry(payload, SETTINGS, dispatch)
        assignment = dispatch.call_args.args[2]
        self.assertEqual((assignment.response_limit_bytes, assignment.output_limit_bytes),
                         (64 * 1024**2, 86 * 1024**2))
        runtime = {"github-repo-ops": {**SETTINGS["github-repo-ops"], "operation_limits": {
            payload["operation"]: {"response_limit": 1024, "output_limit": 2048}}}}
        self.fixture.entry(payload, runtime, dispatch)
        assignment = dispatch.call_args.args[2]
        self.assertEqual((assignment.response_limit_bytes, assignment.output_limit_bytes), (1024, 2048))

    def test_helper_advertises_only_stateless_connect(self):
        result = subprocess.run([sys.executable, str(CLIENTS / "git-remote-portico")],
                                input=b"capabilities\n\n", check=True, capture_output=True)
        self.assertEqual(result.stdout, b"stateless-connect\n\n")


@skipUnless(shutil.which("git"), "git is required for the local upload-pack test")
class LocalGitTests(TestCase):
    def test_clone_fetch_ls_remote_pull_and_push_guidance(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            upstream, clone = root / "upstream", root / "clone"
            fixture = root / "fake_portico.py"
            fixture.write_text(FAKE_PORTICO)
            env = {**os.environ, "PATH": str(CLIENTS) + os.pathsep + os.environ["PATH"],
                   "PGH_PORTICO": shlex.join([sys.executable, "-B", str(fixture), str(upstream), str(ROOT)]),
                   "PGH_SEAT": "github-repo-ops", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

            def git(cwd, *args, check=True):
                result = subprocess.run(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                         "-C", str(cwd), *args], env=env, capture_output=True, timeout=30)
                if check:
                    self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                return result

            git(root, "init", "--initial-branch=main", str(upstream))
            data = Random(10).randbytes(6 * 1024 * 1024)
            (upstream / "data").write_bytes(data)
            git(upstream, "add", "data")
            git(upstream, "commit", "-m", "initial")
            url = "portico::Acme/widgets"
            git(root, "clone", url, str(clone))
            self.assertEqual((clone / "data").read_bytes(), data)
            git(upstream, "commit", "--allow-empty", "-m", "second")
            tip = git(upstream, "rev-parse", "HEAD").stdout.strip()

            def pgh_push():
                return subprocess.run([str(CLIENTS / "pgh"), "--json", "push", "Acme/widgets", "main"],
                                      cwd=clone, env=env, capture_output=True, timeout=30)

            missing = pgh_push()
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn(b"Fetch it first", missing.stderr)
            self.assertIn(tip + b"\trefs/heads/main", git(clone, "ls-remote", "origin").stdout)
            git(clone, "fetch")
            self.assertEqual(git(clone, "rev-parse", "origin/main").stdout.strip(), tip)
            git(clone, "pull", "--ff-only")
            self.assertEqual(git(clone, "rev-parse", "HEAD").stdout.strip(), tip)
            result = git(clone, "push", "origin", "main", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"pgh push", result.stderr)
            git(clone, "commit", "--allow-empty", "-m", "local")
            result = pgh_push()
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            reply = json.loads(result.stdout)["result"]
            self.assertEqual(reply["sha"].encode(), git(clone, "rev-parse", "HEAD").stdout.strip())
            self.assertEqual(reply["commits"], 1)


FAKE_PORTICO = """
from dataclasses import asdict, replace
import json
import os
import subprocess
import sys

source, checkout = sys.argv[1:]
sys.path.insert(0, checkout)
from presets.github.tests.test_github import GitHubTests
from runtime.common.inference_worker import _complete
from runtime.common.worker_auth import WorkerAuth

class Transport:
    def send(self, authorized):
        request = authorized.request
        options = ['--advertise-refs'] if request.method == 'GET' else []
        body = subprocess.run(['git', 'upload-pack', '--stateless-rpc', *options, source],
                              input=request.body, stdout=subprocess.PIPE, check=True,
                              env={**os.environ, 'GIT_PROTOCOL': 'version=2'}).stdout
        return b'001e# service=git-upload-pack\\n0000' + body if options else body

payload = json.load(sys.stdin)
name = payload["operation"]
if name == "github.ref.get":
    branch = payload["input"]["branch"]
    sha = subprocess.check_output(["git", "-C", source, "rev-parse", "refs/heads/" + branch]).decode().strip()
    print(json.dumps({"result": {"ref": {"ref": "refs/heads/" + branch, "object": {"sha": sha}}}}))
    sys.exit(0)
if name == "github.repo.get":
    print(json.dumps({"result": {"repository": {"default_branch": "main"}}}))
    sys.exit(0)
if name == "github.push":
    data = payload["input"]
    expected = subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"]).decode().strip()
    assert data["expected"] == expected and len(data["commits"]) == 1
    assert data["commits"][0]["parents"] == [expected]
    print(json.dumps({"result": {"sha": data["tip"], "commits": len(data["commits"])}}))
    sys.exit(0)
fixture = GitHubTests()
fixture.setUp()
contract = fixture.snapshot.operations[name].operations[name]
job = replace(fixture.job(payload), response_limit_bytes=contract.response_limit_bytes,
              output_limit_bytes=contract.output_limit_bytes)
auth = WorkerAuth(None, job, fixture.snapshot, transport=Transport(), claim=fixture.claim)
print(json.dumps(asdict(_complete(job, payload, snapshot=fixture.snapshot, image_limit=1, auth=auth))))
"""
