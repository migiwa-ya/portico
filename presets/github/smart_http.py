"""Fixed read-only Git smart HTTP and protocol-v2 packet framing."""

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from dataclasses import replace
from functools import partial
import re
from types import MappingProxyType

from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields, make_binding, positive
from portico.managed_worker import MAX_RESULT_FRAME
from portico.operation import Operation, OperationResult, object_bytes

from .inputs import ERROR_DETAILS, require_repository

ADVERTISE = "git.advertise"
UPLOAD_PACK = "git.upload_pack"
OPERATIONS = (ADVERTISE, UPLOAD_PACK)
ORIGIN = "https://github.com"
PACKET_HEADER = re.compile(rb"[0-9a-fA-F]{4}")
VERSION = b"version 2"
SERVICE = b"# service=git-upload-pack"
REQUEST_BYTES = 4 * 1024 * 1024


def packets(data):
    view = memoryview(data)
    position = 0
    while position < len(data):
        header = data[position:position + 4]
        if PACKET_HEADER.fullmatch(header) is None:
            raise ValueError("invalid packet header")
        size = int(header, 16)
        if size in (0, 1, 2):
            yield size
            position += 4
        else:
            if not 4 <= size <= 65520 or position + size > len(data):
                raise ValueError("invalid packet length")
            yield view[position + 4:position + size]
            position += size


def request_data(value):
    if type(value) is not str or len(value) > 4 * ((REQUEST_BYTES + 2) // 3):
        raise ValueError("invalid upload-pack request size")
    data = b64decode(value, validate=True)
    if len(data) > REQUEST_BYTES:
        raise ValueError("invalid upload-pack request size")
    stream = iter(packets(data))
    command = next(stream, None)
    if not isinstance(command, memoryview) or bytes(command).removesuffix(b"\n") not in (
            b"command=ls-refs", b"command=fetch"):
        raise ValueError("unsupported upload-pack command")
    arguments = False
    for packet in stream:
        if packet == 0 and arguments and next(stream, None) is None:
            return data
        if packet == 1 and not arguments:
            arguments = True
            continue
        if not isinstance(packet, memoryview) or not packet:
            raise ValueError("invalid request packet")
        if bytes(packet).startswith(b"command="):
            raise ValueError("duplicate upload-pack command")
    raise ValueError("missing request flush")


def validate_input(value, scope, *, name):
    fields(value, ("owner", "repo") if name == ADVERTISE else ("owner", "repo", "request"))
    require_repository(value, scope)
    if name == UPLOAD_PACK:
        try:
            request_data(value["request"])
        except Base64Error:
            raise ValueError("invalid request encoding") from None


def plan(name, inputs):
    root = ORIGIN + "/{owner}/{repo}.git".format_map(inputs)
    if name == ADVERTISE:
        return "GET", root + "/info/refs?service=git-upload-pack", None
    return "POST", root + "/git-upload-pack", request_data(inputs["request"])


def response_body(name, body):
    stream = iter(packets(body))
    if name == ADVERTISE:
        first = next(stream, None)
        if isinstance(first, memoryview) and bytes(first).removesuffix(b"\n") == SERVICE:
            if next(stream, None) != 0:
                raise ValueError("invalid service announcement")
            first = next(stream, None)
        if not isinstance(first, memoryview) or bytes(first).removesuffix(b"\n") != VERSION:
            raise ProviderFailure(ErrorCode.PROTOCOL_UNSUPPORTED)
    last = None
    for packet in stream:
        last = packet
    if last != 0:
        raise ValueError("missing response flush")
    return body


def project(name, body, limit):
    body = response_body(name, body)
    if 4 * ((len(body) + 2) // 3) + len(object_bytes({"result": {"body": ""}, "usage": {}})) > limit:
        raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
    return OperationResult({"body": b64encode(body).decode("ascii")}, {})


def validate_result(_inputs, result):
    fields(result.result, ("body",))
    fields(result.usage, ())
    # The worker parses the original packets. Check Base64 syntax at each IPC boundary
    # without allocating and decoding a second copy of the pack.
    body = result.result["body"]
    if type(body) is not str or not body or len(body) % 4 or not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", body):
        raise ValueError("invalid Git response")


def register(row, definition):
    config = fields(definition["smart_http"], ("endpoint", "basic_username", "limits"))
    if config["endpoint"] != ORIGIN + "/" or not re.fullmatch(r"[A-Za-z0-9-]+", config["basic_username"]):
        raise ValueError("invalid smart HTTP binding")
    headers = {
        "accept": "application/x-git-upload-pack-result",
        "git-protocol": "version=2",
    }
    binding = make_binding(row, {**definition, "endpoint": config["endpoint"]}, headers,
                           model_in_body=False, dynamic_requests=True)
    binding = replace(binding, auth_kind="basic", basic_username=config["basic_username"],
                      fixed_headers=(("content-type", "application/x-git-upload-pack-request"),
                                     *headers.items()),
                      method_headers=MappingProxyType({"GET": (("git-protocol", "version=2"),)}))
    contracts = {}
    for name, entry in fields(config["limits"], OPERATIONS).items():
        fields(entry, ("response_bytes", "result_bytes"))
        response, output = positive(entry["response_bytes"]), positive(entry["result_bytes"])
        if output > MAX_RESULT_FRAME - 4096 or 4 * ((response + 2) // 3) + 128 > output:
            raise ValueError("invalid smart HTTP limits")
        contracts["github." + name] = Operation(
            positive(definition["input_bytes"][name]), partial(validate_input, name=name), validate_result,
            response_limit_bytes=response, output_limit_bytes=output, binary_response=True, error_details=ERROR_DETAILS)
    return binding, contracts
