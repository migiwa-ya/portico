from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from copy import deepcopy
from dataclasses import asdict, replace
from email.message import Message
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from socket import socketpair
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.response import addinfourl
from uuid import uuid4

from presets.jev import codec
from lanes.registration import configured_snapshot, source_snapshot
from portico.broker import Broker, Config
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.managed import load_snapshot, make_binding
from portico.managed_worker import receive, send
from portico.operation import Operation, OperationResult, OperationSeat, object_bytes, resolve
from portico.worker_exchange import WorkerAssignment, exchange_with_worker
from setup.common.shapes import SHAPES
from runtime.common.cli_entry import run_deployed
from runtime.common.limits import DEFAULT_LIMITS
from setup.linux.settings import template as linux_template
from runtime.mac.cli_entry import invoke
from runtime.mac.inference_worker import run_worker
from runtime.mac.lane_daemon import LaneDaemon
from setup.mac.lane_deployment import render
from runtime.mac.lane_gateway import build_lane_service
from setup.mac.settings import template
from setup.mac.tests import test_lane_deployment
from tests.public_http import _dial, raw_request, read_response

LANE = "jev-api"
MODEL = "jev-1.14.0"
OPERATION = "jev.ask"
SECRET = "synthetic_reflection_0123456789"
ENABLED_SETTINGS = {MODEL: {"state": "enabled", "parameters": {}}}
INPUT = {
    "state": "The door is closed. The temperature is 15 degrees Celsius.",
    "questions": {
        "door": {"type": "noul", "instructions": "Is the door closed?"},
        "temp": {"type": "choice", "criteria": {"cold": "Below 10 C", "warm": "At least 10 C"}},
        "detail": {"type": "score", "instructions": "Rate the detail",
                   "criteria": ["None", "Vague", "Partial", "Mostly specific", "Fully specific"]},
    },
}
PAYLOAD = {"operation": OPERATION, "model": MODEL, "input": INPUT}
WIRE_RESPONSE = b'''{"model":"jev-1.14.0","answers":{
 "door":{"type":"noul","noul":0.98},
 "temp":{"type":"choice","choice":"warm","confidence":0.98,"probabilities":{"cold":0.01,"warm":0.99}},
 "detail":{"type":"score","score":2.61,"confidence":0.42,
   "legend":{"0":"None","1":"Vague","2":"Partial","3":"Mostly specific","4":"Fully specific"},
   "probabilities":{"0":0.0,"1":0.04,"2":0.44,"3":0.39,"4":0.13}}},
 "usage":{"input_tokens":380,"output_tokens":61}}'''
RESPONSE = json.loads(WIRE_RESPONSE)
PROJECTED = OperationResult({
    "answers": {
        "door": {"noul": 0.98},
        "temp": {"choice": "warm", "confidence": 0.98, "probabilities": {"cold": 0.01, "warm": 0.99}},
        "detail": {"score": 2.61, "confidence": 0.42,
                   "probabilities": {"0": 0.0, "1": 0.04, "2": 0.44, "3": 0.39, "4": 0.13}},
    },
}, {"input_tokens": 380, "output_tokens": 61})


def enabled_snapshot():
    return configured_snapshot(source_snapshot(), {LANE: {"seats": ENABLED_SETTINGS}})


def assignment(snapshot, *, expires=None, output=8192):
    return WorkerAssignment(snapshot.generation, uuid4().hex, LANE, "jev", OPERATION, MODEL,
                            monotonic() + 5 if expires is None else expires, 8192, output, uuid4().hex)


class OperationTests(TestCase):
    def setUp(self):
        self.snapshot = enabled_snapshot()

    def test_resolution_rejects_unknown_operation(self):
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            resolve(self.snapshot, dict(PAYLOAD, operation="unknown.ask"))

    def test_resolution_rejects_other_shapes_and_pending_seat(self):
        for model in ("glm-5.3-flash", "claude-code", "jev-latest"):
            with self.subTest(model=model), self.assertRaisesRegex(ProviderFailure, "unknown_model"):
                resolve(self.snapshot, dict(PAYLOAD, model=model))
        with self.assertRaisesRegex(ProviderFailure, "unknown_model"):
            resolve(source_snapshot(), PAYLOAD)

    def test_resolution_rejects_oversize_and_nonobject_input(self):
        for value in ([], dict(INPUT, state="界" * 90000), dict(INPUT, state=float("inf"))):
            with self.subTest(kind=type(value)), self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(self.snapshot, dict(PAYLOAD, input=value))

    def test_ingress_revalidates_result_from_worker(self):
        for bad in (
            {"result": {"answers": {}}, "usage": RESPONSE["usage"]},
            asdict(codec.decode_response(json.dumps(RESPONSE).encode(), MODEL, INPUT)),
        ):
            with self.subTest(result=bad), ThreadPoolExecutor(1) as pool:
                entry, worker = socketpair()
                job = assignment(self.snapshot, output=30 if bad["result"]["answers"] else 8192)

                def forge():
                    with worker:
                        receive(worker, job.expires_at)
                        send(worker, {"assignment": asdict(job), "result": bad}, job.expires_at)

                done = pool.submit(forge)
                with entry, self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                    exchange_with_worker(entry, job, PAYLOAD, snapshot=self.snapshot)
                done.result(5)

    def test_synthetic_operation_registers_with_only_lane_definition_and_driver(self):
        row = dict(id="synthetic", definition="presets/synthetic.json", driver="synthetic", shape="op",
                   operations=["synthetic.echo", "synthetic.other"], binding="synthetic.echo", connector="synthetic", revision=1)
        data = dict(row, schema_version=1, endpoint="https://example.test/echo",
                    credential={"kind": "bearer", "binding": row["binding"]}, input_limit=128)
        registry = json.dumps({"schema_version": 1, "lanes": [row]}).encode()

        def register(row, definition):
            def validate_input(value):
                if value.keys() != {"message"} or type(value["message"]) is not str:
                    raise ValueError()

            def validate_result(inputs, result):
                if result.result != inputs or result.usage != {}:
                    raise ValueError()

            def complete(auth, request, model, inputs):
                return auth.exchange(request, lambda body: OperationResult(json.loads(body), {}))

            driver = type("Echo", (), {"encode": staticmethod(codec.encode), "complete": staticmethod(complete)})
            return (make_binding(row, definition, {}), {
                row["operations"][0]: Operation(16, validate_input, validate_result),
                row["operations"][1]: Operation(definition["input_limit"], validate_input, validate_result),
            }, driver,
                    [OperationSeat("echo", "enabled", "explicit-only", "upstream")])

        snapshot = load_snapshot(registry, lambda _: json.dumps(data).encode(), {"synthetic": register})
        payload = {"operation": row["operations"][1], "model": "echo", "input": {"message": "hello"}}
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            resolve(snapshot, dict(payload, operation=row["operations"][0]))
        job = replace(assignment(snapshot), lane_id="synthetic", driver="synthetic",
                      operation=row["operations"][1], seat="echo")
        with ThreadPoolExecutor(1) as pool:
            entry, worker = socketpair()
            key, bridge = socketpair()
            transport = Mock()
            transport.send.return_value = b'{"message":"hello"}'
            done = pool.submit(run_worker, worker, key, job, snapshot, image_limit=1,
                               claim=lambda _: SECRET, transport=transport)
            with bridge, entry:
                result = exchange_with_worker(entry, job, payload, snapshot=snapshot)
            done.result(5)
        self.assertEqual(result, OperationResult(payload["input"], {}))
        self.assertFalse(snapshot.catalog.models)


class JevTests(TestCase):
    def setUp(self):
        self.snapshot = enabled_snapshot()

    def run_job(self, response=RESPONSE, *, payload=PAYLOAD, status=None, slow=False):
        job = assignment(self.snapshot, expires=monotonic() + 0.1 if slow else None)
        transport = Mock()
        transport.send.return_value = json.dumps(response, ensure_ascii=False).encode()
        claim = Mock(return_value=SECRET)
        if status:
            transport.send.side_effect = ProviderFailure(ErrorCode.UPSTREAM_FAILURE, status)
        if slow:
            def expire(authorized):
                with patch("portico.contracts.monotonic", return_value=job.expires_at):
                    authorized.request.timeout()
            transport.send.side_effect = expire
        entry, worker = socketpair()
        worker_key, bridge = socketpair()
        with ThreadPoolExecutor(1) as pool, entry, bridge:
            done = pool.submit(run_worker, worker, worker_key, job, self.snapshot,
                               image_limit=1, transport=transport, claim=claim)
            try:
                return exchange_with_worker(entry, job, payload, snapshot=self.snapshot)
            finally:
                done.result(5)
                self.transport, self.claim = transport, claim

    def test_text_only_input_types_and_limits(self):
        resolve(self.snapshot, PAYLOAD)
        invalid = [
            {"type": "noul", "instructions": ""},
            {"type": "noul", "instructions": "x", "assets": {}},
            {"type": "choice", "criteria": {"a": "x"}},
            {"type": "choice", "criteria": {"a": "x", "b": 3}},
            {"type": "box", "instructions": "x"},
        ]
        for question in invalid:
            with self.subTest(question=question), self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(self.snapshot, dict(PAYLOAD, input={"state": "x", "questions": {"q": question}}))
        for inputs in (dict(INPUT, assets={}), dict(INPUT, state=""), dict(INPUT, questions={}),
                       dict(INPUT, headers={codec.LONG_CONTEXT_HEADER: "true"}),
                       dict(INPUT, questions={str(i): INPUT["questions"]["door"] for i in range(33)})):
            with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                resolve(self.snapshot, dict(PAYLOAD, input=inputs))
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            resolve(self.snapshot, dict(PAYLOAD, headers={codec.LONG_CONTEXT_HEADER: "true"}))

    def test_choice_count_bounds_through_worker(self):
        criteria = {str(i): f"Option {i}" for i in range(255)}
        question = {"type": "choice", "criteria": criteria}
        inputs = {"state": "x", "questions": {"q": question}}
        payload = dict(PAYLOAD, input=inputs)
        answer = {"choice": "0", "probabilities": dict.fromkeys(criteria, 0), "confidence": 1}
        answer["probabilities"]["0"] = 1
        response = dict(RESPONSE, answers={"q": answer})
        self.assertEqual(self.run_job(response, payload=payload).result, {"answers": {"q": answer}})

        criteria["255"] = "Another option"
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            self.run_job(response, payload=payload)
        self.claim.assert_not_called()

    def test_score_level_bounds_through_worker(self):
        for count in (1, 2, 10, 11):
            with self.subTest(count=count):
                levels = [f"Level {i}" for i in range(count)]
                question = {"type": "score", "criteria": levels, "instructions": "Rate the detail"}
                payload = dict(PAYLOAD, input={"state": "x", "questions": {"q": question}})
                probabilities = {str(i): int(i == count - 1) for i in range(count)}
                answer = {"score": count - 1, "confidence": 1, "probabilities": probabilities}
                legend = {str(i): level for i, level in enumerate(levels)}
                response = dict(RESPONSE, answers={"q": dict(answer, legend=legend)})
                if count in (1, 11):
                    with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                        self.run_job(response, payload=payload)
                    self.claim.assert_not_called()
                else:
                    self.assertEqual(self.run_job(response, payload=payload).result, {"answers": {"q": answer}})
                    response["answers"]["q"]["score"] = count - 0.5
                    with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                        self.run_job(response, payload=payload)

    def test_worker_checks_input_before_claim(self):
        with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
            self.run_job(payload=dict(PAYLOAD, input=dict(INPUT, state="")))
        self.claim.assert_not_called()
        self.transport.send.assert_not_called()

    def test_long_context_header_at_each_boundary(self):
        single = {'問"': {"type": "noul", "instructions": '答え"\n'}}
        batch = {f"問{i}": {"type": "noul", "instructions": '答え"\n' + "x" * 21000}
                 for i in range(3)}
        for threshold, questions in ((32768, single), (65536, batch)):
            for offset in (-1, 0, 1):
                with self.subTest(threshold=threshold, offset=offset):
                    state = '状態"\n'
                    padding = threshold + offset - len(object_bytes(questions)) - len(state.encode("utf-8"))
                    inputs = {"state": state + "x" * padding, "questions": questions}
                    response = dict(RESPONSE, answers={key: {"noul": 1} for key in questions})
                    self.run_job(response, payload=dict(PAYLOAD, input=inputs))
                    authorized, = self.transport.send.call_args.args
                    for request in (authorized.seal, authorized.request):
                        user_agents = [header for header in request.headers if header[0].lower() == "user-agent"]
                        self.assertEqual(user_agents, [("user-agent", "portico-jev/1")])
                    headers = dict(authorized.request.headers)
                    self.assertEqual(headers.get(codec.LONG_CONTEXT_HEADER), "true" if offset > 0 else None)

    def test_binding_rejects_unexpected_long_context_header_before_authorization(self):
        seat = self.snapshot.seats[MODEL]
        binding = self.snapshot.bindings[seat.preset.binding]
        for inputs, extra in ((INPUT, ((codec.LONG_CONTEXT_HEADER, "true"),)),
                              (dict(INPUT, state="x" * 32768), ()),
                              (dict(INPUT, state="x" * 32768), ((codec.LONG_CONTEXT_HEADER, "false"),))):
            with self.subTest(extra=extra):
                request = SealedRequest(LANE, binding.method, binding.url_for(MODEL),
                                        (*binding.headers_for(MODEL), *extra),
                                        object_bytes(codec.encode(MODEL, inputs)), 5, 8192, Deadline(monotonic() + 5))
                with self.assertRaisesRegex(ProviderFailure, "invalid_request"):
                    self.snapshot.bind_operation(seat, request, OPERATION)

    def test_types_project_with_fixed_upstream_model_and_binding(self):
        result = self.run_job()
        self.assertEqual(result, PROJECTED)
        self.claim.assert_called_once()
        authorized, = self.transport.send.call_args.args
        self.assertEqual(authorized.request.url, "https://api.typesafe.ai/v1/systemone")
        self.assertEqual(dict(authorized.request.headers)["authorization"], "Bearer " + SECRET)
        self.assertNotIn(codec.LONG_CONTEXT_HEADER, dict(authorized.request.headers))
        self.assertEqual(json.loads(authorized.request.body), {"model": MODEL, **INPUT})

    def test_actual_wire_response_projects_all_three_answers(self):
        self.assertEqual(codec.decode_response(WIRE_RESPONSE, MODEL, INPUT), PROJECTED)

    def test_score_legend_and_probabilities_require_exact_levels(self):
        score = RESPONSE["answers"]["detail"]
        legend = score["legend"]
        probabilities = score["probabilities"]
        for field, invalid in (
            ("legend", dict(legend, **{"0": "Different wording"})),
            ("legend", dict(legend, **{"0": legend["1"], "1": legend["0"]})),
            ("legend", dict(legend, **{"0": 0})),
            ("legend", list(legend.values())),
            ("probabilities", [0.0, 0.04, 0.44, 0.39, 0.13]),
            ("probabilities", dict(probabilities, **{"0": 0.026})),
            ("probabilities", dict(probabilities, **{"0": -0.01, "1": 0.05})),
            *((field, {key: value for key, value in score[field].items() if key != "4"})
              for field in ("legend", "probabilities")),
            *((field, dict(score[field], **{"5": score[field]["4"]}))
              for field in ("legend", "probabilities")),
        ):
            response = deepcopy(RESPONSE)
            response["answers"]["detail"][field] = invalid
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                codec.decode_response(json.dumps(response).encode(), MODEL, INPUT)

    def test_score_legend_and_probabilities_are_an_optional_pair(self):
        for missing in (("legend",), ("probabilities",), ("legend", "probabilities")):
            with self.subTest(missing=missing):
                response = deepcopy(RESPONSE)
                answer = response["answers"]["detail"]
                for key in missing:
                    del answer[key]
                if len(missing) == 1:
                    with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                        self.run_job(response)
                else:
                    self.assertEqual(self.run_job(response).result["answers"]["detail"],
                                     {"score": 2.61, "confidence": 0.42})

    def test_score_distribution_tolerance_uses_number_of_levels(self):
        response = deepcopy(RESPONSE)
        probabilities = response["answers"]["detail"]["probabilities"]
        probabilities["0"] = 0.024
        self.assertEqual(self.run_job(response).result["answers"]["detail"]["probabilities"], probabilities)

    def test_judge_shaped_fixture_and_choice_distribution_tolerance(self):
        fixture = Path(__file__).with_name("judge_request.json")
        inputs = json.loads(fixture.read_text(encoding="utf-8"))
        inputs["state"] = json.dumps(inputs["state"], ensure_ascii=False, separators=(",", ":"),
                                     sort_keys=True, allow_nan=False)
        payload = dict(PAYLOAD, input=inputs)
        option_id, line_id = inputs["questions"]
        options = inputs["questions"][line_id]["criteria"]
        self.assertEqual(len(options), 51)
        probabilities = dict.fromkeys(options, 0)
        first, second, *_ = options
        probabilities[first] = 0.5
        answer = {"choice": first, "confidence": 0.5, "probabilities": probabilities}
        response = dict(RESPONSE, answers={
            option_id: {"choice": "keep", "confidence": 1, "probabilities": {"keep": 1, "revise": 0, "skip": 0}},
            line_id: answer,
        })
        for total in (0.744, 0.75, 1.25, 1.256):
            with self.subTest(total=total):
                probabilities[second] = total - 0.5
                if abs(total - 1) <= 0.25:
                    self.assertEqual(self.run_job(response, payload=payload).result["answers"][line_id], answer)
                    authorized, = self.transport.send.call_args.args
                    self.assertEqual(json.loads(authorized.request.body), {"model": MODEL, **inputs})
                    self.assertNotIn(codec.LONG_CONTEXT_HEADER, dict(authorized.request.headers))
                else:
                    with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                        self.run_job(response, payload=payload)

    def test_choice_rejects_legend_and_array(self):
        response = deepcopy(RESPONSE)
        choice = response["answers"]["temp"]
        choice["legend"] = ["cold", "warm"]
        with self.assertRaises(ValueError):
            codec.decode_response(json.dumps(response).encode(), MODEL, INPUT)
        choice["probabilities"] = [0.01, 0.99]
        with self.assertRaises(ValueError):
            codec.decode_response(json.dumps(response).encode(), MODEL, INPUT)

    def test_readme_precheck_reaches_transport_with_validated_input(self):
        readme = Path(__file__).resolve().parents[1] / "README.md"
        section = readme.read_text().split("## Jev preflight checks", 1)[1]
        script = section.split("<<'PYTHON'\n", 1)[1].split("\nPYTHON\n", 1)[0]
        output = StringIO()
        requests = []

        def https_open(_handler, request):
            requests.append(request)
            response = addinfourl(BytesIO(WIRE_RESPONSE), Message(), request.full_url, 200)
            response.msg = "OK"
            return response

        with patch("getpass.getpass", return_value=SECRET), redirect_stdout(output), \
                patch("lanes.api.http_transport._tls_context"), \
                patch("lanes.api.http_transport._DeadlineHTTPSHandler.https_open", https_open):
            exec(compile(script, str(readme), "exec"), {})
        short, long = requests
        self.assertEqual(json.loads(short.data), {"model": MODEL, **INPUT})
        self.assertEqual(json.loads(long.data), {"model": MODEL, **dict(INPUT, state=INPUT["state"] + " Context." * 3700)})
        for outbound, expected in ((short, None), (long, "true")):
            self.assertEqual(outbound.full_url, "https://api.typesafe.ai/v1/systemone")
            self.assertEqual(outbound.get_method(), "POST")
            user_agents = [value for key, value in outbound.header_items() if key.lower() == "user-agent"]
            self.assertEqual(user_agents, ["portico-jev/1"])
            self.assertEqual({key.lower(): val for key, val in outbound.header_items()}.get(codec.LONG_CONTEXT_HEADER),
                             expected)
        self.assertEqual(output.getvalue(), "Jev PASS\n")

    def test_missing_and_extra_question_ids_fail(self):
        for keys in (("door", "detail"), ("door", "detail", "temp", "extra")):
            with self.subTest(keys=keys), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job(dict(RESPONSE, answers={key: RESPONSE["answers"].get(key, {}) for key in keys}))

    def test_invalid_typed_answers_fail(self):
        for key, changes in (
            ("door", {"noul": True}), ("door", {"noul": 1.1}), ("door", {"type": "score"}),
            ("temp", {"choice": "outside"}), ("temp", {"probabilities": {"cold": 1}}),
            ("temp", {"confidence": float("inf")}), ("temp", {"probabilities": {"cold": 0.5, "warm": 0.3}}),
            ("detail", {"score": float("nan")}), ("detail", {"score": -0.1}),
            ("detail", {"confidence": -1}), ("detail", {"probabilities": [1]}),
        ):
            response = deepcopy(RESPONSE)
            response["answers"][key].update(changes)
            with self.subTest(key=key, changes=changes), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job(response)

    def test_model_and_usage_are_validated(self):
        for response in (dict(RESPONSE, model="jev-latest"),
                         dict(RESPONSE, usage={"input_tokens": 1, "output_tokens": True}),
                         dict(RESPONSE, usage={"input_tokens": -1, "output_tokens": 0})):
            with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job(response)

    def test_usage_limits_follow_request_mode(self):
        for inputs, limit in ((INPUT, 65536), (dict(INPUT, state="x" * 32768), 262144)):
            payload = dict(PAYLOAD, input=inputs)
            usage = {"input_tokens": limit, "output_tokens": 65536}
            self.assertEqual(self.run_job(dict(RESPONSE, usage=usage), payload=payload).usage, usage)
            for key in usage:
                with self.subTest(input_limit=limit, key=key):
                    with self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                        self.run_job(dict(RESPONSE, usage=dict(usage, **{key: usage[key] + 1})), payload=payload)

    def test_statuses_are_fixed(self):
        for status, code in ((401, "unauthorized"), (403, "unauthorized"), (400, "invalid_request"),
                             (422, "invalid_request"), (429, "upstream_failure"), (529, "upstream_failure"),
                             (307, "upstream_failure")):
            with self.subTest(status=status), self.assertRaisesRegex(ProviderFailure, code):
                self.run_job(status=status)

    def test_reflection_is_rejected_even_in_unpublished_legend(self):
        for encoded in (
            SECRET,
            "".join(f"%{ord(char):02x}" for char in SECRET),
            "".join(f"\\u{ord(char):04x}" for char in SECRET),
            b64encode(SECRET.encode()).decode(),
            b64encode(SECRET.encode("utf-16-le")).decode(),
            "".join(chr(ord(char) + 0xFEE0) for char in SECRET),
        ):
            response = deepcopy(RESPONSE)
            response["answers"]["detail"]["legend"]["0"] = encoded
            inputs = deepcopy(INPUT)
            inputs["questions"]["detail"]["criteria"][0] = encoded
            with self.subTest(encoded=encoded), self.assertRaisesRegex(ProviderFailure, "upstream_failure"):
                self.run_job(response, payload=dict(PAYLOAD, input=inputs))

    def test_absolute_deadline_is_enforced(self):
        with self.assertRaisesRegex(ProviderFailure, ErrorCode.REQUEST_TIMEOUT.value):
            self.run_job(slow=True)

    def test_cli_through_daemon_and_worker(self):
        raw = json.dumps(RESPONSE).encode()
        for extra in (0, 1):
            with self.subTest(extra=extra):
                self.check_cli_exchange(raw, response_limit=len(raw) - extra,
                                        error="response_too_large" if extra else None)

    def test_cli_accepts_exact_input_byte_limit_through_worker(self):
        padding = 262144 - len(object_bytes(dict(INPUT, state="")))
        inputs = dict(INPUT, state="界" * (padding // 3) + "x" * (padding % 3))
        self.assertEqual(len(object_bytes(inputs)), 262144)
        authorized, data = self.check_cli_exchange(WIRE_RESPONSE, payload=dict(PAYLOAD, input=inputs))
        self.assertEqual(dict(authorized.request.headers)[codec.LONG_CONTEXT_HEADER], "true")
        self.assertEqual(authorized.request.body, object_bytes({"model": MODEL, **inputs}))
        self.assertEqual(data["result"], PROJECTED.result)

        inputs["state"] += "x"
        self.assertEqual(len(object_bytes(inputs)), 262145)
        self.check_cli_exchange(WIRE_RESPONSE, payload=dict(PAYLOAD, input=inputs),
                                error="invalid_request", dispatched=False)

    def test_cli_large_choice_result_can_use_raised_deployment_limits(self):
        option = "x" * 70000
        question = {"type": "choice", "criteria": {option: "Yes", "no": "No"}}
        inputs = {"state": "x", "questions": {"q": question}}
        payload = dict(PAYLOAD, input=inputs)
        answer = {"choice": option, "confidence": 1, "probabilities": {option: 1, "no": 0}}
        raw = object_bytes(dict(RESPONSE, answers={"q": answer}))
        self.check_cli_exchange(raw, payload=payload, error="response_too_large")
        self.check_cli_exchange(raw, payload=payload, response_limit=2**20, error="upstream_failure")
        _, data = self.check_cli_exchange(raw, payload=payload, response_limit=2**20, output_limit=2**20)
        self.assertEqual(data["result"]["answers"]["q"], answer)

    def check_cli_exchange(self, raw, *, payload=PAYLOAD, response_limit=DEFAULT_LIMITS["response_limit"],
                           output_limit=DEFAULT_LIMITS["output_limit"], error=None, dispatched=True):
        with TemporaryDirectory() as directory, ThreadPoolExecutor(2) as pool:
            base = Path(directory)
            (base / "lane-runtime.json").write_text(json.dumps({LANE: {
                "callers": {str(os.geteuid()): {"seats": [MODEL]}}, "uid": 430, "seats": ENABLED_SETTINGS,
                "maximum_seconds": 5, "response_limit": response_limit, "output_limit": output_limit,
            }}))
            entry, peer = socketpair()
            claim = Mock(return_value=SECRET)
            transport = Mock()
            transport.send.return_value = raw

            @contextmanager
            def launch(job, uid):
                self.assertEqual(uid, 430)
                supervisor, worker = socketpair()
                worker_key, bridge = socketpair()
                task = pool.submit(run_worker, worker, worker_key, job, self.snapshot,
                                   image_limit=1, claim=claim, transport=transport)
                with supervisor, bridge:
                    yield supervisor
                task.result(5)

            def validate(job):
                self.assertEqual((job.lane_id, job.operation, job.seat), (LANE, OPERATION, MODEL))

            with patch("runtime.mac.lane_daemon.caller_uid", lambda channel: os.geteuid()):
                daemon = LaneDaemon(LANE, 430, {str(os.geteuid()): {"seats": [MODEL]}}, launch=launch,
                                    validate=validate, maximum_seconds=5, snapshot=self.snapshot)
            with entry, peer, patch("runtime.mac.lane_daemon.peer_uid", side_effect=lambda channel: 0 if channel is entry_mock else os.geteuid()), \
                    patch("runtime.common.cli_entry.source_snapshot", return_value=source_snapshot()), \
                    patch("runtime.common.lane_daemon.socket") as socket_factory, \
                    patch("runtime.common.worker_auth.read_credential") as read, \
                    patch("lanes.api.http_transport.UrllibTransport.send") as upstream:
                entry_mock = Mock(wraps=entry)
                daemon_tasks = []
                entry_mock.connect = lambda _: daemon_tasks.append(pool.submit(daemon.serve_peer, peer))
                socket_factory.return_value.__enter__.return_value = entry_mock
                output = BytesIO()
                status = run_deployed(base, BytesIO(object_bytes(payload) + b"\n"), output, {}, invoke_cli=invoke)
                for daemon_task in daemon_tasks:
                    daemon_task.result(5)
                data = json.loads(output.getvalue())
                if error:
                    self.assertEqual(status, 1)
                    self.assertEqual(data, {"status": "error", "reply": None, "usage": None,
                                            "finish_reason": None, "error_code": error})
                else:
                    self.assertEqual(status, 0, output.getvalue())
                    self.assertEqual(set(data), {"operation", "model", "result", "usage"})
                    self.assertEqual((data["operation"], data["model"]), (OPERATION, MODEL))
                read.assert_not_called()
                upstream.assert_not_called()
                self.assertEqual(len(daemon_tasks), int(dispatched))
                self.assertEqual(claim.call_count, int(dispatched))
                self.assertEqual(transport.send.call_count, int(dispatched))
                authorized = transport.send.call_args.args[0] if dispatched else None
                return authorized, data

    def test_http_catalog_and_chat_exclude_enabled_operation(self):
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
            self.assertNotIn(MODEL, {row["id"] for row in models["data"]})
            body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}).encode()
            self.assertEqual(request("POST", "/v1/chat/completions", body),
                             (400, {"error": {"code": "unknown_model"}}))

    def test_template_and_review_render_operation_lane(self):
        for make_template in (lambda **kwargs: template({}, **kwargs), linux_template):
            accounts = make_template()["accounts"]
            self.assertEqual(accounts[LANE]["seats"], {MODEL: {"state": "pending-verification", "parameters": {}}})
            self.assertNotIn(LANE, make_template(enabled_only=True)["accounts"])
        settings = test_lane_deployment.LaneDeploymentTests().arguments()
        source = settings["snapshot"]
        self.assertEqual(source.seats[MODEL].state, "pending-verification")
        files, _ = render(**settings)
        self.assertNotIn(LANE, json.loads(files["lane-runtime.json"][1]))

        account = template({})["accounts"][LANE]
        account["seats"] = ENABLED_SETTINGS
        settings["accounts"][LANE] = account
        files, manifest = render(**settings)
        row, = [row for row in json.loads(files["lane-bindings.json"][1]) if row["lane"] == LANE]
        self.assertEqual(row["credential_shape"], SHAPES[None])
        self.assertIn("prefix", row)
        runtime = json.loads(files["lane-runtime.json"][1])
        self.assertEqual(runtime[LANE]["egress"], "api.typesafe.ai:443")
        self.assertEqual(configured_snapshot(source, runtime).seats[MODEL].state, "enabled")
        self.assertIn(settings["label"] + ".jev-api.plist", manifest)
