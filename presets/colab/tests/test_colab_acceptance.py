import base64
import sys
import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from presets.colab.tools import colab_acceptance as probe


class FakeGateway:
    def __init__(self, test, *, corrupt=False, seat=probe.CPU, max_active=1):
        self.test = test
        self.seat = seat
        self.corrupt = corrupt
        self.now = 0
        self.max_active = max_active
        self.active = set()
        self.requests = {}
        self.summaries = {}
        self.files = {}
        self.job = None
        self.calls = []

    def advance(self, seconds):
        self.now += seconds

    def __call__(self, operation, model, inputs):
        self.calls.append((operation, model, inputs))
        if operation == "session.create":
            if model != self.seat:
                raise probe.Rejected("unknown_model")
            key = inputs["client_request_id"]
            if key not in self.requests:
                if len(self.active) >= self.max_active:
                    raise probe.Rejected("busy")
                ident = "ptc-" + "a" * 12 + "-" + f"{len(self.summaries):032x}"
                idle_until = self.now + inputs.get("idle_timeout_s", 1800)
                self.requests[key] = ident
                self.active.add(ident)
                self.summaries[ident] = {"session_id": ident, "state": "ready",
                                         "idle_expires_at": str(idle_until)}
            return dict(self.summaries[self.requests[key]])
        if operation == "session.list":
            if model != self.seat:
                return {"items": [], "next_cursor": None}
            if "cursor" not in inputs:
                return {"items": [], "next_cursor": "fixture-cursor"}
            self.test.assertEqual(inputs["cursor"], "fixture-cursor")
            return {"items": list(self.summaries.values()), "next_cursor": None}
        self.test.assertEqual(model, self.seat)
        ident = inputs["session_id"]
        summary = self.summaries[ident]
        if operation == "session.status":
            if self.now >= int(summary["idle_expires_at"]):
                summary["state"] = "deleted"
                self.active.discard(ident)
            return {**summary, "last_active_at": "fixture-clock"}
        if operation == "session.delete":
            summary["state"] = "deleted"
            self.active.discard(ident)
            return {"session_id": ident, "state": "deleted"}
        self.test.assertIn(ident, self.active)
        if operation == "colab.exec":
            code = inputs["code"]
            if code.startswith("raise RuntimeError"):
                return {"state": "failed", "stderr": "RuntimeError: portico-acceptance"}
            if "nvidia-smi" in code:
                self.test.assertIn("'--query-gpu=name', '--format=csv,noheader'", code)
                return {"state": "ok", "stdout": "NVIDIA " + probe.GPU_NAMES[self.seat] + "\n"}
            return {"state": "ok", "stdout": "portico-acceptance\n"}
        if operation == "colab.upload":
            block = base64.b64decode(inputs["data_base64"], validate=True)
            data = self.files.get(inputs["path"], b"")
            self.test.assertEqual(inputs["index"], 1 + len(data) // probe.TRANSFER_BLOCK)
            data += block
            self.files[inputs["path"]] = data
            return {"next_index": inputs["index"] + 1, "bytes_received": len(data),
                    "complete": inputs["final"]}
        if operation == "colab.download":
            data = self.files[inputs["path"]]
            offset = inputs["offset"]
            block = data[offset:offset + inputs["length"]]
            if self.corrupt:
                block = bytes([block[0] ^ 1]) + block[1:]
            end = offset + len(block)
            return {"data_base64": base64.b64encode(block).decode(), "next_offset": end,
                    "total_bytes": len(data), "eof": end == len(data)}
        if operation == "colab.job.start":
            if self.job is None:
                self.job = inputs
            self.test.assertEqual(inputs, self.job)
            return {"job_id": "fixture-job-id", "state": "running"}
        self.test.assertEqual(operation, "colab.job.status")
        self.test.assertEqual(inputs["job_id"], "fixture-job-id")
        offset = inputs["log_offset"]
        block = probe.JOB_LOG[offset:offset + 16384]
        end = offset + len(block)
        return {"state": "exited", "log_base64": base64.b64encode(block).decode(), "exit_code": 7,
                "next_offset": end, "eof": end == len(probe.JOB_LOG), "log_truncated": False}


class ColabAcceptanceTests(TestCase):
    def exercise(self, fake, call=None):
        output = []
        result = probe.accept(call or fake, output.append, seat=fake.seat, clock=lambda: fake.now, pause=fake.advance)
        for line in output:
            self.assertRegex(line, r"^[a-z0-9-]+ (PASS [0-9]+\.[0-9]{3}s(?: max_active=[1-8])?|"
                             r"FAIL [0-9]+\.[0-9]{3}s reason=[a-z0-9_-]+ operation=[a-z.]+)\Z")
        return result, output

    def test_acceptance_through_fake_gateway(self):
        fake = FakeGateway(self)
        result, output = self.exercise(fake)
        self.assertEqual(result, 0)
        self.assertEqual(output[0], "session-create PASS 0.000s max_active=1")
        self.assertEqual([" ".join(line.split()[:2]) for line in output], [line + " PASS" for line in (
            "session-create", "session-status-list", "colab-exec", "colab-transfer-sha256",
            "colab-job", "session-delete", "session-idle-sweep")])
        self.assertEqual([call[2]["log_offset"] for call in fake.calls if call[0] == "colab.job.status"], [0, 16384])
        self.assertEqual(sorted(map(len, fake.files.values())), [1024, 9 * probe.MIB])
        self.assertEqual([(inputs["offset"], inputs["length"])
                          for operation, _, inputs in fake.calls if operation == "colab.download"],
                         [(0, 1024), (0, 8 * probe.MIB), (8 * probe.MIB, probe.MIB)])
        self.assertEqual([call[0] for call in fake.calls[-2:]], ["session.create", "session.status"])
        self.assertFalse(fake.active)

    def test_extra_sessions_are_deleted_immediately_after_busy(self):
        fake = FakeGateway(self, max_active=3)
        result, output = self.exercise(fake)
        self.assertEqual(result, 0)
        self.assertEqual(output[0], "session-create PASS 0.000s max_active=3")
        _, *extras, _ = fake.requests.values()
        operations = [operation for operation, _, _ in fake.calls]
        first_delete = operations.index("session.delete")
        self.assertEqual(operations[:first_delete], ["session.create"] * 5)
        self.assertLess(first_delete + len(extras) - 1, operations.index("colab.exec"))
        self.assertEqual(fake.calls[first_delete:first_delete + len(extras)], [
            ("session.delete", fake.seat, {"session_id": ident}) for ident in extras
        ])
        for ident in extras:
            self.assertEqual(fake.calls.count(("session.delete", fake.seat, {"session_id": ident})), 1)
        self.assertFalse(fake.active)

    def test_extra_session_with_invalid_delete_response_is_retried_in_cleanup(self):
        fake = FakeGateway(self, max_active=3)
        failed_deletes = []

        def call(operation, model, inputs):
            if (operation == "session.delete" and not failed_deletes
                    and inputs["session_id"] == list(fake.requests.values())[1]):
                failed_deletes.append(len(fake.calls))
                fake.calls.append((operation, model, inputs))
                return {"session_id": inputs["session_id"], "state": "ready"}
            return fake(operation, model, inputs)

        result, output = self.exercise(fake, call)
        self.assertEqual(result, 0)
        self.assertEqual(output[-1], "session-cleanup PASS 0.000s")
        _, retry, other, _ = fake.requests.values()
        self.assertEqual(len(failed_deletes), 1)
        first_delete = failed_deletes[0]
        self.assertEqual(fake.calls[first_delete + 1], ("session.delete", fake.seat, {"session_id": other}))
        self.assertEqual(fake.calls[-1], fake.calls[first_delete])
        self.assertEqual(fake.calls[-1], ("session.delete", fake.seat, {"session_id": retry}))
        self.assertFalse(fake.active)

    def test_busy_check_accepts_eight_sessions(self):
        fake = FakeGateway(self, max_active=8)
        result, output = self.exercise(fake)
        self.assertEqual(result, 0)
        self.assertEqual(output[0], "session-create PASS 0.000s max_active=8")
        self.assertFalse(fake.active)

    def test_busy_check_stops_after_eight_probes_and_cleans_up_every_session(self):
        fake = FakeGateway(self, max_active=10)
        result, output = self.exercise(fake)
        self.assertEqual(result, 1)
        self.assertEqual(output, ["session-create FAIL 0.000s reason=expected-rejection operation=session.create",
                                  "session-cleanup PASS 0.000s"])
        self.assertEqual(len(fake.requests), 9)
        self.assertFalse(fake.active)

    def test_cleanup_attempts_remaining_deletes_after_one_fails(self):
        fake = FakeGateway(self, max_active=2, corrupt=True)

        def call(operation, model, inputs):
            if operation == "session.delete" and inputs["session_id"] == next(iter(fake.requests.values())):
                raise probe.Rejected("upstream_failure")
            return fake(operation, model, inputs)

        result, output = self.exercise(fake, call)
        self.assertEqual(result, 1)
        self.assertEqual(output[-1], "session-cleanup FAIL 0.000s reason=upstream_failure operation=session.delete")
        self.assertEqual(fake.active, {next(iter(fake.requests.values()))})

    def test_gpu_acceptance_checks_selected_device(self):
        for seat in probe.GPU_NAMES:
            with self.subTest(seat=seat):
                fake = FakeGateway(self, seat=seat)
                self.assertEqual(self.exercise(fake)[0], 0)
                self.assertEqual({model for _, model, _ in fake.calls}, {seat})

        fake = FakeGateway(self, seat="colab-a100")

        def wrong_device(operation, model, inputs):
            reply = fake(operation, model, inputs)
            if operation == "colab.exec" and "nvidia-smi" in inputs["code"]:
                reply["stdout"] = "NVIDIA T4"
            return reply

        result, output = self.exercise(fake, wrong_device)
        self.assertEqual(result, 1)
        self.assertIn("colab-exec FAIL 0.000s reason=exec-gpu-name operation=colab.exec", output)
        self.assertFalse(fake.active)

    def test_capacity_unavailable_skips_create(self):
        def unavailable(*request):
            raise probe.Rejected("capacity_unavailable")

        output = []
        self.assertEqual(probe.accept(unavailable, output.append, seat="colab-a100"), 3)
        self.assertEqual(output, ["session-create SKIP reason=capacity_unavailable"])

    def test_same_length_download_corruption_fails_and_session_is_deleted(self):
        fake = FakeGateway(self, corrupt=True)
        result, output = self.exercise(fake)
        self.assertEqual(result, 1)
        self.assertEqual(output[-2:], ["colab-transfer-sha256 FAIL 0.000s reason=download-sha256 operation=colab.download",
                                      "session-cleanup PASS 0.000s"])
        self.assertEqual(fake.calls[-1][0], "session.delete")
        self.assertFalse(fake.active)

    def test_unexpected_rejection_during_busy_check_reports_received_code(self):
        fake = FakeGateway(self)

        def call(operation, model, inputs):
            try:
                return fake(operation, model, inputs)
            except probe.Rejected:
                raise probe.Rejected("upstream_failure") from None

        result, output = self.exercise(fake, call)
        self.assertEqual(result, 1)
        self.assertEqual(output, ["session-create FAIL 0.000s reason=upstream_failure operation=session.create",
                                  "session-cleanup PASS 0.000s"])
        self.assertFalse(fake.active)

    def test_job_result_mismatches_report_only_the_failed_check(self):
        log = b"fixture-sensitive-log"
        encoded = base64.b64encode(log).decode("ascii")
        terminal = {"log_base64": encoded, "next_offset": len(log), "eof": True}
        cases = (
            ("colab.job.start", {"state": "fixture-sensitive-state"}, "job-start-state"),
            ("colab.job.status", {"log_base64": encoded, "next_offset": -1}, "job-status-offset"),
            ("colab.job.status", {**terminal, "exit_code": 42}, "job-exit-code"),
            ("colab.job.status", terminal, "job-log-mismatch"),
            ("colab.job.status", {"log_base64": [encoded]}, "invalid-result"),
        )
        for target, fields, reason in cases:
            with self.subTest(reason=reason):
                fake = FakeGateway(self)

                def call(operation, model, inputs):
                    reply = fake(operation, model, inputs)
                    if operation == target:
                        reply.update(fields)
                    return reply

                result, output = self.exercise(fake, call)
                self.assertEqual(result, 1)
                self.assertEqual(output[-2:], [f"colab-job FAIL 0.000s reason={reason} operation={target}",
                                              "session-cleanup PASS 0.000s"])
                self.assertFalse(fake.active)

    def test_job_poll_timeout_reports_status_operation(self):
        fake = FakeGateway(self)

        def call(operation, model, inputs):
            reply = fake(operation, model, inputs)
            if operation == "colab.job.status":
                reply.update(state="running", log_base64="", next_offset=0, eof=False)
            return reply

        result, output = self.exercise(fake, call)
        self.assertEqual(result, 1)
        self.assertEqual(output[-2:], ["colab-job FAIL 90.000s reason=timeout operation=colab.job.status",
                                      "session-cleanup PASS 0.000s"])
        self.assertFalse(fake.active)

    def test_gateway_timeout_reports_operation_without_exception_details(self):
        fake = FakeGateway(self)

        def call(operation, model, inputs):
            if operation == "colab.job.status":
                raise TimeoutExpired([inputs["session_id"], inputs["job_id"]], 1,
                                     output=b"fixture-sensitive-log", stderr=b"fixture-sensitive-credential")
            return fake(operation, model, inputs)

        result, output = self.exercise(fake, call)
        self.assertEqual(result, 1)
        self.assertEqual(output[-2:], ["colab-job FAIL 0.000s reason=timeout operation=colab.job.status",
                                      "session-cleanup PASS 0.000s"])
        self.assertFalse(fake.active)

    def test_gateway_failure_replies_report_only_fixed_reasons(self):
        cases = (
            (1, {"status": "error", "error_code": "rate_limited"}, "", "rate_limited"),
            (1, {"status": "error", "error_code": "fixture-sensitive-code"}, "", "invalid-error-code"),
            (1, {"status": "error", "error_code": []}, "", "invalid-error-code"),
            (0, {}, "fixture-sensitive-credential", "gateway-stderr"),
            (2, "fixture-sensitive-log", "", "gateway-exit"),
            (0, "fixture-sensitive-log", "", "invalid-json"),
            (0, {"operation": "fixture-sensitive-operation"}, "", "gateway-envelope"),
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            gateway = root / "portico"
            gateway.touch(mode=0o755)
            for exit_code, body, stderr, reason in cases:
                with self.subTest(reason=reason):
                    stdout = json.dumps(body) if isinstance(body, dict) else body
                    gateway.write_text(f"#!{sys.executable} -IB\n" f"import sys\nsys.stdout.write({stdout!r})\n"
                                       f"sys.stderr.write({stderr!r})\nraise SystemExit({exit_code})\n")
                    output = []
                    result = probe.accept(lambda *request: probe.gateway(root, *request), output.append, clock=lambda: 0)
                    self.assertEqual(result, 1)
                    self.assertEqual(output, [f"session-create FAIL 0.000s reason={reason} operation=session.create"])

    def test_gateway_accepts_an_encoded_eight_mib_download(self):
        data = base64.b64encode(probe.TRANSFER[:probe.TRANSFER_BLOCK]).decode("ascii")
        result = {"data_base64": data}
        envelope = {"operation": "colab.download", "model": probe.CPU, "result": result}
        reply = CompletedProcess([], 0, json.dumps(envelope).encode("ascii"), b"")
        with TemporaryDirectory() as directory:
            root = Path(directory)
            gateway = root / "portico"
            gateway.touch(mode=0o755)
            gateway.touch()
            with patch.object(probe.subprocess, "run", return_value=reply):
                self.assertEqual(probe.gateway(root, "colab.download", probe.CPU, {}), result)
                reply.stdout = b" " * (16 * probe.MIB + 1)
                with self.assertRaisesRegex(probe.Failed, "^gateway-output-size$"):
                    probe.gateway(root, "colab.download", probe.CPU, {})

    def test_deployed_gateway_subprocess_receives_only_requested_envelope(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            gateway = root / "portico"
            gateway.touch(mode=0o755)
            gateway.write_text(f"#!{sys.executable} -IB\n" "import json, os, sys\n"
                               "assert sys.argv[1:] == []\n"
                               "assert 'PORTICO_LOCAL_TOKEN' not in os.environ\n"
                               "request = json.load(sys.stdin)\n"
                               "request['result'] = request.pop('input')\n"
                               "print(json.dumps(request))\n")
            self.assertEqual(probe.gateway(root, "session.list", probe.CPU, {"limit": 1}), {"limit": 1})
            gateway.write_text(f"#!{sys.executable} -IB\n" "import sys\nprint('fixture-secret', file=sys.stderr)\n")
            with self.assertRaises(probe.Failed) as failure:
                probe.gateway(root, "session.list", probe.CPU, {})
            self.assertNotIn("fixture-secret", str(failure.exception))
