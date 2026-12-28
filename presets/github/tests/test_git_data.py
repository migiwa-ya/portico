from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from hashlib import sha1
import json
import os
from pathlib import Path
import shlex
import shutil
from socket import socketpair
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import TestCase, skipUnless
from urllib.parse import urlsplit

from lanes.registration import configured_snapshot, source_snapshot
from portico.contracts import ErrorCode, ProviderFailure
from portico.operation import result_from_wire
from portico.worker_exchange import exchange_with_worker
from runtime.common.inference_worker import _complete, run_worker
from runtime.common.lane_daemon import LaneDaemon
from runtime.common.worker_auth import WorkerAuth

from . import test_github as fixtures


BRANCH = "work/topic"
TIP = "refs/heads/" + BRANCH
IDENT = {"name": "Alice", "email": "alice@example.test", "date": "2026-12-07T09:31:42+09:30"}
COMMITTER = dict(IDENT, date="2026-12-06T17:52:10-05:45")
PUSH = "push"
DELETE = "branch.delete"


def oid(kind, raw):
    return sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest()


def tree_id(entries):
    def path_key(entry):
        return (entry["path"] + ("/" if entry["type"] == "tree" else "")).encode()

    return oid("tree", b"".join(
        (entry["mode"].lstrip("0") + " " + entry["path"] + "\0").encode()
        + bytes.fromhex(entry["sha"]) for entry in sorted(entries, key=path_key)))


def commit_id(commit):
    rows = ["tree " + commit["tree"], *("parent " + sha for sha in commit["parents"])]
    for role in ("author", "committer"):
        person = commit[role]
        date = datetime.fromisoformat(person["date"].replace("Z", "+00:00"))
        rows.append(f'{role} {person["name"]} <{person["email"]}> {int(date.timestamp())} {date:%z}')
    if "signature" in commit:
        rows.append("gpgsig " + commit["signature"].replace("\n", "\n "))
    return oid("commit", ("\n".join(rows) + "\n\n" + commit["message"]).encode())


def simple_push(expected=None, parents=(), content=b"hello", message="日本語\n"):
    blob = {"sha": oid("blob", content), "content": b64encode(content).decode()}
    entries = [{"path": "日本語", "mode": "100644", "type": "blob", "sha": blob["sha"]}]
    tree = {"sha": tree_id(entries), "entries": entries}
    commit = {"tree": tree["sha"], "parents": list(parents),
              "author": IDENT, "committer": COMMITTER, "message": message}
    commit["sha"] = commit_id(commit)
    return {"branch": BRANCH, "expected": expected, "tip": commit["sha"],
            "commits": [commit], "trees": [tree], "blobs": [blob]}


class GitDataApi:
    def __init__(self, *, current=None, default="main", branch=BRANCH, fail=None, echo=None):
        self.current = current
        self.default = default
        self.branch = branch
        self.ref_name = "refs/heads/" + branch
        self.fail = fail
        self.echo = echo
        self.calls = []
        self.objects = {"blob": {}, "tree": {}, "commit": {}}

    def send(self, authorized):
        request = authorized.request
        target = urlsplit(request.url)
        assert target.netloc == "api.github.com"
        path = target.path.removeprefix("/repos/Acme/widgets")
        body = json.loads(request.body) if request.body else None
        key = (request.method, path)
        self.calls.append((key, body))
        if self.fail and self.fail[0] == key:
            failure = self.fail[1]
            if isinstance(failure, Exception):
                raise failure
            return json.dumps(failure).encode()
        if key == ("GET", ""):
            reply = {"default_branch": self.default}
        elif key == ("GET", "/git/ref/heads/" + self.branch):
            if self.current is None:
                self.reject(404)
            reply = self.ref()
        elif key == ("POST", "/git/refs"):
            if self.current or body["ref"] != self.ref_name:
                self.reject(422)
            self.current = body["sha"]
            reply = self.ref()
        elif key == ("PATCH", "/git/refs/heads/" + self.branch):
            assert body["force"] is False
            if not self.ancestor(self.current, body["sha"]):
                self.reject(422)
            self.current = body["sha"]
            reply = self.ref()
        elif key == ("DELETE", "/git/refs/heads/" + self.branch):
            self.current = None
            return b""
        elif request.method == "GET":
            sha = path.split("/")[-1]
            if sha not in self.objects["commit"]:
                self.reject(404)
            reply = {"sha": sha}
        else:
            kind = path.rsplit("/", 1)[1][:-1]
            if kind == "blob":
                assert body["encoding"] == "base64"
                sha = oid("blob", b64decode(body["content"], validate=True))
            elif kind == "tree":
                if any(entry["sha"] not in self.objects[entry["type"]] for entry in body["tree"]):
                    self.reject(422)
                sha = tree_id(body["tree"])
            else:
                assert body["tree"] in self.objects["tree"]
                assert all(parent in self.objects["commit"] for parent in body["parents"])
                sha = commit_id(body)
            self.objects[kind][sha] = body
            reply = {"sha": sha}
        if self.echo == path:
            reply["discarded"] = b64encode(b"prefix " + fixtures.SECRET.encode()).decode()
        return json.dumps(reply).encode()

    def ref(self):
        return {"ref": self.ref_name, "object": {"sha": self.current}}

    @staticmethod
    def reject(status):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status)

    def ancestor(self, ancestor, sha):
        return ancestor == sha or any(self.ancestor(ancestor, parent)
                                      for parent in self.objects["commit"][sha]["parents"])

    def ref_writes(self):
        return [key for key, _ in self.calls if key[0] != "GET" and key[1].startswith("/git/refs")]


class GitDataTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.GitHubTests()
        self.fixture.setUp()

    def configure_default_branch_push(self, enabled):
        runtime = deepcopy(fixtures.SETTINGS)
        runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]["default_branch_push"] = enabled
        self.fixture.snapshot = configured_snapshot(source_snapshot(), runtime)
        return runtime

    def run_job(self, api, inputs, name=PUSH):
        payload = self.fixture.payload(name, inputs)
        snapshot = self.fixture.snapshot
        job = self.fixture.job(payload)
        auth = WorkerAuth(None, job, snapshot, transport=api, claim=self.fixture.claim)
        result = _complete(job, payload, snapshot=snapshot, image_limit=1, auth=auth)
        self.assertEqual(result, result_from_wire(
            {"result": result.result, "usage": result.usage}, payload, job, snapshot))
        return result.result

    def test_create_fast_forward_and_delete(self):
        api = GitDataApi()
        first = simple_push()
        self.assertEqual(self.run_job(api, first), {"branch": BRANCH, "sha": first["tip"],
                                                    "created": True, "commits": 1, "blobs": 1})
        self.fixture.claim.assert_called_once()
        second = simple_push(first["tip"], [first["tip"]])
        self.assertFalse(self.run_job(api, second)["created"])
        self.assertEqual(api.current, second["tip"])
        self.assertEqual(self.run_job(api, {"branch": BRANCH, "sha": second["tip"]}, DELETE),
                         {"branch": BRANCH, "sha": second["tip"], "deleted": True})
        self.assertIsNone(api.current)
        self.assertEqual([method for method, _ in api.ref_writes()], ["POST", "PATCH", "DELETE"])

    def test_default_branch_fast_forward_and_non_fast_forward(self):
        root = simple_push()
        api = GitDataApi()
        self.run_job(api, root)
        api = GitDataApi(current=root["tip"], branch="main")
        api.objects["commit"][root["tip"]] = root["commits"][0]
        runtime = self.configure_default_branch_push(True)
        update = dict(simple_push(root["tip"], [root["tip"]], message="update"), branch="main")
        self.fixture.entry(self.fixture.payload(PUSH, update), runtime, self.fixture.transport)
        self.fixture.transport.assert_called_once()
        self.assertEqual(self.run_job(api, update)["sha"], update["tip"])
        self.assertIn((("PATCH", "/git/refs/heads/main"), {"sha": update["tip"], "force": False}), api.calls)

        side = dict(simple_push(update["tip"], [root["tip"]], message="side"), branch="main")
        with self.assertRaisesRegex(ProviderFailure, "invalid_state"):
            self.run_job(api, side)
        self.assertEqual(api.calls[-1][0], ("PATCH", "/git/refs/heads/main"))
        self.assertEqual(api.current, update["tip"])

    def test_default_branch_push_rejects_invalid_state_and_preserves_other_scopes(self):
        runtime = self.configure_default_branch_push(True)
        for api, inputs, name in (
            (GitDataApi(branch="main"), dict(simple_push(), branch="main"), PUSH),
            (GitDataApi(branch="main", current=fixtures.SHA),
             dict(simple_push("b" * 40), branch="main"), PUSH),
            (GitDataApi(branch="other/topic"), dict(simple_push(), branch="other/topic"), PUSH),
            (GitDataApi(default=BRANCH), {"branch": BRANCH, "sha": fixtures.SHA}, DELETE),
        ):
            with self.subTest(name=name, branch=inputs["branch"], expected=inputs.get("expected")):
                self.fixture.entry(self.fixture.payload(name, inputs), runtime, self.fixture.transport)
                with self.assertRaisesRegex(ProviderFailure, "invalid_state"):
                    self.run_job(api, inputs, name)
                self.assertTrue(api.calls)
                self.assertTrue(all(method == "GET" for (method, _), _ in api.calls))

        self.fixture.transport.reset_mock()
        for name, inputs, code, details in (
            (PUSH, dict(simple_push(), branch="../main"), "invalid_request", None),
            (DELETE, {"branch": "main", "sha": fixtures.SHA}, "invalid_state",
             {"reason": "branch_not_allowed", "allowed_prefixes": ["work/"]}),
            ("pr.create", {"head": "main", "base": BRANCH, "title": "PR"}, "invalid_state",
             {"reason": "branch_not_allowed", "allowed_prefixes": ["work/"]}),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(ProviderFailure, code) as error:
                self.fixture.entry(self.fixture.payload(name, inputs), runtime, self.fixture.transport)
            self.assertEqual(error.exception.details, details)
        self.fixture.transport.assert_not_called()

    def test_default_branch_push_disabled_at_entry_and_worker(self):
        runtime = self.configure_default_branch_push(False)
        update = simple_push(fixtures.SHA, [fixtures.SHA])
        for branch in ("main", BRANCH):
            with self.subTest(branch=branch):
                inputs = dict(update, branch=branch)
                payload = self.fixture.payload(PUSH, inputs)
                if branch == "main":
                    with self.assertRaisesRegex(ProviderFailure, "invalid_state") as error:
                        self.fixture.entry(payload, runtime, self.fixture.transport)
                    self.assertEqual(error.exception.details, {
                        "reason": "branch_not_allowed", "allowed_prefixes": ["work/"],
                    })
                    self.fixture.transport.assert_not_called()
                else:
                    self.fixture.entry(payload, runtime, self.fixture.transport)
                    self.fixture.transport.assert_called_once()
                api = GitDataApi(default=branch, branch=branch, current=fixtures.SHA)
                with self.assertRaisesRegex(ProviderFailure, "invalid_state") as error:
                    self.run_job(api, inputs)
                details = ({"reason": "branch_not_allowed", "allowed_prefixes": ["work/"]}
                           if branch == "main" else {"reason": "default_branch_push_disabled"})
                self.assertEqual(error.exception.details, details)
                self.assertEqual(api.calls, [(("GET", ""), None)] if branch == BRANCH else [])

    def test_entry_and_worker_input_limits_and_submodules(self):
        bad_mode = simple_push()
        bad_mode["trees"][0]["entries"][0].update(mode="160000", type="commit")
        over_commits = simple_push()
        over_commits["commits"] *= 21
        over_trees = simple_push()
        over_trees["trees"] *= 33
        over_entries = simple_push()
        over_entries["trees"][0]["entries"] *= 1025
        invalid = [
            (PUSH, dict(simple_push(), branch="other/../x")),
            (DELETE, {"branch": "outside..", "sha": fixtures.SHA}),
            (DELETE, {"branch": BRANCH}),
            (PUSH, bad_mode), (PUSH, over_commits), (PUSH, over_trees), (PUSH, over_entries),
            (PUSH, dict(simple_push(), blobs=[{"sha": f"{i:040x}", "content": ""} for i in range(65)])),
            (PUSH, simple_push(content=b"x" * (2 * 1024 * 1024 + 1))),
            (PUSH, dict(simple_push(), blobs=[{"sha": fixtures.SHA, "content": "%%%"}])),
            (PUSH, dict(simple_push(), tip="x" * 40)),
            (PUSH, dict(simple_push(), tip=fixtures.SHA)),
        ]
        oversized = simple_push()
        oversized["commits"][0]["message"] = "a" * (4 * 1024 * 1024)
        invalid.append((PUSH, oversized))
        for signature in (None, "", "\n", "a\0b", "a" * 16385):
            signed = simple_push()
            signed["commits"][0]["signature"] = signature
            invalid.append((PUSH, signed))
        for index, (name, inputs) in enumerate(invalid):
            with self.subTest(name=name, index=index):
                api = GitDataApi()
                with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                    self.fixture.entry(self.fixture.payload(name, inputs), fixtures.SETTINGS, self.fixture.transport)
                self.fixture.transport.assert_not_called()
                with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                    self.run_job(api, inputs, name)
                self.assertEqual(api.calls, [])
                self.fixture.claim.assert_not_called()

    def test_rfc3339_fraction_and_zone_validation(self):
        payload = simple_push()
        commit = payload["commits"][0]
        commit["author"] = dict(IDENT, date="2026-12-07T09:31:42.0+09:30")
        self.fixture.entry(self.fixture.payload(PUSH, payload), fixtures.SETTINGS, self.fixture.transport)
        for date in ("2026-12-07T09:31:42", "2026-02-30T09:31:42Z", "2026-12-07T09:31:42+05:60"):
            commit["author"]["date"] = date
            with self.subTest(date=date), self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                self.run_job(GitDataApi(), payload)

    def test_ref_guards_and_missing_parent(self):
        for api, inputs, name in (
            (GitDataApi(default=BRANCH), simple_push(), PUSH),
            (GitDataApi(default=BRANCH), {"branch": BRANCH, "sha": fixtures.SHA}, DELETE),
            (GitDataApi(current=fixtures.SHA), simple_push(), PUSH),
            (GitDataApi(current=fixtures.SHA), simple_push("b" * 40), PUSH),
            (GitDataApi(), simple_push(fixtures.SHA), PUSH),
            (GitDataApi(current=fixtures.SHA), {"branch": BRANCH, "sha": "b" * 40}, DELETE),
            (GitDataApi(), simple_push(parents=[fixtures.SHA]), PUSH),
        ):
            with self.subTest(name=name, head=api.current), self.assertRaisesRegex(ProviderFailure, "invalid_state"):
                try:
                    self.run_job(api, inputs, name)
                finally:
                    self.assertEqual(api.ref_writes(), [])
                    self.assertTrue(all(method == "GET" for (method, _), _ in api.calls))

    def test_ref_is_rechecked_after_object_creation(self):
        api = GitDataApi()
        send = api.send

        def race(request):
            raw = send(request)
            if api.calls[-1][0] == ("POST", "/git/commits"):
                api.current = fixtures.SHA
            return raw

        api.send = race
        with self.assertRaisesRegex(ProviderFailure, "invalid_state") as error:
            self.run_job(api, simple_push())
        self.assertEqual(error.exception.details, {"reason": "head_mismatch"})
        self.assertEqual(api.ref_writes(), [])

    def test_external_parent_is_checked_and_non_fast_forward_is_rejected(self):
        api = GitDataApi()
        root = simple_push()
        self.run_job(api, root)
        tip = simple_push(root["tip"], [root["tip"]], message="main\n")
        self.run_job(api, tip)
        side = simple_push(tip["tip"], [root["tip"]], message="side\n")
        with self.assertRaisesRegex(ProviderFailure, "invalid_state"):
            self.run_job(api, side)
        self.assertEqual(api.current, tip["tip"])
        self.assertIn((("GET", "/git/commits/" + root["tip"]), None), api.calls)
        self.assertEqual(api.calls[-1][0], ("PATCH", "/git/refs/heads/" + BRANCH))

    def test_all_object_sha_mismatches_stop_before_ref_write(self):
        for kind in ("blobs", "trees", "commits"):
            api = GitDataApi(fail=(("POST", "/git/" + kind), {"sha": fixtures.SHA}))
            with self.subTest(kind=kind), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job(api, simple_push())
            self.assertEqual(api.ref_writes(), [])

    def test_deadline_and_upstream_failure_by_stage(self):
        for path, code in (("/git/blobs", "request_timeout"), ("/git/refs", "outcome_unknown")):
            api = GitDataApi(fail=(("POST", path), ProviderFailure(ErrorCode.REQUEST_TIMEOUT)))
            with self.subTest(path=path), self.assertRaisesRegex(ProviderFailure, code):
                self.run_job(api, simple_push())
            self.assertEqual(bool(api.ref_writes()), path == "/git/refs")
        api = GitDataApi(fail=(("POST", "/git/refs"), ProviderFailure(
            ErrorCode.REQUEST_TIMEOUT, request_sent=False)))
        with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
            self.run_job(api, simple_push())
        api = GitDataApi(fail=(("POST", "/git/blobs"), ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 409)))
        with self.assertRaisesRegex(ProviderFailure, "invalid_state") as error:
            self.run_job(api, simple_push())
        self.assertEqual(error.exception.details, {"reason": "upstream_rejected"})
        self.assertEqual(api.ref_writes(), [])

    def test_reflection_in_blob_and_message_and_upstream_response(self):
        for api, payload in (
            (GitDataApi(), simple_push(content=b"abc\0" + fixtures.SECRET.encode())),
            (GitDataApi(), simple_push(message="commit " + fixtures.SECRET)),
            (GitDataApi(echo="/git/blobs"), simple_push()),
        ):
            with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job(api, payload)
            self.assertEqual(api.ref_writes(), [])
            if api.echo is None and fixtures.SECRET in payload["commits"][0]["message"]:
                self.assertNotIn(("POST", "/git/commits"), [key for key, _ in api.calls])
            elif api.echo is None:
                self.assertNotIn(("POST", "/git/blobs"), [key for key, _ in api.calls])

    def test_deadline_through_daemon_and_worker_ipc(self):
        snapshot = self.fixture.snapshot
        payload = self.fixture.payload(PUSH, simple_push())
        for stall_path, code in (("/git/blobs", "request_timeout"), ("/git/refs", "outcome_unknown")):
            api = GitDataApi()

            def send_with_stall(authorized):
                url = urlsplit(authorized.request.url)
                if url.path.endswith(stall_path):
                    if authorized.on_send is not None:
                        authorized.on_send()
                    sleep(0.6)
                return api.send(authorized)

            class Transport:
                send = staticmethod(send_with_stall)

            with ThreadPoolExecutor(2) as pool:
                @contextmanager
                def launch(job, uid):
                    peer, worker = socketpair()
                    key, bridge = socketpair()
                    task = pool.submit(run_worker, worker, key, job, snapshot, image_limit=1,
                                       claim=self.fixture.claim, transport=Transport())
                    with peer, bridge:
                        yield peer
                    try:
                        task.result(2)
                    except (TimeoutError, OSError, EOFError):
                        pass

                daemon = LaneDaemon("github-repo-ops", 430, {str(os.geteuid()): {"seats": ["github-repo-ops"]}},
                                    launch=launch, validate=lambda _: None,
                                    maximum_seconds=2, snapshot=snapshot, peer_uid=lambda _: os.geteuid())
                job = replace(self.fixture.job(payload), expires_at=monotonic() + 0.4)
                entry, peer = socketpair()
                task = pool.submit(daemon.serve_peer, peer)
                with self.subTest(path=stall_path), entry, self.assertRaisesRegex(ProviderFailure, code):
                    exchange_with_worker(entry, job, payload, keep_request_open=True, snapshot=snapshot)
                task.result(2)


@skipUnless(shutil.which("git"), "local git unavailable")
class PghPushTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.log = self.root / "requests.jsonl"
        self.pgh = Path(__file__).resolve().parents[3] / "clients/github/pgh"
        self.git("init", "-q", "--initial-branch=" + BRANCH)
        self.git("config", "user.name", "Example")
        self.git("config", "user.email", "example@example.test")
        self.git("config", "commit.gpgsign", "false")
        tree = self.git("mktree", data=b"").strip().decode()
        self.default_tip = self.git("commit-tree", tree, "-m", "independent main").strip().decode()

    def git(self, *args, data=None):
        env = dict(os.environ, GIT_AUTHOR_DATE=IDENT["date"], GIT_COMMITTER_DATE=COMMITTER["date"],
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        return subprocess.run(["git", *args], cwd=self.repo, env=env, input=data,
                              capture_output=True, check=True).stdout

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message, "--allow-empty")
        return self.git("rev-parse", "HEAD").decode().strip()

    def pgh_call(self, *args, expected=None, wrong_result=False, default_tip=None, branch=BRANCH):
        dummy = r"""
import json, sys
x = json.load(sys.stdin)
with open(sys.argv[1], 'a') as f:
    f.write(json.dumps(x) + '\n')
value = x['input']
operation = x['operation']
if operation == 'github.repo.get':
    result = {'repository': {'default_branch': 'main'}}
elif operation == 'github.ref.get':
    sha = sys.argv[4] if value['branch'] == 'main' else sys.argv[2]
    if sha == '-':
        result = {'error_code': 'not_found_or_forbidden'}
        print(json.dumps(result))
        sys.exit(1)
    result = {'ref': {'ref': 'refs/heads/' + value['branch'], 'object': {'sha': sha}}}
else:
    result = {'branch': value['branch'], 'sha': value.get('tip', value.get('sha'))}
    if sys.argv[3] == 'True':
        result['sha'] = '0' * 40
print(json.dumps({'result': result}))
"""
        self.log.write_text("")
        command = shlex.join([sys.executable, "-B", "-c", dummy, str(self.log), expected or "-",
                              str(wrong_result), default_tip or self.default_tip])
        completed = subprocess.run([sys.executable, "-B", str(self.pgh), "--portico", command,
                                    "--seat", "fixture", "--json", *args, "Acme/widgets", branch],
                                   cwd=self.repo, capture_output=True)
        requests = [json.loads(line) for line in self.log.read_text().splitlines()]
        return completed, requests

    def test_local_git_shas_match_fake_api_for_creation_and_merge_fast_forward(self):
        (self.repo / "unchanged").mkdir()
        (self.repo / "unchanged" / "README").write_text("keep")
        (self.repo / "historical").write_bytes(b"old")
        self.commit("historical")
        (self.repo / "historical").unlink()
        base = self.commit("base")
        completed, requests = self.pgh_call("push")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        initial = requests[-1]["input"]
        self.assertIsNone(initial["expected"])
        self.assertEqual(initial["tip"], base)
        self.assertEqual([request["operation"] for request in requests],
                         ["github.ref.get", "github.repo.get", "github.ref.get", "github.push"])
        self.assertEqual(requests[2]["input"], {**fixtures.REPO, "branch": "main"})
        self.assertTrue(all(request["model"] == "fixture" for request in requests))

        (self.repo / "日本語").mkdir()
        (self.repo / "日本語" / "empty").touch()
        (self.repo / "日本語" / "link").symlink_to("empty")
        (self.repo / "日本語" / "binary").write_bytes(b"\x00\xff\x81")
        (self.repo / "executable").write_text("#!/bin/sh\n")
        (self.repo / "executable").chmod(0o755)
        self.commit("日本語の変更")
        self.git("checkout", "-qb", "side", base)
        (self.repo / "reused").write_bytes(b"old")
        side = self.commit("side")
        self.git("checkout", "-q", BRANCH)
        self.git("merge", "--no-ff", "-qm", "マージ", "side")
        tip = self.git("rev-parse", "HEAD").decode().strip()
        completed, requests = self.pgh_call("push", expected=base)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        update = requests[-1]["input"]
        self.assertEqual(update["expected"], base)
        self.assertEqual(update["tip"], tip)
        self.assertEqual(len(update["commits"]), 3)
        self.assertEqual(update["commits"][-1]["parents"][-1], side)
        self.assertEqual({entry["mode"] for tree in update["trees"] for entry in tree["entries"]},
                         {"100644", "100755", "120000", "040000"})
        self.assertNotIn(oid("blob", b"old"), {blob["sha"] for blob in update["blobs"]})
        old_tree = self.git("rev-parse", base + ":unchanged").decode().strip()
        self.assertNotIn(old_tree, {tree["sha"] for tree in update["trees"]})
        self.assertTrue({b"", b"\x00\xff\x81", b"empty"} <= {
            b64decode(blob["content"]) for blob in update["blobs"]})
        self.assertTrue({"+09:30", "-05:45"} <= {
            commit[role]["date"][-6:] for role in ("author", "committer") for commit in update["commits"]})
        fixture = GitDataTests()
        fixture.setUp()
        api = GitDataApi()
        self.assertEqual(fixture.run_job(api, initial)["sha"], base)
        self.assertEqual(fixture.run_job(api, update)["sha"], tip)
        self.assertEqual(json.loads(completed.stdout)["result"]["sha"], tip)

    def test_local_git_fast_forwards_default_branch(self):
        self.git("checkout", "-qb", "main")
        (self.repo / "unchanged").write_bytes(b"already remote")
        base = self.commit("base")
        (self.repo / "new").write_bytes(b"new")
        tip = self.commit("update")
        completed, requests = self.pgh_call("push", branch="main", default_tip=base)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual([request["operation"] for request in requests],
                         ["github.ref.get", "github.repo.get", "github.push"])
        update = requests[-1]["input"]
        self.assertEqual((update["branch"], update["expected"], update["tip"]), ("main", base, tip))
        self.assertEqual([commit["sha"] for commit in update["commits"]], [tip])
        self.assertEqual([b64decode(blob["content"]) for blob in update["blobs"]], [b"new"])
        api = GitDataApi(branch="main", current=base)
        self.seed_remote(api, base)
        worker = GitDataTests()
        worker.setUp()
        worker.configure_default_branch_push(True)
        self.assertEqual(worker.run_job(api, update)["sha"], tip)
        self.assertEqual(api.current, tip)
        self.assertEqual(json.loads(completed.stdout)["result"]["sha"], tip)

    def seed_remote(self, api, *tips):
        for sha in self.git("rev-list", "--objects", "--no-object-names", *tips).decode().splitlines():
            kind = self.git("cat-file", "-t", sha).decode().strip()
            api.objects[kind][sha] = None

    def test_new_branch_sends_only_objects_beyond_long_default_history(self):
        self.git("checkout", "-qb", "main")
        (self.repo / "large").write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        for index in range(65):
            (self.repo / f"file-{index}").write_text(str(index))
        self.commit("initial")
        for index in range(21):
            default = self.commit(f"main {index}")
        self.git("checkout", "-qb", BRANCH)
        (self.repo / "first").write_bytes(b"first")
        first = self.commit("first")
        (self.repo / "second").write_bytes(b"second")
        tip = self.commit("second")

        completed, requests = self.pgh_call("push", default_tip=default)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        inputs = requests[-1]["input"]
        self.assertIsNone(inputs["expected"])
        self.assertEqual([item["sha"] for item in inputs["commits"]], [first, tip])
        self.assertEqual([item["sha"] for item in inputs["trees"]],
                         [self.git("rev-parse", sha + "^{tree}").decode().strip() for sha in (first, tip)])
        self.assertEqual({item["sha"] for item in inputs["blobs"]},
                         {oid("blob", b"first"), oid("blob", b"second")})

        fixture = GitDataTests()
        fixture.setUp()
        api = GitDataApi()
        self.seed_remote(api, default)
        result = fixture.run_job(api, inputs)
        self.assertEqual(result, {"branch": BRANCH, "sha": tip, "created": True, "commits": 2, "blobs": 2})
        self.assertEqual(api.current, json.loads(completed.stdout)["result"]["sha"])
        self.assertEqual([key for key, _ in api.calls if key[1].startswith("/git/commits/")],
                         [("GET", "/git/commits/" + default)])

    def test_missing_default_or_explicit_base_stops_before_push(self):
        self.commit("local")
        for args, default in (((), "f" * 40), (("--base", "missing"), self.default_tip)):
            with self.subTest(args=args):
                completed, requests = self.pgh_call("push", *args, default_tip=default)
                self.assertEqual(completed.returncode, 1)
                self.assertIn(b"Fetch it first", completed.stderr)
                self.assertEqual([request["operation"] for request in requests],
                                 ["github.ref.get", "github.repo.get", "github.ref.get"])

    def test_explicit_bases_exclude_merge_parents_and_their_objects(self):
        (self.repo / "main-file").write_text("main")
        default = self.commit("main")
        self.git("checkout", "-qb", "side")
        (self.repo / "side-file").write_text("side")
        side = self.commit("side")
        self.git("checkout", "-qb", "other", default)
        (self.repo / "other-file").write_text("other")
        other = self.commit("other")
        self.git("checkout", "-q", BRANCH)
        self.git("merge", "--no-ff", "-qm", "merge side", "side")
        intermediate = self.git("rev-parse", "HEAD").decode().strip()
        self.git("merge", "--no-ff", "-qm", "merge other", "other")
        tip = self.git("rev-parse", "HEAD").decode().strip()

        completed, requests = self.pgh_call("push", "--base", "side", "--base", other, default_tip=default)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        inputs = requests[-1]["input"]
        self.assertNotIn("base", inputs)
        self.assertEqual([item["sha"] for item in inputs["commits"]], [intermediate, tip])
        self.assertEqual([item["parents"] for item in inputs["commits"]],
                         [[default, side], [intermediate, other]])
        self.assertEqual(inputs["blobs"], [])
        fixture = GitDataTests()
        fixture.setUp()
        api = GitDataApi()
        self.seed_remote(api, default, side, other)
        self.assertEqual(fixture.run_job(api, inputs)["sha"], tip)

    def test_missing_remote_blob_fails_tree_creation_without_writing_ref(self):
        (self.repo / "missing").write_bytes(b"missing")
        default = self.commit("base")
        (self.repo / "added").write_bytes(b"added")
        self.commit("change")
        completed, requests = self.pgh_call("push", default_tip=default)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        inputs = requests[-1]["input"]
        self.assertEqual([item["sha"] for item in inputs["blobs"]], [oid("blob", b"added")])

        fixture = GitDataTests()
        fixture.setUp()
        api = GitDataApi()
        self.seed_remote(api, default)
        del api.objects["blob"][oid("blob", b"missing")]
        with self.assertRaisesRegex(ProviderFailure, "invalid_state"):
            fixture.run_job(api, inputs)
        self.assertEqual(api.calls[-1][0], ("POST", "/git/trees"))
        self.assertEqual(api.ref_writes(), [])

    def test_local_non_fast_forward_missing_and_no_op(self):
        base = self.commit("base")
        self.git("checkout", "-qb", "side")
        side = self.commit("side")
        self.git("checkout", "-q", BRANCH)
        for expected, reason in ((side, b"fast-forward"), ("f" * 40, b"Fetch it first")):
            completed, requests = self.pgh_call("push", expected=expected)
            self.assertEqual(completed.returncode, 1)
            self.assertIn(reason, completed.stderr)
            self.assertEqual(len(requests), 3)
        completed, requests = self.pgh_call("push", expected=base)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(len(requests), 3)
        self.assertEqual(json.loads(completed.stdout)["result"]["commits"], 0)

    def test_signed_commits_keep_their_shas(self):
        (self.repo / "signed").write_text("signed")
        raw = self.git("cat-file", "commit", self.commit("base"))
        head, message = raw.split(b"\n\n", 1)
        lines = b"-----BEGIN PGP SIGNATURE-----\n\nexample\n-----END PGP SIGNATURE-----"
        for signature in (lines, lines + b"\n"):
            with self.subTest(signature=signature):
                header = b"\ngpgsig " + signature.replace(b"\n", b"\n ")
                sha = self.git("hash-object", "-t", "commit", "-w", "--stdin",
                               data=head + header + b"\n\n" + message).decode().strip()
                self.git("update-ref", TIP, sha)
                completed, requests = self.pgh_call("push")
                self.assertEqual(completed.returncode, 0, completed.stderr)
                payload = requests[-1]["input"]
                self.assertEqual(payload["commits"][-1]["signature"], signature.decode())
                api = GitDataApi()
                lane = GitDataTests()
                lane.setUp()
                self.addCleanup(lane.doCleanups)
                lane.run_job(api, {key: value for key, value in payload.items()
                                   if key not in fixtures.REPO})
                self.assertEqual(api.current, sha)

    def test_unsupported_commit_headers_and_submodule_are_not_sent(self):
        base = self.commit("base")
        raw = self.git("cat-file", "commit", base)
        head, message = raw.split(b"\n\n", 1)
        for header, reason in ((b"gpgsig-sha256 -----BEGIN PGP SIGNATURE-----\n example", b"encoding header"),
                               (b"encoding ISO-8859-1", b"encoding header"),
                               (b"mergetag object " + base.encode() + b"\n type commit", b"unsupported header"),
                               (b"gpgsig one\ngpgsig two", b"unsupported header")):
            sha = self.git("hash-object", "-t", "commit", "-w", "--stdin",
                           data=head + b"\n" + header + b"\n\n" + message).decode().strip()
            self.git("update-ref", TIP, sha)
            completed, requests = self.pgh_call("push")
            self.assertEqual(completed.returncode, 1)
            self.assertIn(reason, completed.stderr)
            self.assertEqual(len(requests), 3)
        self.git("update-ref", TIP, base)
        self.git("update-index", "--add", "--cacheinfo", "160000," + base + ",module")
        self.git("commit", "-qm", "gitlink")
        completed, requests = self.pgh_call("push", expected=base)
        self.assertEqual(completed.returncode, 1)
        self.assertIn(b"submodules", completed.stderr)
        self.assertEqual(len(requests), 3)

    def test_delete_reads_expected_tip_and_push_checks_reported_sha(self):
        tip = self.commit("base")
        completed, requests = self.pgh_call("branch", "delete", expected=tip)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(requests[-1], {"operation": "github.branch.delete", "model": "fixture",
                                       "input": {**fixtures.REPO, "branch": BRANCH, "sha": tip}})
        completed, requests = self.pgh_call("push", wrong_result=True)
        self.assertEqual(completed.returncode, 1)
        self.assertIn(b"unexpected push SHA", completed.stderr)
        self.assertEqual(requests[-1]["input"]["tip"], tip)
