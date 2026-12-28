"""Map ledger sessions to Colab runtimes and their kernel sessions."""

from hashlib import sha256
import re
from time import monotonic
from uuid import UUID, uuid4

from lanes.api.worker_http import ResponseFailure
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from portico.operation import ID, RECONCILE_REJECTIONS, matching

from .mcp import NoConnection, RESULT_ERRORS, ToolFailure, runtime_absent

SPECS = {
    "colab-cpu": ("VARIANT_CPU", "NONE", "SHAPE_STANDARD"),
    "colab-t4": ("VARIANT_GPU", "T4", "SHAPE_STANDARD"),
    "colab-l4": ("VARIANT_GPU", "L4", "SHAPE_STANDARD"),
    "colab-a100": ("VARIANT_GPU", "A100", "SHAPE_STANDARD"),
}
SPEC_FIELDS = ("variant", "accelerator", "shape")
SESSION_RETRY_DELAYS = (2, 4, 8)


def request_id(key, attempt=1):
    # Preserve the first attempt's ID for reconciliation of existing ledger rows.
    seed = b"portico-colab-create\0" + UUID(key).bytes
    if attempt > 1:
        seed += b"\0" + str(attempt).encode("ascii")
    digest = sha256(seed).digest()
    return str(UUID(bytes=digest[:16], version=4))


def reference(session_id):
    return "runtimes/" + session_id


def validate_reference(session_id, value, _parameters=None):
    if not matching(ID, session_id) or value != reference(session_id):
        raise ValueError("unexpected Colab runtime")


def create(mcp, model, ctx):
    spec = dict(zip(SPEC_FIELDS, model.split(".")))
    accelerator_listed = eligible_false = False
    for entry in mcp.resources("list_runtime_specs", "runtimeSpecs"):
        if type(entry.get("eligible", False)) is not bool:
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        key = entry.get("key")
        if type(key) is dict and key.get("accelerator") == spec["accelerator"]:
            accelerator_listed = True
            eligible_false |= entry.get("eligible") is False
        if entry.get("eligible") and type(key) is not dict:
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if entry.get("eligible") and all(key.get(k) == v for k, v in spec.items()):
            break
    else:
        mcp.auth.observe("colab_create_ineligible",
                         details=f"accelerator_listed={str(accelerator_listed).lower()} "
                                 f"eligible_false={str(eligible_false).lower()}")
        raise ProviderFailure(ErrorCode.INVALID_STATE)
    result = None
    try:
        result = mcp.call("create_runtime", mutation=True, runtime={"runtimeSpec": spec},
                          runtimeId=ctx["session_id"],
                          requestId=request_id(ctx["client_request_id"], ctx.get("create_attempt", 1)))
        value = result.get("runtime", result)["name"]
        validate_reference(ctx["session_id"], value)
    except ToolFailure as failure:
        capacity = spec["variant"] == "VARIANT_GPU" and (
            failure.capacity or (failure.grpc in (None, "FAILED_PRECONDITION")
                                 and "precondition" in failure.hints)
        )
        mcp.record_create_failure(failure=failure, capacity=capacity)
        if failure.code == ErrorCode.RATE_LIMITED:
            raise
        if capacity:
            raise ProviderFailure(ErrorCode.CAPACITY_UNAVAILABLE) from None
        raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from failure
    except RESULT_ERRORS:
        mcp.record_create_failure(result=result)
        raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from None
    return {"reference": value}


def presence(mcp, name):
    try:
        mcp.connection(name, optional=True)
    except NoConnection:
        pass
    except ToolFailure as failure:
        if failure.code == ErrorCode.RATE_LIMITED:
            raise
        if runtime_absent(failure):
            return "absent"
        return listed_presence(mcp, name)
    except ProviderFailure as failure:
        if failure.code == ErrorCode.RATE_LIMITED:
            raise
        if runtime_absent(failure):
            return "absent"
        return "unknown"
    return "present"


def listed_presence(mcp, name, *, attempts=4):
    found = False
    try:
        for item in mcp.resources("list_runtimes", "runtimes", attempts=attempts):
            listed_name = item.get("name")
            if type(listed_name) is not str or not listed_name:
                return "unknown"
            if listed_name == name:
                found = True
    except (ProviderFailure,) + RESULT_ERRORS:
        return "unknown"
    return "present" if found else "absent"


def status(mcp, ctx):
    name = reference(ctx["session_id"])
    state = presence(mcp, name)
    return {"presence": state, **({"reference": name} if state == "present" else {})}


def reconcile(mcp, model, ctx):
    result = status(mcp, ctx)
    if ctx["allow_create"] and result["presence"] == "absent":
        try:
            result = {"presence": "present", **create(mcp, model, ctx)}
        except ProviderFailure as failure:
            if failure.code in RECONCILE_REJECTIONS:
                result = {"presence": "absent", "cause": RECONCILE_REJECTIONS[failure.code]}
            elif failure.code == ErrorCode.OUTCOME_UNKNOWN:
                result = {"presence": "unknown", "cause": "upstream_pending"}
            else:
                raise
    ids = []
    try:
        for item in mcp.resources("list_runtimes", "runtimes"):
            name = item.get("name")
            if type(name) is str and name.startswith("runtimes/") and matching(ID, name[9:]):
                ids.append(name[9:])
                if len(ids) == 100:
                    break
    except ProviderFailure:
        # This inventory is advisory. Only status determines presence.
        pass
    return {**result, "observed_ids": list(dict.fromkeys(ids))}


def validate_kernel_name(parent, name):
    if (type(parent) is not str or type(name) is not str
            or not re.fullmatch(re.escape(parent) + r"/sessions/[A-Za-z0-9_.~-]{1,256}", name)):
        raise ValueError("unexpected Colab kernel session")


def _session_name(parent, item):
    name = item.get("name")
    try:
        validate_kernel_name(parent, name)
    except ValueError:
        raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "unexpected_result") from None
    return name


def delete(mcp, ctx):
    name = reference(ctx["session_id"])
    try:
        for item in mcp.resources("list_sessions", "sessions", parent=name):
            try:
                mcp.call("delete_session", mutation=True, name=_session_name(name, item))
            except ProviderFailure:
                continue
    except ProviderFailure:
        pass
    mcp.call("delete_runtime", mutation=True, name=name, allowMissing=True)
    return {}


class Kernel:
    def __init__(self, mcp, parent, cached=None, *, create=True, announce_create=True):
        self.mcp = mcp
        self.parent = parent
        self.announce_create = announce_create
        try:
            validate_kernel_name(parent, cached)
        except ValueError:
            self.cached = False
            self._discover(create=create)
        else:
            self.cached = True
            self.name = cached

    def _discover(self, *, create=True):
        retry_tool = None
        for attempt, delay in enumerate((*SESSION_RETRY_DELAYS, None)):
            tool = "list_sessions"
            outcome = "failure"
            try:
                sessions = self.mcp.resources(tool, "sessions", parent=self.parent)
                item = next(sessions, None)
                if item is None:
                    if not create:
                        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
                    tool = "create_session"
                    result = self.mcp.call(tool, mutation=self.announce_create, parent=self.parent)
                    item = result.get("session", result)
                self.name = _session_name(self.parent, item)
                outcome = "success"
                return
            except ToolFailure as error:
                failure = error
                if (failure.code == ErrorCode.RATE_LIMITED or failure.status == 429
                        or failure.not_found or delay is None):
                    raise
            finally:
                if retry_tool is not None:
                    self.mcp.auth.observe("colab_kernel_session_retry",
                                          details=f"tool={retry_tool} attempt={attempt} result={outcome}")

            if not self.mcp.wait_for_retry(delay):
                raise failure
            retry_tool = tool

    def execute(self, code, *, mutation=False):
        execution_id = str(uuid4())
        try:
            return self._execute(code, mutation, execution_id)
        except ToolFailure as failure:
            if not self.cached or not failure.not_found:
                raise
        # A structured missing-session rejection is the only execute response
        # that permits rediscovery. The rejected request could not run code.
        self.cached = False
        self._discover()
        return self._execute(code, mutation, execution_id)

    def probe(self, code, *, timeout=None):
        if timeout is None:
            return self._probe(code)
        parent = self.mcp.deadline
        child = Deadline(min(parent.expires_at, monotonic() + timeout),
                         retain_background=lambda _: parent.retain_background())
        with parent.interrupt_with(child.cancel):
            self.mcp.deadline = child
            try:
                return self._probe(code)
            finally:
                self.mcp.deadline = parent

    def _probe(self, code):
        return self.mcp.call("execute_code", attempts=1, session=self.name,
                             code=code, executionId=str(uuid4()))

    def _execute(self, code, mutation, execution_id):
        try:
            return self.mcp.call("execute_code", mutation=mutation, session=self.name,
                                 code=code, executionId=execution_id)
        except ToolFailure as failure:
            if failure.code == ErrorCode.RATE_LIMITED:
                raise
            if mutation and (failure.grpc in {"DEADLINE_EXCEEDED", "CANCELLED", "UNKNOWN",
                                             "INTERNAL", "UNAVAILABLE", "ABORTED", "DATA_LOSS"}
                             or failure.status in (500, 502, 503, 504)):
                raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from failure
            raise
