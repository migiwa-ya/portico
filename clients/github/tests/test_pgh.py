from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from runpy import run_path
import shlex
import subprocess
import sys
from unittest import TestCase
from unittest.mock import Mock


PGH = Path(__file__).resolve().parents[1] / "pgh"
REPO = {"owner": "Acme", "repo": "widgets"}
SHA = "a" * 40
URL = "https://example.test/check"
RUN_URL = "https://example.test/run"


def run(run_id, name="CI", *, created="2026-12-07T03:00:00Z", attempt=1, status="completed", conclusion=None):
    return {"id": run_id, "name": name, "created_at": created, "run_attempt": attempt, "workflow_id": 9,
            "status": status, "conclusion": conclusion, "html_url": RUN_URL}


def job(name, conclusion=None, status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion, "html_url": URL}


def commit_status(name, state):
    return {"context": name, "state": state, "target_url": URL}


def check(name, bucket, state, workflow=""):
    return {"name": name, "bucket": bucket, "state": state, "link": URL, "workflow": workflow}


def response(inputs, result):
    return {**REPO, **inputs}, {"result": result, "usage": {}}, 0


class PghTests(TestCase):
    def test_only_human_terminal_output_escapes_controls_and_bidi(self):
        reply = run_path(str(PGH))["print_reply"]
        log = "ok\n\t\x00\r\x1b[0m\x7f\x9b\u061c\u200e\u202e\u2066\u2069日本語"
        result = {"result": {"log": log, "truncated": False}}
        output = StringIO()
        output.isatty = Mock(return_value=True)
        with redirect_stdout(output):
            reply(0, result, {}, False)
        self.assertTrue(output.getvalue().startswith("ok\n\t"))
        self.assertTrue(output.getvalue().endswith("日本語"))
        for char in "\x00\r\x1b\x7f\x9b\u061c\u200e\u202e\u2066\u2069":
            self.assertNotIn(char, output.getvalue())
            self.assertIn(f"\\u{ord(char):04x}", output.getvalue())
        output = StringIO()
        output.isatty = Mock(return_value=True)
        with redirect_stdout(output):
            reply(0, {"result": {"issues": [{"title": log}]}}, {}, False)
        self.assertIn(r"\u202e", output.getvalue())
        self.assertNotIn("\u202e", output.getvalue())
        for tty, machine in ((False, False), (True, True)):
            output = StringIO()
            output.isatty = Mock(return_value=tty)
            with redirect_stdout(output):
                reply(0, result, {}, machine)
            if machine:
                self.assertEqual(json.loads(output.getvalue()), result)
            else:
                self.assertEqual(output.getvalue(), log)
        error = StringIO()
        error.isatty = Mock(return_value=True)
        with redirect_stderr(error):
            reply(1, {"error_details": {"reason": "checks_not_passed", "checks": [log]}}, {}, False)
        self.assertIn(r"\u202e", error.getvalue())
        self.assertNotIn("\u202e", error.getvalue())

    def invoke(self, args, routes, *, print_json=True):
        fake = f"""
import json, sys
request = json.load(sys.stdin)
assert request['model'] == 'fixture'
operation = request['operation'].removeprefix('github.')
assert request['operation'] == 'github.' + operation
if operation == 'actions.jobs':
    operation += ':' + str(request['input']['run_id'])
inputs, reply, status = {routes!r}[operation]
assert request['input'] == inputs, request['input']
print(json.dumps(reply))
sys.exit(status)
"""
        command = [sys.executable, "-B", str(PGH), "--portico", shlex.join([sys.executable, "-B", "-c", fake]),
                   "--seat", "fixture"]
        if print_json:
            command.append("--json")
        return subprocess.run([*command, *args], capture_output=True, encoding="utf-8", timeout=10)

    def checks(self, *, runs=(), statuses=(), jobs=None, truncated=None, failed=None, print_json=True):
        routes = {
            "pr.get": response({"number": 42}, {"pull_request": {"head": {"sha": SHA}}, "truncated": True}),
            "checks.get": response({"ref": SHA}, {"statuses": list(statuses), "check_runs_available": False,
                                                  "check_runs": None, "truncated": truncated == "checks.get"}),
            "actions.runs": response({"head_sha": SHA}, {"runs": list(runs), "total_count": len(runs),
                                                         "truncated": truncated == "actions.runs"}),
        }
        for run_id, rows in (jobs or {}).items():
            key = f"actions.jobs:{run_id}"
            routes[key] = response({"run_id": run_id, "filter": "latest"},
                                   {"jobs": rows, "total_count": len(rows), "truncated": truncated == key})
        if failed:
            inputs, _, _ = routes[failed]
            routes[failed] = inputs, {"error_code": "not_found_or_forbidden"}, 1
        return self.invoke(["pr", "checks", "Acme/widgets", "42"], routes, print_json=print_json)

    def assert_checks(self, result, expected):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout), expected)

    def test_utf8_display_and_ascii_json(self):
        item = {"filename": "日本語/メモ.txt", "status": "added"}
        routes = {"pr.get": response({"number": 42}, {"files": [item]})}
        args = ["pr", "get", "Acme/widgets", "42"]
        human = self.invoke(args, routes, print_json=False)
        self.assertIn("日本語/メモ.txt", human.stdout)
        machine = self.invoke(args, routes)
        self.assertTrue(machine.stdout.isascii())
        self.assertEqual(json.loads(machine.stdout)["result"]["files"], [item])

        checks = self.checks(statuses=[commit_status("検査", "success")], print_json=False)
        self.assertIn("検査", checks.stdout)

    def test_merge_lookup_flags_and_cleanup(self):
        args = ["pr", "merge", "Acme/widgets", "42", "--delete-branch", "--skip-checks"]
        inputs = {"number": 42, "sha": SHA, "method": "merge", "delete_branch": True, "skip_checks": True}
        for reason in (None, "head_moved"):
            result = {"merge": {"sha": SHA, "merged": True},
                      "head_branch": {"ref": "work/topic", "deleted": reason is None, "reason": reason}}
            routes = {"pr.get": response({"number": 42}, {"pull_request": {"head": {"sha": SHA}}}),
                      "pr.merge": response(inputs, result)}
            reply = self.invoke(args, routes, print_json=False)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            self.assertIn("work/topic", reply.stdout)
            self.assertIn(reason or "deleted", reply.stdout)

    def test_merge_explicit_sha_and_check_errors(self):
        args = ["pr", "merge", "Acme/widgets", "42", "--sha", SHA, "--method", "squash"]
        inputs = dict(REPO, number=42, sha=SHA, method="squash")
        for reason, message in (("checks_not_passed", "flutter-tests"), ("checks_unavailable", "complete list")):
            error = {"error_code": "invalid_state", "error_details": {"reason": reason, "checks": ["flutter-tests"]}}
            reply = self.invoke(args, {"pr.merge": (inputs, error, 1)}, print_json=False)
            self.assertEqual(reply.returncode, 1)
            self.assertIn(message, reply.stderr)

    def test_tag_create(self):
        args = ["tag", "create", "Acme/widgets", "v1.2.3", "--sha", SHA]
        inputs = {"tag": "v1.2.3", "sha": SHA}
        result = dict(inputs, created=True)
        inputs["branch"] = "stable/main"
        routes = {
            "repo.get": response({}, {"repository": {"default_branch": inputs["branch"]}}),
            "tag.create": response(inputs, result),
        }
        self.assert_checks(self.invoke(args, routes), {"result": result, "usage": {}})
        self.assert_checks(self.invoke(args, routes, print_json=False), result)
        self.assertEqual(self.invoke(args[:-2], routes).returncode, 2)
        for reason, message in (
            ("release_tag_disabled", "does not allow release tags"),
            ("tag_not_default_head", "tip of the default branch"),
            ("tag_exists", "already exists"),
        ):
            reply = {"error_code": "invalid_state", "error_details": {"reason": reason}}
            routes["tag.create"] = ({**REPO, **inputs}, reply, 1)
            human = self.invoke(args, routes, print_json=False)
            self.assertEqual(human.returncode, 1)
            self.assertIn(message, human.stderr)
            machine = self.invoke(args, routes)
            self.assertEqual(machine.returncode, 1)
            self.assertEqual(json.loads(machine.stdout), reply)

        failure = {"error_code": "not_found_or_forbidden"}
        failed = self.invoke(args, {"repo.get": (REPO, failure, 1)})
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(json.loads(failed.stdout), failure)

    def test_branch_rejection_message_and_json_envelope(self):
        branch = "feat/x"
        details = {"reason": "branch_not_allowed", "allowed_prefixes": ["claude/", "codex/", "issue-"]}
        reply = {"error_code": "invalid_state", "error_details": details}
        routes = {
            "ref.get": response({"branch": branch}, {"ref": {
                "ref": "refs/heads/" + branch, "object": {"sha": SHA},
            }}),
            "branch.delete": ({**REPO, "branch": branch, "sha": SHA}, reply, 1),
        }
        args = ["branch", "delete", "Acme/widgets", branch]
        human = self.invoke(args, routes, print_json=False)
        self.assertEqual(human.returncode, 1)
        self.assertEqual(human.stdout, "")
        self.assertEqual(human.stderr.splitlines(), [
            "invalid_state", 'branch "feat/x" is not allowed; allowed prefixes: claude/, codex/, issue-',
        ])
        machine = self.invoke(args, routes)
        self.assertEqual(machine.returncode, 1)
        self.assertEqual(machine.stderr, "")
        self.assertEqual(json.loads(machine.stdout), reply)

    def test_pr_list_and_get_include_merge_time_in_summary_and_json(self):
        merged_at = "2026-12-07T03:00:00Z"
        summaries = [{"number": 41, "state": "closed", "merged_at": None},
                     {"number": 42, "state": "closed", "merged_at": merged_at}]
        rows = [dict(summary, body="omitted from summary") for summary in summaries]
        for verb, extra_args, inputs, key, data, expected in (
            ("list", ["--state", "closed"], {"state": "closed"}, "pull_requests", rows, summaries),
            ("get", ["42"], {"number": 42}, "pull_request", rows[1], summaries[1:]),
        ):
            with self.subTest(verb=verb):
                args = ["pr", verb, "Acme/widgets", *extra_args]
                route = response(inputs, {key: data, "truncated": False})
                routes = {"pr." + verb: route}
                self.assert_checks(self.invoke(args, routes), route[1])
                short = self.invoke(args, routes, print_json=False)
                self.assertEqual(short.returncode, 0, short.stderr)
                self.assertEqual(short.stderr, "")
                self.assertEqual(short.stdout.splitlines(),
                                 [f"{key} {json.dumps(summary)}" for summary in expected])

    def test_pr_ready_uses_node_id_from_get_and_prints_ready_result(self):
        args = ["pr", "ready", "Acme/widgets", "42"]
        inputs = {"number": 42}
        node_id = "PR_from_get-01="
        ready = {"number": 42, "node_id": node_id, "title": "Ready", "draft": False}
        routes = {
            "pr.get": response(inputs, {"pull_request": dict(ready, title="Draft", draft=True)}),
            "pr.ready": response(dict(inputs, node_id=node_id), {"pull_request": ready}),
        }
        self.assert_checks(self.invoke(args, routes), routes["pr.ready"][1])
        short = self.invoke(args, routes, print_json=False)
        self.assertEqual(short.returncode, 0, short.stderr)
        self.assertEqual(short.stdout, 'pull_request {"number": 42, "title": "Ready"}\n')

        failure = {"error_code": "not_found_or_forbidden"}
        lookup_failed = self.invoke(args, {"pr.get": ({**REPO, **inputs}, failure, 1)})
        self.assertEqual(lookup_failed.returncode, 1)
        self.assertEqual(json.loads(lookup_failed.stdout), failure)
        self.assertEqual(lookup_failed.stderr, "")

    def test_pr_checks_actions_only(self):
        conclusions = {
            "success": "pass", "failure": "fail", "timed_out": "fail", "startup_failure": "fail",
            "action_required": "fail", "stale": "fail", "cancelled": "cancel", "skipped": "skipping",
            "neutral": "skipping", "unknown": "pending",
        }
        jobs = [job(state, state) for state in conclusions] + [job("waiting", "success", "queued")]
        expected = [check(state, bucket, state, "CI") for state, bucket in conclusions.items()]
        expected.append(check("waiting", "pending", "queued", "CI"))
        self.assert_checks(self.checks(runs=[run(1)], jobs={1: jobs}), expected)

    def test_pr_checks_commit_statuses_only(self):
        states = {"success": "pass", "error": "fail", "failure": "fail", "pending": "pending"}
        statuses = [commit_status(state, state) for state in states]
        self.assert_checks(self.checks(statuses=statuses),
                           [check(state, bucket, state) for state, bucket in states.items()])

    def test_pr_checks_combines_sources_even_when_names_match(self):
        result = self.checks(runs=[run(1)], statuses=[commit_status("ci", "success")],
                             jobs={1: [job("ci", "failure")]})
        self.assert_checks(result, [check("ci", "pass", "success"), check("ci", "fail", "failure", "CI")])

    def test_pr_checks_reads_only_latest_run_per_name(self):
        runs = [run(1, attempt=8), run(3, "Lint"), run(2, created="2026-12-07T04:00:00Z", attempt=2),
                run(2, created="2026-12-07T04:00:00Z"), run(4, "Lint")]
        result = self.checks(runs=runs, jobs={2: [job("ci", "success")], 4: [job("lint", "success")]})
        self.assert_checks(result, [check("ci", "pass", "success", "CI"), check("lint", "pass", "success", "Lint")])

    def test_pr_checks_empty_array(self):
        self.assert_checks(self.checks(), [])
        self.assert_checks(self.checks(print_json=False), [])

    def test_pr_checks_unfinished_runs_without_jobs(self):
        for status in ("queued", "waiting", "requested", "pending", "in_progress"):
            with self.subTest(status=status):
                result = self.checks(runs=[run(1, status=status, conclusion="success")], jobs={1: []})
                self.assert_checks(result, [dict(check("CI", "pending", status, "CI"), link=RUN_URL)])

    def test_pr_checks_completed_runs_without_jobs(self):
        conclusions = {
            "startup_failure": "fail", "failure": "fail", "action_required": "fail", "timed_out": "fail",
            "cancelled": "cancel", "success": "pass", "skipped": "skipping", "neutral": "skipping",
            None: "pending", "unknown": "pending",
        }
        for conclusion, bucket in conclusions.items():
            with self.subTest(conclusion=conclusion):
                result = self.checks(runs=[run(1, conclusion=conclusion)], jobs={1: []})
                self.assert_checks(result, [dict(check("CI", bucket, conclusion, "CI"), link=RUN_URL)])

    def test_pr_checks_unnamed_run_without_jobs_uses_workflow_id(self):
        result = self.checks(runs=[run(1, None, status="queued")], jobs={1: []})
        self.assert_checks(result, [dict(check("9", "pending", "queued", None), link=RUN_URL)])

    def test_pr_checks_empty_truncated_jobs_still_reports_run(self):
        result = self.checks(runs=[run(1, status="queued")], jobs={1: []}, truncated="actions.jobs:1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("truncated", result.stderr)
        self.assertEqual(json.loads(result.stdout), [dict(check("CI", "pending", "queued", "CI"), link=RUN_URL)])

    def test_pr_checks_truncation_is_visible_and_nonzero(self):
        for source in ("checks.get", "actions.runs", "actions.jobs:1"):
            with self.subTest(source=source):
                result = self.checks(runs=[run(1)], jobs={1: [job("ci", "success")]}, truncated=source)
                self.assertEqual(result.returncode, 2)
                self.assertIn("truncated", result.stderr)
                self.assertEqual(json.loads(result.stdout), [check("ci", "pass", "success", "CI")])

    def test_pr_checks_read_failure_is_nonzero(self):
        for operation in ("pr.get", "checks.get", "actions.runs", "actions.jobs:1"):
            with self.subTest(operation=operation):
                options = {"runs": [run(1)], "jobs": {1: [job("ci", "success")]}, "failed": operation}
                result = self.checks(**options, print_json=False)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr.strip(), "not_found_or_forbidden")
                machine = self.checks(**options)
                self.assertEqual(machine.returncode, 1)
                self.assertEqual(machine.stderr, "")
                self.assertEqual(json.loads(machine.stdout), {"error_code": "not_found_or_forbidden"})
                self.assertEqual(result.stdout, "")

    def test_list_commands_send_typed_inputs_and_keep_json_envelopes(self):
        for operation, args, inputs, data in (
            ("actions.runs", ["run", "list", "Acme/widgets", "--sha", SHA, "--branch", "work/topic", "--status", "queued",
                              "--event", "push", "--page", "2", "--per-page", "3"],
             {"head_sha": SHA, "branch": "work/topic", "status": "queued", "event": "push", "page": 2, "per_page": 3},
             {"runs": [], "total_count": 0, "truncated": False}),
            ("issue.comments", ["issue", "comments", "Acme/widgets", "42", "--page", "2", "--per-page", "3"],
             {"number": 42, "page": 2, "per_page": 3}, {"comments": [], "truncated": False}),
        ):
            with self.subTest(operation=operation):
                route = response(inputs, data)
                self.assert_checks(self.invoke(args, {operation: route}), route[1])

    def test_run_jobs_summary_includes_failed_step_names(self):
        row = dict(job("ci", "failure"), steps=[{"name": "setup", "conclusion": "success"},
                                                {"name": "tests", "conclusion": "failure"}])
        result = self.invoke(["run", "jobs", "Acme/widgets", "42", "--filter", "all"], {
            "actions.jobs:42": response({"run_id": 42, "filter": "all"},
                                        {"jobs": [row], "total_count": 1, "truncated": False}),
        }, print_json=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        jobs = [line.removeprefix("jobs ") for line in result.stdout.splitlines() if line.startswith("jobs ")]
        self.assertEqual(len(jobs), 1)
        summary = json.loads(jobs[0])
        self.assertEqual(summary, {"name": "ci", "status": "completed", "conclusion": "failure",
                                   "html_url": URL, "failed_steps": ["tests"]})
