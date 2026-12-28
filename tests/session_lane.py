"""Fake session driver and subprocess worker. The fake upstream is a fixture file."""

import json
import os
from pathlib import Path
import socket
import sys
from time import sleep

from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields, load_snapshot, make_binding
from portico.operation import Operation, OperationResult, OperationSeat
from portico.operation import ID, matching
from portico.worker_exchange import WorkerAssignment
from runtime.common.inference_worker import run_worker

LANE = "fixture-session"
SEAT = "fixture-seat"
OTHER_SEAT = "fixture-other"
ROLES = {role: LANE + ".worker-" + role for role in ("create", "status", "delete", "reconcile")}
USE = LANE + ".use"
WORKER_USE = LANE + ".worker-use"


def _public(value):
    fields(value, ("session_id", "text"))
    if type(value["text"]) is not str:
        raise ValueError("invalid fixture input")


def _context(value):
    fields(value, ("session_id", "client_request_id", "max_age_s", "idle_timeout_s",
                   "reference", "allow_create"))
    if not matching(ID, value["session_id"]):
        raise ValueError("invalid fixture session ID")


def _use(value):
    fields(value, ("session", "input"))
    _context(value["session"])
    _public(value["input"])


def _done(_inputs, reply):
    fields(reply.usage, ())


def _used(inputs, reply):
    _done(inputs, reply)
    if reply.result != {"echo": inputs.get("input", inputs)["text"]}:
        raise ValueError("invalid use result")


def snapshot(states=None):
    states = {} if states is None else states
    names = [*ROLES.values(), USE, WORKER_USE]
    roles = {**ROLES, "uses": {USE: WORKER_USE}}
    row = {"id": LANE, "definition": "presets/fixture-session.json", "driver": LANE, "revision": 1,
           "shape": "op", "operations": names, "sessions": roles}
    definition = {key: row[key] for key in ("id", "shape", "driver", "operations", "sessions")}
    definition["schema_version"] = 1
    row.update(binding=LANE + ".binding", connector=LANE + ".connector")
    definition.update(endpoint="https://fixture.invalid/op",
                      credential={"binding": row["binding"], "kind": "bearer"})
    return load_snapshot(json.dumps({"schema_version": 1, "lanes": [row]}).encode(),
                         lambda _: json.dumps(definition).encode(),
                         {LANE: lambda row, definition: _register(row, definition, states)})


def _register(row, definition, states):
    contracts = {name: Operation(4096, _context, _done, mutation=role in {"create", "delete"})
                 for role, name in ROLES.items()}
    contracts[USE] = Operation(4096, _public, _used)
    contracts[WORKER_USE] = Operation(8192, _use, _used)
    return make_binding(row, definition, {}), contracts, Codec, [
        OperationSeat(name, states.get(name, "enabled"), "explicit-only", name)
        for name in (SEAT, OTHER_SEAT) if name not in states or states[name] is not None]


class Codec:
    @staticmethod
    def validate_reference(session_id, value, _parameters):
        if value != "fixture/account/resources/" + session_id:
            raise ValueError("foreign resource")

    @staticmethod
    def encode(model, inputs):
        return {"model": model, **inputs}

    @staticmethod
    def complete(auth, request, _model, inputs):
        return auth.upstream(request.binding.operation, inputs)


class Upstream:
    def __init__(self, _channel, _assignment, _snapshot, **_options):
        self.path = Path(sys.argv[3])

    def upstream(self, operation, inputs):
        state = json.loads(self.path.read_text())
        session = inputs.get("session", inputs)
        session_id = session["session_id"]
        key = session["client_request_id"]
        resources = state["resources"]
        state["calls"].append([operation, session_id, key, session["allow_create"]])
        reference = "fixture/account/resources/" + session_id
        mode = state.get("mode")
        reply = {}
        if operation == ROLES["create"]:
            if mode == "collision":
                resources[session_id] = "somebody-else"
            elif mode not in ("absent", "delayed"):
                resources[session_id] = key
            if mode == "delayed":
                state["pending"] = [session_id, key]
            reply = {"reference": reference if mode != "bad-reference" else "foreign/reference"}
        elif operation in (ROLES["reconcile"], ROLES["status"]):
            if resources.get(session_id) == key:
                reply = {"presence": "present", "reference": reference}
            elif session_id in resources or state.get("pending"):
                reply = {"presence": "unknown"}
            else:
                reply = {"presence": "absent"}
            reply["observed_ids"] = list(resources)
        elif operation == ROLES["delete"]:
            state["deletions"].append("child")
            try:
                if state.get("fail_child"):
                    raise RuntimeError("fake child failure")
            except RuntimeError:
                pass
            state["deletions"].append("parent")
            if not state.get("fail_parent") and resources.get(session_id) == key:
                del resources[session_id]
        else:
            reply = {"echo": inputs["input"]["text"]}
        update = self.path.with_suffix(".next")
        update.write_text(json.dumps(state))
        update.replace(self.path)
        if operation == ROLES["create"]:
            if mode == "lost":
                os._exit(0)
            if mode == "kill":
                os.kill(os.getpid(), 9)
            if mode == "disconnect":
                sleep(10)
            if mode in ("delayed", "absent", "collision"):
                raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN)
        if operation == ROLES["delete"]:
            if state.get("lose_delete_reply"):
                os._exit(0)
            if state.get("fail_parent") or state.get("fail_child"):
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if operation == WORKER_USE and inputs["input"]["text"] == "fail":
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        return OperationResult(reply, {})


def main():
    descriptor, job = sys.argv[1:3]
    credentials, unused = socket.socketpair()
    with unused:
        run_worker(socket.socket(fileno=int(descriptor)), credentials, WorkerAssignment(**json.loads(job)),
                   snapshot(json.loads(sys.argv[4])), image_limit=1024, auth_factory=Upstream)


if __name__ == "__main__":
    main()
