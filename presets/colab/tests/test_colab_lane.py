"""Exercise the Colab registry, ledger, worker IPC and checked transports together."""

import ast
from base64 import b64decode, b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timezone
from email.message import Message
from functools import partial
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
from queue import Queue
from threading import Event, Thread
from time import monotonic, sleep, time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlsplit
from uuid import UUID, uuid4

from presets.colab.codec import STREAM_LIMIT, TRANSFER_LIMIT
from presets.colab.files import DOWNLOAD_BLOCK, RANGE_OVERLAP, UPLOAD_BLOCK
from presets.colab.lifecycle import SPECS
from presets.colab.mcp import Receipt
from lanes.api.http_transport import _read_bounded
from lanes.registration import configured_snapshot, source_snapshot
from portico import cli
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.managed_worker import receive, send
from portico.operation import CREATE, DELETE, LIST, PUBLIC, STATUS, OperationResult, filter_error_details
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from runtime.common.inference_worker import run_worker
from runtime.common.lane_daemon import SWEEP, LaneDaemon
from runtime.common.sessions.service import SessionService
from runtime.common.limits import DEFAULT_CAPACITY_WAIT_S, operation_limits, session_settings
from runtime.common.worker_auth import WorkerAuth
from runtime.linux.diagnostics import record as linux_record
from runtime.mac.worker_auth import MacWorkerAuth

KEY = json.dumps({"v": 1, "client_id": "123-syntheticcolab.apps.googleusercontent.com",
                  "client_secret": "synthetic-colab-client-secret",
                  "refresh_token": "1//fixture-colab-refresh-token"})
ACCESS = "synthetic.colab.access.token"
CPU = "colab-cpu"
T4 = "colab-t4"
UNTRUSTED = "ya29.fixture-secret runtimes/synthetic-private-runtime"


class FakeColab:
    def __init__(self, root):
        self.root = root
        (root / "content").mkdir(parents=True, exist_ok=True)
        self.runtimes = set()
        self.sessions = set()
        self.creates = []
        self.calls = []
        self.file_calls = []
        self.tokens = []
        self.modes = set()
        self.exec_results = {}
        self.runtime_pages = {}
        self.mcp_reject = lambda _tool, _args: None
        self.put_rejections = 0

    def send(self, authorization):
        request = authorization.request
        authorization.check(authorization.seal)
        if authorization.on_send:
            authorization.on_send()
        if request.url == "https://oauth2.googleapis.com/token":
            return json.dumps({"access_token": ACCESS, "token_type": "Bearer",
                               "expires_in": 300}).encode()
        if request.url == "https://colaboratory.googleapis.com/mcp":
            assert dict(request.headers)["authorization"] == "Bearer " + ACCESS
            assert dict(request.headers)["x-goog-user-project"] == "fixture-project"
            return self.mcp(authorization)
        return self.jupyter(authorization)

    def mcp(self, authorization):
        request = authorization.request
        value = json.loads(request.body)
        method = value["method"]
        headers = Message()
        headers["Content-Type"] = "application/json"
        if method == "initialize":
            headers["Mcp-Session-Id"] = "fixture-protocol-session"
            result, code = {"protocolVersion": "2025-03-26"}, 200
        else:
            assert dict(request.headers)["mcp-session-id"] == "fixture-protocol-session"
            if method == "notifications/initialized":
                authorization.receipt(202, headers)
                return b""
            assert method == "tools/call"
            tool, args = (value["params"][key] for key in ("name", "arguments"))
            self.calls.append((tool, args))
            rejected = self.mcp_reject(tool, args)
            if rejected is None:
                payload, code = self.tool(tool, args)
            else:
                payload, code, delay = rejected
                if delay is not None:
                    headers["Retry-After"] = delay
            if isinstance(payload, str):
                result = {"isError": True, "content": [{"type": "text", "text": payload}]}
            elif tool == "execute_code" and "exec_text_payload" in self.modes:
                result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
            else:
                result = {"structuredContent": payload}
        if "sse" in self.modes and code == 200:
            headers.replace_header("Content-Type", "text/event-stream")
        authorization.receipt(code, headers)
        raw = json.dumps({"jsonrpc": "2.0", "id": value["id"], "result": result}).encode()
        if headers.get_content_type() == "text/event-stream":
            return b": metadata\n\ndata: " + raw + b"\n\n"
        return raw

    def tool(self, tool, args):
        if tool == "list_runtime_specs":
            return {"runtimeSpecs": [{"eligible": "ineligible" not in self.modes,
                                      "key": dict(zip(("variant", "accelerator", "shape"), spec))}
                                     for spec in SPECS.values()]}, 200
        if tool == "create_runtime":
            self.creates.append(args)
            if "precondition" in self.modes:
                return f"Failed precondition for {UNTRUSTED}", 200
            if "named_precondition" in self.modes:
                return f"FAILED_PRECONDITION: {UNTRUSTED}", 200
            if "other_precondition" in self.modes:
                return f"PERMISSION_DENIED: failed precondition for {UNTRUSTED}", 200
            if "capacity" in self.modes:
                return "FAILED_PRECONDITION: accelerator capacity exhausted", 200
            if "quota_diagnostic" in self.modes:
                return f"RESOURCE_EXHAUSTED: quota exceeded for {UNTRUSTED}", 200
            if "shape_diagnostic" in self.modes:
                return {"runtime": {"private-key": UNTRUSTED}, "message": "billing deadline",
                        "private-top-level-key": UNTRUSTED}, 200
            if "malformed_diagnostic" in self.modes:
                return [f"FAILED_PRECONDITION: subscription {UNTRUSTED}"], 200
            name = "runtimes/" + args["runtimeId"]
            if "lost_before_create" in self.modes:
                self.modes.remove("lost_before_create")
                raise OSError()
            self.runtimes.add(name)
            if "lost_create" in self.modes:
                self.modes.remove("lost_create")
                raise OSError()
            return {"runtime": {"name": name + "-wrong" if "wrong_name" in self.modes else name}}, 200
        if tool == "get_runtime":
            name = args["name"]
            if "get_transport_failure" in self.modes:
                raise OSError()
            if "get_text_error" in self.modes or (
                "missing_text_error" in self.modes and name not in self.runtimes
            ):
                return "Runtime not found", 200
            if "get_other_grpc" in self.modes:
                return {"error": {"code": 7}}, 403
            if name not in self.runtimes:
                return {"error": {"code": 5}}, 404
            if "no_connection" in self.modes:
                return {"runtime": {"name": name}}, 200
            token = "proxy-token-synthetic-" + uuid4().hex
            self.tokens.append(token)
            data = {"name": name, "connectionInfo": {"url": "https://runtime.region.prod.r.colab.dev/",
                                                       "token": token}}
            if "connection_reflect" in self.modes:
                data["extra"] = token
            return {"runtime": data}, 200
        if tool == "list_runtimes":
            if self.runtime_pages:
                return self.runtime_pages[args.get("pageToken", "")], 200
            return {"runtimes": [{"name": name} for name in sorted(self.runtimes)]}, 200
        if tool == "list_sessions":
            name = args["parent"] + "/sessions/kernel"
            return {"sessions": [{"name": name}] if name in self.sessions else []}, 200
        if tool == "create_session":
            name = args["parent"] + "/sessions/kernel"
            self.sessions.add(name)
            return {"session": {"name": name}}, 200
        if tool == "delete_session":
            return "UNAVAILABLE", 200
        if tool == "delete_runtime":
            assert args["allowMissing"] is True
            self.runtimes.discard(args["name"])
            return {}, 200
        if tool == "execute_code":
            if args["session"] not in self.sessions:
                return {"error": {"status": "NOT_FOUND", "code": 5}}, 200
            code = args["code"]
            if code == "timeout":
                sleep(1.05)
                return {"stdout": "late"}, 200
            if code in self.exec_results:
                return self.exec_results[code], 200
            if code == "oversize":
                return {"stdout": "z" * (128 * 1024)}, 200
            return self.kernel(code), 200
        raise AssertionError(tool)

    def kernel(self, code):
        # The fixed scripts still execute as written, with the Colab filesystem
        # rooted in a fixture directory and a portable process liveness probe.
        module = ast.parse(code)
        if code.startswith("exec("):
            code = module.body[0].value.args[0].value
        content = str(self.root / "content")
        code = code.replace("/content", content)
        code = code.replace("Path('/') / path", f"Path({str(self.root)!r}) / path")
        if os.uname().sysname != "Linux":
            code = code.replace("fields = Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()",
                                "os.kill(pid, 0)").replace("return fields[19] if fields[0] != 'Z' else None",
                                                           "return 'alive'")
        out = StringIO()
        with redirect_stdout(out):
            exec(code, {})
        return {"stdout": out.getvalue()}

    def jupyter(self, authorization):
        request = authorization.request
        headers = dict(request.headers)
        assert authorization.public_only
        assert headers["x-colab-runtime-proxy-token"] == self.tokens[-1]
        assert "authorization" not in headers and "x-goog-user-project" not in headers
        path = urlsplit(request.url).path
        self.file_calls.append((request.method, path, headers))
        response = Message()
        if request.method == "PUT":
            if self.put_rejections:
                self.put_rejections -= 1
                response["Retry-After"] = "0"
                authorization.receipt(429, response)
                return b"{}"
            assert headers["content-type"] == "application/json"
            value = json.loads(request.body)
            raw = b64decode(value["content"])
            if "corrupt" in self.modes:
                raw = b"!" * len(raw)
            target = self.root / unquote(path.removeprefix("/api/contents/"))
            with target.open("wb" if value.get("chunk", 1) == 1 else "ab") as stream:
                stream.write(raw)
            if "lost_chunk" in self.modes:
                raise OSError()
            authorization.receipt(201, response)
            return b"{}"
        assert headers["accept-encoding"] == "identity"
        try:
            raw = (self.root / unquote(path.removeprefix("/files/"))).read_bytes()
        except FileNotFoundError:
            authorization.receipt(404, response)
            return b""
        start, end = map(int, headers["range"].removeprefix("bytes=").split("-"))
        covers_file = "tornado_range" in self.modes and start == 0 and end >= len(raw) - 1
        if covers_file or self.modes.intersection({"ignore_range", "full_response"}):
            if covers_file or "full_response" in self.modes:
                response["Content-Length"] = str(len(raw))
                response["Content-Encoding"] = "Identity"
            if "bad_length" in self.modes:
                response.replace_header("Content-Length", str(len(raw) + 1))
            if "encoded" in self.modes:
                response.replace_header("Content-Encoding", "gzip")
            if "range_header" in self.modes:
                response["Content-Range"] = f"bytes 0-{len(raw) - 1}/{len(raw)}"
            authorization.receipt(200, response)
            return raw
        if start >= len(raw):
            response["Content-Range"] = f"bytes */{len(raw)}"
            authorization.receipt(416, response)
            return b""
        end = min(end, len(raw) - 1)
        body = raw[start:end + 1]
        if "file_reflect" in self.modes:
            body = self.tokens[-1].encode()
        total = 2**31 if "large_total" in self.modes else len(raw)
        response["Content-Range"] = f"bytes {start + ('bad_range' in self.modes)}-{end}/{total}"
        authorization.receipt(206, response)
        return body


class ColabLaneTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.transport = FakeColab(self.root / "runtime")
        bare = source_snapshot()
        seats = {seat: {"state": "enabled", "parameters": {}} for seat in SPECS}
        self.assertEqual({bare.seats[seat].state for seat in SPECS}, {"pending-verification"})
        self.runtime = {
            "seats": seats, "credential_headers": {"x-goog-user-project": "fixture-project"},
            "response_limit": 128 * 1024, "output_limit": 96 * 1024,
            "sessions": {"deployment_id": str(uuid4()), "subject_id": str(uuid4()), "seats": {
                seat: {"scope_id": str(uuid4()), "max_age_s": 100, "idle_timeout_s": 100,
                       **({"compute_units_per_hour": 2} if seat == T4 else {})} for seat in seats}},
        }
        self.snapshot = configured_snapshot(bare, {"colab-gpu": self.runtime})
        self.events = []
        self.errors = []
        self.auth_factory = WorkerAuth
        self.now = 1_800_000_000
        self.service = SessionService(self.root, "colab-gpu", self.snapshot, self.runtime,
                                      clock=lambda: self.now, observe=lambda *args, **kw: self.events.append((args, kw)))

    @contextmanager
    def launch(self, job, _uid=None):
        entry, worker = socket.socketpair()
        key, unused = socket.socketpair()
        with entry, unused:
            thread = Thread(target=run_worker, args=(worker, key, job, self.snapshot),
                            kwargs={"image_limit": 0, "transport": self.transport,
                                    "claim": lambda _: KEY, "on_exception": self.errors.append,
                                    "auth_factory": self.auth_factory})
            thread.start()
            try:
                yield entry
            finally:
                thread.join(timeout=10)
                self.assertFalse(thread.is_alive())

    def exchange(self, job, payload, deadline):
        with self.launch(job) as entry:
            return exchange_with_worker(entry, job, payload, snapshot=self.snapshot)

    def assignment(self, action, seat, seconds=10, output=TRANSFER_LIMIT):
        preset = self.snapshot.seats[seat].preset
        response, maximum = operation_limits(self.runtime, preset, action)
        return WorkerAssignment(self.snapshot.generation, uuid4().hex, "colab-gpu", "colab", action, seat,
                                monotonic() + seconds, response, min(output, maximum), uuid4().hex)

    def call(self, action, inputs=None, *, seat=CPU, seconds=10, output=TRANSFER_LIMIT):
        job = self.assignment(action, seat, seconds, output)
        return self.service.public(501, job, {"operation": action, "model": seat, "input": inputs or {}},
                                   Deadline(job.expires_at), self.exchange).result

    def use(self, action, **inputs):
        return self.call("colab." + action, {"session_id": self.session, **inputs})

    def create(self, key=None, **opts):
        self.session = self.call(CREATE, {"client_request_id": key or str(uuid4())}, **opts)["session_id"]
        return self.session

    def failure(self, expected, call, *args, **kwargs):
        with self.assertRaises(ProviderFailure) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, expected, self.errors)

    def sweep(self, seconds=10):
        job = self.assignment("session.sweep", CPU, seconds=seconds)
        self.service.sweep(job, Deadline(job.expires_at), self.exchange)

    def keepalive_policy(self, **overrides):
        self.service.policies[CPU].update(max_age_s=1000, idle_timeout_s=500, **overrides)

    def execution_calls(self):
        return [args for tool, args in self.transport.calls if tool == "execute_code"]

    def test_cold_session_is_warmed_by_next_sweep(self):
        self.create()
        self.sweep()
        self.assertEqual([call["code"] for call in self.execution_calls()], ["pass"])

    def test_cold_exec_warms_once_and_persists_before_user_code(self):
        self.create()

        timestamps = []

        def inspect(tool, args):
            if tool == "execute_code" and args["code"] != "pass":
                with closing(sqlite3.connect(self.service.store.path)) as db, db:
                    timestamps.append(db.execute("SELECT last_kernel_execution_at FROM sessions").fetchone()[0])
            return None

        self.now += 1
        self.transport.mcp_reject = inspect
        self.use("exec", code="print(1)", timeout_s=1)
        self.use("exec", code="print(2)", timeout_s=1)
        self.assertEqual([call["code"] for call in self.execution_calls()],
                         ["pass", "print(1)", "print(2)"])
        self.assertEqual(timestamps, [self.now, self.now])

    def test_cold_exec_retries_probe_without_replaying_user_code(self):
        self.create()
        failures = iter([({"error": {"status": "DEADLINE_EXCEEDED"}}, 200, None),
                         ({"error": {"status": "UNAVAILABLE"}}, 503, None)])
        first = True

        def reject(tool, args):
            nonlocal first
            if tool == "execute_code" and args["code"] == "pass":
                if first:
                    first = False
                    raise TimeoutError()
                return next(failures, None)

        self.transport.mcp_reject = reject
        log = StringIO()
        self.auth_factory = partial(WorkerAuth, observe=linux_record)
        with patch("presets.colab.mcp.Event") as event, redirect_stderr(log):
            self.use("exec", code="print(1)", timeout_s=1)
        self.assertEqual([call["code"] for call in self.execution_calls()],
                         ["pass", "pass", "pass", "pass", "print(1)"])
        self.assertEqual([call.args for call in event.return_value.wait.call_args_list], [(1,), (2,), (4,)])
        self.assertIn(f"colab_kernel_warmup seat={CPU} session_id={self.session} "
                      "trigger=use result=ok attempts=4 lane=colab-gpu", log.getvalue())

    def test_cold_exec_warmup_failure_is_retryable_and_leaves_session_cold(self):
        self.create()
        self.transport.mcp_reject = lambda tool, args: (
            ({"error": {"status": "DEADLINE_EXCEEDED"}}, 200, None)
            if tool == "execute_code" and args["code"] == "pass" else None)
        with patch("presets.colab.mcp.Event"), self.assertRaises(ProviderFailure) as caught:
            self.use("exec", code="print(1)", timeout_s=1)
        self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertEqual(caught.exception.details["stage"], "kernel_warmup")
        self.assertIs(caught.exception.details["retryable"], True)
        self.assertTrue(self.execution_calls())
        self.assertEqual({call["code"] for call in self.execution_calls()}, {"pass"})
        with closing(sqlite3.connect(self.service.store.path)) as db, db:
            self.assertEqual(db.execute("SELECT last_kernel_execution_at FROM sessions").fetchone(), (None,))

    def test_cold_job_start_warms_before_sending_the_job_helper(self):
        self.create()
        script = self.transport.root / "content/job.py"
        script.write_text("print(1)")
        self.use("job.start", script_path="content/job.py", client_request_id=str(uuid4()))
        calls = self.execution_calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["code"], "pass")
        self.assertNotEqual(calls[1]["code"], "pass")

    def test_v7_ledger_does_not_treat_readiness_as_kernel_execution(self):
        self.create()
        with closing(sqlite3.connect(self.service.store.path)) as db, db:
            db.execute("UPDATE sessions SET last_kernel_execution_at = created_at")
            db.execute("PRAGMA user_version = 7")
        self.sweep()
        self.assertEqual([call["code"] for call in self.execution_calls()], ["pass"])
        with closing(sqlite3.connect(self.service.store.path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (8,))

    def test_kernel_warmup_error_details_allowlist(self):
        operations = self.snapshot.seats[CPU].preset.operations
        allowed = {"stage": "kernel_warmup", "retryable": True}
        self.assertEqual(filter_error_details(operations["colab.worker-keepalive"],
                                              ErrorCode.UPSTREAM_FAILURE,
                                              {**allowed, "raw": UNTRUSTED}), allowed)
        self.assertEqual(filter_error_details(operations["colab.exec"], ErrorCode.UPSTREAM_FAILURE,
                                              {**allowed, "kernel_executed": True}), allowed)

    def test_keepalive_default_interval_and_kernel_cache(self):
        self.keepalive_policy()
        self.create()
        start = self.now
        self.sweep()
        self.transport.calls.clear()
        self.now += 299
        self.sweep()
        self.assertEqual(self.execution_calls(), [])
        self.now += 1
        self.sweep()
        self.sweep()
        [call] = self.execution_calls()
        self.assertEqual(call["code"], "pass")
        self.assertEqual(call["session"], "runtimes/" + self.session + "/sessions/kernel")
        with self.service.store.admission(self.now, self.service.observe) as (db, _):
            self.assertEqual(tuple(db.execute(
                "SELECT last_active_at, last_kernel_execution_at, auxiliary_reference FROM sessions"
            ).fetchone()), (start, self.now, call["session"]))
        self.assertIn((("session_keepalive",), {"lane": "colab-gpu",
                      "details": f"seat={CPU} session_id={self.session} result=ok"}), self.events)
        self.now += 200
        self.sweep()
        self.assertEqual(len(self.execution_calls()), 1)

    def test_keepalive_skips_idle_expired_absolute_expired_disabled_and_pending(self):
        self.service.max_active = 4
        self.runtime["callers"] = {"501": {"seats": [CPU, T4], "sessions": {"max_active": 4}}}
        self.keepalive_policy(keepalive_interval_s=60)
        self.service.policies[T4].update(max_age_s=1000, idle_timeout_s=500, keepalive_interval_s=0)
        self.call(CREATE, {"client_request_id": str(uuid4()), "idle_timeout_s": 60})
        self.call(CREATE, {"client_request_id": str(uuid4()), "max_age_s": 60, "idle_timeout_s": 60})
        self.create(seat=T4)
        self.transport.modes = {"lost_create"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create)
        self.now += 60
        self.sweep()
        self.assertEqual(self.execution_calls(), [])
        self.assertEqual(sorted(item["state"] for item in self.call(LIST)["items"]),
                         ["deleted", "deleted", "ready"])

    def test_keepalive_uses_exec_timestamp_and_cached_kernel(self):
        self.keepalive_policy(keepalive_interval_s=60)
        self.create()
        self.now += 59
        self.use("exec", code="print(1)", timeout_s=1)
        self.transport.calls.clear()
        self.now += 59
        self.sweep()
        self.assertEqual(self.execution_calls(), [])
        self.now += 1
        self.sweep()
        self.assertEqual([tool for tool, _ in self.transport.calls], ["execute_code"])
        self.assertEqual(self.execution_calls()[0]["code"], "pass")

    def test_kernel_execution_updates_for_upload_and_job_start(self):
        self.keepalive_policy(keepalive_interval_s=60)
        self.create()
        self.now += 55
        self.use("upload", path="content/job.py", transfer_id=str(uuid4()), index=1,
                 final=True, data_base64=b64encode(b"print(1)").decode())
        self.now += 5
        self.transport.calls.clear()
        self.sweep()
        self.assertEqual(self.execution_calls(), [])
        self.now += 50
        key = str(uuid4())
        self.use("job.start", script_path="content/job.py", client_request_id=key)
        self.now += 5
        self.transport.calls.clear()
        self.sweep()
        self.assertEqual(self.execution_calls(), [])
        self.use("job.status", job_id=key)
        with self.service.store.admission(self.now, self.service.observe) as (db, _):
            self.assertEqual(tuple(db.execute(
                "SELECT last_kernel_execution_at, last_active_at FROM sessions"
            ).fetchone()), (self.now - 5, self.now))

    def test_keepalive_rate_limit_stops_sweep_and_retries_next_time(self):
        self.service.max_active = 2
        self.keepalive_policy(keepalive_interval_s=60)
        self.create()
        self.create()
        self.now += 60
        self.transport.mcp_reject = lambda tool, _: ({}, 429, "0") if tool == "execute_code" else None
        self.sweep()
        self.assertEqual(len(self.execution_calls()), 1)
        self.assertTrue(self.events[-1][1]["details"].endswith("result=rate_limited"))
        self.transport.mcp_reject = lambda *_: None
        self.now += 60
        self.sweep()
        self.assertEqual(len(self.execution_calls()), 3)

    def test_keepalive_discards_stale_kernel_cache_and_retries_next_sweep(self):
        self.keepalive_policy(keepalive_interval_s=60)
        self.create()
        self.use("exec", code="pass", timeout_s=1)
        self.transport.sessions.clear()
        self.transport.calls.clear()
        self.now += 60
        self.sweep()
        self.assertEqual(len(self.execution_calls()), 1)
        self.assertNotIn("create_session", [tool for tool, _ in self.transport.calls])
        self.now += 60
        self.sweep()
        self.assertEqual(len(self.execution_calls()), 2)
        self.assertIn("create_session", [tool for tool, _ in self.transport.calls])

    def test_keepalive_shares_sweep_budget_with_capacity_retry(self):
        self.service.max_active = 2
        self.keepalive_policy(keepalive_interval_s=60)
        self.service.policies[T4]["max_age_s"] = 1000
        self.create()
        self.transport.modes = {"capacity"}
        self.create(seat=T4)
        self.now += 60
        self.transport.modes.clear()
        budgets = []

        def exchange(job, payload, deadline):
            budgets.append((job.operation, deadline.remaining()))
            return self.exchange(job, payload, deadline)

        job = self.assignment("session.sweep", CPU, seconds=60)
        self.service.sweep(job, Deadline(job.expires_at), exchange)
        self.assertEqual([name for name, _ in budgets], ["colab.worker-keepalive", "colab.worker-create"])
        self.assertLessEqual(budgets[0][1], 15)
        self.assertGreaterEqual(budgets[1][1], 45)

    def test_keepalive_policy_bounds(self):
        settings = self.runtime["sessions"]
        policy = settings["seats"][CPU]
        for interval in (0, 60, 900):
            policy["keepalive_interval_s"] = interval
            self.assertEqual(session_settings(settings, set(SPECS))["seats"][CPU]["keepalive_interval_s"], interval)
        for interval in (-1, 59, 901, True, 60.0, "60", None):
            with self.subTest(interval=interval):
                policy["keepalive_interval_s"] = interval
                with self.assertRaisesRegex(ValueError, "invalid session keep-alive interval"):
                    session_settings(settings, set(SPECS))

    def test_keepalive_migrates_v6_ledger(self):
        self.keepalive_policy(keepalive_interval_s=60)
        self.create()
        with closing(sqlite3.connect(self.service.store.path)) as db, db:
            db.execute("ALTER TABLE sessions DROP COLUMN last_kernel_execution_at")
            db.execute("PRAGMA user_version = 6")
        self.now += 60
        self.sweep()
        self.assertEqual(len(self.execution_calls()), 1)
        with closing(sqlite3.connect(self.service.store.path)) as db, db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (8,))
            self.assertEqual(db.execute("SELECT last_kernel_execution_at FROM sessions").fetchone(), (self.now,))

    def test_upstream_reclaimed_via_status_sweep_or_use(self):
        self.service.max_active = 4
        self.keepalive_policy(keepalive_interval_s=60)
        self.transport.exec_results["pass"] = {}
        for mode in ("status", "sweep", "use", "use_denied", "delete"):
            with self.subTest(mode=mode):
                self.create()
                ident = {"session_id": self.session}
                if mode == "delete":
                    self.call(DELETE, ident)
                    self.assertEqual(self.call(STATUS, ident)["reason"], "deleted")
                    continue
                self.transport.runtimes.clear()
                self.transport.modes = {"get_other_grpc"} if mode == "use_denied" else set()
                if mode == "status":
                    self.assertEqual(self.call(STATUS, ident)["reason"], "cleanup_unconfirmed")
                elif mode == "sweep":
                    self.now += 60
                    self.transport.mcp_reject = lambda tool, _: (
                        ({"error": {"code": 5}}, 404, None) if tool == "list_sessions" else None)
                    self.sweep()
                    self.transport.mcp_reject = lambda *_: None
                else:
                    with self.assertRaises(ProviderFailure) as caught:
                        self.use("download", path="content/file", offset=0, length=1)
                    self.assertEqual(caught.exception.details["runtime"], "absent")
                    self.transport.modes.clear()
                self.sweep()
                status = self.call(STATUS, ident)
                self.assertEqual((status["state"], status["reason"]), ("deleted", "upstream_reclaimed"))
                PUBLIC[STATUS].validate_result(ident, OperationResult(status, {}))

    def test_job_status_runtime_unavailable_confirmed(self):
        for mode in ("structured_not_found", "list_required", "denied"):
            with self.subTest(mode=mode):
                self.create()
                self.transport.runtimes.clear()
                self.transport.modes = ({"get_text_error"} if mode == "list_required" else
                                        {"get_other_grpc"} if mode == "denied" else set())
                inputs = {"job_id": str(uuid4()), "log_offset": 42}
                expected = {"state": "lost", "exit_code": None, "log_base64": "", "next_offset": 42,
                            "eof": True, "log_truncated": False, "lost_reason": "runtime_unavailable"}
                self.assertEqual(self.use("job.status", **inputs), expected)
                self.sweep()
                self.assertEqual(self.use("job.status", **inputs), expected)

    def test_job_status_confirms_reclamation_after_proxy_disconnect(self):
        self.create()
        send = self.transport.send

        def disconnect(authorization):
            if "/files/" in authorization.request.url:
                self.transport.runtimes.clear()
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 503)
            return send(authorization)

        with patch.object(self.transport, "send", side_effect=disconnect):
            result = self.use("job.status", job_id=str(uuid4()))
        self.assertEqual((result["state"], result["lost_reason"], result["log_base64"], result["eof"]),
                         ("lost", "runtime_unavailable", "", True))
        self.assertIn(("list_runtimes", {}), self.transport.calls)

    def test_job_status_connection_failure_without_confirmed_absence(self):
        self.create()
        self.transport.modes = {"get_text_error"}
        self.transport.runtime_pages = {"": {"nextPageToken": "missing"}, "missing": "UNAVAILABLE"}
        with self.assertRaises(ProviderFailure) as caught:
            self.use("job.status", job_id=str(uuid4()))
        self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertEqual(caught.exception.details["runtime"], "unknown")
        self.assertEqual(caught.exception.details["stage"], "connection")
        self.assertIn(("list_runtimes", {"pageToken": "missing"}), self.transport.calls)

    def worker_presence(self):
        job = self.assignment("colab.worker-status", CPU)
        payload = {"operation": job.operation, "model": CPU, "input": {
            "session_id": self.session, "client_request_id": str(uuid4()),
            "max_age_s": 100, "idle_timeout_s": 100,
            "reference": "runtimes/" + self.session, "allow_create": False,
        }}
        self.transport.calls.clear()
        result = self.exchange(job, payload, Deadline(job.expires_at)).result
        return result["presence"], [args for tool, args in self.transport.calls if tool == "list_runtimes"]

    def test_lifecycle_and_child_delete_failure(self):
        self.transport.modes.update({"sse", "missing_text_error"})
        self.create("00000000-0000-1000-8000-000000000123")
        created = self.transport.creates[0]
        self.assertEqual(created["runtimeId"], self.session)
        self.assertEqual(UUID(created["requestId"]).version, 4)
        self.assertEqual(self.call(STATUS, {"session_id": self.session})["state"], "ready")
        self.assertIsNone(self.call(STATUS, {"session_id": self.session})["estimated_compute_units"])
        self.now += 1
        self.use("exec", code="print('use')", timeout_s=1)
        self.assertNotEqual(self.call(STATUS, {"session_id": self.session})["created_at"],
                            self.call(STATUS, {"session_id": self.session})["last_active_at"])
        orphan = self.service.prefix + uuid4().hex
        other_deployment = SessionService(
            self.root, "colab-gpu", self.snapshot,
            {**self.runtime, "sessions": {**self.runtime["sessions"], "deployment_id": str(uuid4())}},
        )
        foreign = other_deployment.prefix + uuid4().hex
        self.transport.runtime_pages = {
            "": {"nextPageToken": "page-2"},
            "page-2": {"runtimes": [{"name": "runtimes/" + item} for item in (orphan, foreign)]},
        }
        self.assertEqual(self.call(DELETE, {"session_id": self.session})["state"], "deleted")
        self.assertEqual(self.call(STATUS, {"session_id": self.session})["state"], "deleted")
        tools = [name for name, _ in self.transport.calls]
        self.assertLess(tools.index("delete_session"), tools.index("delete_runtime"))
        self.assertIn(("list_runtimes", {"pageToken": "page-2"}), self.transport.calls)
        self.assertEqual({data["session_id"] for event, data in self.events
                          if event == ("session_unregistered_resource",)}, {orphan})

    def test_create_rejections_and_reference_mismatch(self):
        self.transport.modes = {"ineligible"}
        self.failure(ErrorCode.INVALID_STATE, self.create)
        self.assertFalse(self.transport.creates)
        self.transport.modes = {"capacity"}
        self.service.policies[T4]["capacity_wait_s"] = 0
        self.failure(ErrorCode.CAPACITY_UNAVAILABLE, self.create, seat=T4)
        self.assertEqual(self.transport.creates[0]["runtime"]["runtimeSpec"]["accelerator"], "T4")
        self.transport.modes = {"wrong_name"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create)
        self.sweep()
        self.assertEqual(self.call(LIST)["items"][-1]["state"], "ready")

    def test_slow_capacity_retry_leaves_public_worker_available(self):
        self.service.max_active = 2
        self.keepalive_policy(keepalive_interval_s=0)
        ready = {"session_id": self.create()}
        self.service.policies[T4]["max_age_s"] = 3600
        self.transport.modes = {"capacity"}
        request = {"client_request_id": str(uuid4())}
        waiting = {"session_id": self.call(CREATE, request, seat=T4)["session_id"]}
        self.assertEqual(self.call(STATUS, waiting, seat=T4)["reason"], "waiting_for_capacity")
        self.now += 60
        entered, released = Event(), Event()
        calls = []
        original = self.transport.mcp_reject

        def reject(tool, args):
            if tool == "create_runtime":
                calls.append(args["requestId"])
                entered.set()
                if not released.wait(5):
                    raise AssertionError("capacity retry was not released")
            return original(tool, args)

        self.transport.mcp_reject = reject

        peers = Queue()
        uids = {}
        daemon = LaneDaemon("colab-gpu", 502, {"501": {"seats": list(self.runtime["seats"])}},
                            launch=self.launch, validate=lambda _: None,
                            maximum_seconds=60, peer_uid=uids.__getitem__, snapshot=self.snapshot,
                            base=self.root, runtime=self.runtime, session_factory=lambda *_a, **_k: self.service,
                            observe=self.service.observe)
        listener = Mock()

        def accept():
            peer = peers.get(timeout=10)
            if peer is None:
                raise EOFError
            return peer, None

        listener.accept.side_effect = accept

        @contextmanager
        def connect(uid):
            client, server = socket.socketpair()
            uids[server] = uid
            peers.put(server)
            with client:
                yield client

        def sweep(client):
            job = self.assignment(SWEEP, T4, seconds=59)
            send(client, {"assignment": asdict(job), "payload": {}}, job.expires_at)
            return receive(client, job.expires_at)

        def public(action, inputs, seat=CPU):
            job = self.assignment(action, seat, seconds=2)
            with connect(501) as client:
                return exchange_with_worker(
                    client, job, {"operation": action, "model": seat, "input": inputs},
                    snapshot=self.snapshot, keep_request_open=True).result

        with ThreadPoolExecutor(max_workers=2) as pool:
            serving = pool.submit(daemon.serve, listener)
            try:
                with connect(502) as client:
                    sweeping = pool.submit(sweep, client)
                    try:
                        self.assertTrue(entered.wait(2))
                        upstream_calls = list(self.transport.calls)
                        status = public(STATUS, waiting, T4)
                        self.assertEqual(status["state"], "reconciling")
                        # The in-flight create is recorded as unknown before dispatch.
                        self.assertEqual(status["reason"], "outcome_unknown")
                        self.assertEqual(public(STATUS, waiting, T4), status)
                        self.assertEqual(self.transport.calls, upstream_calls)
                        self.assertEqual(public(STATUS, ready)["state"], "ready")
                        with connect(502) as other_sweep:
                            self.assertEqual(sweep(other_sweep), {"error": "busy"})
                        self.assertEqual(public("colab.exec", {**ready, "code": "print(123)", "timeout_s": 1})[
                            "stdout"], "123\n")
                        self.failure(ErrorCode.BUSY, public, DELETE, waiting, T4)
                        self.assertEqual(public(CREATE, request, T4)["session_id"], waiting["session_id"])
                        self.failure(ErrorCode.BUSY, public, CREATE, {"client_request_id": str(uuid4())})
                    finally:
                        released.set()
                        response = sweeping.result(timeout=3)
                    self.assertEqual(response, {"error": None})
                    status = public(STATUS, waiting, T4)
                    self.assertEqual(status["state"], "reconciling")
                    self.assertEqual(status["reason"], "waiting_for_capacity")
                    self.assertEqual(status["create_attempts"], 2)
            finally:
                peers.put(None)
                with self.assertRaises(EOFError):
                    serving.result(timeout=3)
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(calls[0], self.transport.creates[0]["requestId"])
        self.assertTrue(any(event == ("daemon_session_started",) and fields["details"].startswith("queued_ms=")
                            for event, fields in self.events))

    def test_status_and_exec_during_ready_keepalive(self):
        self.keepalive_policy(keepalive_interval_s=60)
        ident = {"session_id": self.create()}
        self.now += 60
        expected = self.call(STATUS, ident)
        entered, released = Event(), Event()

        def reject(tool, args):
            if tool == "execute_code":
                entered.set()
                if not released.wait(5):
                    raise AssertionError("keep-alive was not released")

        self.transport.mcp_reject = reject
        with ThreadPoolExecutor(max_workers=1) as pool:
            sweeping = pool.submit(self.sweep)
            try:
                self.assertTrue(entered.wait(2))
                upstream_calls = list(self.transport.calls)
                self.assertEqual(self.call(STATUS, ident), expected)
                self.failure(ErrorCode.BUSY, self.call, "colab.exec",
                             {**ident, "code": "print(123)", "timeout_s": 1})
                self.assertEqual(self.transport.calls, upstream_calls)
            finally:
                released.set()
            sweeping.result(timeout=3)

    def test_exec_with_budget_spent_in_queue_returns_busy(self):
        self.create()
        inputs = {"session_id": self.session, "code": "print(123)", "timeout_s": 1}
        job = replace(self.assignment("colab.exec", CPU, seconds=0.5), issued_at=monotonic() - 2)
        payload = {"operation": job.operation, "model": CPU, "input": inputs}
        self.failure(ErrorCode.BUSY, self.service.public, 501, job, payload,
                     Deadline(job.expires_at), self.exchange)
        self.failure(ErrorCode.INVALID_REQUEST, self.service.public, 501, job,
                     {**payload, "input": {**inputs, "timeout_s": 61}}, Deadline(job.expires_at), self.exchange)
        self.assertEqual(self.execution_calls(), [])

    def test_capacity_wait_retries_with_new_request_ids(self):
        self.service.policies[T4]["max_age_s"] = 3600
        key = str(uuid4())
        args = {"client_request_id": key}
        self.transport.modes = {"precondition"}
        summary = self.call(CREATE, args, seat=T4)
        self.assertEqual(summary["state"], "reconciling")
        self.assertEqual(self.call(CREATE, args, seat=T4), summary)
        self.failure(ErrorCode.BUSY, self.create)
        ident = {"session_id": summary["session_id"]}
        status = self.call(STATUS, ident, seat=T4)
        PUBLIC[STATUS].validate_result(ident, OperationResult(status, {}))
        self.assertEqual(status["reason"], "waiting_for_capacity")
        self.assertEqual(status["create_attempts"], 1)
        for key, seconds in (("next_check_at", 60),
                             ("capacity_wait_expires_at", DEFAULT_CAPACITY_WAIT_S)):
            self.assertEqual(status[key], datetime.fromtimestamp(self.now + seconds, timezone.utc).isoformat())
        self.sweep(seconds=60)
        self.assertEqual(len(self.transport.creates), 1)
        self.now += 60
        self.sweep(seconds=60)
        self.assertEqual(self.call(STATUS, ident, seat=T4)["create_attempts"], 2)
        self.now += 60
        self.transport.modes.clear()
        self.sweep(seconds=60)
        self.assertEqual(self.call(STATUS, ident, seat=T4)["state"], "ready")
        self.assertEqual({call["runtimeId"] for call in self.transport.creates}, {summary["session_id"]})
        self.assertEqual(len({call["requestId"] for call in self.transport.creates}), 3)
        events = [fields for event, fields in self.events if event == ("session_capacity_retry",)]
        self.assertEqual(events, [
            {"lane": "colab-gpu", "details": f"seat={T4} session_id={ident['session_id']} attempt={number} result={result}"}
            for number, result in enumerate(("capacity_unavailable", "capacity_unavailable", "ready"), 1)
        ])

    def test_capacity_wait_expires_only_after_confirming_absence(self):
        self.service.policies[T4]["capacity_wait_s"] = 70
        self.transport.modes = {"precondition"}
        ident = {"session_id": self.create(seat=T4)}
        self.now += 60
        with patch.object(self, "exchange", wraps=self.exchange) as exchange:
            self.sweep(seconds=60)
        retry_job = exchange.call_args.args[0]
        self.assertLessEqual(retry_job.expires_at, monotonic() + 10)
        self.assertEqual(len(self.transport.creates), 2)
        self.now += 10
        self.transport.modes = {"get_transport_failure"}
        self.sweep(seconds=60)
        status = self.call(STATUS, ident, seat=T4)
        self.assertEqual((status["state"], status["reason"]), ("deleting", "capacity_unavailable"))
        self.failure(ErrorCode.BUSY, self.create)
        self.transport.modes.clear()
        for _ in range(2):
            self.now += 60
            self.sweep(seconds=60)
        status = self.call(STATUS, ident, seat=T4)
        self.assertEqual((status["state"], status["reason"]), ("failed", "capacity_unavailable"))
        self.assertEqual(len(self.transport.creates), 2)

    def test_delete_cancels_capacity_wait(self):
        self.transport.modes = {"precondition"}
        ident = {"session_id": self.create(seat=T4)}
        self.transport.calls.clear()
        self.assertEqual(self.call(DELETE, ident, seat=T4)["state"], "deleted")
        self.assertIn("get_runtime", [tool for tool, _ in self.transport.calls])
        self.now += 60
        self.sweep(seconds=60)
        self.assertEqual(len(self.transport.creates), 1)

    def test_uncertain_capacity_retry_reuses_request_id(self):
        self.service.policies[T4]["max_age_s"] = 3600
        self.transport.modes = {"precondition"}
        ident = {"session_id": self.create(seat=T4)}
        self.now += 60
        self.transport.modes = {"lost_before_create"}
        self.sweep(seconds=60)
        status = self.call(STATUS, ident, seat=T4)
        self.assertEqual(status["reason"], "outcome_unknown")
        self.assertEqual(status["reconcile_expires_at"],
                         datetime.fromtimestamp(self.now + 300, timezone.utc).isoformat())
        self.now += 60
        self.sweep(seconds=60)
        first, retry, replay = self.transport.creates
        self.assertNotEqual(first["requestId"], retry["requestId"])
        self.assertEqual(retry, replay)
        self.assertEqual(self.call(STATUS, ident, seat=T4)["state"], "ready")

    def test_capacity_rejection_during_uncertain_replay_starts_wait(self):
        self.service.policies[T4]["max_age_s"] = 3600
        self.transport.modes = {"lost_before_create"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create, seat=T4)
        first = self.transport.creates[0]
        ident = {"session_id": first["runtimeId"]}
        self.now += 60
        self.transport.modes = {"precondition"}
        self.sweep(seconds=60)
        self.assertEqual(self.transport.creates, [first, first])
        status = self.call(STATUS, ident, seat=T4)
        self.assertEqual(status["reason"], "waiting_for_capacity")
        self.assertEqual(status["create_attempts"], 1)
        self.now += 60
        self.transport.modes.clear()
        self.sweep(seconds=60)
        self.assertNotEqual(self.transport.creates[-1]["requestId"], first["requestId"])
        self.assertEqual(self.call(STATUS, ident, seat=T4)["state"], "ready")

    def test_sweep_gives_one_capacity_retry_a_full_budget_and_rotates_rows(self):
        self.service.max_active = 2
        self.service.policies[T4]["max_age_s"] = 3600
        self.transport.modes = {"precondition"}
        first = self.create(seat=T4)
        second = self.create(seat=T4)
        expires_at = datetime.fromtimestamp(self.now + DEFAULT_CAPACITY_WAIT_S, timezone.utc).isoformat()
        for session_id in (first, second):
            status = self.call(STATUS, {"session_id": session_id}, seat=T4)
            self.assertEqual(status["capacity_wait_expires_at"], expires_at)
        self.now += 60
        self.sweep(seconds=40)
        self.assertEqual(len(self.transport.creates), 2)
        self.sweep(seconds=60)
        self.assertEqual([call["runtimeId"] for call in self.transport.creates], [first, second, first])
        self.now += 60
        self.sweep(seconds=60)
        self.assertEqual([call["runtimeId"] for call in self.transport.creates], [first, second, first, second])

    def test_capacity_wait_policy_bounds(self):
        settings = self.runtime["sessions"]
        policy = settings["seats"][T4]
        for seconds in (0, 3600):
            policy["capacity_wait_s"] = seconds
            self.assertEqual(session_settings(settings, set(SPECS))["seats"][T4]["capacity_wait_s"], seconds)
        for seconds in (-1, 3601, True, 60.0, "60", None):
            with self.subTest(seconds=seconds):
                policy["capacity_wait_s"] = seconds
                with self.assertRaisesRegex(ValueError, "invalid session capacity wait"):
                    session_settings(settings, set(SPECS))

    def test_precondition_create_rejection_and_reconciliation(self):
        self.service.policies[T4]["capacity_wait_s"] = 0
        key = str(uuid4())
        self.transport.modes = {"precondition"}
        self.failure(ErrorCode.CAPACITY_UNAVAILABLE, self.create, key, seat=T4)
        self.assertEqual(self.call(CREATE, {"client_request_id": key}, seat=T4)["state"], "failed")
        first = self.transport.creates[0]
        status = self.call(STATUS, {"session_id": first["runtimeId"]}, seat=T4)
        self.assertEqual((status["state"], status["reason"]), ("failed", "create_unconfirmed"))
        self.sweep()
        self.assertEqual(self.transport.creates, [first])

        key = str(uuid4())
        self.transport.modes = {"lost_before_create"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create, key, seat=T4)
        self.transport.modes = {"precondition"}
        self.sweep()
        self.assertEqual(len(self.transport.creates), 3)
        self.assertEqual(*self.transport.creates[1:])
        retry = self.transport.creates[1]
        status = self.call(STATUS, {"session_id": retry["runtimeId"]}, seat=T4)
        self.assertEqual((status["state"], status["reason"]), ("failed", "capacity_unavailable"))
        calls = list(self.transport.calls)
        self.now += 120
        self.sweep()
        self.assertEqual(self.transport.calls, calls)

    def test_uncertain_create_stops_replaying_and_cleans_up_at_timeout(self):
        self.service.policies[CPU]["max_age_s"] = 3600
        self.transport.modes = {"precondition"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create)
        args = {"session_id": self.transport.creates[0]["runtimeId"]}

        before = len(self.transport.calls)
        status = self.call(STATUS, args)
        self.assertEqual(status["reason"], "outcome_unknown")
        self.assertIsNone(status["next_check_at"])
        expiry = datetime.fromtimestamp(self.now + 300, timezone.utc).isoformat()
        self.assertEqual(status["reconcile_expires_at"], expiry)
        self.assertEqual(len(self.transport.calls), before)

        for _ in range(5):
            self.sweep()
            status = self.call(STATUS, args)
            self.assertEqual((status["state"], status["reason"]), ("reconciling", "upstream_pending"))
            self.assertEqual(status["next_check_at"], datetime.fromtimestamp(self.now + 60, timezone.utc).isoformat())
            PUBLIC[STATUS].validate_result(args, OperationResult(status, {}))
            self.now += 60
        self.assertEqual(len(self.transport.creates), 6)

        self.sweep()
        self.assertEqual(len(self.transport.creates), 6)
        status = self.call(STATUS, args)
        self.assertEqual((status["state"], status["reason"]), ("deleting", "reconcile_timeout"))
        self.assertEqual(status["reconcile_expires_at"], expiry)
        self.assertEqual(status["next_check_at"], datetime.fromtimestamp(self.now + 60, timezone.utc).isoformat())
        PUBLIC[STATUS].validate_result(args, OperationResult(status, {}))
        self.failure(ErrorCode.BUSY, self.create)
        self.now += 60
        self.sweep()
        status = self.call(STATUS, args)
        self.assertEqual((status["state"], status["reason"]), ("failed", "reconcile_timeout"))
        PUBLIC[STATUS].validate_result(args, OperationResult(status, {}))
        self.assertEqual(sum(event == ("session_reconcile_timeout",) for event, _ in self.events), 1)
        details = [fields["details"] for event, fields in self.events if event == ("session_reconcile",)]
        self.assertEqual(len(details), 7)
        self.assertEqual(details[-1], f'seat={CPU} session_id={args["session_id"]} result=absent elapsed_s=360')

    def test_timeout_deletes_late_runtime_and_requires_two_absences(self):
        self.service.policies[CPU]["reconcile_timeout_s"] = 75
        self.transport.modes = {"lost_create"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create)
        args = {"session_id": self.transport.creates[0]["runtimeId"]}
        self.transport.modes = {"get_transport_failure"}
        self.now += 60
        self.sweep()
        status = self.call(STATUS, args)
        self.assertEqual(status["reason"], "reconcile_failed")
        self.assertEqual(status["next_check_at"], datetime.fromtimestamp(self.now + 15, timezone.utc).isoformat())

        self.now += 15
        self.transport.modes.clear()
        self.sweep()
        self.assertFalse(self.transport.runtimes)
        self.assertIn(("delete_runtime", {"name": "runtimes/" + args["session_id"], "allowMissing": True}),
                      self.transport.calls)
        status = self.call(STATUS, args)
        self.assertEqual((status["state"], status["reason"]), ("deleting", "reconcile_timeout"))
        self.now += 60
        self.sweep()
        status = self.call(STATUS, args)
        self.assertEqual((status["state"], status["reason"]), ("failed", "reconcile_timeout"))
        self.assertEqual(len(self.transport.creates), 1)
        self.assertEqual(sum(name == "delete_runtime" for name, _ in self.transport.calls), 1)

    def test_ineligible_replay_fails_immediately(self):
        self.transport.modes = {"lost_before_create"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create)
        args = {"session_id": self.transport.creates[0]["runtimeId"]}
        self.transport.modes = {"ineligible"}
        self.sweep()
        status = self.call(STATUS, args)
        self.assertEqual((status["state"], status["reason"]), ("failed", "create_rejected"))
        self.assertEqual(len(self.transport.creates), 1)

    def test_reconcile_timeout_policy_bounds(self):
        settings = self.runtime["sessions"]
        policy = settings["seats"][CPU]
        seats = set(SPECS)
        self.assertNotIn("reconcile_timeout_s", session_settings(settings, seats)["seats"][CPU])
        for timeout in (60, 3600):
            policy["reconcile_timeout_s"] = timeout
            self.assertEqual(session_settings(settings, seats)["seats"][CPU]["reconcile_timeout_s"], timeout)
        for timeout in (59, 3601, True, 60.0, "60", None):
            with self.subTest(timeout=timeout):
                policy["reconcile_timeout_s"] = timeout
                with self.assertRaisesRegex(ValueError, "invalid session reconcile timeout"):
                    session_settings(settings, seats)

    def test_cpu_precondition_remains_uncertain(self):
        self.transport.modes = {"precondition"}
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create, seat=CPU)

    def check_create_diagnostics(self):
        cases = (
            ("quota_diagnostic", ErrorCode.RATE_LIMITED,
             "colab_create_failure kind=tool_failure grpc=RESOURCE_EXHAUSTED http_status=200 "
             "capacity=false hints=exhaust,quota"),
            ("capacity", ErrorCode.CAPACITY_UNAVAILABLE,
             "colab_create_failure kind=tool_failure grpc=FAILED_PRECONDITION http_status=200 "
             "capacity=true hints=capacity,exhaust,precondition"),
            ("precondition", ErrorCode.CAPACITY_UNAVAILABLE,
             "colab_create_failure kind=tool_failure grpc=none http_status=200 "
             "capacity=true hints=precondition"),
            ("named_precondition", ErrorCode.CAPACITY_UNAVAILABLE,
             "colab_create_failure kind=tool_failure grpc=FAILED_PRECONDITION http_status=200 "
             "capacity=true hints=precondition"),
            ("other_precondition", ErrorCode.OUTCOME_UNKNOWN,
             "colab_create_failure kind=tool_failure grpc=PERMISSION_DENIED http_status=200 "
             "capacity=false hints=permission,precondition"),
            ("shape_diagnostic", ErrorCode.OUTCOME_UNKNOWN,
             "colab_create_failure kind=unexpected_result grpc=none http_status=200 "
             "capacity=false hints=billing,deadline keys=message,runtime"),
            ("malformed_diagnostic", ErrorCode.OUTCOME_UNKNOWN,
             "colab_create_failure kind=unexpected_result grpc=FAILED_PRECONDITION http_status=200 "
             "capacity=false hints=precondition,subscription keys=structuredContent"),
            ("ineligible", ErrorCode.INVALID_STATE,
             "colab_create_ineligible accelerator_listed=true eligible_false=true"),
        )
        def run(action):
            job = self.assignment(action, T4)
            session = f"ptc-0123456789ab-{uuid4().hex}"
            payload = {"operation": job.operation, "model": T4, "input": {
                "session_id": session, "client_request_id": str(uuid4()),
                "max_age_s": 100, "idle_timeout_s": 100,
                "reference": None, "allow_create": True,
            }}
            return self.exchange(job, payload, Deadline(job.expires_at)).result

        for mode, code, _ in cases:
            with self.subTest(mode=mode):
                self.transport.modes = {mode}
                self.failure(code, run, "colab.worker-create")
        self.transport.modes = {"quota_diagnostic", "missing_text_error"}
        self.failure(ErrorCode.RATE_LIMITED, run, "colab.worker-reconcile")
        self.transport.modes = {"precondition", "missing_text_error"}
        self.assertEqual(run("colab.worker-reconcile")["presence"], "absent")
        return [f"{line} lane=colab-gpu" for _, _, line in (*cases, cases[0], cases[2])]

    def test_create_diagnostics_mac(self):
        self.auth_factory = MacWorkerAuth
        with patch("runtime.mac.diagnostics._write") as sink, patch("presets.colab.mcp.Event"):
            expected = self.check_create_diagnostics()
        lines = [call.args[1] for call in sink.call_args_list if call.args[1].startswith("colab_create_")]
        self.assertEqual(lines, expected)

    def test_create_diagnostics_linux(self):
        self.auth_factory = partial(WorkerAuth, observe=linux_record)
        log = StringIO()
        with redirect_stderr(log), patch("presets.colab.mcp.Event"):
            expected = self.check_create_diagnostics()
        lines = [line for line in log.getvalue().splitlines() if line.startswith("colab_create_")]
        self.assertEqual(lines, expected)

    def test_create_reply_loss_and_idempotent_resend(self):
        self.transport.modes = {"lost_before_create", "missing_text_error"}
        key = str(uuid4())
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create, key)
        self.sweep()
        self.assertEqual(len(self.transport.creates), 2)
        self.assertEqual(*self.transport.creates)
        self.assertEqual(self.create(key), self.transport.creates[0]["runtimeId"])

    def test_create_applied_with_reply_lost(self):
        self.transport.modes = {"lost_create"}
        key = str(uuid4())
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.create, key)
        self.sweep()
        self.assertEqual(self.create(key), self.transport.creates[0]["runtimeId"])
        self.assertEqual(len(self.transport.creates), 1)

    def test_kernel_reference_reused_and_replaced_on_structured_not_found(self):
        self.create()
        parent = "runtimes/" + self.session
        old = parent + "/sessions/kernel"
        new = parent + "/sessions/replacement"
        self.use("exec", code="pass", timeout_s=1)
        self.transport.calls.clear()
        self.use("exec", code="pass", timeout_s=1)
        self.assertNotIn("list_sessions", [tool for tool, _ in self.transport.calls])

        self.transport.sessions.remove(old)
        self.transport.sessions.add(new)
        tool = self.transport.tool

        def replacement(name, args):
            if name == "list_sessions":
                return {"sessions": [{"name": new}]}, 200
            return tool(name, args)

        self.transport.calls.clear()
        with patch.object(self.transport, "tool", replacement):
            self.use("exec", code="pass", timeout_s=1)
        calls = [(tool, args.get("session")) for tool, args in self.transport.calls
                 if tool in ("execute_code", "list_sessions")]
        self.assertEqual(calls, [("execute_code", old), ("list_sessions", None), ("execute_code", new)])

        self.transport.calls.clear()
        self.transport.exec_results["ambiguous"] = "Execution failed mentioning NOT_FOUND"
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "exec", code="ambiguous", timeout_s=1)
        calls = [(tool, args.get("session")) for tool, args in self.transport.calls
                 if tool in ("execute_code", "list_sessions")]
        self.assertEqual(calls, [("execute_code", new)])

    def test_daemon_rejects_foreign_auxiliary_reference(self):
        self.create()
        self.use("exec", code="pass", timeout_s=1)
        name = "runtimes/" + self.session + "/sessions/kernel"
        foreign = "runtimes/" + self.service.prefix + uuid4().hex + "/sessions/kernel"
        job = self.assignment("colab.exec", CPU)
        payload = {"operation": "colab.exec", "model": CPU,
                   "input": {"session_id": self.session, "code": "pass", "timeout_s": 1}}

        def forged(_job, worker_payload, _deadline):
            self.assertEqual(worker_payload["input"]["session"]["auxiliary_reference"], name)
            return OperationResult({"state": "ok", "stdout": "", "stderr": "", "truncated": False,
                                    "auxiliary_reference": foreign}, {})

        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.service.public, 501, job, payload,
                     Deadline(job.expires_at), forged)
        with self.service.store.admission(self.now, self.service.observe) as (db, _):
            self.assertEqual(db.execute("SELECT auxiliary_reference FROM sessions").fetchone()[0], name)

    def test_exec_deadline_bounds_and_errors(self):
        self.create()
        self.transport.exec_results["output"] = {"stdout": "亜" * 4000, "stderr": "x" * 9000}
        reply = self.use("exec", code="output", timeout_s=1)
        self.assertEqual((len(reply["stdout"].encode()), len(reply["stderr"]), reply["truncated"]),
                         (8190, 8192, True))
        self.transport.exec_results["exception"] = {"executionError": {
            "ename": "ZeroDivisionError", "evalue": "division by zero",
            "traceback": ["\x1b[31mTraceback\x1b[0m", "1/0"],
        }}
        self.assertEqual(self.use("exec", code="exception", timeout_s=1), {
            "state": "failed", "stdout": "", "stderr": "ZeroDivisionError: division by zero\nTraceback\n1/0",
            "truncated": False,
        })
        self.transport.modes.add("exec_text_payload")
        self.transport.exec_results["exception"]["executionError"]["traceback"].append("x" * 9000)
        reply = self.use("exec", code="exception", timeout_s=1)
        self.assertTrue(reply["truncated"])
        self.assertEqual(len(reply["stderr"]), 8192)

        self.transport.exec_results["exception"] = {"executionError": {"message": ACCESS}}
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "exec", code="exception", timeout_s=1)
        self.failure(ErrorCode.INVALID_REQUEST, self.call, "colab.exec",
                     {"session_id": self.session, "code": "foo", "timeout_s": 5}, seconds=3)
        self.now += 98
        self.failure(ErrorCode.INVALID_REQUEST, self.use, "exec", code="foo", timeout_s=5)

    def test_mutating_mcp_retries_header_body_and_default_delays(self):
        self.create()
        self.sweep()
        self.transport.calls.clear()
        rejections = iter([
            ({"message": "Retry after 1 second"}, 429, "3"),
            ("RESOURCE_EXHAUSTED: retry in 1.25s", 200, None),
            ({}, 429, None),
        ])
        self.transport.mcp_reject = lambda tool, _: next(rejections, None) if tool == "execute_code" else None
        self.auth_factory = MacWorkerAuth
        with patch("presets.colab.mcp.Event") as event, patch("runtime.mac.diagnostics._write") as sink:
            self.assertEqual(self.use("exec", code="print(123)", timeout_s=9)["stdout"], "123\n")
        self.assertEqual([call.args for call in event.return_value.wait.call_args_list], [(3,), (1.25,), (8,)])
        attempts = [args["executionId"] for tool, args in self.transport.calls if tool == "execute_code"]
        self.assertEqual(len(attempts), 4)
        self.assertEqual(len(set(attempts)), 1)
        self.assertEqual([call.args[1] for call in sink.call_args_list if "colab_rate_limited_retry" in call.args[1]],
                         ["colab_rate_limited_retry attempt=1 wait_ms=3000 lane=colab-gpu",
                          "colab_rate_limited_retry attempt=2 wait_ms=1250 lane=colab-gpu",
                          "colab_rate_limited_retry attempt=3 wait_ms=8000 lane=colab-gpu"])

    def test_mcp_retry_stops_at_deadline_or_retry_limit(self):
        self.create()
        self.sweep()
        self.transport.calls.clear()
        for delay, timeout, calls in ((None, 1, 1), ("60", 9, 1), ("0", 9, 4)):
            with self.subTest(delay=delay, timeout=timeout), patch("presets.colab.mcp.Event") as event:
                self.transport.calls.clear()
                self.transport.mcp_reject = lambda tool, _: ({}, 429, delay) if tool == "execute_code" else None
                self.failure(ErrorCode.RATE_LIMITED, self.use, "exec", code="print(123)", timeout_s=timeout)
                self.assertEqual([tool for tool, _ in self.transport.calls].count("execute_code"), calls)
                self.assertEqual(event.return_value.wait.call_count, calls - 1)

    def test_kernel_session_list_recovers_before_exec(self):
        self.create()
        self.transport.calls.clear()
        failures = iter([(UNTRUSTED, 200, None)])
        self.transport.mcp_reject = lambda tool, _: next(failures, None) if tool == "list_sessions" else None
        self.auth_factory = MacWorkerAuth
        with patch("presets.colab.mcp.Event") as event, patch("runtime.mac.diagnostics._write") as sink:
            self.assertEqual(self.use("exec", code="print(123)", timeout_s=9)["stdout"], "123\n")
        event.return_value.wait.assert_called_once_with(2)
        self.assertEqual([tool for tool, _ in self.transport.calls],
                         ["list_sessions", "list_sessions", "create_session", "execute_code", "execute_code"])
        self.assertIn("colab_kernel_session_retry tool=list_sessions attempt=1 result=success lane=colab-gpu",
                      [call.args[1] for call in sink.call_args_list])

    def test_kernel_session_create_recovers_existing_session(self):
        self.create()
        self.transport.calls.clear()

        def reject(tool, args):
            if tool == "create_session":
                self.transport.sessions.add(args["parent"] + "/sessions/kernel")
                return UNTRUSTED, 200, None

        self.transport.mcp_reject = reject
        with patch("presets.colab.mcp.Event") as event:
            self.assertEqual(self.use("exec", code="print(123)", timeout_s=9)["stdout"], "123\n")
        event.return_value.wait.assert_called_once_with(2)
        self.assertEqual([tool for tool, _ in self.transport.calls],
                         ["list_sessions", "create_session", "list_sessions", "execute_code", "execute_code"])

    def test_kernel_session_retry_limit_deadline_and_public_details(self):
        self.create()
        for tool in ("list_sessions", "create_session"):
            for timeout, seconds, delays in ((1, 2, []), (30, 31, [(2,), (4,), (8,)])):
                with self.subTest(tool=tool, timeout=timeout), patch("presets.colab.mcp.Event") as event:
                    self.transport.calls.clear()
                    self.transport.mcp_reject = lambda name, _: (UNTRUSTED, 200, None) if name == tool else None
                    with self.assertRaises(ProviderFailure) as caught:
                        self.call("colab.exec", {"session_id": self.session, "code": "print(123)",
                                                 "timeout_s": timeout}, seconds=seconds)
                    self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
                    self.assertEqual(caught.exception.details, {
                        "stage": "kernel_warmup", "kind": "tool_failure", "http_status": 200,
                        "retryable": True, "runtime": "unknown",
                    })
                    cycle = ["list_sessions"] if tool == "list_sessions" else ["list_sessions", "create_session"]
                    self.assertEqual([name for name, _ in self.transport.calls],
                                     cycle * (len(delays) + 1) + ["list_runtimes"])
                    self.assertEqual([call.args for call in event.return_value.wait.call_args_list], delays)

    def test_kernel_session_rate_limit_uses_only_mcp_retry(self):
        self.create()
        self.transport.calls.clear()
        self.transport.mcp_reject = lambda tool, _: ({}, 429, "0") if tool == "create_session" else None
        with patch("presets.colab.mcp.Event") as event:
            with self.assertRaises(ProviderFailure) as caught:
                self.use("exec", code="print(123)", timeout_s=9)
        self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertEqual(caught.exception.details["stage"], "kernel_warmup")
        self.assertEqual([tool for tool, _ in self.transport.calls], ["list_sessions"] + ["create_session"] * 4)
        self.assertEqual([call.args for call in event.return_value.wait.call_args_list], [(0,)] * 3)

    def test_public_create_key_can_be_reused_after_rate_limit(self):
        key = str(uuid4())
        self.transport.mcp_reject = lambda tool, _: ({}, 429, "0") if tool == "create_runtime" else None
        self.failure(ErrorCode.RATE_LIMITED, self.create, key)
        self.transport.mcp_reject = lambda *_: None
        self.assertIsNotNone(self.create(key))
        self.assertEqual(len(self.transport.creates), 1)

    def test_public_status_and_delete_preserve_explicit_rate_rejections(self):
        self.create()
        for operation, rejected in ((STATUS, "get_runtime"), (DELETE, "delete_runtime")):
            self.transport.mcp_reject = lambda tool, _: ({}, 429, "0") if tool == rejected else None
            self.failure(ErrorCode.RATE_LIMITED, self.call, operation, {"session_id": self.session})
        self.transport.mcp_reject = lambda *_: None
        self.assertEqual(self.call(DELETE, {"session_id": self.session})["state"], "deleted")

    def test_runtime_lookup_retries_structured_grpc_delay(self):
        self.create()
        (self.transport.root / "content/output").write_bytes(b"x")
        rejections = iter([
            ({"error": {"code": 8, "details": [
                {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "0.25s"}]}}, 200, None)
        ])
        self.transport.mcp_reject = lambda tool, _: next(rejections, None) if tool == "get_runtime" else None
        with patch("presets.colab.mcp.Event") as event:
            self.assertEqual(self.use("download", path="content/output", offset=0, length=1)["data_base64"],
                             "eA==")
        event.return_value.wait.assert_called_once_with(0.25)

    def test_use_diagnostics_are_value_free(self):
        self.create()
        self.auth_factory = MacWorkerAuth
        self.transport.exec_results.update({
            "tool": f"FAILED_PRECONDITION: {UNTRUSTED}",
            "shape": {"stdout": {UNTRUSTED: "private output"}, "message": "quota exceeded",
                      UNTRUSTED: "another private value"},
            "reflection": {"stdout": ACCESS, "stderr": "private output quota"},
            "failed": {"executionError": {"message": "Python raised an exception"}},
        })
        with patch("runtime.mac.diagnostics._write") as sink:
            for code in ("tool", "shape", "reflection"):
                self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "exec", code=code, timeout_s=1)
            self.failure(ErrorCode.OUTCOME_UNKNOWN, self.use, "exec", code="oversize", timeout_s=1)
            self.assertEqual(self.use("exec", code="failed", timeout_s=1)["state"], "failed")
            self.transport.modes = {"connection_reflect"}
            self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "download",
                         path="content/private", offset=0, length=1)
        lines = [call.args[1] for call in sink.call_args_list if call.args[1].startswith("colab_use_")]
        self.assertEqual(lines, [
            "colab_use_failure operation=exec kind=tool_failure grpc=FAILED_PRECONDITION "
            "http_status=200 stage=execute_code hints=precondition lane=colab-gpu",
            "colab_use_failure operation=exec kind=unexpected_result grpc=none "
            "http_status=200 stage=exec_result hints=quota keys=message,stdout lane=colab-gpu",
            "colab_use_failure operation=exec kind=reflection grpc=none "
            "http_status=200 stage=execute_code hints=none lane=colab-gpu",
            "colab_use_failure operation=exec kind=limit grpc=none "
            "http_status=200 stage=execute_code hints=none lane=colab-gpu",
            "colab_use_failure operation=download kind=reflection grpc=none "
            "http_status=200 stage=get_runtime hints=none lane=colab-gpu",
        ])

    def test_exec_checks_stdout_before_worker_truncation(self):
        self.create()
        stdout = "x" * STREAM_LIMIT + ACCESS
        self.transport.exec_results["truncate"] = {"stdout": stdout}
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "exec", code="truncate", timeout_s=1)

    def test_invalid_use_result_is_recorded_before_worker_rejection(self):
        self.create()
        log = StringIO()
        self.auth_factory = partial(WorkerAuth, observe=linux_record)
        with patch("presets.colab.jobs.status", return_value={"state": UNTRUSTED, UNTRUSTED: ACCESS[:5]}):
            with redirect_stderr(log):
                self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "job.status", job_id=str(uuid4()))
        lines = [line for line in log.getvalue().splitlines() if line.startswith("colab_use_")]
        self.assertEqual(lines, [
            "colab_use_failure operation=job.status kind=unexpected_result grpc=none "
            "http_status=202 stage=result_validation hints=none keys=state lane=colab-gpu",
        ])

    def test_exec_inherits_worker_background_retention(self):
        self.create()
        retained = []
        released = []

        def retain(parent):
            retained.append(parent)
            return lambda: released.append(parent)

        send = self.transport.send

        def send_with_retention(authorization):
            release = authorization.request.deadline.retain_background()
            try:
                return send(authorization)
            finally:
                release()

        with patch("runtime.common.inference_worker.Deadline",
                   side_effect=lambda expires: Deadline(expires, retain_background=retain)) as worker_deadline, patch.object(
                       self.transport, "send", side_effect=send_with_retention):
            self.assertEqual(self.use("exec", code="print('ready')", timeout_s=1)["stdout"], "ready\n")
            self.assertTrue(any(tool == "execute_code" for tool, _ in self.transport.calls))
            self.assertTrue(retained)
            self.assertEqual(retained, released)
            self.assertEqual({parent.expires_at for parent in retained},
                             {call.args[0] for call in worker_deadline.call_args_list})

    def test_presence_from_complete_runtime_listing(self):
        self.create()
        target = {"name": "runtimes/" + self.session}
        self.transport.modes = {"get_text_error"}
        self.assertEqual(self.worker_presence(), ("present", [{}]))
        self.transport.runtimes.clear()
        self.assertEqual(self.worker_presence(), ("absent", [{}]))

        pages = self.transport.runtime_pages = {
            "": {"nextPageToken": "second"},
            "second": {"runtimes": [target], "nextPageToken": "third"},
            "third": {"runtimes": []},
        }
        calls = [{}, {"pageToken": "second"}, {"pageToken": "third"}]
        self.assertEqual(self.worker_presence(), ("present", calls))
        pages["second"]["runtimes"] = []
        self.assertEqual(self.worker_presence(), ("absent", calls))
        self.transport.modes = {"get_other_grpc"}
        self.assertEqual(self.worker_presence(), ("absent", calls))

    def test_presence_from_incomplete_runtime_listing(self):
        self.create()
        self.transport.modes = {"get_text_error"}
        for page in ("Listing unavailable", {"nextPageToken": "second"}, {"runtimes": [{}]}):
            with self.subTest(page=page):
                self.transport.runtime_pages = {
                    "": {"nextPageToken": "second"}, "second": page,
                }
                self.assertEqual(self.worker_presence(), ("unknown", [{}, {"pageToken": "second"}]))
        self.transport.runtime_pages = {
            (str(index) if index else ""): {"nextPageToken": str(index + 1)}
            for index in range(8)
        }
        self.assertEqual(self.worker_presence(), ("unknown", [{}] + [
            {"pageToken": str(index)} for index in range(1, 8)
        ]))

    def test_presence_without_runtime_listing(self):
        self.create()
        self.transport.modes = {"no_connection"}
        self.assertEqual(self.worker_presence(), ("present", []))
        self.transport.runtimes.clear()
        self.assertEqual(self.worker_presence(), ("absent", []))
        self.transport.modes = {"get_transport_failure"}
        self.assertEqual(self.worker_presence(), ("unknown", []))

    def test_exec_ambiguous_timeout_and_oversize(self):
        self.create()
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.use, "exec", code="timeout", timeout_s=1)
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.use, "exec", code="oversize", timeout_s=1)
        self.failure(ErrorCode.RESPONSE_TOO_LARGE, self.call, "colab.exec",
                     {"session_id": self.session, "code": "print('finished')", "timeout_s": 1}, output=10)

    def upload(self, body, *, transfer=None, index=1, final=True, path="content/output"):
        return self.use("upload", path=path, transfer_id=transfer or str(uuid4()), index=index,
                        data_base64=b64encode(body).decode(), final=final)

    def test_upload_one_and_multipart(self):
        self.create()
        self.assertEqual(self.upload(b"hello"), {"next_index": 2, "bytes_received": 5, "complete": True})
        output = self.transport.root / "content/output"
        self.assertEqual(output.read_bytes(), b"hello")
        transfer = str(uuid4())
        self.assertFalse(self.upload(b"a", transfer=transfer, final=False)["complete"])
        self.assertEqual(output.read_bytes(), b"hello")
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"c", transfer=transfer, index=3)
        self.assertTrue(self.upload(b"b", transfer=transfer, index=2)["complete"])
        self.assertEqual(output.read_bytes(), b"ab")
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"x", index=2)

    def test_upload_middle_put_and_final_commit_recover_from_rate_limits(self):
        self.create()
        key = str(uuid4())
        self.transport.calls.clear()
        self.assertFalse(self.upload(b"a", transfer=key, final=False)["complete"])
        self.assertEqual(len(self.execution_calls()), 2)
        self.assertEqual(self.execution_calls()[0]["code"], "pass")

        self.transport.calls.clear()
        self.transport.put_rejections = 4
        self.failure(ErrorCode.RATE_LIMITED, self.upload, b"b", transfer=key, index=2, final=False)
        self.assertNotIn("execute_code", [tool for tool, _ in self.transport.calls])
        self.assertEqual(self.upload(b"b", transfer=key, index=2, final=False)["bytes_received"], 2)
        self.assertNotIn("execute_code", [tool for tool, _ in self.transport.calls])
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"c", transfer=key, index=4)
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"x", transfer=key, index=2, final=False)
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"c", transfer=key, index=3, path="content/other")

        self.transport.calls.clear()
        self.transport.mcp_reject = lambda tool, _: ({}, 429, "0") if tool == "execute_code" else None
        self.failure(ErrorCode.RATE_LIMITED, self.upload, b"c", transfer=key, index=3)
        self.assertEqual([tool for tool, _ in self.transport.calls].count("execute_code"), 4)
        self.assertFalse((self.transport.root / "content/output").exists())
        self.transport.calls.clear()
        self.transport.file_calls.clear()
        self.transport.mcp_reject = lambda *_: None
        self.assertEqual(self.upload(b"c", transfer=key, index=3)["bytes_received"], 3)
        self.assertEqual([tool for tool, _ in self.transport.calls].count("execute_code"), 1)
        self.assertNotIn("PUT", [method for method, _, _ in self.transport.file_calls])
        self.assertEqual((self.transport.root / "content/output").read_bytes(), b"abc")
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"c", transfer=key, index=3)

    def test_upload_verifies_all_staged_bytes_before_publication(self):
        self.create()
        key = str(uuid4())
        self.upload(b"a", transfer=key, final=False)
        self.upload(b"b", transfer=key, index=2, final=False)
        first = self.transport.root / "content/.portico/uploads" / key / "1.block"
        first.write_bytes(first.read_bytes()[:-1] + b"z")
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"c", transfer=key, index=3)
        self.assertFalse((self.transport.root / "content/output").exists())

    def test_upload_integrity_and_unknown_chunk(self):
        self.create()
        self.transport.modes = {"corrupt"}
        self.failure(ErrorCode.INVALID_STATE, self.upload, b"hello")
        self.assertFalse((self.transport.root / "content/output").exists())
        self.transport.modes = {"lost_chunk"}
        transfer = str(uuid4())
        self.failure(ErrorCode.OUTCOME_UNKNOWN, self.upload, b"a", transfer=transfer, final=False)
        self.assertFalse(self.upload(b"a", transfer=transfer, final=False)["complete"])
        puts = [call for call in self.transport.file_calls if call[0] == "PUT"]
        self.assertEqual(len(puts), 2)

    def test_download_maximum_and_reflection(self):
        self.create()
        path = "content/maximum.bin"
        target = self.transport.root / path
        raw = bytes(range(256)) * (DOWNLOAD_BLOCK // 256)
        target.write_bytes(raw)
        self.transport.modes.add("full_response")
        request = {"path": path, "offset": 0, "length": DOWNLOAD_BLOCK}
        reply = self.use("download", **request)
        self.assertEqual(b64decode(reply["data_base64"]), raw)
        self.assertEqual(reply["next_offset"], DOWNLOAD_BLOCK)
        self.assertTrue(reply["eof"])

        # Include the credential at the end of a full block and at an
        # unaligned offset in its Base64 representation.
        secret = ACCESS.encode()
        target.write_bytes(raw[:-len(secret)] + secret)
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "download", **request)

    def test_download_reflection_across_public_boundary(self):
        self.create()
        path = "content/split.bin"
        target = self.transport.root / path
        self.auth_factory = MacWorkerAuth
        secret = ACCESS.encode()
        escaped = "".join(f"%5c%75%30%30%{ord(h):02x}%{ord(l):02x}"
                          for h, l in (f"{byte:02x}" for byte in secret)).encode()
        forms = {
            "raw": secret,
            "utf16": ACCESS.encode("utf-16-le"),
            "base64": b64encode(b"z" + secret + b"zz"),
            "escaped": escaped,
        }
        for form, reflected in forms.items():
            with self.subTest(form=form), patch("runtime.mac.diagnostics._write") as sink:
                prefix = b"\xff" * (RANGE_OVERLAP + 7)
                boundary = len(prefix) + len(reflected) // 2
                target.write_bytes(prefix + reflected + b"\xfe" * (RANGE_OVERLAP + 7))
                count = len(self.transport.file_calls)
                for offset, length in ((boundary - 16, 16), (boundary, 16)):
                    self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "download",
                                 path=path, offset=offset, length=length)
                ranges = [headers["range"] for _, _, headers in self.transport.file_calls[count:]]
                self.assertEqual(ranges, [
                    f"bytes={offset - RANGE_OVERLAP}-{offset + 16 + RANGE_OVERLAP - 1}"
                    for offset in (boundary - 16, boundary)
                ])
                logs = [call.args[1] for call in sink.call_args_list]
                self.assertEqual(sum("kind=reflection" in line and "stage=proxy_download" in line
                                     for line in logs), 2)
                self.assertTrue(all(ACCESS not in line for line in logs))

    def test_download_reassembles_nine_mib_with_overlap(self):
        self.create()
        path = "content/nine-mib.bin"
        raw = bytes(range(256)) * (9 * 1024 * 1024 // 256)
        (self.transport.root / path).write_bytes(raw)
        digest = sha256()
        offset = 0
        for length, eof in ((DOWNLOAD_BLOCK, False), (1024 * 1024, True)):
            reply = self.use("download", path=path, offset=offset, length=length)
            self.assertEqual((reply["next_offset"], reply["total_bytes"], reply["eof"]),
                             (offset + length, len(raw), eof))
            digest.update(b64decode(reply["data_base64"]))
            offset = reply["next_offset"]
        self.assertEqual(digest.digest(), sha256(raw).digest())

    def test_download_full_response(self):
        self.create()
        data = b"abcd" * 256
        path = "content/small.bin"
        self.upload(data, path=path)
        for modes, length in (({"full_response"}, len(data)), ({"ignore_range"}, len(data) + 1)):
            with self.subTest(modes=modes, length=length):
                self.transport.modes = modes
                result = self.use("download", path=path, offset=0, length=length)
                self.assertEqual(b64decode(result["data_base64"]), data)
                self.assertEqual(result["next_offset"], len(data))
                self.assertEqual(result["total_bytes"], len(data))
                self.assertIs(result["eof"], True)

    def test_download_reassembles_full_responses_with_overlap(self):
        self.create()
        path = "content/whole.bin"
        target = self.transport.root / path
        raw = b"a" * (64 * 1024) + b"b" * (36 * 1024)
        target.write_bytes(raw)
        self.transport.modes = {"tornado_range"}
        length = 64 * 1024
        first = self.use("download", path=path, offset=0, length=length)
        self.assertEqual((first["next_offset"], first["total_bytes"], first["eof"]),
                         (length, len(raw), False))
        tail = self.use("download", path=path, offset=first["next_offset"], length=length)
        self.assertEqual((tail["next_offset"], tail["total_bytes"], tail["eof"]),
                         (len(raw), len(raw), True))
        self.assertEqual(b64decode(first["data_base64"]) + b64decode(tail["data_base64"]), raw)

        # The encoded credential is only in the fetched prefix, outside the public page.
        self.auth_factory = MacWorkerAuth
        encoded = "".join(f"%{byte:02x}" for byte in ACCESS.encode()).encode()
        target.write_bytes(encoded + raw[len(encoded):])
        with patch("runtime.mac.diagnostics._write") as sink:
            self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "download",
                         path=path, offset=length, length=length)
        self.assertTrue(any("kind=reflection" in call.args[1] and "http_status=200" in call.args[1]
                            for call in sink.call_args_list))

    def test_download_full_response_at_or_past_eof(self):
        self.create()
        path = "content/short.bin"
        (self.transport.root / path).write_bytes(b"abcd")
        self.transport.modes = {"tornado_range"}
        for offset in (4, 5):
            with self.subTest(offset=offset):
                self.assertEqual(self.use("download", path=path, offset=offset, length=4), {
                    "data_base64": "", "next_offset": offset, "total_bytes": 4, "eof": True,
                })

    def test_download_rejects_unexpected_full_response(self):
        self.create()
        path = "content/small.bin"
        target = self.transport.root / path
        for modes, offset, length in (
            ({"full_response"}, 0, 3),
            ({"full_response"}, RANGE_OVERLAP + 1, 4),
            ({"full_response", "bad_length"}, 0, 4),
            ({"full_response", "encoded"}, 0, 4),
            ({"full_response", "range_header"}, 0, 4),
        ):
            with self.subTest(modes=modes, offset=offset, length=length):
                target.write_bytes(b"x" * (RANGE_OVERLAP + 4) if offset == 0 and length == 3 else b"abcd")
                self.transport.modes = modes
                self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "download",
                             path=path, offset=offset, length=length)

    def test_download_empty_file(self):
        self.create()
        path = "content/empty.bin"
        (self.transport.root / path).touch()
        for modes in (set(), {"full_response"}):
            with self.subTest(modes=modes):
                self.transport.modes = modes
                result = self.use("download", path=path, offset=0, length=1)
                self.assertEqual(result, {"data_base64": "", "next_offset": 0,
                                          "total_bytes": 0, "eof": True})

    def test_download_eof_range_and_connection_reflection(self):
        self.create()
        path = "content/空 ;.txt"
        self.upload(b"abcd" * 30, path=path)
        result = self.use("download", path=path, offset=2, length=5)
        self.assertEqual((b64decode(result["data_base64"]), result["next_offset"], result["eof"]),
                         (b"cdabc", 7, False))
        self.assertIn("%E7%A9%BA%20%3B.txt", self.transport.file_calls[-1][1])
        self.assertTrue(self.use("download", path=path, offset=118, length=5)["eof"])
        self.assertEqual(self.use("download", path=path, offset=120, length=2)["data_base64"], "")
        beyond = 120 + RANGE_OVERLAP + 1
        self.assertEqual(self.use("download", path=path, offset=beyond, length=2), {
            "data_base64": "", "next_offset": beyond, "total_bytes": 120, "eof": True,
        })
        self.assertEqual(len(set(self.transport.tokens)), 5)
        for flag in ("bad_range", "connection_reflect", "file_reflect"):
            with self.subTest(flag=flag):
                self.transport.modes = {flag}
                self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "download", path=path, offset=0, length=80)
        (self.transport.root / path).write_bytes(b"x" * (RANGE_OVERLAP + 10))
        self.transport.modes = {"large_total"}
        self.failure(ErrorCode.RESPONSE_TOO_LARGE, self.use, "download", path=path, offset=0, length=10)

    def test_paths_and_limits(self):
        self.create()
        for path in ("", "/content/f", "elsewhere/f", "content//f", "content/.", "content/../f",
                     "content/.portico", "content/.portico/a", "content/abc\\d", "content/f%20",
                     "content/a?", "content/#a", "content/a\x00", "content/" + "界" * 100):
            with self.subTest(path=path):
                self.failure(ErrorCode.INVALID_REQUEST, self.upload, b"", path=path)
        self.failure(ErrorCode.INVALID_REQUEST, self.upload, b"x" * (UPLOAD_BLOCK + 1))
        self.failure(ErrorCode.INVALID_REQUEST, self.use, "exec", code="x" * 16385)
        self.failure(ErrorCode.INVALID_REQUEST, self.use, "download", path="content/f", offset=0, length=DOWNLOAD_BLOCK + 1)
        self.failure(ErrorCode.INVALID_REQUEST, self.use, "upload", path="content/f",
                     transfer_id=str(uuid4()), index=1, final=True, data_base64="Zh==")
        self.assertFalse(self.transport.file_calls)

    def test_transport_stops_at_complete_large_sse_event(self):
        receipt = Receipt(4)
        headers = Message()
        headers["Content-Type"] = "text/event-stream"
        receipt(200, headers)
        result = {"stdout": "x" * 80000}
        envelope = json.dumps({"jsonrpc": "2.0", "id": 4, "result": result}).encode()
        event = b"data: " + envelope + b"\n\n"
        trailing = b"data: unexpected trailing bytes\n\n"
        body = BytesIO(event + trailing)
        request = SealedRequest("colab-gpu", "POST", "https://fixture.invalid/mcp", (), b"",
                                1, 128 * 1024, Deadline(monotonic() + 1))
        raw = _read_bounded(body, request.response_limit_bytes, request, receipt.event_line)
        self.assertEqual(raw, event)
        self.assertEqual(receipt.envelope(raw, 4)[1], result)
        self.assertEqual(body.read(), trailing)

    def test_origin_header_policy_and_maximum_transfer(self):
        self.create()
        policy = self.snapshot.bindings["colab.api"].dynamic_origin
        for header in (("range", "bytes=4-3"), ("range", "bytes=0-1,4-8"),
                       ("accept-encoding", "gzip"), ("content-type", "text/html"),
                       ("authorization", "Bearer supplied")):
            with self.subTest(header=header), self.assertRaises(ValueError):
                policy.extra_headers((header,))
        raw = b"a" * UPLOAD_BLOCK
        key = str(uuid4())
        request = {"operation": "colab.upload", "model": CPU, "input": {
            "session_id": self.session, "path": "content/output", "transfer_id": key,
            "index": 1, "final": False, "data_base64": b64encode(raw).decode(),
        }}
        body = json.dumps(request).encode()
        out = BytesIO()
        self.assertEqual(cli.run((), BytesIO(body), out, {}, invoke_cli=lambda payload, _: OperationResult(
            self.call(payload["operation"], payload["input"], seconds=20), {})), 0, out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["result"]["bytes_received"], len(raw))
        self.assertEqual(self.upload(b"b", transfer=key, index=2)["bytes_received"], len(raw) + 1)
        self.assertEqual((self.transport.root / "content/output").read_bytes(), raw + b"b")
        self.runtime["operation_limits"] = {"colab.download": {"response_limit": 4096}}
        self.failure(ErrorCode.RESPONSE_TOO_LARGE, self.use, "download",
                     path="content/output", offset=0, length=4097)

    def test_job_idempotency_busy_exit_lost_and_log_offsets(self):
        self.create()
        script = "content/job.py"
        self.upload(b"import time\nprint('x' * 16384 + 'y' * 3071, flush=True)\ntime.sleep(0.9)\n",
                    path=script)
        self.transport.modes = {"tornado_range"}
        key = str(uuid4())
        started = self.use("job.start", client_request_id=key, script_path=script)
        self.assertEqual(started, self.use("job.start", client_request_id=key, script_path=script))
        self.transport.calls.clear()
        running = self.use("job.status", job_id=key)
        self.assertEqual(running["state"], "running")
        self.assertEqual([tool for tool, _ in self.transport.calls], ["get_runtime"])
        self.failure(ErrorCode.BUSY, self.use, "job.start", client_request_id=str(uuid4()), script_path=script)
        directory = self.transport.root / "content/.portico/jobs" / key
        self.wait_for_exit(directory)
        chunk = self.use("job.status", job_id=key)
        self.assertEqual((chunk["state"], chunk["exit_code"], chunk["next_offset"], chunk["eof"]),
                         ("exited", 0, 16384, False))
        tail = self.use("job.status", job_id=key, log_offset=chunk["next_offset"])
        self.assertEqual((tail["next_offset"], tail["eof"]), (19 * 1024, True))
        self.assertEqual(b64decode(chunk["log_base64"]), b"x" * 16384)
        self.assertEqual(b64decode(tail["log_base64"]), b"y" * 3071 + b"\n")
        state = json.loads((directory / "state.json").read_text())
        state.update(exit_code=None, updated_at=time() - 60)
        (directory / "state.json").write_text(json.dumps(state))
        self.assertEqual(self.use("job.status", job_id=key)["state"], "lost")

    def wait_for_exit(self, directory):
        until = monotonic() + 5
        while monotonic() < until:
            if json.loads((directory / "state.json").read_text())["exit_code"] is not None:
                return
            sleep(0.02)
        self.fail("job did not exit")

    def test_job_status_excludes_state_read_delay_from_heartbeat_age(self):
        self.create()
        key = str(uuid4())
        directory = self.transport.root / "content/.portico/jobs" / key
        directory.mkdir(parents=True)
        now = time()
        (directory / "state.json").write_text(json.dumps({
            "job_id": key, "updated_at": now - 5, "exit_code": None, "log_truncated": False,
        }))
        (directory / "log").write_bytes(key.encode() + b"progress")
        clock = Mock(return_value=now)
        original = self.transport.send

        def send(authorization):
            response = original(authorization)
            if authorization.request.url.endswith("/state.json"):
                clock.return_value = now + 40
            return response

        self.transport.calls.clear()
        with patch.object(self.transport, "send", side_effect=send), patch("presets.colab.jobs.time", clock):
            result = self.use("job.status", job_id=key)
        self.assertEqual((result["state"], result["eof"], result["lost_reason"]), ("running", False, None))
        self.assertEqual(b64decode(result["log_base64"]), b"progress")
        self.assertEqual([tool for tool, _ in self.transport.calls], ["get_runtime"])

    def test_stale_job_status_keeps_verified_live_runner_running(self):
        self.create()
        key = str(uuid4())
        script = "content/noop.py"
        self.upload(b"pass", path=script)
        self.use("job.start", client_request_id=key, script_path=script)
        directory = self.transport.root / "content/.portico/jobs" / key
        self.wait_for_exit(directory)
        (directory / "state.json").write_text(json.dumps({
            "job_id": key, "updated_at": time() - 60, "exit_code": None, "log_truncated": True,
        }))
        (directory / "start.json").write_text(json.dumps({
            "job_id": key, "boot_id": "current-boot", "pid": 123, "pid_start": "42",
        }))
        (directory / "log").write_bytes(key.encode() + b"progress")
        original = self.transport.kernel

        def kernel(code):
            program = ast.parse(code).body[0].value.args[0].value
            functions, invoke = program.rsplit("\nprint(", 1)
            return original(functions + "\nboot_id = lambda: 'current-boot'\n"
                            "proc_stat = lambda pid: ('S', '42')\nprint(" + invoke)

        self.transport.calls.clear()
        with patch.object(self.transport, "kernel", side_effect=kernel):
            result = self.use("job.status", job_id=key, log_offset=3)
        self.assertEqual(result, {
            "state": "running", "exit_code": None, "eof": False, "lost_reason": None,
            "log_base64": b64encode(b"gress").decode(), "next_offset": 8, "log_truncated": True,
        })
        self.assertEqual(sum(tool == "execute_code" for tool, _ in self.transport.calls), 1)
        self.assertFalse((directory / "lost.json").exists())

    def test_lost_reason_probe_and_cache(self):
        self.create()
        script = "content/noop.py"
        self.upload(b"pass", path=script)
        for expected, boot, count, probe_failure in (
                ("runtime_restarted", "old-boot", 5, None),
                ("oom_killed", "current-boot", 4, None),
                ("runner_terminated", "current-boot", 5, None),
                ("runtime_unavailable", "current-boot", 5, ("UNAVAILABLE", 503, None)),
                ("unknown", "current-boot", 5, ("RESOURCE_EXHAUSTED", 429, "0"))):
            with self.subTest(expected=expected):
                key = str(uuid4())
                self.use("job.start", client_request_id=key, script_path=script)
                directory = self.transport.root / "content/.portico/jobs" / key
                self.wait_for_exit(directory)
                metadata = json.loads((directory / "start.json").read_text())
                self.assertEqual(metadata["job_id"], key)
                self.assertGreater(metadata["pid"], 0)
                self.assertIn("boot_id", metadata)
                self.assertIn("oom_kill", metadata)
                self.assertEqual(list(directory.glob("start.json.next-*")), [])
                metadata.update(boot_id=boot, oom_group="fixture", oom_kill=count)
                (directory / "start.json").write_text(json.dumps(metadata))
                state = json.loads((directory / "state.json").read_text())
                state.update(exit_code=None, updated_at=time() - 60)
                (directory / "state.json").write_text(json.dumps(state))

                original = self.transport.kernel

                def kernel(code):
                    program = ast.parse(code).body[0].value.args[0].value
                    functions, invoke = program.rsplit("\nprint(", 1)
                    return original(functions + "\nboot_id = lambda: 'current-boot'\n"
                                    "oom_counter = lambda: ('fixture', 5)\n"
                                    "proc_stat = lambda pid: ('Z', None)\nprint(" + invoke)

                self.transport.calls.clear()
                with patch.object(self.transport, "kernel", side_effect=kernel):
                    self.transport.mcp_reject = lambda tool, _: probe_failure if tool == "execute_code" else None
                    result = self.use("job.status", job_id=key)
                self.transport.mcp_reject = lambda *_: None
                self.assertEqual(result["state"], "lost")
                self.assertIsNone(result["exit_code"])
                self.assertEqual(result["lost_reason"], expected)
                self.assertEqual(sum(tool == "execute_code" for tool, _ in self.transport.calls), 1)
                if probe_failure is None:
                    self.transport.calls.clear()
                    self.assertEqual(self.use("job.status", job_id=key)["lost_reason"], expected)
                    self.assertEqual([tool for tool, _ in self.transport.calls], ["get_runtime"])
                else:
                    self.assertFalse((directory / "lost.json").exists())

    def test_public_upstream_error_details(self):
        self.create()
        original = self.transport.send
        proxy_failure = None

        def send(authorization):
            if proxy_failure is not None and "/files/" in authorization.request.url:
                raise proxy_failure
            return original(authorization)

        def details(operation, inputs, expected_code, **expected):
            with self.assertRaises(ProviderFailure) as caught:
                self.use(operation, **inputs)
            failure = caught.exception
            self.assertEqual(failure.code, expected_code)
            self.assertIsNotNone(failure.details)
            self.assertNotIn(UNTRUSTED, json.dumps(failure.details))
            for key, value in expected.items():
                self.assertEqual(failure.details[key], value, failure.details)
            return failure

        with patch.object(self.transport, "send", side_effect=send):
            proxy_failure = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 503)
            details("download", {"path": "content/file", "offset": 0, "length": 1},
                    ErrorCode.UPSTREAM_FAILURE, stage="proxy_get", kind="http_error",
                    http_status=503, runtime="present", retryable=True)
            proxy_failure = ProviderFailure(ErrorCode.REQUEST_TIMEOUT)
            details("job.status", {"job_id": str(uuid4())}, ErrorCode.REQUEST_TIMEOUT,
                    stage="proxy_get", kind="timeout", runtime="present", retryable=True)

        self.transport.exec_results["failure"] = f"FAILED_PRECONDITION: {UNTRUSTED}"
        failure = details("exec", {"code": "failure", "timeout_s": 1}, ErrorCode.UPSTREAM_FAILURE,
                          stage="execute_code", kind="tool_failure", retryable=False)
        out = BytesIO()
        request = json.dumps({"operation": "colab.exec", "model": CPU, "input": {}}).encode()
        self.assertEqual(cli.run((), BytesIO(request), out, {},
                                 invoke_cli=Mock(side_effect=failure)), 1)
        self.assertEqual(json.loads(out.getvalue())["error_details"], failure.details)
        self.transport.mcp_reject = lambda tool, _: (
            (f"RESOURCE_EXHAUSTED: {UNTRUSTED}", 429, "300") if tool == "execute_code" else None)
        details("job.start", {"script_path": "content/file.py", "client_request_id": str(uuid4())},
                ErrorCode.RATE_LIMITED, stage="execute_code", kind="rate_limited",
                http_status=429, retryable=True)
        self.transport.runtimes.clear()
        details("upload", {"path": "content/file", "transfer_id": str(uuid4()), "index": 1,
                           "final": True, "data_base64": "eA=="}, ErrorCode.UPSTREAM_FAILURE,
                stage="connection", kind="runtime_unavailable", runtime="absent", retryable=False)

    def test_upload_unknown_requires_an_unconfirmed_mutation(self):
        self.create()
        original = self.transport.send
        failure = None
        during = None

        def send(authorization):
            request = authorization.request
            if during == request.method and "/api/contents/" in request.url:
                if failure.request_sent and authorization.on_send:
                    authorization.on_send()
                raise failure
            return original(authorization)

        with patch.object(self.transport, "send", side_effect=send):
            during = "PUT"
            for failure, code, kind, retryable in (
                    (ProviderFailure(ErrorCode.REQUEST_TIMEOUT, request_sent=False),
                     ErrorCode.REQUEST_TIMEOUT, "timeout", True),
                    (ProviderFailure(ErrorCode.UPSTREAM_FAILURE, 400, request_sent=True),
                     ErrorCode.UPSTREAM_FAILURE, "http_error", False),
                    (ProviderFailure(ErrorCode.REQUEST_TIMEOUT, request_sent=True),
                     ErrorCode.OUTCOME_UNKNOWN, "timeout", False)):
                with self.subTest(code=code):
                    with self.assertRaises(ProviderFailure) as caught:
                        self.upload(b"small", transfer=str(uuid4()))
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(caught.exception.details["stage"], "proxy_put")
                    self.assertEqual(caught.exception.details["kind"], kind)
                    self.assertIs(caught.exception.details["retryable"], retryable)
            self.assertFalse((self.transport.root / "content/output").exists())

    def test_session_create_preserves_fixed_upstream_details(self):
        self.transport.modes = {"precondition"}
        with self.assertRaises(ProviderFailure) as caught:
            self.create()
        self.assertEqual(caught.exception.code, ErrorCode.OUTCOME_UNKNOWN)
        self.assertEqual(caught.exception.details, {
            "stage": "runtime_management", "kind": "tool_failure", "http_status": 200,
            "retryable": False, "runtime": "unknown",
        })

    def test_job_status_reads_atomic_state_and_checks_job_identity(self):
        self.create()
        key, other = str(uuid4()), str(uuid4())
        root = self.transport.root / "content/.portico/jobs"
        for job_id in (key, other):
            directory = root / job_id
            directory.mkdir(parents=True)
            (directory / "state.json").write_text(json.dumps({
                "job_id": job_id, "updated_at": time(), "exit_code": 0, "log_truncated": False,
            }))
            (directory / "log").write_bytes(job_id.encode() + b"private log")
            (directory / "state.json.next-123").write_text('{"exit_code":')
        self.transport.calls.clear()
        self.assertEqual(b64decode(self.use("job.status", job_id=key, log_offset=8)["log_base64"]), b"log")
        self.failure(ErrorCode.INVALID_STATE, self.use, "job.status", job_id=str(uuid4()))
        self.failure(ErrorCode.INVALID_REQUEST, self.use, "job.status", job_id="../" + other)
        (root / key / "log").write_bytes((root / other / "log").read_bytes())
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "job.status", job_id=key, log_offset=8)
        (root / key / "state.json").write_bytes((root / other / "state.json").read_bytes())
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "job.status", job_id=key)
        (root / key / "state.json").write_text('{"exit_code":')
        self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "job.status", job_id=key)
        self.assertTrue(all(tool == "get_runtime" for tool, _ in self.transport.calls))

    def test_job_status_reads_old_terminal_job(self):
        self.create()
        key = str(uuid4())
        directory = self.transport.root / "content/.portico/jobs" / key
        directory.mkdir(parents=True)
        (directory / "started").touch()
        (directory / "exit").write_text("7")
        (directory / "log").write_bytes(b"old log")
        self.assertEqual(self.use("job.status", job_id=key, log_offset=4), {
            "state": "exited", "exit_code": 7, "log_base64": "bG9n", "next_offset": 7,
            "eof": True, "log_truncated": False, "lost_reason": None,
        })

    def test_job_status_checks_reflection_across_log_pages(self):
        self.create()
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                key = str(uuid4())
                directory = self.transport.root / "content/.portico/jobs" / key
                directory.mkdir(parents=True)
                if legacy:
                    (directory / "started").touch()
                    (directory / "exit").write_text("0")
                else:
                    (directory / "state.json").write_text(json.dumps({
                        "job_id": key, "updated_at": time(), "exit_code": 0, "log_truncated": False,
                    }))
                prefix = b"" if legacy else key.encode()
                body = b"!" * (16384 - len(ACCESS) // 2) + ACCESS.encode()
                (directory / "log").write_bytes(prefix + body)
                for offset in (0, 16384):
                    self.failure(ErrorCode.UPSTREAM_FAILURE, self.use, "job.status",
                                 job_id=key, log_offset=offset)

    def test_job_log_cap(self):
        self.create()
        script = "content/large.py"
        self.upload(b"import os\nfor _ in range(65): os.write(1, b'x' * 1048576)\n", path=script)
        key = str(uuid4())
        self.use("job.start", client_request_id=key, script_path=script)
        directory = self.transport.root / "content/.portico/jobs" / key
        self.wait_for_exit(directory)
        self.assertEqual((directory / "log").stat().st_size, 64 * 1024 * 1024 + len(key))
        result = self.use("job.status", job_id=key, log_offset=64 * 1024 * 1024)
        self.assertTrue(result["log_truncated"])
        self.assertTrue(result["eof"])
