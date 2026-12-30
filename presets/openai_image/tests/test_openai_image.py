from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
from socket import socketpair
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from presets.openai_image.codec import INPUT_LIMIT, OUTPUT_LIMIT, validate_result
from portico.cli import run
from presets.openai_image.pricing import BUDGET, EDIT, GENERATE, LANE, MODEL
from lanes.registration import configured_snapshot, source_snapshot
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.managed_worker import send
from portico.operation import OperationResult
from portico.worker_exchange import WorkerAssignment, exchange_with_worker, receive_worker_request
from runtime.common.inference_worker import run_worker
from runtime.common.lane_daemon import LaneDaemon
from runtime.common.worker_process import LeaseRevocationFailed
from presets.openai_image.tools.probe_openai_image import chunk, synthetic_png

SECRET = "sk-fixture-openai-image-credential-2026"
IMAGE = synthetic_png()
BASE64 = b64encode(IMAGE).decode()
INPUT = {"prompt": "a crane", "size": "1024x1024", "quality": "low"}
USAGE = {"input_tokens": 4, "output_tokens": 50, "total_tokens": 54,
         "input_tokens_details": {"image_tokens": 0, "text_tokens": 4},
         "output_tokens_details": {"image_tokens": 50, "text_tokens": 0}}


def settings(*, images=5, dollars="5", max_n=1):
    return {"seats": {LANE: {"state": "enabled", "parameters": {"max_n": max_n}}},
            "image_budget": {"daily_images": images, "daily_usd": dollars,
                             "pricing": {"model": MODEL, "version": "fixture",
                                         "usd_per_million_tokens": {"text_input": 5, "image_input": 8, "image_output": 30},
                                         "max_output_image_tokens": {"1024x1024": {"low": 100}},
                                         "max_reference_image_tokens": 1024}}}


def with_size(size, content=b""):
    padding = size - len(IMAGE) - 12
    return IMAGE[:-12] + chunk(b"tEXt", content + b"x" * (padding - len(content))) + IMAGE[-12:]


class FakeUpstream:
    def __init__(self):
        self.calls = []
        self.usage = USAGE
        self.revised = None
        self.image = BASE64
        self.failure = None

    def send(self, authorized):
        authorized.on_send()
        self.calls.append(authorized.request)
        if self.failure:
            raise self.failure
        image = {"b64_json": self.image}
        if self.revised is not None:
            image["revised_prompt"] = self.revised
        body = {"model": MODEL, "output_format": "png", "data": [image]}
        if self.usage is not None:
            body["usage"] = self.usage
        return json.dumps(body).encode()


class ImageTests(TestCase):
    def setUp(self):
        base = TemporaryDirectory()
        self.addCleanup(base.cleanup)
        self.base = base.name
        self.now = datetime(2026, 12, 9, 23, 59, tzinfo=timezone.utc).timestamp()
        self.upstream = FakeUpstream()
        self.events = []
        self.launches = []

    def observe(self, event, **fields):
        self.events.append((event, fields))

    def deployment(self, runtime=None, *, claim=lambda _: SECRET):
        self.runtime = runtime if runtime is not None else settings()
        self.snapshot = configured_snapshot(source_snapshot(), {LANE: self.runtime})

        @contextmanager
        def launch(assignment, uid):
            self.launches.append(assignment.operation)
            parent, child = socketpair()
            key_a, key_b = socketpair()
            with parent, child, key_a, key_b:
                worker = Thread(target=run_worker, args=(child, key_a, assignment, self.snapshot),
                                kwargs={"image_limit": 1, "transport": self.upstream, "claim": claim})
                worker.start()
                try:
                    yield parent
                finally:
                    worker.join(12)
                    self.assertFalse(worker.is_alive())

        self.daemon = LaneDaemon(LANE, 440, {"501": {"seats": [LANE]}},
                                 launch=launch, validate=lambda _: None, maximum_seconds=15,
                                 peer_uid=lambda _: 501, snapshot=self.snapshot, base=self.base,
                                 runtime=self.runtime, observe=self.observe)
        self.daemon._completion.ledger.clock = lambda: self.now

    def call(self, name=GENERATE, inputs=None, *, output=OUTPUT_LIMIT, response=OUTPUT_LIMIT):
        job = WorkerAssignment(self.snapshot.generation, uuid4().hex, LANE, LANE, name, LANE,
                               monotonic() + 14, response, output, uuid4().hex)
        payload = {"operation": name, "model": LANE,
                   "input": ({} if name == BUDGET else INPUT) if inputs is None else inputs}
        entry, peer = socketpair()
        with entry, peer:
            thread = Thread(target=self.daemon.serve_peer, args=(peer,))
            thread.start()
            try:
                return exchange_with_worker(entry, job, payload, snapshot=self.snapshot, keep_request_open=True)
            finally:
                entry.close()
                thread.join(15)
                self.assertFalse(thread.is_alive())

    def test_generate_edit_and_budget_use_real_ipc(self):
        self.deployment()
        self.assertEqual(self.call(BUDGET).result["budget"]["remaining_images"], 5)
        self.assertEqual(self.launches, [])
        result = self.call()
        self.assertEqual(result.result["images"], [{"b64": BASE64, "mime_type": "image/png"}])
        self.assertEqual(result.usage["tokens"], USAGE)
        self.assertEqual(result.usage["estimated_cost_usd"], "0.001520")
        self.assertEqual(result.usage["accounting"], "settled")
        request = self.upstream.calls[-1]
        self.assertEqual((request.method, request.url), ("POST", "https://api.openai.com/v1/images/generations"))
        self.assertEqual(json.loads(request.body), {"model": MODEL, "n": 1, "output_format": "png", **INPUT})
        self.assertEqual(dict(request.headers)["authorization"], f"Bearer {SECRET}")

        self.upstream.revised = "Redraw"
        references = [with_size(5 * 1024 * 1024), with_size(3 * 1024 * 1024)]
        images = [{"mime_type": "image/png", "b64": b64encode(image).decode()} for image in references]
        result = self.call(EDIT, {**INPUT, "prompt": "界" * 2730 + "ab", "images": images})
        request = self.upstream.calls[-1]
        self.assertEqual(request.url, "https://api.openai.com/v1/images/edits")
        self.assertTrue(dict(request.headers)["content-type"].startswith("multipart/form-data; boundary="))
        self.assertEqual(request.body.count(b'name="image[]"'), 2)
        self.assertTrue(all(image in request.body for image in references))
        self.assertLessEqual(len(request.body), INPUT_LIMIT)
        self.assertEqual(result.result["images"][0]["revised_prompt"], self.upstream.revised)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_images"], 2)

    def test_input_rejections_before_launch(self):
        self.deployment()
        cases = [
            ({"mask": "hidden"}, "mask", "unsupported_field"),
            ({"private-field": "hidden"}, "input", "unsupported_field"),
            ({"url": "hidden"}, "input", "unsupported_field"),
            ({"n": 2}, "n", "above_maximum"),
            ({"size": "1024x1536"}, "size", "unsupported_value"),
            ({"quality": "high"}, "quality", "unsupported_value"),
            ({"prompt": "界" * 2731}, "prompt", "input_too_large"),
        ]
        for addition, field, reason in cases:
            with self.subTest(field=field, reason=reason), self.assertRaises(ProviderFailure) as caught:
                self.call(inputs={**INPUT, **addition})
            self.assertEqual(caught.exception.code, ErrorCode.INVALID_REQUEST)
            self.assertEqual(caught.exception.details, {"field": field, "reason": reason})
        image = {"mime_type": "image/png", "b64": b64encode(with_size(8 * 1024 * 1024 + 1)).decode()}
        with self.assertRaises(ProviderFailure) as caught:
            self.call(EDIT, {**INPUT, "images": [image]})
        self.assertEqual(caught.exception.details, {"field": "images", "reason": "input_too_large"})
        self.assertEqual(self.launches, [])

    def test_cli_preserves_fixed_error_details(self):
        self.deployment()
        stdin = BytesIO(json.dumps({"operation": GENERATE, "model": LANE, "input": {**INPUT, "n": 2}}).encode())
        stdout = BytesIO()
        self.assertEqual(run([], stdin, stdout, {}, invoke_cli=lambda payload, _: self.call(inputs=payload["input"])), 1)
        self.assertEqual(json.loads(stdout.getvalue()), {
            "status": "error", "error_code": "invalid_request", "reply": None, "usage": None, "finish_reason": None,
            "error_details": {"field": "n", "reason": "above_maximum"},
        })

    def test_ipc_limits_with_accounting_and_escaping(self):
        self.deployment()
        reply = self.call()
        limit = len(json.dumps({"result": reply.result, "usage": reply.usage},
                               ensure_ascii=False, separators=(",", ":")).encode())
        again = self.call(output=limit)
        self.assertEqual(again.result, reply.result)
        self.assertEqual(again.usage["budget"], self.call(BUDGET).result["budget"])
        with self.assertRaises(ProviderFailure) as caught:
            self.call(output=limit - 1)
        self.assertEqual(caught.exception.code, ErrorCode.RESPONSE_TOO_LARGE)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.004560")

        self.upstream.revised = "𐐀" * 3000
        with self.assertRaises(ProviderFailure) as caught:
            self.call(output=18000)
        self.assertEqual(caught.exception.code, ErrorCode.RESPONSE_TOO_LARGE)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.006080")

        with self.assertRaises(ProviderFailure) as caught:
            self.call(response=128)
        self.assertEqual(caught.exception.code, ErrorCode.OUTCOME_UNKNOWN)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.009115")

    def test_default_return_limit_accepts_exactly_sixteen_mebibytes(self):
        self.deployment()
        self.upstream.revised = ""
        reply = self.call()
        overhead = len(json.dumps({"result": reply.result, "usage": reply.usage}, separators=(",", ":")))
        self.upstream.revised = "x" * (OUTPUT_LIMIT - overhead)
        reply = self.call()
        self.assertEqual(len(json.dumps({"result": reply.result, "usage": reply.usage}, separators=(",", ":"))),
                         OUTPUT_LIMIT)
        self.upstream.revised += "x"
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.RESPONSE_TOO_LARGE)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.004560")

    def test_reflection_is_rejected_even_inside_a_png(self):
        self.deployment()
        self.upstream.image = b64encode(with_size(10000, SECRET.encode())).decode()
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.UPSTREAM_FAILURE)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.003035")

    def test_missing_usage_keeps_reservation(self):
        self.deployment()
        self.upstream.usage = None
        result = self.call()
        self.assertIsNone(result.usage["tokens"])
        self.assertEqual(result.usage["accounting"], "reserved")
        self.assertEqual(result.usage["estimated_cost_usd"], "0.003035")

    def test_missing_and_invalid_pricing_fail_closed_but_allow_query(self):
        for policy in (None, {}, {"timezone": "No/Such-Zone"}):
            with self.subTest(policy=policy):
                config = settings()
                config["image_budget"] = policy
                self.deployment(config)
                with self.assertRaises(ProviderFailure) as caught:
                    self.call()
                self.assertEqual(caught.exception.code, ErrorCode.BUDGET_UNCONFIGURED)
                self.assertIsNone(self.call(BUDGET).result["budget"]["limit_usd"])
                self.assertEqual(self.call(BUDGET).result["budget"]["timezone"], "UTC")
        self.assertEqual(self.launches, [])

    def test_uncertain_response_survives_restart_without_resend(self):
        self.deployment()
        self.upstream.failure = TimeoutError()
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.OUTCOME_UNKNOWN)
        self.deployment()
        self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.003035")
        self.assertEqual(len(self.upstream.calls), 1)

    def check_failure(self, code, images, usd, calls, **limits):
        with self.assertRaises(ProviderFailure) as caught:
            self.call(**limits)
        self.assertEqual(caught.exception.code, code)
        self.assertIsNone(caught.exception.details)
        budget = self.call(BUDGET).result["budget"]
        self.assertEqual((budget["used_images"], budget["used_usd"]), (images, usd))
        self.assertEqual(len(self.upstream.calls), calls)

    def test_claim_denied_at_exact_caps_allows_retry(self):
        def deny(_):
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)

        self.deployment(settings(images=1, dollars="0.003035"), claim=deny)
        self.check_failure(ErrorCode.CREDENTIAL_UNAVAILABLE, 0, "0.000000", 0)
        self.deployment(self.runtime)
        self.assertEqual(self.call().usage["accounting"], "settled")
        self.assertEqual(len(self.upstream.calls), 1)

    def test_deadline_expires_after_reservation_before_launch(self):
        self.deployment()
        service = self.daemon._completion
        reserve = service.reserve

        def expire(request_id, inputs, deadline):
            reserve(request_id, inputs, deadline)
            deadline.cancel()

        with patch.object(service, "reserve", expire):
            self.check_failure(ErrorCode.REQUEST_TIMEOUT, 0, "0.000000", 0)
        self.assertEqual(self.launches, [])

    def test_worker_validation_before_send(self):
        self.deployment()
        self.check_failure(ErrorCode.INVALID_REQUEST, 0, "0.000000", 0, response=OUTPUT_LIMIT + 1)
        self.assertEqual(self.launches, [GENERATE])

    def test_http_refusals(self):
        self.deployment(settings(images=6))
        for calls, status in enumerate((401, 403, 404, 429, 400, 500), 1):
            with self.subTest(status=status):
                code = ErrorCode.UNAUTHORIZED if status in (401, 403) else ErrorCode.UPSTREAM_FAILURE
                self.upstream.failure = ProviderFailure(code, status, request_sent=True)
                usd = {400: "0.003035", 500: "0.006070"}.get(status, "0.000000")
                self.check_failure(code, 0, usd, calls)

    def test_invalid_refusal_results(self):
        for status in (True, "401", 401.0, 200, 299, 600, None):
            with self.subTest(status=status), self.assertRaises(ValueError):
                validate_result(GENERATE, INPUT, OperationResult({"refused_status": status}, {}))
        for result, usage in (({"refused_status": 401, "extra": 1}, {}), ({"refused_status": 401}, {"tokens": None})):
            with self.assertRaises(ValueError):
                validate_result(GENERATE, INPUT, OperationResult(result, usage))

    def test_after_send_failures_keep_reservations(self):
        self.deployment()
        self.upstream.failure = TimeoutError()
        self.check_failure(ErrorCode.OUTCOME_UNKNOWN, 1, "0.003035", 1)
        self.upstream.failure = ConnectionResetError()
        self.check_failure(ErrorCode.OUTCOME_UNKNOWN, 2, "0.006070", 2)
        self.upstream.failure = None
        self.check_failure(ErrorCode.OUTCOME_UNKNOWN, 3, "0.009105", 3, response=128)
        self.upstream.revised = SECRET
        self.check_failure(ErrorCode.UPSTREAM_FAILURE, 4, "0.012140", 4)
        supervisor = self.daemon._supervisor
        job = WorkerAssignment(self.snapshot.generation, uuid4().hex, LANE, LANE, GENERATE, LANE,
                               monotonic() + 5, OUTPUT_LIMIT, OUTPUT_LIMIT, uuid4().hex)
        signals = []
        with self.assertRaises(ProviderFailure) as caught:
            supervisor.exchange(job, {"operation": GENERATE, "model": LANE, "input": INPUT},
                                Deadline(job.expires_at), on_mutation=lambda: signals.append(True))
        self.assertEqual(signals, [True])
        self.assertIsNone(caught.exception.request_sent)

    def test_silent_or_invalid_worker_keeps_reservation(self):
        self.deployment()

        @contextmanager
        def broken(job, uid):
            parent, child = socketpair()

            def disconnect():
                with child:
                    receive_worker_request(child, job.expires_at)
                    if malformed:
                        send(child, {"error": "credential_unavailable"}, job.expires_at)

            with parent:
                worker = Thread(target=disconnect)
                worker.start()
                yield parent
                worker.join(5)

        self.daemon._supervisor._launch = broken
        for malformed, count, usd in ((False, 1, "0.003035"), (True, 2, "0.006070")):
            self.check_failure(ErrorCode.UPSTREAM_FAILURE, count, usd, 0)

    def test_ledger_failure_preserves_original_error(self):
        self.deployment()
        self.upstream.failure = ProviderFailure(ErrorCode.UNAUTHORIZED, 401)
        ledger = self.daemon._completion.ledger
        with ledger.transaction(Deadline(monotonic() + 5)) as (db, _, _):
            db.execute("CREATE TRIGGER refuse BEFORE DELETE ON charges BEGIN SELECT RAISE(ABORT, 'busy'); END")
        self.check_failure(ErrorCode.UNAUTHORIZED, 1, "0.003035", 1)

        self.daemon._supervisor._slots[440][0].failed = True
        self.check_failure(ErrorCode.CREDENTIAL_UNAVAILABLE, 2, "0.006070", 1)

    def test_cleanup_failure_overrides_refusal(self):
        self.upstream.failure = ProviderFailure(ErrorCode.UNAUTHORIZED, 401)
        for count, error in enumerate((LeaseRevocationFailed, OSError), 1):
            self.deployment()
            launch = self.daemon._supervisor._launch

            @contextmanager
            def failed_cleanup(*args):
                with launch(*args) as channel:
                    yield channel
                raise error()

            self.daemon._supervisor._launch = failed_cleanup
            self.check_failure(ErrorCode.CREDENTIAL_UNAVAILABLE, count, f"0.{3035 * count:06d}", count)

    def test_release_only_unsettled_reservation_across_midnight(self):
        self.deployment()
        service = self.daemon._completion
        deadline = Deadline(monotonic() + 5)
        for key in ("drop", "keep", "paid"):
            service.reserve(key, INPUT, deadline)
        service.settle("paid", OperationResult({"images": [{}]}, {"tokens": USAGE}), deadline)
        self.now += 120
        service.reserve("new", INPUT, deadline)
        for _ in range(2):
            service._release("drop", deadline)
            service._release("keep", deadline, keep_cost=True)
            service._release("paid", deadline, keep_cost=True)
            service._release("paid", deadline)
        with service.ledger.transaction(deadline) as (db, _, _):
            rows = db.execute("SELECT id, day, images, micros FROM charges ORDER BY id").fetchall()
        self.assertEqual(rows, [("keep", "2026-12-09", 0, 3035), ("new", "2026-12-10", 1, 3035),
                                ("paid", "2026-12-09", 1, 1520)])

    def test_verified_launch_failure_releases_reservation(self):
        self.deployment()

        @contextmanager
        def unavailable(*_):
            raise OSError("worker did not launch")
            yield

        self.daemon._supervisor._launch = unavailable
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.CREDENTIAL_UNAVAILABLE)
        self.assertEqual(self.call(BUDGET).result["budget"]["used_images"], 0)

    def test_concurrent_reservations_exact_caps_and_warning_once(self):
        self.deployment(settings(images=3, dollars="0.009105"))
        service = self.daemon._completion

        def reserve(index):
            try:
                service.reserve(str(index), INPUT, Deadline(monotonic() + 5))
                return None
            except ProviderFailure as failure:
                return failure.code

        with ThreadPoolExecutor(max_workers=6) as pool:
            codes = list(pool.map(reserve, range(6)))
        self.assertCountEqual(codes, [None] * 3 + [ErrorCode.BUDGET_EXHAUSTED] * 3)
        budget = self.call(BUDGET).result["budget"]
        self.assertEqual((budget["remaining_images"], budget["remaining_usd"], budget["warning"]), (0, "0.000000", True))
        self.deployment(self.runtime)
        self.call(BUDGET)
        self.assertEqual([fields for event, fields in self.events if event == "image_budget_warning"], [{"lane": LANE}])

    def test_warning_is_strictly_above_eighty_percent(self):
        self.deployment(settings(images=100, dollars="0.015175"))
        service = self.daemon._completion
        for index in range(4):
            service.reserve(str(index), INPUT, Deadline(monotonic() + 3))
        self.assertFalse(self.call(BUDGET).result["budget"]["warning"])
        service.reserve("fifth", INPUT, Deadline(monotonic() + 3))
        self.assertTrue(self.call(BUDGET).result["budget"]["warning"])

    def test_reservation_day_settlement_and_clock_rollback(self):
        self.deployment()
        service = self.daemon._completion
        deadline = Deadline(monotonic() + 10)
        service.reserve("old", INPUT, deadline)
        self.now += 120
        self.assertEqual(self.call(BUDGET).result["budget"]["used_images"], 0)
        reply = OperationResult({"images": [{"b64": BASE64, "mime_type": "image/png"}]}, {"tokens": USAGE})
        with ThreadPoolExecutor(max_workers=2) as pool:
            summaries = list(pool.map(lambda _: service.settle("old", reply, deadline), range(2)))
        self.assertEqual(summaries[0], summaries[1])
        self.assertEqual(summaries[0]["budget"]["day"], "2026-12-09")
        self.assertEqual(summaries[0]["budget"]["used_usd"], "0.001520")
        self.now -= 120
        self.assertEqual(self.call(BUDGET).result["budget"]["day"], "2026-12-10")
        self.now -= 25 * 3600
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.BUDGET_LEDGER_UNAVAILABLE)

    def test_unpriced_text_output_uses_image_rate(self):
        self.deployment()
        charges = []
        for text in (0, 1):
            self.upstream.usage = {**USAGE, "output_tokens_details": {"image_tokens": 50 - text, "text_tokens": text}}
            charges.append(self.call().usage["estimated_cost_usd"])
        self.assertEqual(charges[0], charges[1])
        self.assertEqual(len(self.upstream.calls), 2)

    def test_overshoot_is_recorded_and_stops_future_days(self):
        self.deployment()
        self.upstream.usage = {**USAGE, "output_tokens": 160, "total_tokens": 164,
                               "output_tokens_details": {"image_tokens": 160, "text_tokens": 0}}
        self.assertEqual(self.call().usage["estimated_cost_usd"], "0.004820")
        self.now += 86400
        self.deployment()
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.BUDGET_EXHAUSTED)
        self.assertEqual(len(self.upstream.calls), 1)

    def test_process_death_after_reservation_and_during_settlement(self):
        self.deployment()
        code = """
import json, os, sys
from time import monotonic
from portico.contracts import Deadline
from presets.openai_image.image_budget import ImageBudgetService
service = ImageBudgetService(sys.argv[1], json.loads(sys.argv[2]), observe=lambda *args, **kwargs: None,
                             clock=lambda: float(sys.argv[3]))
deadline = Deadline(monotonic() + 10)
if sys.argv[4] == "reserve":
    service.reserve("crash", json.loads(sys.argv[5]), deadline)
    os._exit(77)
with service.ledger.transaction(deadline, settling=True) as (db, _, _):
    db.execute("UPDATE charges SET micros = 0, settled = 1 WHERE id = 'crash'")
    os._exit(77)
"""
        for phase in ("reserve", "settle"):
            proc = subprocess.run([sys.executable, "-B", "-c", code, self.base, json.dumps(self.runtime),
                                   str(self.now), phase, json.dumps(INPUT)])
            self.assertEqual(proc.returncode, 77)
            self.deployment()
            self.assertEqual(self.call(BUDGET).result["budget"]["used_usd"], "0.003035")

    def test_missing_database_after_initialization_fails_closed(self):
        self.deployment()
        self.call(BUDGET)
        self.daemon._completion.ledger.path.unlink()
        with self.assertRaises(ProviderFailure) as caught:
            self.call()
        self.assertEqual(caught.exception.code, ErrorCode.BUDGET_LEDGER_UNAVAILABLE)
        self.assertEqual(self.launches, [])
