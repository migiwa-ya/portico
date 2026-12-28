"""Test-only operation that acquires an upstream connection and reads it."""

import json

from lanes.plugins import OAUTH
from portico.plugins import LanePlugin, build_drivers
from lanes.registration import configured_snapshot
from portico.managed import fields, load_snapshot, make_binding
from portico.operation import Operation, OperationResult, OperationSeat
from portico.public import read_json

LANE = "fixture-oauth"
SEAT = "fixture-oauth-seat"
OP = LANE + ".read"
TOKEN_URL = "https://oauth.fixture.invalid/token"
MCP_URL = "https://service.fixture.invalid/mcp"
DATA_URL = "https://one.two.prod.fixture.invalid/files/result"
HEADER = "x-fixture-proxy-token"
PROJECT = "x-fixture-project"
SCOPE = "https://fixture.invalid/scope"


class Codec:
    @staticmethod
    def encode(_model, inputs):
        return inputs

    @staticmethod
    def complete(auth, request, _model, _inputs):
        origin = auth.acquire_origin(request, object_path=("connection",), url_key="url",
                                     header_fields={HEADER: "token"})
        return auth.exchange_origin(origin, "GET", lambda body: OperationResult(read_json(body), {}))


def validate_result(_inputs, reply):
    fields(reply.result, ("value",))
    fields(reply.usage, ())


def snapshot(*, configured=True):
    row = {"id": LANE, "binding": LANE + ".binding", "connector": LANE + ".connector",
           "definition": "presets/fixture-oauth.json", "driver": LANE, "revision": 1,
           "shape": "op", "operations": [OP]}
    definition = {key: row[key] for key in ("id", "shape", "driver", "operations")}
    definition.update(schema_version=1, endpoint=MCP_URL, credential={
        "binding": row["binding"], "kind": "oauth-refresh", "auth": "bearer",
        "scope": SCOPE, "token_endpoint": TOKEN_URL, "additional_header": PROJECT,
    }, dynamic_origin={
        "scheme": "https", "labels": 2, "suffix": "prod.fixture.invalid", "port": 443,
        "path_prefixes": ["/api/contents/", "/files/"], "methods": ["GET"], "headers": [HEADER],
    })

    def register(row, definition):
        return (make_binding(row, definition, {}, model_in_body=False),
                {OP: Operation(4096, lambda value: fields(value, ()), validate_result)},
                Codec, [OperationSeat(SEAT, "enabled", "explicit-only", SEAT)])

    drivers = build_drivers((OAUTH, LanePlugin("fixture", {LANE: register})))
    source = load_snapshot(json.dumps({"schema_version": 1, "lanes": [row]}).encode(),
                           lambda _: json.dumps(definition).encode(), drivers)
    if configured:
        return configured_snapshot(source, {LANE: {"credential_headers": {PROJECT: "reviewed-project"}}})
    return source
