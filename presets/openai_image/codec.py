"""Bounded OpenAI image requests and typed responses."""

from base64 import b64decode
from dataclasses import replace
from functools import partial
import re
import struct
from types import MappingProxyType
from uuid import uuid4
import zlib

from portico.plugins import LanePlugin, RuntimeConfig
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields, make_binding
from portico.managed_worker import decode
from portico.operation import Operation, OperationResult, OperationSeat, object_bytes

from .pricing import BUDGET, EDIT, GENERATE, LANE, MODEL, load_image_budget, valid_quality, valid_size

MIB = 1024 * 1024
INPUT_LIMIT = 12 * MIB
OUTPUT_LIMIT = 16 * MIB
REFERENCE_LIMIT = 8 * MIB
PNG = b"\x89PNG\r\n\x1a\n"
GENERATION_URL = "https://api.openai.com/v1/images/generations"
EDIT_URL = "https://api.openai.com/v1/images/edits"
MULTIPART = "multipart/form-data; boundary="
INPUT_FIELDS = {
    "input", "prompt", "size", "quality", "n", "background", "output_format", "images", "mask",
}
INPUT_REASONS = {"required", "unsupported_field", "unsupported_value", "above_maximum", "input_too_large"}


def invalid(field, reason):
    raise ProviderFailure(ErrorCode.INVALID_REQUEST, details={"field": field, "reason": reason})


def decode_png(text, limit):
    if type(text) is not str:
        raise ValueError("invalid base64")
    if len(text) > 4 * ((limit + 2) // 3):
        raise OverflowError("image too large")
    image = b64decode(text, validate=True)
    if len(image) > limit:
        raise OverflowError("image too large")
    if not image.startswith(PNG):
        raise ValueError("invalid PNG")
    offset = len(PNG)
    dimensions = None
    has_data = False
    while offset + 12 <= len(image):
        length, kind = struct.unpack_from(">I4s", image, offset)
        end = offset + 12 + length
        if end > len(image):
            break
        checksum, = struct.unpack_from(">I", image, end - 4)
        if zlib.crc32(memoryview(image)[offset + 4:end - 4]) != checksum:
            break
        if dimensions is None:
            if kind != b"IHDR" or length != 13:
                break
            dimensions = struct.unpack_from(">II", image, offset + 8)
            if not all(0 < side < 2**31 for side in dimensions):
                break
        if kind == b"IDAT":
            has_data = True
        if kind == b"IEND" and length == 0 and has_data and end == len(image):
            return image, dimensions
        offset = end
    raise ValueError("invalid PNG")


def references(inputs):
    images = inputs.get("images")
    if type(images) is not list or not 1 <= len(images) <= 2:
        invalid("images", "unsupported_value")
    decoded = []
    remaining = REFERENCE_LIMIT
    for row in images:
        if type(row) is not dict or row.keys() != {"b64", "mime_type"} or row["mime_type"] != "image/png":
            invalid("images", "unsupported_value")
        try:
            image, (width, height) = decode_png(row["b64"], remaining)
        except OverflowError:
            invalid("images", "input_too_large")
        except ValueError:
            invalid("images", "unsupported_value")
        if width > 4096 or height > 4096:
            invalid("images", "unsupported_value")
        decoded.append(image)
        remaining -= len(image)
    return decoded


def validate_input(operation, inputs, parameters):
    if operation == BUDGET:
        if inputs:
            invalid("input", "unsupported_field")
        return
    if "mask" in inputs:
        invalid("mask", "unsupported_field")
    allowed = {"prompt", "size", "quality", "n", "background", "output_format"}
    required = ["prompt", "size", "quality"]
    if operation == EDIT:
        allowed.add("images")
        required.append("images")
    if inputs.keys() - allowed:
        invalid("input", "unsupported_field")
    for key in required:
        if key not in inputs:
            invalid(key, "required")
    prompt = inputs["prompt"]
    if type(prompt) is not str or not prompt.strip():
        invalid("prompt", "unsupported_value")
    if len(prompt.encode("utf-8")) > 8192:
        invalid("prompt", "input_too_large")
    if not valid_size(inputs["size"]):
        invalid("size", "unsupported_value")
    if not valid_quality(inputs["quality"]):
        invalid("quality", "unsupported_value")
    n = inputs.get("n", 1)
    if type(n) is not int or n < 1:
        invalid("n", "unsupported_value")
    if n > parameters.get("max_n", 1):
        invalid("n", "above_maximum")
    if inputs.get("output_format", "png") != "png":
        invalid("output_format", "unsupported_value")
    if inputs.get("background", "auto") not in ("auto", "opaque", "transparent"):
        invalid("background", "unsupported_value")
    if operation == EDIT:
        references(inputs)


def validate_parameters(value):
    fields(value, (), ("max_n",))
    n = value.get("max_n", 1)
    if type(n) is not int or not 1 <= n < 2**31:
        raise ValueError("invalid image seat maximum")


def request_parts(operation, inputs):
    values = {"model": MODEL, **{key: value for key, value in inputs.items() if key != "images"}}
    values.setdefault("n", 1)
    values.setdefault("output_format", "png")
    if operation == GENERATE:
        return "application/json", object_bytes(values)
    images = references(inputs)
    boundary = uuid4().hex
    while any(boundary.encode() in image for image in images) or boundary in values["prompt"]:
        boundary = uuid4().hex
    parts = []
    for key, value in values.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode())
    for index, image in enumerate(images, 1):
        parts.extend((f'--{boundary}\r\nContent-Disposition: form-data; name="image[]"; '
                      f'filename="reference-{index}.png"\r\nContent-Type: image/png\r\n\r\n'.encode(),
                      image, b"\r\n"))
    parts.append(f"--{boundary}--\r\n".encode())
    return MULTIPART + boundary, b"".join(parts)


def validate_request(operation, headers, body, model):
    if len(body) > INPUT_LIMIT or model != MODEL or len(headers) != 1 or headers[0][0] != "content-type":
        raise ValueError("invalid image request")
    content_type = headers[0][1]
    if operation == GENERATE and content_type == "application/json":
        if decode(body)["model"] == model:
            return
    if operation == EDIT and re.fullmatch(MULTIPART + r"[0-9a-f]{32}", content_type):
        boundary = content_type[len(MULTIPART):]
        prefix = f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n--{boundary}\r\n'
        if body.startswith(prefix.encode()) and body.endswith(f"--{boundary}--\r\n".encode()):
            return
    raise ValueError("invalid image request")


def validated_tokens(tokens, *, project=False):
    if tokens is None:
        return None
    keys = ("input_tokens", "output_tokens", "total_tokens", "input_tokens_details", "output_tokens_details")
    detail_keys = ("image_tokens", "text_tokens")

    def pick(value, names):
        return {name: value[name] for name in names} if project else fields(value, names)

    tokens = pick(tokens, keys)
    incoming = pick(tokens["input_tokens_details"], detail_keys)
    outgoing = pick(tokens["output_tokens_details"], detail_keys)
    totals = [tokens[key] for key in keys[:3]]
    if (any(type(n) is not int or not 0 <= n < 2**31 for n in (*totals, *incoming.values(), *outgoing.values()))
            or totals != [sum(incoming.values()), sum(outgoing.values()), sum(totals[:2])]):
        raise ValueError("invalid image tokens")
    return {**tokens, "input_tokens_details": incoming, "output_tokens_details": outgoing}


def valid_refusal(status):
    return type(status) is int and 300 <= status <= 599


def validate_result(operation, inputs, reply):
    if operation == BUDGET:
        fields(reply.result, ("budget",))
        validate_budget(reply.result["budget"])
        fields(reply.usage, ())
        return
    if reply.result.keys() == {"refused_status"}:
        if not valid_refusal(reply.result["refused_status"]):
            raise ValueError("invalid image refusal status")
        fields(reply.usage, ())
        return
    if reply.result.keys() == {"overflow_images"}:
        count = reply.result["overflow_images"]
        if type(count) is not int or not 1 <= count <= inputs.get("n", 1):
            raise ValueError("invalid overflow image count")
        fields(reply.usage, ("tokens",))
    else:
        rows = fields(reply.result, ("images",))["images"]
        if type(rows) is not list or not 1 <= len(rows) <= inputs.get("n", 1):
            raise ValueError("invalid image count")
        for row in rows:
            fields(row, ("b64", "mime_type"), ("revised_prompt",))
            if row["mime_type"] != "image/png" or ("revised_prompt" in row and type(row["revised_prompt"]) is not str):
                raise ValueError("invalid result image")
            decode_png(row["b64"], OUTPUT_LIMIT)
        if reply.usage.keys() != {"tokens"}:
            fields(reply.usage, ("tokens", "estimated_cost_usd", "accounting", "price_table_version", "budget"))
            if reply.usage["accounting"] not in ("settled", "reserved"):
                raise ValueError("invalid accounting state")
            validate_budget(reply.usage["budget"])
    validated_tokens(reply.usage["tokens"])


def validate_budget(value):
    fields(value, ("day", "timezone", "used_usd", "limit_usd", "used_images", "limit_images",
                   "remaining_usd", "remaining_images", "warning"))
    for key in ("used_usd", "limit_usd", "remaining_usd"):
        amount = value[key]
        if amount is not None and (type(amount) is not str or not re.fullmatch(r"[0-9]+\.[0-9]{6}", amount)):
            raise ValueError("invalid budget amount")
    for key in ("used_images", "limit_images", "remaining_images"):
        count = value[key]
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError("invalid budget count")
    if (type(value["day"]) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value["day"])
            or type(value["timezone"]) is not str or type(value["warning"]) is not bool):
        raise ValueError("invalid budget metadata")


def decode_response(body, inputs):
    raw = decode(body)
    if raw["model"] != MODEL or raw.get("output_format", "png") != "png":
        raise ValueError("invalid upstream image model or format")
    images = []
    for item in raw["data"]:
        row = {"b64": item["b64_json"], "mime_type": "image/png"}
        if "revised_prompt" in item:
            row["revised_prompt"] = item["revised_prompt"]
        images.append(row)
    return OperationResult({"images": images}, {"tokens": validated_tokens(raw.get("usage"), project=True)})


def complete(auth, request, assignment, inputs):
    def decoder(body):
        reply = decode_response(body, inputs)
        validate_result(assignment.operation, inputs, reply)
        return reply

    try:
        reply = auth.exchange(request, decoder, mutation=True)
    except ProviderFailure as failure:
        if not valid_refusal(failure.status):
            raise
        return OperationResult({"refused_status": failure.status}, {})
    # Retain validated usage if the result cannot fit in the worker frame.
    from portico.worker_exchange import operation_result_fits

    if not operation_result_fits(reply, assignment, OUTPUT_LIMIT):
        return OperationResult({"overflow_images": len(reply.result["images"])}, reply.usage)
    return reply


class ImageCodec:
    parameters_template = {"max_n": 1}
    validate_parameters = staticmethod(validate_parameters)
    request_parts = staticmethod(request_parts)
    complete = staticmethod(complete)


def register(row, definition):
    fields(definition, ("schema_version", "id", "shape", "operations", "driver",
                        "endpoint", "credential", "seats"))
    binding = make_binding(row, definition, {}, model_in_body=False)
    seat = OperationSeat(LANE, "pending-verification", "explicit-only", MODEL)
    if (definition["seats"] != [vars(seat)] or binding.url != GENERATION_URL
            or binding.auth_kind != "bearer" or row["connector"] != "custom.openai"):
        raise ValueError("invalid OpenAI image definition")
    operations = {
        name: Operation(INPUT_LIMIT if name != BUDGET else 1024, partial(validate_input, name),
                        partial(validate_result, name), mutation=name != BUDGET,
                        staged_mutation=name != BUDGET, response_limit_bytes=OUTPUT_LIMIT,
                        output_limit_bytes=OUTPUT_LIMIT, input_error_details=(INPUT_FIELDS, INPUT_REASONS))
        for name in (GENERATE, EDIT, BUDGET)
    }
    routes = MappingProxyType({GENERATE: ("POST", GENERATION_URL), EDIT: ("POST", EDIT_URL)})
    return replace(binding, operation_targets=routes, operation_request_validator=validate_request), operations, ImageCodec, [seat]


def configure_runtime(snapshot, runtime):
    if LANE not in runtime:
        return None
    settings = runtime[LANE].get("image_budget")
    try:
        budget = load_image_budget(settings)
    except ValueError:
        budget = None
    return RuntimeConfig(generation_fields={"image_budget": settings}, extension=budget)


PLUGIN = LanePlugin(LANE, {LANE: register}, configure_runtime=configure_runtime,
                    extension_setting_prefixes=("image_budget.",))
