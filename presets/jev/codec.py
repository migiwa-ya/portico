"""Jev's bounded text-only System One operation."""

from dataclasses import replace
from functools import partial
import json

from portico.plugins import LanePlugin
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields, identifier, make_binding, positive, validate_empty_parameters
from portico.managed_worker import decode
from portico.operation import Operation, OperationResult, OperationSeat


USER_AGENT = "portico-jev/1"
LONG_CONTEXT_HEADER = "typesafe-danger-zone-long-context"
STANDARD_TOKEN_LIMIT = 65536
LONG_INPUT_TOKEN_LIMIT = 262144


def _text(value):
    if type(value) is not str or not value.strip():
        raise ValueError("expected nonempty text")


def validate_input(value, _parameters=None, *, question_limit, choice_limit):
    fields(value, ("state", "questions"))
    _text(value["state"])
    questions = value["questions"]
    if type(questions) is not dict or not 1 <= len(questions) <= question_limit:
        raise ValueError("invalid questions")
    for key, question in questions.items():
        _text(key)
        fields(question, ("type",), ("criteria", "instructions"))
        kind = question["type"]
        if kind == "noul":
            fields(question, ("type", "instructions"))
        elif kind == "choice":
            fields(question, ("type", "criteria"), ("instructions",))
            criteria = question["criteria"]
            if type(criteria) is not dict or not 2 <= len(criteria) <= choice_limit:
                raise ValueError("invalid choice criteria")
            for option, criterion in criteria.items():
                _text(option)
                _text(criterion)
        elif kind == "score":
            fields(question, ("type", "instructions", "criteria"))
            criteria = question["criteria"]
            if type(criteria) is not list or not 2 <= len(criteria) <= 10:
                raise ValueError("expected 2 to 10 score criteria")
            for level in criteria:
                _text(level)
        else:
            raise ValueError("invalid question type")
        if "instructions" in question:
            _text(question["instructions"])


def _number(value, maximum=1):
    if type(value) not in (float, int) or not 0 <= value <= maximum:
        raise ValueError("invalid answer number")


def _distribution(values):
    for value in values:
        _number(value)
    if abs(sum(values) - 1.0) > max(0.001, 0.005 * len(values)):
        raise ValueError("invalid probability distribution")


def _score_keys(question):
    return tuple(str(level) for level in range(len(question["criteria"])))


def long_context(inputs):
    def size(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                              sort_keys=True, allow_nan=False).encode("utf-8"))

    state_bytes = len(inputs["state"].encode("utf-8"))
    questions = inputs["questions"]
    return (state_bytes + max(size({key: question}) for key, question in questions.items()) > 32768
            or state_bytes + size(questions) > 65536)


def request_headers(inputs):
    return ((LONG_CONTEXT_HEADER, "true"),) if long_context(inputs) else ()


def _validate_request(_operation, headers, body, _model, *, fixed_headers):
    if headers != (*fixed_headers, *request_headers(decode(body))):
        raise ValueError("unexpected Jev headers")


def validate_result(inputs, result):
    questions = inputs["questions"]
    answers = fields(result.result, ("answers",))["answers"]
    fields(answers, questions)
    for key, question in questions.items():
        answer = answers[key]
        kind = question["type"]
        if kind == "noul":
            fields(answer, ("noul",))
            _number(answer["noul"])
        elif kind == "choice":
            fields(answer, ("choice", "probabilities", "confidence"))
            options = question["criteria"]
            if type(answer["choice"]) is not str or answer["choice"] not in options:
                raise ValueError("unregistered choice")
            probabilities = fields(answer["probabilities"], options)
            _distribution(probabilities.values())
            _number(answer["confidence"])
        else:
            fields(answer, ("score", "confidence"), ("probabilities",))
            _number(answer["score"], len(question["criteria"]) - 1)
            _number(answer["confidence"])
            if "probabilities" in answer:
                probabilities = fields(answer["probabilities"], _score_keys(question))
                _distribution(probabilities.values())
    usage = fields(result.usage, ("input_tokens", "output_tokens"))
    input_limit = LONG_INPUT_TOKEN_LIMIT if long_context(inputs) else STANDARD_TOKEN_LIMIT
    for name, limit in (("input_tokens", input_limit), ("output_tokens", STANDARD_TOKEN_LIMIT)):
        if type(usage[name]) is not int or not 0 <= usage[name] <= limit:
            raise ValueError("invalid token usage")


def encode(model, inputs):
    return {"model": model, **inputs}


def decode_response(body, model, inputs):
    raw = fields(decode(body.decode("utf-8")), ("model", "answers", "usage"))
    if raw["model"] != model:
        raise ValueError("unexpected upstream model")
    answers = fields(raw["answers"], inputs["questions"])
    projected = {}
    for key, answer in answers.items():
        question = inputs["questions"][key]
        kind = question["type"]
        fields(answer, (kind,), ("type", "probabilities", "legend", "confidence"))
        if answer.get("type", kind) != kind:
            raise ValueError("unexpected answer type")
        answer = {name: value for name, value in answer.items() if name != "type"}
        if kind == "score":
            fields(answer, ("score", "confidence"), ("legend", "probabilities"))
            if ("legend" in answer) != ("probabilities" in answer):
                raise ValueError("score legend and probabilities must arrive together")
            if "legend" in answer:
                levels = _score_keys(question)
                legend = fields(answer.pop("legend"), levels)
                if [legend[level] for level in levels] != question["criteria"]:
                    raise ValueError("score legend does not match criteria")
        projected[key] = answer
    result = OperationResult({"answers": projected}, raw["usage"])
    validate_result(inputs, result)
    return result


def complete(auth, request, model, inputs):
    try:
        return auth.exchange(request, partial(decode_response, model=model, inputs=inputs))
    except ProviderFailure as failure:
        if failure.status in (400, 422):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
        if failure.status in (401, 403):
            raise ProviderFailure(ErrorCode.UNAUTHORIZED) from None
        raise


def register(row, definition):
    fields(definition, ("schema_version", "id", "shape", "operations", "driver",
                        "endpoint", "credential", "limits", "seats"))
    limits = fields(definition["limits"], ("input_bytes", "questions", "choices"))
    operation = Operation(
        positive(limits["input_bytes"]),
        partial(validate_input, question_limit=positive(limits["questions"]),
                choice_limit=positive(limits["choices"])),
        validate_result,
    )
    binding = make_binding(row, definition, {"user-agent": USER_AGENT})
    if binding.auth_kind != "bearer":
        raise ValueError("expected bearer credential")
    binding = replace(binding, operation_request_validator=partial(_validate_request, fixed_headers=binding.fixed_headers))
    seats = []
    for raw in definition["seats"]:
        fields(raw, ("id", "state", "selection", "upstream_model"))
        identifier(raw["id"])
        identifier(raw["upstream_model"])
        seats.append(OperationSeat(**raw))
    if not seats:
        raise ValueError("expected a seat")
    # The driver exposes the encoder and worker completion together.
    return binding, {"jev.ask": operation}, JevCodec, seats


class JevCodec:
    parameters_template = {}
    validate_parameters = staticmethod(validate_empty_parameters)
    encode = staticmethod(encode)
    request_headers = staticmethod(request_headers)
    complete = staticmethod(complete)


def describe_allowed(preset, name, contract):
    if name == "jev.ask":
        return dict(contract.validate_input.keywords)
    return None


PLUGIN = LanePlugin("jev", {"jev": register}, describe_allowed=describe_allowed)
