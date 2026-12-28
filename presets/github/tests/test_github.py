from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import shlex
from socket import socketpair
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from lanes.api import http_transport
from presets.github.codec import READY_QUERY
from presets.github.inputs import narrow_parameters
from lanes.registration import configured_snapshot, source_snapshot
from portico.broker import Broker, Config
from portico.cli import run as run_cli
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from lanes.presets import registry_bytes
from portico.managed import registration_index
from portico.operation import OperationResult, object_bytes, resolve, result_from_wire
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from runtime.common.cli_entry import invoke
from runtime.common.inference_worker import _complete, run_worker
from runtime.common.lane_daemon import LaneDaemon
from runtime.common.worker_auth import WorkerAuth
from runtime.mac.lane_gateway import build_lane_service
from tests.public_http import _dial, raw_request, read_response

SECRET = "synthetic_reflection_token_0123456789"
SHA = "a" * 40
REPO = {"owner": "Acme", "repo": "widgets"}
SCOPE = {"repositories": ["acme/Widgets"], "branch_prefixes": ["work/"], "allow_merge": True}
SETTINGS = {"github-repo-ops": {"seats": {"github-repo-ops": {"state": "enabled", "parameters": SCOPE}}}}
BRANCH = {"ref": "work/topic", "sha": SHA, "repo": {"full_name": "acme/widgets"}}
REPOSITORY = {"full_name": "acme/widgets", "default_branch": "main", "private": True, "html_url": "https://example.test"}
ISSUE = {"number": 2, "title": "Issue", "body": "Body", "state": "open", "labels": [{"name": "bug", "id": 2}],
         "user": {"login": "fixture", "name": "private"}, "html_url": "https://example.test",
         "created_at": "created", "updated_at": "updated"}
PR = dict(ISSUE, node_id="PR_fixture-01=", head=BRANCH, base=dict(BRANCH, ref="main"),
          draft=False, merged_at=None)
DRAFT_PR = dict(PR, draft=True)
INVALID_NODE_IDS = ("", "x" * 129, "PR/unsafe", "PR_123\n", 123, None)
READY_RESULT = {"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": False}}}}
COMMENT = {k: ISSUE[k] for k in ("body", "user", "html_url", "created_at", "updated_at")}
COMMENT["id"] = 4
REVIEW = {"id": 4, "body": None, "state": "APPROVED", "user": ISSUE["user"],
          "submitted_at": "now", "html_url": ISSUE["html_url"]}
FILE = {"filename": "README.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "+ private"}
CHECK = {"name": "ci", "status": "completed", "conclusion": "success", "details_url": ISSUE["html_url"]}
STATUS = {"context": "ci", "state": "success", "target_url": None}
CONTENT = {"type": "file", "name": "README.md", "encoding": "base64", "size": 3, "content": "YWJj\n"}
RUN_ID = 12345678901
RUN = {"id": RUN_ID, "name": "CI", "workflow_id": 14, "head_branch": "work/topic", "head_sha": SHA,
       "event": "pull_request", "status": "in_progress", "conclusion": None, "run_number": 3,
       "run_attempt": 2, "created_at": "created", "updated_at": "updated", "html_url": "https://example.test/run"}
STEP = {"number": 2, "name": "test", "status": "completed", "conclusion": "failure"}
JOB = {"id": RUN_ID + 1, "run_id": RUN_ID, "name": "ci", "status": "queued", "conclusion": None,
       "started_at": None, "completed_at": None, "html_url": "https://example.test/job", "steps": [STEP]}
COMMENTS = [dict(COMMENT, user={"login": "fixture"})]
NEW_LISTS = {
    "actions.runs": ("runs", "workflow_runs", dict(RUN, extra="discard"), [RUN]),
    "actions.jobs": ("jobs", "jobs", dict(JOB, extra="discard", steps=[dict(STEP, extra="discard")]), [JOB]),
    "issue.comments": ("comments", None, dict(COMMENT, extra="discard"), COMMENTS),
}


def list_body(name, rows, *, total=None):
    upstream_key = NEW_LISTS[name][1]
    return {upstream_key: rows, "total_count": len(rows) if total is None else total} if upstream_key else rows


CASES = {
    "repo.get": ({}, [REPOSITORY], [("GET", "")]),
    "ref.get": ({"branch": "work/topic"}, [{"ref": "refs/heads/work/topic", "object": {"sha": SHA}}],
                [("GET", "/git/ref/heads/work/topic")]),
    "issue.list": ({"state": "open", "labels": ["good first issue"], "page": 2},
                   [[ISSUE, dict(PR, pull_request={})]], [("GET", "/issues")]),
    "issue.get": ({"number": 2}, [ISSUE, [COMMENT]], [("GET", "/issues/2"), ("GET", "/issues/2/comments")]),
    "issue.comments": ({"number": 2}, [list_body("issue.comments", [NEW_LISTS["issue.comments"][2]])],
                       [("GET", "/issues/2/comments")]),
    "issue.create": ({"title": "New", "body": "長文\n"}, [ISSUE], [("POST", "/issues")]),
    "issue.update": ({"number": 2, "state": "closed", "state_reason": "completed"}, [ISSUE, ISSUE],
                     [("GET", "/issues/2"), ("PATCH", "/issues/2")]),
    "issue.comment": ({"number": 2, "body": "comment"}, [COMMENT], [("POST", "/issues/2/comments")]),
    "pr.list": ({"head": "work/topic"}, [[PR]], [("GET", "/pulls")]),
    "pr.get": ({"number": 2}, [PR, [REVIEW], [COMMENT], [FILE]],
               [("GET", "/pulls/2"), ("GET", "/pulls/2/reviews"), ("GET", "/pulls/2/comments"), ("GET", "/pulls/2/files")]),
    "pr.create": ({"title": "New", "head": "work/topic", "base": "main", "draft": True}, [PR],
                  [("POST", "/pulls")]),
    "pr.update": ({"number": 2, "title": "New"}, [PR, PR], [("GET", "/pulls/2"), ("PATCH", "/pulls/2")]),
    "pr.ready": ({"number": 2, "node_id": PR["node_id"]}, [DRAFT_PR, READY_RESULT, PR],
                 [("GET", "/pulls/2"), ("POST", "/graphql"), ("GET", "/pulls/2")]),
    "pr.merge": ({"number": 2, "sha": SHA, "method": "squash"}, [PR, {"sha": SHA, "merged": True}],
                 [("GET", "/pulls/2"), ("PUT", "/pulls/2/merge")]),
    "checks.get": ({"ref": "work/topic"}, [{"statuses": [STATUS]}, {"check_runs": [CHECK]}],
                   [("GET", "/commits/work%2Ftopic/status"), ("GET", "/commits/work%2Ftopic/check-runs")]),
    "actions.runs": ({}, [list_body("actions.runs", [NEW_LISTS["actions.runs"][2]])], [("GET", "/actions/runs")]),
    "actions.jobs": ({"run_id": RUN_ID}, [list_body("actions.jobs", [NEW_LISTS["actions.jobs"][2]])],
                     [("GET", f"/actions/runs/{RUN_ID}/jobs")]),
    "content.get": ({"path": ".github/README example.md", "ref": "main"}, [CONTENT],
                    [("GET", "/contents/.github/README%20example.md")]),
}


class GitHubTests(TestCase):
    def setUp(self):
        self.snapshot = configured_snapshot(source_snapshot(), SETTINGS)
        self.transport = Mock()
        self.claim = Mock(return_value=SECRET)

    def test_optional_repositories_still_validate_names(self):
        settings = deepcopy(SETTINGS)
        scope = settings["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]
        del scope["repositories"]
        snapshot = configured_snapshot(source_snapshot(), settings)
        for name, extra in (("repo.get", {}), ("actions.job_logs", {"job_id": 7}), ("git.advertise", {}),
                            ("git.upload_pack", {"request": "MDAxNGNvbW1hbmQ9bHMtcmVmcwowMDAxMDAwMA=="})):
            payload = self.payload(name, dict(extra, owner="Another", repo="elsewhere"))
            with self.subTest(name=name):
                resolve(snapshot, payload)
                with self.assertRaises(ProviderFailure):
                    resolve(self.snapshot, payload)
                for change in ({"owner": "a/b"}, {"repo": ".."}):
                    with self.assertRaises((ProviderFailure, ValueError)):
                        resolve(snapshot, dict(payload, input={**payload["input"], **change}))

    def test_narrow_repositories_with_and_without_seat_list(self):
        scope = {"branch_prefixes": []}
        override = {"repositories": ["Other/One", "Other/Two"]}
        self.assertEqual(narrow_parameters(scope, {}), scope)
        restricted = narrow_parameters(scope, override)
        self.assertEqual(restricted, {**scope, **override})
        self.assertEqual(narrow_parameters(restricted, {"repositories": ["other/one"]})["repositories"],
                         ["other/one"])
        for repos in ([], None, ["bad"], ["a/b", "A/B"]):
            with self.assertRaises(ValueError):
                narrow_parameters(scope, {"repositories": repos})
        with self.assertRaisesRegex(ValueError, "outside seat"):
            narrow_parameters(restricted, {"repositories": ["outside/repo"]})

    def payload(self, name, inputs=None):
        return {"operation": "github." + name, "model": "github-repo-ops",
                "input": {**REPO, **(CASES[name][0] if inputs is None else inputs)}}

    def job(self, payload, snapshot=None, *, limit=65536):
        return WorkerAssignment((snapshot or self.snapshot).generation, "test", "github-repo-ops", "github",
                                payload["operation"], "github-repo-ops", monotonic() + 10, 131072, limit, "lease")

    def run_job(self, name, responses=None, *, inputs=None, failure=None, snapshot=None, limit=65536, expires=None, on_mutation=None):
        snapshot = snapshot or self.snapshot
        payload = self.payload(name, inputs)
        job = self.job(payload, snapshot, limit=limit)
        if expires is not None:
            job = replace(job, expires_at=expires)
        self.transport.reset_mock()
        self.claim.reset_mock()
        self.transport.send.side_effect = failure if failure is not None else [
            json.dumps(value).encode() for value in (CASES[name][1] if responses is None else responses)]
        auth = WorkerAuth(None, job, snapshot, transport=self.transport, claim=self.claim)
        auth.on_mutation = on_mutation
        return _complete(job, payload, snapshot=snapshot, image_limit=1, auth=auth)

    def entry(self, payload, runtime, exchange):
        runtime = deepcopy(runtime)
        callers = {str(os.geteuid()): {"seats": ["github-repo-ops"]}}
        runtime["github-repo-ops"].update(uid=430, callers=callers, maximum_seconds=5,
                                           response_limit=131072, output_limit=65536)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "lane-runtime.json").write_text(json.dumps(runtime))
            return invoke(root, payload, Config(token="local-application-token"), socket_path=lambda base, lane: base / lane,
                          exchange=exchange, lane_owners=lambda row: row["uid"])

    def test_all_operations_use_fixed_paths_and_one_claim(self):
        for name, (_, _, expected) in CASES.items():
            with self.subTest(operation=name):
                reply = self.run_job(name)
                payload = self.payload(name)
                self.assertEqual(reply, result_from_wire(
                    {"result": reply.result, "usage": reply.usage}, payload, self.job(payload), self.snapshot))
                self.claim.assert_called_once()
                calls = []
                for call in self.transport.send.call_args_list:
                    request = call.args[0].request
                    url = urlsplit(request.url)
                    self.assertEqual((url.scheme, url.netloc, url.fragment), ("https", "api.github.com", ""))
                    calls.append((request.method, url.path.removeprefix("/repos/Acme/widgets")))
                    self.assertEqual(dict(request.headers)["authorization"], "Bearer " + SECRET)
                    self.assertEqual(dict(request.headers)["accept"], "application/vnd.github+json")
                    self.assertEqual(dict(request.headers)["x-github-api-version"], "2022-11-28")
                self.assertEqual(calls, expected)
                if name == "pr.merge":
                    self.assertEqual(json.loads(request.body), {"sha": SHA, "merge_method": "squash"})
                if name == "issue.list":
                    self.assertEqual(len(reply.result["issues"]), 1)
                    self.assertIn("labels=good+first+issue", url.query)
                if name in {"pr.get", "pr.create", "pr.update", "pr.ready"}:
                    self.assertEqual(reply.result["pull_request"]["node_id"], PR["node_id"])
                if name == "pr.list":
                    self.assertEqual(reply.result["pull_requests"][0]["node_id"], PR["node_id"])
                    self.assertIn("head=Acme%3Awork%2Ftopic", url.query)

    def test_new_reads_project_fields_and_forward_fixed_queries(self):
        runtime = {"github-repo-ops": {"seats": {"github-repo-ops": {"state": "enabled", "parameters": {
            "repositories": SCOPE["repositories"], "branch_prefixes": [],
        }}}}}
        snapshot = configured_snapshot(source_snapshot(), runtime)
        for name, filters in (
            ("actions.runs", {"head_sha": SHA, "branch": "work/topic", "event": "pull_request", "status": "queued"}),
            ("actions.jobs", {"filter": "all"}),
            ("issue.comments", {}),
        ):
            with self.subTest(operation=name):
                key, upstream, _, rows = NEW_LISTS[name]
                expected = {key: rows, "truncated": False}
                if upstream:
                    expected["total_count"] = 1
                self.assertEqual(self.run_job(name, snapshot=snapshot).result, expected)
                default_query = {"per_page": ["20"]}
                if name == "actions.jobs":
                    default_query["filter"] = ["latest"]
                request = self.transport.send.call_args.args[0].request
                self.assertEqual(parse_qs(urlsplit(request.url).query), default_query)
                self.assertFalse(snapshot.enabled["github-repo-ops"].preset.operations["github." + name].mutation)

                query = {**filters, "page": 2, "per_page": 2}
                inputs = dict(CASES[name][0], **query)
                self.entry(self.payload(name, inputs), runtime, Mock(return_value=OperationResult(expected, {})))
                reply = self.run_job(name, inputs=inputs, snapshot=snapshot)
                self.assertEqual(reply.result, expected)
                request = self.transport.send.call_args.args[0].request
                self.assertEqual(parse_qs(urlsplit(request.url).query),
                                 {field: [str(value)] for field, value in query.items()})
                wire = {"result": dict(expected, **{key: [dict(rows[0], extra="discard")]}), "usage": {}}
                payload = self.payload(name, inputs)
                with self.assertRaises(ValueError):
                    result_from_wire(wire, payload, self.job(payload, snapshot), snapshot)

    def test_new_reads_truncate_full_pages_and_byte_limits(self):
        for name, (key, upstream, raw, rows) in NEW_LISTS.items():
            with self.subTest(operation=name):
                inputs = dict(CASES[name][0], page=2, per_page=1)
                data = [list_body(name, [raw], total=2)]
                expected = {key: rows, "truncated": True}
                if upstream:
                    expected["total_count"] = 2
                self.assertEqual(self.run_job(name, data, inputs=inputs).result, expected)
                self.assertEqual(self.run_job(name, data, limit=100).result, dict(expected, **{key: []}))
                data = [list_body(name, [raw, raw], total=3)]
                result = self.run_job(name, data, inputs=inputs).result
                self.assertTrue(result["truncated"])
                self.assertEqual(result[key], rows)
                if upstream:
                    data = [list_body(name, [raw], total=4)]
                    self.assertTrue(self.run_job(name, data, inputs=dict(inputs, per_page=2)).result["truncated"])
                    data = [list_body(name, [raw], total=3)]
                    self.assertFalse(self.run_job(name, data, inputs=dict(inputs, per_page=2)).result["truncated"])

    def test_job_steps_are_bounded_and_revalidated_on_the_wire(self):
        name = "actions.jobs"
        steps = [dict(STEP, number=i) for i in range(1, 52)]
        raw = dict(JOB, steps=steps)
        reply = self.run_job(name, [list_body(name, [raw])]).result
        self.assertEqual(reply, {"jobs": [dict(JOB, steps=steps[:50])], "total_count": 1, "truncated": True})
        payload = self.payload(name)
        for invalid in (raw, dict(JOB, steps=[dict(STEP, extra="discard")])):
            with self.subTest(steps=len(invalid["steps"])), self.assertRaises(ValueError):
                wire = {"result": dict(reply, jobs=[invalid]), "usage": {}}
                result_from_wire(wire, payload, self.job(payload), self.snapshot)

    def test_new_reads_preserve_fixed_errors_reflection_and_deadlines(self):
        for name, (_, _, raw, _) in NEW_LISTS.items():
            for status, limited, code in (
                (401, False, "unauthorized"), (403, False, "not_found_or_forbidden"),
                (404, False, "not_found_or_forbidden"), (409, False, "invalid_state"),
                (422, False, "invalid_state"), (403, True, "rate_limited"), (429, True, "rate_limited"),
                (503, False, "upstream_failure"), (302, False, "upstream_failure"),
            ):
                with self.subTest(operation=name, status=status, limited=limited), self.assertRaisesRegex(ProviderFailure, code):
                    self.run_job(name, failure=ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status, rate_limited=limited))
                self.transport.send.assert_called_once()
            with self.subTest(operation=name):
                for token in (SECRET, b64encode(SECRET.encode()).decode()):
                    with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                        self.run_job(name, [list_body(name, [dict(raw, extra=token)])])
                with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
                    self.run_job(name, failure=TimeoutError())
                with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
                    self.run_job(name, expires=monotonic() - 1)
                self.transport.send.assert_not_called()
                self.claim.assert_not_called()

    def test_new_reads_reject_bad_inputs_at_entry_and_worker(self):
        invalid = {
            "actions.runs": [{"head_sha": "a" * 39}, {"status": "unknown"}, {"branch": "a/../b"},
                             {"branch": "a" * 256}, {"event": "pull-request"}, {"event": "a" * 65}],
            "actions.jobs": [{"run_id": run_id} for run_id in ("1/../x", "1", True, 0, 2**63)] + [{"filter": "old"}],
            "issue.comments": [{"number": "2"}, {"number": 0}, {"number": 2**31}],
        }
        for name, changes in invalid.items():
            for change in [*changes, {"repo": "outside"}, {"page": 101}, {"per_page": 0}, {"per_page": 21}]:
                with self.subTest(operation=name, change=change):
                    inputs = dict(CASES[name][0], **change)
                    exchange = Mock()
                    for call in (lambda: self.entry(self.payload(name, inputs), SETTINGS, exchange),
                                 lambda: self.run_job(name, inputs=inputs)):
                        with self.assertRaisesRegex(ProviderFailure, "invalid_request") as error:
                            call()
                        expected = {"reason": "repository_not_allowed"} if "repo" in change else None
                        self.assertEqual(error.exception.details, expected)
                    exchange.assert_not_called()
                    self.transport.send.assert_not_called()
                    self.claim.assert_not_called()

    def test_checks_result_and_wire_validation(self):
        name = "checks.get"
        payload = self.payload(name)
        expected = {"statuses": [STATUS], "check_runs": [CHECK],
                    "check_runs_available": True, "truncated": False}
        self.assertEqual(self.run_job(name).result, expected)
        status_body = json.dumps({"statuses": [STATUS]}).encode()
        for status in (403, 404):
            with self.subTest(status=status):
                failure = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status)
                reply = self.run_job(name, failure=[status_body, failure])
                self.assertEqual(reply.result, dict(expected, check_runs=None, check_runs_available=False))
                self.assertEqual(reply, result_from_wire(
                    {"result": reply.result, "usage": {}}, payload, self.job(payload), self.snapshot))
        for changes in ({"check_runs": None}, {"check_runs_available": False},
                        {"check_runs_available": 1}, {"statuses": None}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                result_from_wire({"result": dict(expected, **changes), "usage": {}},
                                 payload, self.job(payload), self.snapshot)

    def test_checks_preserves_fixed_errors(self):
        for status in (403, 404):
            with self.subTest(status=status), self.assertRaisesRegex(ProviderFailure, "not_found_or_forbidden"):
                self.run_job("checks.get", failure=ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status))
            self.transport.send.assert_called_once()
        status_body = json.dumps({"statuses": [STATUS]}).encode()
        for status, limited, code in (
            (403, True, ErrorCode.RATE_LIMITED), (429, True, ErrorCode.RATE_LIMITED),
            (429, False, ErrorCode.UPSTREAM_FAILURE), (503, False, ErrorCode.UPSTREAM_FAILURE),
            (401, False, ErrorCode.UNAUTHORIZED),
        ):
            with self.subTest(status=status, limited=limited), self.assertRaisesRegex(ProviderFailure, code.value):
                failure = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status, rate_limited=limited)
                self.run_job("checks.get", failure=[status_body, failure])
        with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
            self.run_job("checks.get", failure=[status_body, TimeoutError()])
        with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
            self.run_job("checks.get", [{"statuses": [STATUS]}, {"check_runs": None}])

    def test_entry_and_worker_reject_invalid_inputs_without_io(self):
        runtime = deepcopy(SETTINGS)
        runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]["allow_merge"] = False
        snapshot = configured_snapshot(source_snapshot(), runtime)
        invalid = [
            ("repo.get", {"owner": "Acme%20"}),
            ("content.get", {"path": "a/../x"}), ("content.get", {"path": "/outside"}),
            ("content.get", {"path": "a/%2F"}), ("content.get", {"path": "a\nx"}),
            ("ref.get", {"branch": "refs/heads/main"}), ("ref.get", {"branch": "主"}),
            ("issue.list", {"page": True}), ("issue.list", {"per_page": 21}),
            ("issue.list", {"labels": ["x,y"]}), ("issue.list", {"labels": ["x" * 51]}),
            ("issue.comment", {"number": 2, "body": "界" * 6000}),
            ("pr.create", {"head": "other:work/topic", "title": "T", "base": "main"}),
            ("pr.merge", CASES["pr.merge"][0]),
            ("pr.ready", {}),
            ("pr.ready", {"number": 2}),
            ("pr.ready", dict(CASES["pr.ready"][0], query="mutation {}")),
            *(("pr.ready", {"number": 2, "node_id": node_id}) for node_id in INVALID_NODE_IDS),
        ]
        for name, inputs in invalid:
            with self.subTest(operation=name, fields=inputs.keys()):
                exchange = Mock()
                with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                    self.entry(self.payload(name, inputs), runtime, exchange)
                exchange.assert_not_called()
                with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                    self.run_job(name, inputs=inputs, snapshot=snapshot)
                self.transport.send.assert_not_called()
                self.claim.assert_not_called()
        for changes in ({"sha": "a"}, {"method": "unexpected"}):
            with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(self.snapshot, self.payload("pr.merge", dict(CASES["pr.merge"][0], **changes)))

    def merge_snapshot(self, **params):
        settings = deepcopy(SETTINGS)
        settings["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"].update(
            {"merge_checks": ["ci"], **params})
        return configured_snapshot(source_snapshot(), settings)

    def test_merge_scope_and_bypass(self):
        seat = dict(SCOPE, merge_checks=["ci"])
        for checks in (None, "ci", [], ["CI"], ["ci", "ci"], ["ci", ""], ["ci", "a\n"],
                       ["ci", "界" * 86], ["ci", 1], ["ci", *map(str, range(32))]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                narrow_parameters(seat, {"merge_checks": checks})
        checks = ["界" * 85 + "a", "ci"]
        self.assertEqual(narrow_parameters(seat, {"merge_checks": checks})["merge_checks"], checks)
        with self.assertRaises(ValueError):
            narrow_parameters(seat, {"allow_merge_check_bypass": True})
        self.assertFalse(narrow_parameters(dict(seat, allow_merge_check_bypass=True),
                                           {"allow_merge_check_bypass": False})["allow_merge_check_bypass"])
        for extra in ({"skip_checks": True}, {"skip_checks": 1}, {"delete_branch": 0}):
            with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(self.snapshot, self.payload("pr.merge", dict(CASES["pr.merge"][0], **extra)))
        for snapshot, skip in ((self.merge_snapshot(merge_checks=[]), False),
                               (self.merge_snapshot(allow_merge_check_bypass=True), True)):
            reply = self.run_job("pr.merge", inputs=dict(CASES["pr.merge"][0], skip_checks=skip),
                                 snapshot=snapshot)
            self.assertIsNone(reply.result["head_branch"])
            self.assertEqual(self.transport.send.call_count, 2)
            self.assertEqual(json.loads(self.transport.send.call_args.args[0].request.body),
                             {"sha": SHA, "merge_method": "squash"})

    def test_merge_checks_latest_and_exact_match(self):
        merged = CASES["pr.merge"][1][1]
        snapshot = self.merge_snapshot()
        runs = [dict(RUN, id=42, created_at="before"), RUN, dict(RUN, run_attempt=1)]
        success = dict(JOB, status="completed", conclusion="success")
        for pages in (
            [{"statuses": []}, list_body("actions.runs", [])],
            [{"statuses": [STATUS, dict(STATUS, context="CI", state="failure")]},
             list_body("actions.runs", runs), list_body("actions.jobs", [success])],
        ):
            result = self.run_job("pr.merge", [PR, *pages, merged], snapshot=snapshot)
            self.assertEqual(result.result, {"merge": merged, "head_branch": None})
        base = "https://api.github.com/repos/Acme/widgets"
        self.assertEqual([(c.args[0].request.method, c.args[0].request.url)
                          for c in self.transport.send.call_args_list], [
            ("GET", base + "/pulls/2"), ("GET", base + f"/commits/{SHA}/status?per_page=11"),
            ("GET", base + f"/actions/runs?head_sha={SHA}&per_page=20"),
            ("GET", base + f"/actions/runs/{RUN_ID}/jobs?filter=latest&per_page=20"),
            ("PUT", base + "/pulls/2/merge")])

    def test_merge_checks_all_matching_rows_must_pass(self):
        snapshot = self.merge_snapshot(merge_checks=["ci", "14"])
        for status, conclusion in (("completed", "failure"), ("queued", "success"), ("completed", "cancelled")):
            pages = [{"statuses": [STATUS]}, list_body("actions.runs", [RUN, dict(RUN, id=42, name=None)]),
                     list_body("actions.jobs", [dict(JOB, status=status, conclusion=conclusion)]),
                     list_body("actions.jobs", [])]
            with self.subTest(status=status, conclusion=conclusion), self.assertRaises(ProviderFailure) as error:
                self.run_job("pr.merge", [PR, *pages], snapshot=snapshot)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_STATE)
            self.assertEqual(error.exception.details, {"reason": "checks_not_passed", "checks": ["ci", "14"]})
            self.assertTrue(all(c.args[0].request.method == "GET" for c in self.transport.send.call_args_list))
        with self.assertRaises(ProviderFailure) as error:
            self.run_job("pr.merge", [PR, {"statuses": [dict(STATUS, state="pending"), STATUS]},
                                      list_body("actions.runs", [])], snapshot=snapshot)
        self.assertEqual(error.exception.details, {"reason": "checks_not_passed", "checks": ["ci"]})

    def test_merge_unavailable_and_unsafe_run_ids_never_write(self):
        snapshot = self.merge_snapshot()
        failure = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 403)
        statuses = {"statuses": []}
        runs = list_body("actions.runs", [RUN])
        for pages in (
            [failure], [statuses, failure], [statuses, runs, failure],
            [{"statuses": [STATUS] * 11}], [dict(statuses, total_count=1)],
            [statuses, list_body("actions.runs", [], total=1)],
            [statuses, list_body("actions.runs", [RUN] * 20)],
            [statuses, runs, list_body("actions.jobs", [], total=1)],
            *([statuses, list_body("actions.runs", [dict(RUN, id=value)])]
              for value in ("//outside.test", "../../other/jobs?#", True, -1, 0, 2**63)),
        ):
            responses = [v if v is failure else object_bytes(v) for v in [PR, *pages]]
            with self.subTest(pages=pages), self.assertRaises(ProviderFailure) as error:
                self.run_job("pr.merge", snapshot=snapshot, failure=responses)
            self.assertEqual(error.exception.code, ErrorCode.INVALID_STATE)
            self.assertEqual(error.exception.details, {"reason": "checks_unavailable"})
            self.assertEqual(self.transport.send.call_count, len(responses))
            for call in self.transport.send.call_args_list:
                request = call.args[0].request
                self.assertEqual(request.method, "GET")
                self.assertTrue(request.url.startswith("https://api.github.com/repos/Acme/widgets/"))

    def test_merge_delete_outcomes_and_single_mutation_signal(self):
        inputs = dict(CASES["pr.merge"][0], delete_branch=True)
        tip = CASES["ref.get"][1][0]
        missing = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 404)
        for reason, cleanup in (
            (None, [REPOSITORY, tip, b""]),
            ("default_branch", [dict(REPOSITORY, default_branch="work/topic")]),
            ("head_moved", [REPOSITORY, dict(tip, object={"sha": "b" * 40})]),
            ("already_deleted", [REPOSITORY, missing]),
            ("delete_failed", [ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 503)]),
            ("delete_failed", [REPOSITORY, dict(tip, ref="refs/heads/other")]),
            ("delete_failed", [REPOSITORY, tip, TimeoutError()]),
            ("delete_failed", [REPOSITORY, tip, ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 403)]),
            ("not_merged", []),
        ):
            merged = {"sha": SHA, "merged": reason != "not_merged"}
            pending = iter([PR, merged, *cleanup])
            signals = []

            def send(authorized):
                if authorized.on_send:
                    authorized.on_send()
                value = next(pending)
                if isinstance(value, Exception):
                    raise value
                return object_bytes(value) if isinstance(value, dict) else value

            with self.subTest(reason=reason):
                reply = self.run_job("pr.merge", inputs=inputs, failure=send,
                                     on_mutation=lambda: signals.append(self.transport.send.call_count))
                self.assertEqual(signals, [2])
                self.assertEqual(reply.result, {"merge": merged, "head_branch": {
                    "ref": "work/topic", "deleted": reason is None, "reason": reason}})
                payload = self.payload("pr.merge", inputs)
                self.assertEqual(result_from_wire({"result": reply.result, "usage": {}}, payload,
                                                  self.job(payload), self.snapshot), reply)
                base = "https://api.github.com/repos/Acme/widgets"
                expected = [("GET", ""), ("GET", "/git/ref/heads/work/topic"), ("DELETE", "/git/refs/heads/work/topic")]
                self.assertEqual([(c.args[0].request.method, c.args[0].request.url)
                                  for c in self.transport.send.call_args_list[2:]],
                                 [(method, base + path) for method, path in expected[:len(cleanup)]])

    def test_merge_check_failure_and_delete_failure_through_worker_ipc(self):
        runtime = deepcopy(SETTINGS)
        runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]["merge_checks"] = ["検査", "ci"]
        self.snapshot = configured_snapshot(source_snapshot(), runtime)
        payload = self.payload("pr.merge", dict(CASES["pr.merge"][0], delete_branch=True))
        statuses = [dict(STATUS, state="pending"), dict(STATUS, context="検査", state="failure")]
        runs = list_body("actions.runs", [])
        with self.supervisor_exchange() as exchange:
            self.transport.send.side_effect = [object_bytes(v) for v in (PR, {"statuses": statuses}, runs)]
            with self.assertRaises(ProviderFailure) as denied:
                self.entry(payload, runtime, exchange)
            self.assertEqual(denied.exception.details, {"reason": "checks_not_passed", "checks": ["検査", "ci"]})
            responses = iter([PR, {"statuses": []}, runs, CASES["pr.merge"][1][1], REPOSITORY, CASES["ref.get"][1][0]])

            def send(authorized):
                if authorized.on_send:
                    authorized.on_send()
                if authorized.request.method == "DELETE":
                    raise TimeoutError()
                return object_bytes(next(responses))

            self.transport.send.side_effect = send
            result = self.entry(payload, runtime, exchange).result
            self.assertTrue(result["merge"]["merged"])
            self.assertEqual(result["head_branch"]["reason"], "delete_failed")

    def test_merge_reserves_time_for_result_before_cleanup(self):
        inputs = dict(CASES["pr.merge"][0], delete_branch=True)
        reply = self.run_job("pr.merge", inputs=inputs, expires=monotonic() + 0.4)
        self.assertEqual(self.transport.send.call_count, 2)
        self.assertTrue(reply.result["merge"]["merged"])
        self.assertEqual(reply.result["head_branch"]["reason"], "delete_failed")

    def test_tag_create_scope_and_input(self):
        lane = "github-repo-ops"
        inputs = {"tag": "v0.1.999999999", "sha": SHA, "branch": "main"}
        runtime = deepcopy(SETTINGS)
        scope = runtime[lane]["seats"][lane]["parameters"]
        payload = self.payload("tag.create", inputs)
        with self.assertRaisesRegex(ValueError, "cannot enable"):
            narrow_parameters(scope, {"allow_release_tag": True})
        with self.assertRaises(ValueError):
            narrow_parameters(scope, {"allow_release_tag": 1})
        scope["allow_release_tag"] = True
        restricted = narrow_parameters(scope, {"allow_release_tag": False})
        runtime[lane]["callers"] = {"501": {"seats": [lane], "parameters": {lane: restricted}}}
        enabled = configured_snapshot(source_snapshot(), runtime)
        resolve(enabled, payload)
        for snapshot in (self.snapshot, enabled.for_caller(501)):
            with self.assertRaisesRegex(ProviderFailure, "invalid_state") as error:
                resolve(snapshot, payload)
            self.assertEqual(error.exception.details, {"reason": "release_tag_disabled"})
        with self.assertRaisesRegex(ProviderFailure, "invalid_request") as error:
            resolve(enabled, self.payload("tag.create", dict(inputs, owner="other")))
        self.assertEqual(error.exception.details, {"reason": "repository_not_allowed"})
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            resolve(enabled, self.payload("tag.create", {"tag": inputs["tag"], "sha": SHA}))
        for branch in ("", "../tags/v1.2.3", "main?ref=x"):
            with self.subTest(branch=branch), self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(enabled, self.payload("tag.create", dict(inputs, branch=branch)))
        for tag in ("1.2.3", "v1.2", "v01.2.3", "v1.02.3", "v1.2.03", "v1.2.1000000000",
                    "v1.2.3-rc1", "v1.2.3+build", "v1.2.3\n", "v１.2.3", "refs/tags/v1.2.3", None):
            with self.subTest(tag=tag), self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(enabled, self.payload("tag.create", dict(inputs, tag=tag)))
        for sha in (SHA[:-1], SHA + "a", "g" * 40):
            with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(enabled, self.payload("tag.create", dict(inputs, sha=sha)))

    def test_tag_create_staged_write(self):
        runtime = deepcopy(SETTINGS)
        runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]["allow_release_tag"] = True
        snapshot = configured_snapshot(source_snapshot(), runtime)
        inputs = {"tag": "v1.2.3", "sha": SHA.upper(), "branch": "stable/main"}
        repo = object_bytes({"default_branch": "stable/main"})
        head = object_bytes({"ref": "refs/heads/stable/main", "object": {"sha": SHA}})
        missing = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 404)
        ref = "refs/tags/v1.2.3"
        created = object_bytes({"ref": ref, "object": {"sha": SHA}})
        callback = Mock()

        def run(*responses):
            return self.run_job("tag.create", inputs=inputs, failure=list(responses),
                                snapshot=snapshot, on_mutation=callback)

        result = run(repo, head, missing, created)
        self.assertEqual(result.result, {"tag": "v1.2.3", "sha": SHA, "created": True})
        payload = self.payload("tag.create", inputs)
        self.assertEqual(result_from_wire({"result": result.result, "usage": {}}, payload,
                                          self.job(payload, snapshot), snapshot), result)
        self.claim.assert_called_once()
        calls = [call.args[0] for call in self.transport.send.call_args_list]
        base = "https://api.github.com/repos/Acme/widgets"
        self.assertEqual([(c.request.method, c.request.url, c.on_send) for c in calls], [
            ("GET", base, None), ("GET", base + "/git/ref/heads/stable/main", None),
            ("GET", base + "/git/ref/tags/v1.2.3", None), ("POST", base + "/git/refs", callback)])
        self.assertEqual(json.loads(calls[-1].request.body), {"ref": ref, "sha": SHA})

        for responses, reason in (
            ((repo, head.replace(SHA.encode(), b"b" * 40)), "tag_not_default_head"),
            ((repo, head.replace(b"stable/main", b"other")), "tag_not_default_head"),
            ((repo, head, created), "tag_exists"),
            ((object_bytes({"default_branch": "main"}),), "tag_not_default_head"),
        ):
            with self.assertRaisesRegex(ProviderFailure, "invalid_state") as error:
                run(*responses)
            self.assertEqual(error.exception.details, {"reason": reason})
            self.assertEqual(self.transport.send.call_count, len(responses))
        for status, code in ((403, "not_found_or_forbidden"), (500, "upstream_failure")):
            with self.subTest(status=status), self.assertRaisesRegex(ProviderFailure, code):
                run(repo, head, ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status))
            self.assertEqual(self.transport.send.call_count, 3)
        for bad in (created.replace(SHA.encode(), b"b" * 40), created.replace(b"tags", b"heads"),
                    b"{}", b"invalid", b""):
            with self.subTest(reply=bad), self.assertRaisesRegex(ProviderFailure, "outcome_unknown"):
                run(repo, head, missing, bad)
            self.assertEqual(self.transport.send.call_count, 4)

    def test_pr_update_revalidates_current_head_before_patch(self):
        for head in (dict(BRANCH, ref="outside"), dict(BRANCH, repo={"full_name": "fork/widgets"})):
            with self.subTest(head=head), self.assertRaisesRegex(ProviderFailure, "invalid_state"):
                self.run_job("pr.update", [dict(PR, head=head)])
            self.transport.send.assert_called_once()
            self.assertEqual(self.transport.send.call_args.args[0].request.method, "GET")

    def test_pr_ready_posts_fixed_mutation_and_returns_fresh_pr_without_merge_permission(self):
        runtime = deepcopy(SETTINGS)
        runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]["allow_merge"] = False
        snapshot = configured_snapshot(source_snapshot(), runtime)
        final = dict(PR, title="Fresh read")
        reply = self.run_job("pr.ready", [DRAFT_PR, READY_RESULT, final], snapshot=snapshot)
        projected = self.run_job("pr.get", [final, [], [], []]).result["pull_request"]
        self.assertEqual(reply.result, {"pull_request": projected})

        self.run_job("pr.ready", snapshot=snapshot)
        post = self.transport.send.call_args_list[1].args[0].request
        self.assertEqual(post.url, "https://api.github.com/graphql")
        self.assertEqual(json.loads(post.body), {"query": READY_QUERY, "variables": {"id": DRAFT_PR["node_id"]}})
        self.assertEqual(READY_QUERY, "mutation($id: ID!) { markPullRequestReadyForReview(input: "
                                      "{pullRequestId: $id}) { pullRequest { isDraft } } }")

    def test_pr_ready_sends_original_seal_and_stages_only_post(self):
        snapshot_type = type(self.snapshot)
        bind = snapshot_type.bind_operation
        sealed = []

        def capture(snapshot, seat, request, operation):
            request = bind(snapshot, seat, request, operation)
            sealed.append(request)
            return request

        on_mutation = Mock()
        with patch.object(snapshot_type, "bind_operation", capture):
            self.run_job("pr.ready", on_mutation=on_mutation)
        expected = object_bytes({"query": READY_QUERY, "variables": {"id": PR["node_id"]}})
        self.assertEqual(len(sealed), 3)
        self.assertEqual(sealed[1].body, expected)
        self.assertEqual(sealed[1].binding.digest, sha256(expected).digest())
        self.assertEqual(len(self.transport.send.call_args_list), 3)
        for call, request, callback in zip(self.transport.send.call_args_list, sealed, (None, on_mutation, None)):
            authorized = call.args[0]
            self.assertIs(authorized.seal, request)
            self.assertIs(authorized.request.binding, request.binding)
            self.assertEqual(authorized.request.body, request.body)
            self.assertIs(authorized.on_send, callback)

    def test_pr_ready_rejects_mismatched_node_id_before_post(self):
        for draft in (True, False):
            with self.subTest(draft=draft), self.assertRaisesRegex(ProviderFailure, "invalid_state"):
                self.run_job("pr.ready", [dict(PR, node_id="PR_other", draft=draft)])
            self.transport.send.assert_called_once()
            self.assertEqual(self.transport.send.call_args.args[0].request.method, "GET")

    def test_pr_ready_skips_post_when_already_ready(self):
        reply = self.run_job("pr.ready", [PR, dict(PR, title="Fresh read")])
        self.assertEqual(reply.result["pull_request"]["title"], "Fresh read")
        self.assertEqual([call.args[0].request.method for call in self.transport.send.call_args_list],
                         ["GET", "GET"])

    def test_pr_ready_rejects_out_of_scope_pr_before_post(self):
        for raw in (dict(DRAFT_PR, number=3), dict(DRAFT_PR, head=dict(BRANCH, ref="outside")),
                    dict(DRAFT_PR, head=dict(BRANCH, repo={"full_name": "fork/widgets"}))):
            with self.subTest(raw=raw), self.assertRaisesRegex(ProviderFailure, "invalid_state"):
                self.run_job("pr.ready", [raw])
            self.transport.send.assert_called_once()
            self.assertEqual(self.transport.send.call_args.args[0].request.method, "GET")

    def test_pr_ready_rejects_invalid_node_id(self):
        for node_id in INVALID_NODE_IDS:
            with self.subTest(node_id=node_id), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job("pr.ready", [dict(DRAFT_PR, node_id=node_id)])
            self.transport.send.assert_called_once()

    def test_pr_ready_classifies_graphql_errors_without_exposing_messages(self):
        still_draft = {"data": {"markPullRequestReadyForReview": {"pullRequest": {"isDraft": True}}}}
        for response, code in (
            ({"errors": [{"type": "FORBIDDEN", "message": "private detail"}]}, ErrorCode.NOT_FOUND_OR_FORBIDDEN),
            (dict(READY_RESULT, errors=[{"type": "NOT_FOUND"}]), ErrorCode.NOT_FOUND_OR_FORBIDDEN),
            ({"errors": [{"type": "OTHER", "message": "private detail"}]}, ErrorCode.UPSTREAM_FAILURE),
            (still_draft, ErrorCode.INVALID_STATE),
            ({"data": {"markPullRequestReadyForReview": None}}, ErrorCode.UPSTREAM_FAILURE),
        ):
            with self.subTest(response=response):
                with self.assertRaises(ProviderFailure) as failure:
                    self.run_job("pr.ready", [DRAFT_PR, response])
                self.assertEqual(failure.exception.code, code)
                self.assertNotIn("private detail", str(failure.exception))
                self.assertEqual(self.transport.send.call_count, 2)

    def test_pr_ready_post_timeout_has_unknown_outcome(self):
        with self.assertRaisesRegex(ProviderFailure, "outcome_unknown"):
            self.run_job("pr.ready", failure=[json.dumps(DRAFT_PR).encode(), TimeoutError()])
        self.assertEqual(self.transport.send.call_count, 2)
        self.assertEqual(self.transport.send.call_args.args[0].request.method, "POST")

    def test_pr_ready_checks_reflection_in_every_response(self):
        for index in range(3):
            replies = [DRAFT_PR, READY_RESULT, PR]
            replies[index] = dict(replies[index], discarded=SECRET)
            with self.subTest(index=index), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job("pr.ready", replies)
            self.assertEqual(self.transport.send.call_count, index + 1)
        with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
            self.run_job("pr.ready", [DRAFT_PR, {"errors": [{"type": "FORBIDDEN", "message": SECRET}]}])

    def test_pr_results_reject_missing_or_invalid_node_id(self):
        missing = dict(PR)
        del missing["node_id"]
        for row in (missing, *(dict(PR, node_id=value) for value in INVALID_NODE_IDS)):
            for name, responses in (
                ("pr.get", [row, [], [], []]),
                ("pr.list", [[row]]),
                ("pr.create", [row]),
                ("pr.update", [PR, row]),
                ("pr.ready", [DRAFT_PR, READY_RESULT, row]),
            ):
                with self.subTest(operation=name, node_id=row.get("node_id")):
                    with self.assertRaises(ProviderFailure) as error:
                        self.run_job(name, responses)
                    expected = (ErrorCode.OUTCOME_UNKNOWN if name in {"pr.create", "pr.update"}
                                else ErrorCode.UPSTREAM_FAILURE)
                    self.assertEqual(error.exception.code, expected)

    def test_pr_results_project_merge_time(self):
        closed = dict(PR, number=3, state="closed")
        merged = dict(closed, number=4, merged_at="2026-12-07T03:00:00Z")
        reply = self.run_job("pr.list", [[PR, closed, merged]], inputs={"state": "all"})
        self.assertFalse(reply.result["truncated"])
        self.assertEqual([(row["number"], row["state"], row["merged_at"]) for row in reply.result["pull_requests"]],
                         [(2, "open", None), (3, "closed", None), (4, "closed", "2026-12-07T03:00:00Z")])
        for name, inputs, responses, expected in (
            ("pr.get", {"number": 4}, [merged, [], [], []], ("closed", "2026-12-07T03:00:00Z")),
            ("pr.create", CASES["pr.create"][0], [PR], ("open", None)),
            ("pr.update", {"number": 3, "state": "closed"}, [dict(PR, number=3), closed], ("closed", None)),
        ):
            with self.subTest(operation=name):
                projected = self.run_job(name, responses, inputs=inputs).result["pull_request"]
                self.assertEqual((projected["state"], projected["merged_at"]), expected)

    def test_pr_merge_time_uses_existing_timestamp_validation(self):
        valid = dict(PR, merged_at="界" * 21 + "x")
        valid_result = self.run_job("pr.get", [valid, [], [], []]).result
        self.assertEqual(valid_result["pull_request"]["merged_at"], valid["merged_at"])
        for field in ("updated_at", "merged_at"):
            for invalid in (123, "界" * 21 + "xy"):
                with self.subTest(field=field, value=invalid):
                    bad = dict(valid, **{field: invalid})
                    with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                        self.run_job("pr.get", [bad, [], [], []])
                    page = self.run_job("pr.list", [[bad, valid]]).result
                    self.assertTrue(page["truncated"])
                    self.assertEqual(page["pull_requests"], [valid_result["pull_request"]])

                    projected = dict(valid_result["pull_request"], **{field: invalid})
                    for name, result in (
                        ("pr.get", dict(valid_result, pull_request=projected)),
                        ("pr.list", dict(page, pull_requests=[projected])),
                    ):
                        payload = self.payload(name)
                        with self.assertRaises(ValueError):
                            result_from_wire({"result": result, "usage": {}}, payload, self.job(payload), self.snapshot)

    def test_issue_update_cannot_modify_a_pull_request(self):
        with self.assertRaisesRegex(ProviderFailure, "invalid_state"):
            self.run_job("issue.update", [dict(ISSUE, pull_request={})])
        self.transport.send.assert_called_once()
        self.assertEqual(self.transport.send.call_args.args[0].request.method, "GET")

    def test_projection_and_truncation(self):
        reply = self.run_job("pr.get", [PR, [REVIEW] * 11, [dict(COMMENT, body="x" * 512)] * 5, [FILE]],
                             limit=2300).result
        self.assertTrue(reply["truncated"])
        self.assertEqual(len(reply["reviews"]), 10)
        self.assertLess(len(reply["review_comments"]), 5)
        self.assertNotIn("patch", reply["files"][0])
        self.assertEqual(reply["pull_request"]["head"], {"ref": "work/topic", "sha": SHA})
        self.assertEqual(reply["pull_request"]["labels"], [{"name": "bug"}])
        self.assertEqual(reply["pull_request"]["user"], {"login": "fixture"})
        payload = self.payload("pr.get")
        reply["files"][0]["patch"] = "unapproved"
        with self.assertRaises(ValueError):
            result_from_wire({"result": reply, "usage": {}}, payload, self.job(payload), self.snapshot)
        directory = [{"name": "README.md", "type": "file", "url": "discard"}] * 11
        self.assertEqual(self.run_job("content.get", [directory]).result,
                         {"entries": [{"name": "README.md", "type": "file"}] * 10, "truncated": True})
        self.assertEqual(self.run_job("content.get").result["file"]["encoding"], "base64")

    def test_fixed_statuses_no_redirect_and_rate_limits(self):
        cases = [(401, False, "unauthorized"), (403, False, "not_found_or_forbidden"),
                 (404, False, "not_found_or_forbidden"), (409, False, "invalid_state"),
                 (422, False, "invalid_state"), (403, True, "rate_limited"),
                 (429, True, "rate_limited"), (429, False, "upstream_failure"),
                 (503, False, "upstream_failure"), (301, False, "upstream_failure"),
                 (302, False, "upstream_failure")]
        for status, rate_limited, code in cases:
            with self.subTest(status=status, rate_limited=rate_limited), self.assertRaisesRegex(ProviderFailure, code):
                self.run_job("issue.create", failure=ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status,
                                                                     rate_limited=rate_limited))
            self.transport.send.assert_called_once()
        request = self.transport.send.call_args.args[0]
        for status, headers in ((403, {"x-ratelimit-remaining": "0"}), (429, {"retry-after": "2"})):
            with patch.object(http_transport, "build_opener") as build:
                build.return_value.open.side_effect = HTTPError(request.request.url, status, SECRET, headers, BytesIO())
                with self.assertRaises(ProviderFailure) as failure:
                    http_transport.UrllibTransport().send(request)
                self.assertTrue(failure.exception.rate_limited)
                redirect = build.call_args.args[0]
                self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, "https://other.test"))

    def test_write_ambiguity_and_read_deadline(self):
        for failure in (ProviderFailure(ErrorCode.REQUEST_TIMEOUT), OSError(), ProviderFailure(ErrorCode.UPSTREAM_FAILURE)):
            with self.subTest(failure=type(failure)), self.assertRaisesRegex(ProviderFailure, "outcome_unknown"):
                self.run_job("issue.create", failure=failure)
        with self.assertRaisesRegex(ProviderFailure, "outcome_unknown"):
            self.run_job("issue.create", [{}])
        with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
            self.run_job("repo.get", failure=ProviderFailure(ErrorCode.REQUEST_TIMEOUT))
        with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
            self.run_job("issue.create", failure=ProviderFailure(ErrorCode.REQUEST_TIMEOUT, request_sent=False))
        self.claim.side_effect = ProviderFailure(ErrorCode.REQUEST_TIMEOUT)
        with self.assertRaisesRegex(ProviderFailure, "request_timeout"):
            self.run_job("issue.create")
        self.transport.send.assert_not_called()

    def test_issue_comment_response_over_limit_has_unknown_outcome(self):
        with self.assertRaises(ProviderFailure) as failure:
            self.run_job("issue.comment", failure=[b"x" * 131073])
        self.assertEqual(failure.exception.code, ErrorCode.OUTCOME_UNKNOWN)
        self.transport.send.assert_called_once()
        request = self.transport.send.call_args.args[0].request
        self.assertEqual(request.method, "POST")
        self.assertEqual(urlsplit(request.url).path, "/repos/Acme/widgets/issues/2/comments")

    def test_reflection_even_in_discarded_fields(self):
        for encoded in (SECRET, "".join(f"%{ord(c):02x}" for c in SECRET),
                        "".join(f"\\u{ord(c):04x}" for c in SECRET),
                        b64encode(SECRET.encode()).decode(),
                        "".join(chr(ord(c) + 0xFEE0) for c in SECRET)):
            with self.subTest(encoded=encoded), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job("repo.get", [dict(REPOSITORY, discarded=encoded)])

    def test_reflection_inside_file_bytes(self):
        content = b"prefix " + SECRET.encode() + b" suffix"
        response = dict(CONTENT, size=len(content), content=b64encode(content).decode())
        with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
            self.run_job("content.get", [response])

    def test_settings_and_operation_ownership(self):
        raw = json.loads(registry_bytes())
        lane = next(row for row in raw["lanes"] if row["id"] == "github-repo-ops")
        lane["operations"].append("github.repo.get")
        with self.assertRaisesRegex(ValueError, "duplicate string"):
            registration_index(json.dumps(raw).encode())
        self.assertNotEqual(self.snapshot.generation, source_snapshot().generation)
        for params in (None, {}, dict(SCOPE, repositories=["wrong"]), dict(SCOPE, allow_merge=1),
                       dict(SCOPE, default_branch_push=1), dict(SCOPE, default_branch_push="true")):
            runtime = deepcopy(SETTINGS)
            runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"] = params
            with self.assertRaises(ValueError):
                configured_snapshot(source_snapshot(), runtime)
        with self.assertRaisesRegex(ValueError, "missing lane seat"):
            configured_snapshot(source_snapshot(), {"github-repo-ops": {}})
        with self.assertRaisesRegex(ProviderFailure, "unknown_model"):
            resolve(self.snapshot, dict(self.payload("repo.get"), model="glm-5.3"))
        with self.assertRaisesRegex(ProviderFailure, "unknown_model"):
            resolve(self.snapshot, dict(self.payload("repo.get"), operation="jev.ask"))

    def test_entry_passes_assignment_without_key_or_upstream(self):
        reply = OperationResult({"repository": REPOSITORY}, {})
        exchange = Mock(return_value=reply)
        with patch("runtime.common.worker_auth.read_credential") as key, patch.object(http_transport.UrllibTransport, "send") as send:
            self.assertEqual(self.entry(self.payload("repo.get"), SETTINGS, exchange), reply)
        key.assert_not_called()
        send.assert_not_called()
        _, _, job, payload, _ = exchange.call_args.args
        self.assertEqual((job.generation, job.operation, job.seat), (self.snapshot.generation, payload["operation"], "github-repo-ops"))
        self.assertNotIn("github-repo-ops", {model.id for model in self.snapshot.catalog.models})

    @contextmanager
    def supervisor_exchange(self, callers=None, peer_uid=None):
        if callers is None:
            callers = {str(os.geteuid()): {"seats": ["github-repo-ops"]}}
        with ThreadPoolExecutor(2) as pool:
            @contextmanager
            def launch(job, uid):
                self.assertEqual(uid, 430)
                peer, worker = socketpair()
                key, bridge = socketpair()
                task = pool.submit(run_worker, worker, key, job, self.snapshot, image_limit=1,
                                   claim=self.claim, transport=self.transport)
                with peer, bridge:
                    yield peer
                task.result(5)

            daemon = LaneDaemon("github-repo-ops", 430, callers,
                                launch=launch, validate=lambda _: None,
                                maximum_seconds=10, snapshot=self.snapshot, peer_uid=peer_uid or (lambda _: os.geteuid()))

            def exchange(_path, _owner, assignment, payload, _deadline, *, snapshot):
                entry, peer = socketpair()
                task = pool.submit(daemon.serve_peer, peer)
                with entry:
                    result = exchange_with_worker(entry, assignment, payload, keep_request_open=True, snapshot=snapshot)
                task.result(5)
                return result

            yield exchange

    def test_kernel_uid_selects_push_and_merge_scope_on_one_daemon(self):
        from .test_git_data import GitDataApi, simple_push

        lane = "github-repo-ops"
        narrow = dict(SCOPE, branch_prefixes=["work/alice/"])
        callers = {"501": {"seats": [lane], "parameters": {lane: narrow}}, "502": {"seats": [lane]}}
        self.snapshot = configured_snapshot(source_snapshot(), {lane: dict(SETTINGS[lane], callers=callers)})
        identity = Mock()
        api = GitDataApi()
        push = self.payload("push", simple_push())
        merge = self.payload("pr.merge")
        with self.supervisor_exchange(callers, identity) as exchange:
            def call(uid, payload):
                identity.return_value = uid
                job = replace(self.job(payload), caller_uid=502 if uid == 501 else 501)
                return exchange(None, None, job, payload, None, snapshot=self.snapshot).result

            self.transport.send.side_effect = api.send
            with self.assertRaises(ProviderFailure) as denied:
                call(501, push)
            self.assertEqual(denied.exception.details, {"reason": "branch_not_allowed",
                                                        "allowed_prefixes": narrow["branch_prefixes"]})
            self.claim.assert_not_called()
            self.assertTrue(call(502, push)["created"])
            self.transport.send.reset_mock()
            self.transport.send.side_effect = [json.dumps(value).encode() for value in (PR, *CASES["pr.merge"][1])]
            with self.assertRaises(ProviderFailure) as denied:
                call(501, merge)
            self.assertEqual(denied.exception.details["reason"], "branch_not_allowed")
            self.assertEqual([c.args[0].request.method for c in self.transport.send.call_args_list], ["GET"])
            self.assertTrue(call(502, merge)["merge"]["merged"])
            self.assertEqual([c.args[0].request.method for c in self.transport.send.call_args_list], ["GET", "GET", "PUT"])
            self.assertEqual(self.snapshot.seats[lane].parameters, SCOPE)

    def test_lane_rejects_parameters_in_assignment_or_payload(self):
        @dataclass(frozen=True)
        class ForgedAssignment(WorkerAssignment):
            parameters: dict = None

        lane = "github-repo-ops"
        narrow = dict(SCOPE, repositories=["acme/other"])
        callers = {"501": {"seats": [lane], "parameters": {lane: narrow}}}
        runtime = deepcopy(SETTINGS)
        runtime[lane]["seats"][lane]["parameters"]["repositories"].append("acme/other")
        runtime[lane]["callers"] = callers
        self.snapshot = configured_snapshot(source_snapshot(), runtime)
        payload = self.payload("repo.get")
        job = self.job(payload)
        forged = ForgedAssignment(**vars(job), parameters=SCOPE)
        with self.supervisor_exchange(callers, lambda _: 501) as exchange:
            for assignment, body, code in (
                (job, payload, ErrorCode.INVALID_REQUEST),
                (forged, payload, ErrorCode.UPSTREAM_FAILURE),
                (job, dict(payload, parameters=SCOPE), ErrorCode.INVALID_REQUEST),
                (job, dict(payload, input=dict(payload["input"], parameters=SCOPE)), ErrorCode.INVALID_REQUEST),
            ):
                with self.subTest(body=body), self.assertRaises(ProviderFailure) as denied:
                    exchange(None, None, assignment, body, None, snapshot=self.snapshot)
                self.assertEqual(denied.exception.code, code)
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_target_validation_and_authorization_use_the_same_private_scope(self):
        lane = "github-repo-ops"
        narrow = dict(SCOPE, branch_prefixes=["work/alice/"])
        callers = {"501": {"seats": [lane], "parameters": {lane: narrow}}}
        self.snapshot = configured_snapshot(source_snapshot(), {lane: dict(SETTINGS[lane], callers=callers)})
        binding = self.snapshot.seats[lane].preset.binding
        check = Mock()
        bindings = dict(self.snapshot.bindings)
        bindings[binding] = replace(bindings[binding], dynamic_target_validator=check)
        self.snapshot = replace(self.snapshot, bindings=bindings)
        self.transport.send.return_value = json.dumps(REPOSITORY).encode()
        payload = self.payload("repo.get")
        with self.supervisor_exchange(callers, lambda _: 501) as exchange:
            exchange(None, None, self.job(payload), payload, None, snapshot=self.snapshot)
        self.assertGreaterEqual(check.call_count, 3)
        for call in check.call_args_list:
            self.assertEqual(call.args[2], narrow)

    def test_merge_checks_head_identity_before_writing(self):
        for head, reason in ((dict(BRANCH, sha="b" * 40), "head_mismatch"),
                             (dict(BRANCH, repo=None), "pr_head_repository_mismatch")):
            with self.subTest(reason=reason), self.assertRaises(ProviderFailure) as denied:
                self.run_job("pr.merge", [dict(PR, head=head)])
            self.assertEqual(denied.exception.details["reason"], reason)
            self.transport.send.assert_called_once()

    def test_invalid_runtime_or_missing_caller_scope_fails_closed(self):
        lane = "github-repo-ops"
        for invalid in (dict(SCOPE, branch_prefixes=["outside/"]),
                        {"repositories": SCOPE["repositories"], "branch_prefixes": ["work/a/"]}):
            callers = {"501": {"seats": [lane], "parameters": {lane: invalid}}}
            with self.subTest(scope=invalid), self.assertRaises(ValueError):
                configured_snapshot(source_snapshot(), {lane: dict(SETTINGS[lane], callers=callers)})
        callers = {"501": {"seats": [lane], "parameters": {lane: dict(SCOPE, allow_merge=False)}}}
        with self.assertRaisesRegex(ValueError, "caller scope"):
            LaneDaemon(lane, 430, callers, launch=None, validate=None, maximum_seconds=10,
                       snapshot=self.snapshot, peer_uid=lambda _: 501)

    def test_entry_through_supervisor_and_worker_ipc(self):
        self.transport.send.side_effect = [json.dumps(REPOSITORY).encode()]
        with self.supervisor_exchange() as exchange:
            reply = self.entry(self.payload("repo.get"), SETTINGS, exchange)
        self.assertEqual(reply.result, {"repository": REPOSITORY})
        self.claim.assert_called_once()
        self.transport.send.assert_called_once()

    def test_worker_branch_rejection_reaches_cli(self):
        from .test_git_data import simple_push

        runtime = deepcopy(SETTINGS)
        runtime["github-repo-ops"]["seats"]["github-repo-ops"]["parameters"]["default_branch_push"] = True
        self.snapshot = configured_snapshot(source_snapshot(), runtime)
        self.transport.send.side_effect = [json.dumps(REPOSITORY).encode()]
        payload = self.payload("push", dict(simple_push(), branch="feat/x"))
        out = BytesIO()
        with self.supervisor_exchange() as exchange:
            status = run_cli([], BytesIO(object_bytes(payload)), out, {},
                             invoke_cli=lambda value, _: self.entry(value, runtime, exchange))
        self.assertEqual(status, 1)
        reply = json.loads(out.getvalue())
        self.assertEqual(reply["error_code"], "invalid_state")
        self.assertEqual(reply["error_details"], {
            "reason": "branch_not_allowed", "allowed_prefixes": ["work/"],
        })
        self.claim.assert_called_once()
        self.transport.send.assert_called_once()

    def test_operation_seat_is_absent_from_http(self):
        config = Config(token="local-application-token")
        paths = {seat.preset.id: "/synthetic" for seat in self.snapshot.enabled.values() if seat.shape == "chat"}
        service = build_lane_service(config, self.snapshot, paths)
        with Broker(config, service, bind_and_activate=False) as server:
            def request(method, path, body=b""):
                with _dial(server) as channel:
                    channel.sendall(raw_request(method, path, body=body, headers=[
                        ("Host", config.authority), ("Authorization", "Bearer " + config.token)]))
                    status, _, data = read_response(channel)
                    return status, json.loads(data)

            status, models = request("GET", "/v1/models")
            self.assertEqual(status, 200)
            self.assertNotIn("github-repo-ops", {row["id"] for row in models["data"]})
            body = b'{"model":"github-repo-ops","messages":[{"role":"user","content":"hi"}]}'
            self.assertEqual(request("POST", "/v1/chat/completions", body),
                             (400, {"error": {"code": "unknown_model"}}))

    def test_pgh_preserves_stdin_and_builds_typed_arguments(self):
        pgh = Path(__file__).resolve().parents[3] / "clients/github/pgh"
        dummy = "import json,sys; x=json.load(sys.stdin); print(json.dumps({'result': x}))"
        command = shlex.join([sys.executable, "-c", dummy])
        for args, expected in (
            (["issue", "list", "Acme/widgets", "--state", "open", "--label", "bug", "--page", "2"],
             {"state": "open", "labels": ["bug"], "page": 2}),
            (["issue", "comment", "Acme/widgets", "4", "--body-file", "-"], {"number": 4, "body": "本文\r\n\n"}),
        ):
            result = subprocess.run([sys.executable, "-B", str(pgh), "--portico", command, "--seat", "fixture",
                                     "--json", *args], input="本文\r\n\n".encode(),
                                    capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout)["result"],
                             {"operation": "github." + ".".join(args[:2]), "model": "fixture",
                              "input": {**REPO, **expected}})

    def test_pgh_reports_unavailable_check_runs(self):
        pgh = Path(__file__).resolve().parents[3] / "clients/github/pgh"
        reply = {"result": {"statuses": [STATUS], "check_runs": None,
                            "check_runs_available": False, "truncated": False}}
        command = shlex.join([sys.executable, "-c", f"print({json.dumps(reply)!r})"])
        args = [sys.executable, "-B", str(pgh), "--portico", command, "--seat", "fixture"]
        checks = ["checks", "get", "Acme/widgets", "main"]
        result = subprocess.run([*args, *checks], capture_output=True, check=True, encoding="utf-8")
        self.assertIn("statuses ", result.stdout)
        self.assertIn("Cannot read check-runs (PAT lacks Checks permission)", result.stdout)
        result = subprocess.run([*args, "--json", *checks], capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout), reply)


class JobLogTests(TestCase):
    setUp = GitHubTests.setUp
    payload = GitHubTests.payload
    job = GitHubTests.job

    def test_job_log_redirect(self):
        from email.message import Message

        location = "https://productionresultssa12.blob.core.windows.net/logs/job?sig=private"
        calls = []

        def send(authorized):
            request = authorized.request
            calls.append(request)
            headers = Message()
            if len(calls) == 1:
                self.assertTrue(request.url.endswith("/actions/jobs/123/logs"))
                self.assertEqual(dict(request.headers)["authorization"], "Bearer " + SECRET)
                headers["Location"] = location
                authorized.receipt(302, headers)
                return b""
            self.assertEqual(request.url, location)
            self.assertNotIn("authorization", dict(request.headers))
            headers["Content-Length"] = "9"
            authorized.receipt(200, headers)
            return b"old\nlast\n"

        payload = self.payload("actions.job_logs", {"job_id": 123, "tail_lines": 1})
        job = self.job(payload)
        self.transport.send.side_effect = send
        auth = WorkerAuth(None, job, self.snapshot, transport=self.transport, claim=self.claim)
        reply = _complete(job, payload, snapshot=self.snapshot, image_limit=1, auth=auth)
        self.assertEqual(reply.result, {"log": "last\n", "truncated": True, "total_bytes": 9})
        self.assertEqual(len(calls), 2)

    def test_redirect_rejections_do_not_expose_url(self):
        from email.message import Message
        from portico.operation import filter_error_details

        payload = self.payload("actions.job_logs", {"job_id": 123})
        job = self.job(payload)
        contract = self.snapshot.operations[payload["operation"]].operations[payload["operation"]]
        for destination in (
            "https://evil.example/log", "https://productionresultssa.blob.core.windows.net/log",
            "https://worker.actions.githubusercontent.com.evil.example/log",
            "http://worker.actions.githubusercontent.com/log",
            "https://worker.actions.githubusercontent.com:444/log",
        ):
            headers = Message()
            headers["Location"] = destination + "?sig=synthetic-private"

            def send(authorized):
                authorized.receipt(302, headers)
                return b""

            with self.subTest(destination=destination):
                self.transport.send.reset_mock()
                self.transport.send.side_effect = send
                auth = WorkerAuth(None, job, self.snapshot, transport=self.transport, claim=self.claim)
                with self.assertRaises(ProviderFailure) as raised:
                    _complete(job, payload, snapshot=self.snapshot, image_limit=1, auth=auth)
                error = raised.exception
                self.assertEqual(error.code, ErrorCode.UPSTREAM_FAILURE)
                self.assertEqual(filter_error_details(contract, error.code, error.details),
                                 {"reason": "log_host_not_allowed", "host": urlsplit(destination).hostname})
                self.assertNotIn("synthetic-private", repr(error.details))
                self.transport.send.assert_called_once()

    def test_second_redirect_range_fallback_and_reflection(self):
        from email.message import Message
        from presets.github.job_logs import RECEIVE_LIMIT

        payload = self.payload("actions.job_logs", {"job_id": 123, "tail_lines": 2})
        job = self.job(payload)
        location = "https://worker.actions.githubusercontent.com/log?sig=signed-value"
        for mode in ("redirect", "range", "prefix", "reflection", "signature"):
            with self.subTest(mode=mode):
                self.transport.send.reset_mock()

                def send(authorized):
                    headers = Message()
                    count = self.transport.send.call_count
                    if count == 1:
                        headers["Location"] = location
                        authorized.receipt(302, headers)
                        return b""
                    if mode == "redirect":
                        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 302)
                    if mode == "range":
                        headers["Content-Range"] = f"bytes {RECEIVE_LIMIT}-{RECEIVE_LIMIT + 8}/{RECEIVE_LIMIT + 9}"
                        authorized.receipt(206, headers)
                        return b"cut\nlast\n"
                    if mode == "prefix" and count == 2:
                        self.assertEqual(dict(authorized.request.headers)["range"], f"bytes=-{RECEIVE_LIMIT}")
                        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 416)
                    if mode == "prefix":
                        self.assertNotIn("range", dict(authorized.request.headers))
                        headers["Content-Length"] = str(2 * RECEIVE_LIMIT)
                        authorized.receipt(200, headers)
                        return b"x" * (RECEIVE_LIMIT - 6) + b"\nlast\n"
                    authorized.receipt(200, headers)
                    return (SECRET if mode == "reflection" else "signed-value").encode() + b"\n\xff\nx\n"

                self.transport.send.side_effect = send
                auth = WorkerAuth(None, job, self.snapshot, transport=self.transport, claim=self.claim)
                if mode in ("redirect", "reflection", "signature"):
                    with self.assertRaises(ProviderFailure) as raised:
                        _complete(job, payload, snapshot=self.snapshot, image_limit=1, auth=auth)
                    self.assertEqual(raised.exception.code, ErrorCode.UPSTREAM_FAILURE)
                    self.assertIsNone(raised.exception.details)
                else:
                    reply = _complete(job, payload, snapshot=self.snapshot, image_limit=1, auth=auth)
                    self.assertTrue(reply.result["log"].endswith("last\n"))
                    self.assertTrue(reply.result["truncated"])
                    self.assertGreater(reply.result["total_bytes"], RECEIVE_LIMIT)

    def test_log_limits_and_invalid_utf8(self):
        from presets.github.job_logs import LOG_LIMIT, RESULT_LIMIT, project

        reply = project(b"x" * LOG_LIMIT + b"\xff\n", 0, LOG_LIMIT + 2, 200, RESULT_LIMIT)
        self.assertEqual(len(reply.result["log"].encode()), LOG_LIMIT)
        self.assertTrue(reply.result["log"].endswith("\ufffd\n"))
        self.assertTrue(reply.result["truncated"])
        body = b"x\n" * 201
        reply = project(body, 0, len(body), 200, 65536)
        self.assertEqual(reply.result["log"], "x\n" * 200)
        self.assertTrue(reply.result["truncated"])
        for values in ({"job_id": 0}, {"job_id": 1, "tail_lines": True},
                       {"job_id": 1, "tail_lines": 2001}, {"job_id": 1, "repo": "other"}):
            payload = self.payload("actions.job_logs", values)
            with self.assertRaises(ProviderFailure) as raised:
                resolve(self.snapshot, payload)
            self.assertEqual(raised.exception.code, ErrorCode.INVALID_REQUEST)

    def test_pgh_log_arguments_and_display(self):
        pgh = Path(__file__).resolve().parents[3] / "clients/github/pgh"
        dummy = (
            "import json,sys; x=json.load(sys.stdin); "
            "assert x['operation']=='github.actions.job_logs'; "
            "assert x['input']==dict(owner='Acme',repo='widgets',job_id=123,tail_lines=2); "
            "print(json.dumps(dict(result=dict(log='last\\n',truncated=True,total_bytes=10))))"
        )
        common = [sys.executable, "-B", str(pgh), "--portico", shlex.join([sys.executable, "-c", dummy]),
                  "--seat", "fixture"]
        args = ["run", "log", "Acme/widgets", "123", "--tail", "2"]
        run = subprocess.run([*common, *args], capture_output=True, text=True, check=True)
        self.assertEqual(run.stdout, "last\n")
        self.assertEqual(run.stderr, "Job log was truncated.\n")
        run = subprocess.run([*common, "--json", *args], capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(run.stdout)["result"]["total_bytes"], 10)
        run = subprocess.run([*common, *args[:-1], "2001"], capture_output=True, text=True)
        self.assertEqual(run.returncode, 2)

    def test_urllib_headers_only_body_cap_and_second_redirect(self):
        from email.message import Message
        from lanes.api.worker_http import ExactHttpRequest
        from portico.contracts import SealedRequest

        url = "https://worker.actions.githubusercontent.com/log?sig=signed-value"
        deadline = Deadline(monotonic() + 10)
        request = SealedRequest("github-repo-ops", "GET", url, (), b"", 10, 3, deadline)
        observed = []
        transport = http_transport.UrllibTransport(observe=lambda event, **details: observed.append((event, details)))
        opener = Mock()
        response = BytesIO(b"abcDEF")
        response.status = 200
        response.headers = Message()
        opener.open.return_value = response
        with patch.object(http_transport, "build_opener", return_value=opener):
            exact = ExactHttpRequest(request, public_only=True, signed_url=True, clip_body=True)
            self.assertEqual(transport.send(exact), b"abc")
            outbound = opener.open.call_args.args[0]
            self.assertEqual(outbound.full_url, url)
            self.assertNotIn("Authorization", outbound.headers)
            headers = Message()
            headers["Location"] = "https://evil.example/log?sig=another-secret"
            body = BytesIO(b"redirect body")
            body.read = Mock(wraps=body.read)
            opener.open.side_effect = HTTPError(url, 302, "Found", headers, body)
            receipt = Mock()
            exact = replace(exact, headers_only=True, receipt=receipt, error_statuses=(302,))
            self.assertEqual(transport.send(exact), b"")
            receipt.assert_called_once_with(302, headers)
            body.read.assert_not_called()
            opener.open.side_effect = HTTPError(url, 302, "Found", headers, BytesIO())
            with self.assertRaises(ProviderFailure):
                transport.send(replace(exact, error_statuses=()))
            self.assertEqual(opener.open.call_count, 3)
        self.assertNotIn("signed-value", repr(observed))
        self.assertNotIn("another-secret", repr(observed))

    def test_linux_proxy_generation(self):
        from lanes.presets import using
        from setup.linux.settings import template
        from setup.linux.tests.install_support import colab_settings
        from setup.linux.verify_review import approved_files
        from tests import require_presets

        for colab in (False, True):
            for logs in (False, True):
                with self.subTest(colab=colab, logs=logs):
                    options = {"github": {}}
                    if colab:
                        require_presets("colab")
                        options["colab"] = {}
                    with using(options):
                        settings = template(with_github_log_egress=logs)
                        if colab:
                            full = colab_settings(Path("/usr/local/lib"), enabled=True)
                            settings["accounts"]["colab-gpu"] = full["accounts"]["colab-gpu"]
                            settings["lane_addresses"].update(full["lane_addresses"])
                            settings["colab_egress"] = full["colab_egress"]
                            settings["presets"] = options
                    account = settings["accounts"]["github-repo-ops"]
                    account["seats"]["github-repo-ops"].update(state="enabled", parameters=SCOPE)
                    files = approved_files(settings)
                    github = json.loads(files["lane-runtime.json"][1])["github-repo-ops"]
                    self.assertEqual(github.get("github_log_proxy", False), logs)
                    rules = files["portico.nft"][1].decode()
                    base = "systemd/" + settings["label"]
                    self.assertEqual(base + "-colab-egress.service" in files, colab)
                    self.assertEqual(base + "-github-log-egress.service" in files, logs)
                    self.assertEqual("github-log-egress.json" in files, logs)
                    self.assertEqual("14443" in rules, logs)
                    if colab:
                        service = files[base + "-colab-egress.service"][1]
                        self.assertNotIn(b"github", service)
                        self.assertIn(b"session-origin", service)
                    if not logs:
                        continue
                    allow = f'meta skuid {github["uid"]} oifname "lo" ip daddr 127.0.0.1 tcp dport 14443 accept'
                    deny = 'oifname "lo" ip daddr 127.0.0.1 tcp dport 14443 drop'
                    self.assertLess(rules.index(allow), rules.index(deny))
                    self.assertIn('iifname != "lo" ip daddr 127.0.0.1 tcp dport 14443 drop', rules)
                    self.assertIn(b"ListenStream=127.0.0.1:14443", files[base + "-github-log-egress.socket"][1])
                    service = files[base + "-github-log-egress.service"][1]
                    self.assertIn(b"job-logs", service)
                    self.assertNotIn(b"colab", service)
                    proxy = settings["github_log_egress"]
                    self.assertIn(f'User={proxy["user"]}\n'.encode(), service)
                    self.assertIn(f'meta skuid {proxy["uid"]} fib daddr type local drop', rules)
                    for invalid in (dict(proxy, uid=github["uid"]), dict(proxy, resolvers=["bad"]),
                                    dict(proxy, user=account["user"]), dict(proxy, extra=True)):
                        with self.assertRaises(ValueError):
                            approved_files(dict(settings, github_log_egress=invalid))

    def test_linux_relay_review_and_postinstall(self):
        from types import SimpleNamespace
        from lanes.hooks import activation_order
        from lanes.presets import using
        from setup.linux import admin, postinstall_check
        from setup.linux.settings import template
        from setup.linux.tests.install_support import FakeSystem
        from tests.test_preset_selection import stage_bundle

        with using({"github": {}}), TemporaryDirectory() as folder:
            base = Path(folder)
            settings = template(with_github_log_egress=True)
            account = settings["accounts"]["github-repo-ops"]
            account["seats"]["github-repo-ops"].update(state="enabled", parameters=SCOPE)
            root = stage_bundle(base, "linux", settings)
            self.assertFalse((root / "python/presets/colab/relay.py").exists())
            self.assertTrue((root / "python/runtime/linux/egress_proxy_entry.py").is_file())
            runtime = json.loads((root / "lane-runtime.json").read_bytes())
            ((tcp,), service), = activation_order(settings)
            proxy = settings["github_log_egress"]
            properties = {(tcp, "Listen"): "127.0.0.1:14443 (Stream)",
                          (service, "User"): proxy["user"], (service, "Group"): proxy["user"]}
            identity = SimpleNamespace(pw_uid=proxy["uid"], pw_gid=proxy["uid"])
            system = FakeSystem(base)
            installed = base / settings["label"]
            root.rename(installed)
            reports = []
            with (system.context(), patch.object(admin.pwd, "getpwnam", return_value=identity),
                  patch.object(postinstall_check, "unit_active", side_effect=lambda unit: unit == service),
                  patch.object(postinstall_check, "unit_property", side_effect=lambda *args: properties[args])):
                def check():
                    return postinstall_check.check_sections(installed, runtime, reports.append,
                                                            access=lambda *_: False, registered=lambda name: name == tcp)

                self.assertEqual(check(), 0)
                properties[tcp, "Listen"] = "0.0.0.0:14443 (Stream)"
                self.assertEqual(check(), 1)
            self.assertEqual(reports, ["github-log-egress PASS", "github-log-egress FAIL"])

    def test_log_relay_without_session_preset(self):
        script = """
import sys
from lanes.presets import using
from runtime.linux import egress_proxy_entry as entry
with using({"github": {}}):
    relay = entry.relay_module("job-logs")
    config = dict(lane_uid=1234, fixed_addresses=["192.0.2.1"])
    proxy = relay.build_proxy(entry.Proxy, config, ())
    assert set(relay.listeners(None, config, None)) == {relay.CONNECT_FD}
    assert proxy.permissions is None
    host = "runner.actions.githubusercontent.com"
    assert proxy.authorize_connect(f"CONNECT {host}:443 HTTP/1.1".encode()) == host
    assert not any(m.startswith("presets.colab") for m in sys.modules)
    assert not any(m.endswith((".runtime", ".deploy")) for m in sys.modules)
"""
        subprocess.run([sys.executable, "-B", "-c", script], check=True, cwd=Path(__file__).resolve().parents[3])

    def test_connect_allowlist(self):
        from presets.github.github_logs import github_connect_request

        for host in ("productionresultssa123.blob.core.windows.net", "runner.actions.githubusercontent.com"):
            self.assertEqual(github_connect_request(f"CONNECT {host}:443 HTTP/1.1".encode()), host)
        for host in ("evil.example:443", "worker.actions.githubusercontent.com:444",
                     "productionresultssaX.blob.core.windows.net:443"):
            with self.assertRaises(ValueError):
                github_connect_request(f"CONNECT {host} HTTP/1.1".encode())
