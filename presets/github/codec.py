"""Fixed GitHub API requests and public response projection."""

from dataclasses import replace
from functools import partial
from urllib.parse import quote, urlencode

from portico.plugins import LanePlugin
from portico.contracts import ErrorCode, ProviderFailure
from presets.github.github_logs import host_policy
from lanes.api.github_api import API_ACCEPT, ORIGIN
from portico.managed import fields, header_name, make_binding, positive
from portico.managed_worker import decode
from portico.operation import Operation, OperationResult, OperationSeat

from . import git_data, job_logs, merge, smart_http
from .inputs import (
    ERROR_DETAILS, LOG_ERROR_DETAILS, INPUTS, MAX_PAGE_SIZE, NODE_ID, PAGED, RUN_STATUSES, allowed_head, invalid_state, match,
    SHA, narrow_parameters, validate_input, validate_parameters,
)
from .results import ATTACHMENTS, RESULT_BYTES, bounded, validate_result

READY_QUERY = (
    "mutation($id: ID!) { markPullRequestReadyForReview(input: {pullRequestId: $id}) "
    "{ pullRequest { isDraft } } }"
)
WRITES = {
    "issue.create": ("POST", "/issues"),
    "issue.update": ("PATCH", "/issues/{number}"),
    "issue.comment": ("POST", "/issues/{number}/comments"),
    "pr.create": ("POST", "/pulls"),
    "pr.update": ("PATCH", "/pulls/{number}"),
    "pr.merge": ("PUT", "/pulls/{number}/merge"),
}
READS = {
    "repo.get": ("",),
    "ref.get": ("/git/ref/heads/{branch}",),
    "issue.list": ("/issues",),
    "issue.get": ("/issues/{number}", "/issues/{number}/comments"),
    "issue.comments": ("/issues/{number}/comments",),
    "pr.list": ("/pulls",),
    "pr.get": ("/pulls/{number}", "/pulls/{number}/reviews", "/pulls/{number}/comments",
               "/pulls/{number}/files"),
    "checks.get": ("/commits/{ref}/status", "/commits/{ref}/check-runs"),
    "actions.runs": ("/actions/runs",),
    "actions.job_logs": ("/actions/jobs/{job_id}/logs",),
    "actions.jobs": ("/actions/runs/{run_id}/jobs",),
    "content.get": ("/contents/{path}",),
}


def requests(operation, inputs):
    name = operation.removeprefix("github.")
    if name in smart_http.OPERATIONS:
        return (smart_http.plan(name, inputs),)
    scope = "/repos/{owner}/{repo}".format_map(inputs)
    values = {key: quote(str(inputs[key]), safe="/" if key in {"path", "branch"} else "")
              for key in ("number", "run_id", "job_id", "branch", "path", "ref") if key in inputs}

    def get(path, query=None):
        url = ORIGIN + scope + path.format_map(values)
        return "GET", url + ("?" + urlencode(query) if query else ""), None

    if name in git_data.OPERATIONS:
        return tuple((method, ORIGIN + scope + path, body)
                     for method, path, body in git_data.plans(name, inputs, values["branch"]))
    if name == "pr.ready":
        read = get("/pulls/{number}")
        body = {"query": READY_QUERY, "variables": {"id": inputs["node_id"]}}
        return read, ("POST", ORIGIN + "/graphql", body), read
    if name in WRITES:
        method, path = WRITES[name]
        if name == "pr.merge":
            body = {"sha": inputs["sha"], "merge_method": inputs["method"]}
        else:
            body = {key: inputs[key] for key in (*INPUTS[name][0], *INPUTS[name][1])
                    if key != "number" and key in inputs}
        write = (method, ORIGIN + scope + path.format_map(values), body)
        if name == "pr.merge":
            return get("/pulls/{number}"), write
        # Recheck the resource type or the current head before updating.
        return (get(path), write) if name in {"issue.update", "pr.update"} else (write,)
    paths = READS[name]
    if name in PAGED:
        query = {key: inputs[key] for key in INPUTS[name][1] if key in inputs and key != "labels"}
        if "labels" in inputs:
            query["labels"] = ",".join(inputs["labels"])
        if "head" in query:
            query["head"] = inputs["owner"] + ":" + query["head"]
        if name == "actions.jobs":
            query.setdefault("filter", "latest")
        query.setdefault("per_page", MAX_PAGE_SIZE)
        return (get(paths[0], query),)
    if name == "content.get":
        return (get(paths[0], {"ref": inputs["ref"]} if "ref" in inputs else None),)
    page = {"per_page": ATTACHMENTS + 1}
    if name == "checks.get":
        return tuple(get(path, page) for path in paths)
    return (get(paths[0]), *(get(path, page) for path in paths[1:]))


def classify(failure):
    """Project failures without exposing upstream error details."""
    status = failure.status
    if failure.rate_limited and status in (403, 429):
        return ProviderFailure(ErrorCode.RATE_LIMITED)
    if status == 401:
        return ProviderFailure(ErrorCode.UNAUTHORIZED)
    if status in (403, 404):
        return ProviderFailure(ErrorCode.NOT_FOUND_OR_FORBIDDEN)
    if status in (409, 422):
        return invalid_state("upstream_rejected")
    if status is None:
        return ProviderFailure(failure.code, details=failure.details)
    return ProviderFailure(ErrorCode.UPSTREAM_FAILURE)


def mark_ready(auth, request):
    raw = None

    def inspect(body):
        nonlocal raw
        raw = decode(body.decode("utf-8"))
        # Let auth check the entire response for credential reflection first.
        return OperationResult({}, {})

    auth.exchange(request, inspect, mutation=True)
    if type(raw) is not dict:
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    if "errors" in raw:
        errors = raw["errors"]
        if isinstance(errors, list) and any(
                isinstance(error, dict) and error.get("type") in ("FORBIDDEN", "NOT_FOUND")
                for error in errors):
            raise ProviderFailure(ErrorCode.NOT_FOUND_OR_FORBIDDEN)
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    try:
        draft = raw["data"]["markPullRequestReadyForReview"]["pullRequest"]["isDraft"]
    except (KeyError, TypeError):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None
    if draft is True:
        raise invalid_state("pr_still_draft")
    if draft is not False:
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)


def complete(auth, plans, operation, inputs, limit, scope):
    name = operation.removeprefix("github.")
    if name in git_data.OPERATIONS:
        return git_data.complete(auth, plans, name, inputs, scope, min(limit, RESULT_BYTES), classify)
    if name in smart_http.OPERATIONS:
        try:
            return auth.exchange(plans[0], lambda body: smart_http.project(name, body, limit))
        except ProviderFailure as failure:
            raise classify(failure) from None
    if name == "actions.job_logs":
        return job_logs.complete(auth, plans[0], inputs, limit, classify)
    received = []
    if name in {"issue.update", "pr.update", "pr.ready", "pr.merge"}:
        draft = False
        branch = None

        def verify_resource(body):
            nonlocal draft, branch
            raw = decode(body.decode("utf-8"))
            if type(raw) is not dict:
                raise ValueError("unexpected resource")
            if name in {"pr.ready", "pr.merge"} and type(raw.get("number")) is not int:
                raise ValueError("invalid pull request number")
            if raw["number"] != inputs["number"]:
                if name == "pr.ready":
                    raise invalid_state("pr_identity_mismatch")
                raise ValueError("unexpected resource")
            if name == "issue.update":
                # GitHub exposes pull requests through its Issues API as well.
                if "pull_request" in raw:
                    raise invalid_state("issue_is_pull_request")
            else:
                head = raw["head"]
                if ((head["repo"] or {}).get("full_name", "").lower()
                        != f'{inputs["owner"]}/{inputs["repo"]}'.lower()):
                    raise invalid_state("pr_head_repository_mismatch")
                try:
                    allowed_head(head["ref"], scope)
                except ValueError:
                    raise invalid_state("pr_head_invalid") from None
                if name == "pr.merge":
                    branch = head["ref"]
                    match(head["sha"], SHA)
                    if head["sha"].lower() != inputs["sha"].lower():
                        raise invalid_state("head_mismatch")
            if name == "pr.ready":
                match(raw["node_id"], NODE_ID)
                if raw["node_id"] != inputs["node_id"]:
                    raise invalid_state("pr_identity_mismatch")
                if type(raw["draft"]) is not bool:
                    raise ValueError("invalid pull request draft flag")
                draft = raw["draft"]
            return OperationResult({}, {})

        try:
            auth.exchange(plans[0], verify_resource)
            if name == "pr.ready" and draft:
                mark_ready(auth, plans[1])
        except ProviderFailure as failure:
            raise classify(failure) from None
        if name == "pr.merge":
            return merge.complete(auth, plans, inputs, scope, branch, min(limit, RESULT_BYTES), classify)
        plans = plans[2:] if name == "pr.ready" else plans[1:]

    for index, request in enumerate(plans):
        def project(body):
            received.append(decode(body.decode("utf-8")))
            if name == "checks.get" or index == len(plans) - 1:
                return bounded(name, received, inputs, min(limit, RESULT_BYTES))
            return OperationResult({}, {})

        try:
            result = auth.exchange(request, project, mutation=request.method != "GET")
        except ProviderFailure as failure:
            public_failure = classify(failure)
            if (name == "checks.get" and index == 1 and failure.status in (403, 404)
                    and public_failure.code == ErrorCode.NOT_FOUND_OR_FORBIDDEN):
                # The previous exchange already validated the status-only result.
                return result
            raise public_failure from None
    return result


class GitHubCodec:
    # Omit repositories to use the PAT’s repository scope.
    parameters_template = {
        "repositories": ["OWNER/REPO"], "branch_prefixes": ["work/"],
        "merge_checks": [], "allow_merge_check_bypass": False,
        "allow_merge": False, "allow_release_tag": False, "default_branch_push": False,
    }
    validate_parameters = staticmethod(validate_parameters)
    narrow_parameters = staticmethod(narrow_parameters)
    requests = staticmethod(requests)
    complete = staticmethod(complete)


def register(row, definition):
    fields(definition, ("schema_version", "id", "shape", "operations", "driver",
                        "endpoint", "credential", "headers", "input_bytes", "push_limits", "seats", "smart_http", "job_log_hosts"))
    host_policy(definition)
    headers = fields(definition["headers"], ("accept", "x-github-api-version"))
    for key in headers:
        header_name(key)
    if (definition["endpoint"] != ORIGIN + "/" or definition["credential"]["kind"] != "bearer"
            or headers != {"accept": API_ACCEPT, "x-github-api-version": "2022-11-28"}):
        raise ValueError("invalid GitHub binding")
    binding = make_binding(row, definition, headers, model_in_body=False, dynamic_requests=True)
    seats = [OperationSeat(**raw) for raw in definition["seats"]]
    if len(seats) != 1:
        raise ValueError("expected one seat")
    limits = {key: positive(value) for key, value in fields(definition["push_limits"], git_data.LIMITS).items()}
    staged_writes = {*git_data.OPERATIONS, "pr.ready", "pr.merge"}
    operations = {
        "github." + name: Operation(positive(definition["input_bytes"][name]),
                                    partial(validate_input, name=name, push_limits=limits), partial(validate_result, name=name),
                                    mutation=name in WRITES or name in staged_writes,
                                    staged_mutation=name in staged_writes,
                                    error_details=LOG_ERROR_DETAILS if name == "actions.job_logs" else ERROR_DETAILS,
                                    output_limit_bytes=job_logs.RESULT_LIMIT if name == "actions.job_logs" else None)
        for name in INPUTS
    }
    fields(definition["input_bytes"], (*INPUTS, *smart_http.OPERATIONS))
    git_binding, git_operations = smart_http.register(row, definition)
    return replace(binding, additional_origins=(git_binding,)), {**operations, **git_operations}, GitHubCodec, seats


def describe_allowed(preset, name, contract):
    if preset.id == "github-repo-ops" and name.removeprefix("github.") in INPUTS:
        short_name = name.removeprefix("github.")
        required, optional = INPUTS[short_name]
        allowed = {"required": ["owner", "repo", *required], "optional": list(optional)}
        if "status" in optional:
            allowed["run_statuses"] = RUN_STATUSES
        if short_name == "push":
            allowed["push_limits"] = contract.validate_input.keywords["push_limits"]
        return allowed
    return None


PLUGIN = LanePlugin("github", {"github": register}, describe_allowed=describe_allowed)
