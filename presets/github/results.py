"""Project bounded fields from upstream JSON and revalidate the public shape."""

from base64 import b64decode, b64encode
from dataclasses import asdict

from portico.managed import fields
from portico.operation import OperationResult, object_bytes

from .git_data import OPERATIONS, result_for
from .inputs import BODY_BYTES, BRANCH as BRANCH_NAME, MAX_PAGE_SIZE, NODE_ID, PAGED, SHA, match, path_name, text

ATTACHMENTS = 10
JOB_STEPS = 50
FILE_BYTES = 32768
RESULT_BYTES = 65536
TIMESTAMP_BYTES = 64

# Field values are byte limits, exact scalar types, or nested schemas.
AUTHOR = {"login": 128}
LABEL = {"name": 256}
BRANCH = {"ref": 255, "sha": SHA}
TIMES = {"created_at": TIMESTAMP_BYTES, "updated_at": TIMESTAMP_BYTES}
ITEM = {"number": int, "title": 1024, "body": (BODY_BYTES, type(None)), "state": 32,
        "labels": [LABEL], "user": (AUTHOR, type(None)), **TIMES, "html_url": 2048}
PR = {**ITEM, "node_id": NODE_ID, "head": BRANCH, "base": BRANCH, "draft": bool, "merged_at": (TIMESTAMP_BYTES, type(None))}
COMMENT = {"id": int, "body": BODY_BYTES, "user": (AUTHOR, type(None)), **TIMES, "html_url": 2048}
REVIEW = {"id": int, "body": (BODY_BYTES, type(None)), "state": 32,
          "user": (AUTHOR, type(None)), "submitted_at": (64, type(None)), "html_url": 2048}
FILE = {"filename": 1024, "status": 32, "additions": int, "deletions": int}
CHECK = {"name": 256, "status": 64, "conclusion": (64, type(None)), "details_url": (2048, type(None))}
STATUS = {"context": 256, "state": 64, "target_url": (2048, type(None))}
RUN = {"id": int, "name": (256, type(None)), "workflow_id": int, "head_branch": (255, type(None)),
       "head_sha": SHA, "event": 64, "status": 64, "conclusion": (64, type(None)),
       "run_number": int, "run_attempt": (int, type(None)), **TIMES, "html_url": 2048}
STEP = {"number": int, "name": 1024, "status": 64, "conclusion": (64, type(None))}
JOB = {"id": int, "run_id": int, "name": 1024, "status": 64, "conclusion": (64, type(None)),
       "started_at": (64, type(None)), "completed_at": (64, type(None)),
       "html_url": (2048, type(None)), "steps": [STEP]}
ENTRY = {"name": 512, "type": 32}
REPO = {"full_name": 256, "default_branch": 255, "private": bool, "html_url": 2048}

PRIMARY = {
    "repo.get": ("repository", REPO),
    "ref.get": ("ref", {"ref": 272, "object": {"sha": SHA}}),
    "issue.get": ("issue", ITEM),
    "issue.create": ("issue", ITEM),
    "issue.update": ("issue", ITEM),
    "issue.comment": ("comment", COMMENT),
    "pr.get": ("pull_request", PR),
    "pr.create": ("pull_request", PR),
    "pr.update": ("pull_request", PR),
    "pr.ready": ("pull_request", PR),
    "pr.merge": ("merge", {"sha": (SHA, type(None)), "merged": bool}),
}
LISTS = {
    "issue.list": {"issues": ITEM},
    "issue.get": {"comments": COMMENT},
    "issue.comments": {"comments": COMMENT},
    "pr.list": {"pull_requests": PR},
    "pr.get": {"reviews": REVIEW, "review_comments": COMMENT, "files": FILE},
    "checks.get": {"statuses": STATUS, "check_runs": CHECK},
    "actions.runs": {"runs": RUN},
    "actions.jobs": {"jobs": JOB},
    "content.get": {"entries": ENTRY},
}
ACTION_LISTS = {"actions.runs": "workflow_runs", "actions.jobs": "jobs"}


def select(value, schema, *, strict=False):
    if isinstance(schema, tuple):
        if value is None:
            return None
        schema = schema[0]
    if isinstance(schema, dict):
        if type(value) is not dict:
            raise ValueError("expected result object")
        if strict:
            fields(value, schema)
        return {name: select(value.get(name) if isinstance(kind, tuple) else value[name], kind, strict=strict)
                for name, kind in schema.items()}
    if isinstance(schema, list):
        if type(value) is not list or len(value) > 100:
            raise ValueError("invalid embedded list")
        return [select(item, schema[0], strict=strict) for item in value]
    if type(schema) is int:
        text(value, schema)
    elif type(schema) is type:
        if type(value) is not schema or schema is int and not 0 <= value < 2**63:
            raise ValueError("invalid scalar")
    else:
        match(value, schema)
    return value


def encoded_file(raw):
    if raw["type"] != "file" or raw["encoding"] != "base64":
        raise ValueError("unexpected file encoding")
    if type(raw["content"]) is not str or len(raw["content"]) > 2 * FILE_BYTES:
        raise ValueError("oversize file")
    content = b64decode(raw["content"].replace("\n", ""), validate=True)
    if len(content) > FILE_BYTES or type(raw["size"]) is not int or len(content) != raw["size"]:
        raise ValueError("invalid file size")
    return {"file": {"name": select(raw["name"], 512), "encoding": "base64",
                     "size": len(content), "content": b64encode(content).decode("ascii")}}


def project(name, data):
    if name == "content.get" and type(data[0]) is dict:
        return encoded_file(data[0])
    result = {}
    if name in PRIMARY:
        key, schema = PRIMARY[name]
        result[key] = select(data[0], schema)
        data = data[1:]
    if name == "checks.get":
        available = len(data) == 2
        result["check_runs_available"] = available
        if available:
            data = [data[0]["statuses"], data[1]["check_runs"]]
        else:
            result["check_runs"] = None
            data = [data[0]["statuses"]]
    if name in ACTION_LISTS:
        result["total_count"] = select(data[0]["total_count"], int)
        data = [data[0][ACTION_LISTS[name]]]
    for key, rows in zip(LISTS.get(name, {}), data):
        if type(rows) is not list:
            raise ValueError("invalid upstream list")
        result[key] = rows
    return result


def bounded(name, data, inputs, limit, *, head_branch=None):
    result = project(name, data)
    if name == "pr.merge":
        result["head_branch"] = head_branch
    lists = LISTS.get(name, {})
    cap = inputs.get("per_page", MAX_PAGE_SIZE) if name in PAGED else ATTACHMENTS
    rows_by_key = {key: result[key] for key in lists if key in result and result[key] is not None}
    result.update(dict.fromkeys(rows_by_key, ()))
    truncated = False
    for key, schema in lists.items():
        if key not in rows_by_key:
            continue
        rows = rows_by_key[key]
        result[key] = []
        truncated |= len(rows) > cap or name in PAGED and len(rows) == cap
        if name in ACTION_LISTS:
            offset = (inputs.get("page", 1) - 1) * cap
            truncated |= result["total_count"] > offset + len(rows)
        for row in rows[:cap]:
            if name == "issue.list" and "pull_request" in row:
                continue
            if name == "pr.list":
                # A missing or malformed node ID is an upstream error.
                match(row["node_id"], NODE_ID)
            try:
                if name == "actions.jobs":
                    if type(row) is not dict:
                        raise ValueError("expected job object")
                    steps = row.get("steps")
                    if steps is None:
                        steps = []
                    if type(steps) is not list:
                        raise ValueError("invalid job steps")
                    truncated |= len(steps) > JOB_STEPS
                    row = dict(row, steps=steps[:JOB_STEPS])
                item = select(row, schema)
            except ValueError:
                # A record with excessive text cannot fit the public field limits.
                truncated = True
                continue
            result[key].append(item)
            if len(object_bytes({"result": dict(result, truncated=True), "usage": {}})) > limit:
                result[key].pop()
                truncated = True
                break
    if lists and "file" not in result:
        result["truncated"] = truncated
    answer = OperationResult(result, {})
    if len(object_bytes(asdict(answer))) > limit:
        raise ValueError("oversize result")
    validate_result(inputs, answer, name=name)
    return answer


def validate_result(inputs, result, *, name):
    if name == "actions.job_logs":
        from .job_logs import validate_result as validate_log
        return validate_log(inputs, result)
    if result.usage != {} or len(object_bytes(asdict(result))) > RESULT_BYTES:
        raise ValueError("invalid usage or result size")
    data = result.result
    if name in OPERATIONS:
        expected = result_for(name, inputs)
        select(data, {key: type(value) for key, value in expected.items()}, strict=True)
        if data != expected:
            raise ValueError("invalid ref write result")
        return
    if name == "content.get" and "file" in data:
        fields(data, ("file",))
        file = fields(data["file"], ("name", "encoding", "size", "content"))
        if encoded_file(dict(file, type="file")) != data:
            raise ValueError("invalid file result")
        return
    schema = {}
    if name in PRIMARY:
        key, shape = PRIMARY[name]
        schema[key] = shape
    if name == "pr.merge":
        schema["head_branch"] = ({"ref": BRANCH_NAME, "deleted": bool, "reason": (32, type(None))}
                                 if inputs.get("delete_branch") else type(None))
    if name in LISTS:
        cap = inputs.get("per_page", MAX_PAGE_SIZE) if name in PAGED else ATTACHMENTS
        if name == "checks.get":
            schema["check_runs_available"] = bool
        if name in ACTION_LISTS:
            schema["total_count"] = int
        for key, shape in LISTS[name].items():
            if key == "check_runs" and data.get("check_runs_available") is False:
                schema[key] = type(None)
                continue
            schema[key] = [shape]
            if type(data.get(key)) is not list or len(data[key]) > cap:
                raise ValueError("invalid result count")
        schema["truncated"] = bool
    select(data, schema, strict=True)
    if name == "pr.merge" and data["head_branch"] is not None:
        branch = data["head_branch"]
        path_name(branch["ref"], BRANCH_NAME)
        reason = branch["reason"]
        allowed = (None, "default_branch", "head_moved", "already_deleted", "delete_failed")
        if (reason not in (allowed if data["merge"]["merged"] else ("not_merged",))
                or branch["deleted"] != (reason is None)):
            raise ValueError("invalid head branch outcome")
    if name == "actions.jobs" and any(len(job["steps"]) > JOB_STEPS for job in data["jobs"]):
        raise ValueError("invalid job step count")
