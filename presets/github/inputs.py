"""GitHub operation inputs and deployment scope."""

import re

from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields
from portico.operation import ErrorToken, ErrorTokenList

OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}")
BRANCH = re.compile(r"[A-Za-z0-9_./-]{1,255}")
PATH = re.compile(r"[A-Za-z0-9_./ @+-]{1,512}")
SHA = re.compile(r"[0-9a-fA-F]{40}")
RELEASE_TAG = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
NODE_ID = re.compile(r"[A-Za-z0-9_=-]{1,128}")
EVENT = re.compile(r"[a-z][a-z0-9_]{0,63}")
RUN_STATUSES = ("completed", "action_required", "cancelled", "failure", "neutral", "skipped", "stale",
                "success", "timed_out", "in_progress", "queued", "requested", "waiting", "pending")
MAX_CHECKS = 32
SCOPE_FLAGS = ("allow_merge", "allow_merge_check_bypass", "allow_release_tag", "default_branch_push")
BODY_BYTES = 16384
MAX_PAGE = 100
MAX_PAGE_SIZE = 20
PAGINATION = ("page", "per_page")
PAGED = {"issue.list", "pr.list", "issue.comments", "actions.runs", "actions.jobs"}

ERROR_DETAILS = {
    ErrorCode.INVALID_REQUEST: {"reason": ("repository_not_allowed",)},
    ErrorCode.INVALID_STATE: {
        "reason": (
            "branch_not_allowed", "head_mismatch", "ref_mismatch", "parent_not_found",
            "default_branch_delete", "default_branch_push_disabled", "default_branch_create",
            "release_tag_disabled", "tag_not_default_head", "tag_exists",
            "pr_still_draft", "pr_identity_mismatch", "issue_is_pull_request",
            "pr_head_repository_mismatch", "pr_head_invalid", "upstream_rejected",
            "checks_not_passed", "checks_unavailable",
        ),
        "checks": ErrorTokenList(re.compile(r"[^\x00-\x1f\x7f-\x9f]{1,256}"), MAX_CHECKS),
        "allowed_prefixes": ErrorTokenList(BRANCH, 128),
    },
}

LOG_ERROR_DETAILS = {
    **ERROR_DETAILS,
    ErrorCode.UPSTREAM_FAILURE: {
        "reason": ("log_host_not_allowed",),
        "host": ErrorToken(re.compile(r"[a-z0-9.-]{1,253}")),
    },
}


# The required and optional keys for each CLI input, excluding owner and repo.
INPUTS = {
    "push": (("branch", "expected", "tip", "commits", "trees", "blobs"), ()),
    "tag.create": (("tag", "sha", "branch"), ()),
    "branch.delete": (("branch", "sha"), ()),
    "repo.get": ((), ()),
    "ref.get": (("branch",), ()),
    "issue.list": ((), ("state", "labels", *PAGINATION)),
    "issue.get": (("number",), ()),
    "issue.comments": (("number",), PAGINATION),
    "issue.create": (("title",), ("body", "labels")),
    "issue.update": (("number",), ("title", "body", "state", "state_reason", "labels")),
    "issue.comment": (("number", "body"), ()),
    "pr.list": ((), ("state", "head", "base", *PAGINATION)),
    "pr.get": (("number",), ()),
    "pr.create": (("head", "base", "title"), ("body", "draft")),
    "pr.update": (("number",), ("title", "body", "state", "base")),
    "pr.ready": (("number", "node_id"), ()),
    "pr.merge": (("number", "sha", "method"), ("skip_checks", "delete_branch")),
    "checks.get": (("ref",), ()),
    "actions.runs": ((), ("head_sha", "branch", "event", "status", *PAGINATION)),
    "actions.job_logs": (("job_id",), ("tail_lines",)),
    "actions.jobs": (("run_id",), ("filter", *PAGINATION)),
    "content.get": (("path",), ("ref",)),
}


def match(value, pattern):
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise ValueError("invalid name")


def repository(owner, repo):
    match(owner, OWNER)
    match(repo, REPO)
    if repo == "." or ".." in repo:
        raise ValueError("invalid repository name")
    return f"{owner}/{repo}".lower()


def path_name(value, pattern, *, prefix=False):
    match(value, pattern)
    parts = (value.removesuffix("/") if prefix else value).split("/")
    if (value.startswith("refs/") or ".." in value
            or any(part in {"", "."} for part in parts)
            or pattern is BRANCH and (value == "refs" or value.startswith("-")
                or any(part.startswith(".") or part.endswith((".", ".lock")) for part in parts))):
        raise ValueError("invalid branch or path")


def validate_parameters(value):
    fields(value, ("branch_prefixes",), ("repositories", "merge_checks", *SCOPE_FLAGS))
    checks = value.get("merge_checks", [])
    if (type(checks) is not list or len(checks) > MAX_CHECKS
            or any(type(item) is not str or not item.isprintable()
                   or not 1 <= len(item.encode("utf-8")) <= 256 for item in checks)
            or len(set(checks)) != len(checks)):
        raise ValueError("invalid merge checks")
    repos, prefixes = value.get("repositories", []), value["branch_prefixes"]
    if (type(repos) is not list or len(repos) > 128 or ("repositories" in value and not repos)
            or type(prefixes) is not list or len(prefixes) > 128):
        raise ValueError("invalid scope lists")
    names = []
    for item in repos:
        if type(item) is not str or item.count("/") != 1:
            raise ValueError("invalid repository scope")
        names.append(repository(*item.split("/")))
    for prefix in prefixes:
        path_name(prefix, BRANCH, prefix=True)
    if len(set(names)) != len(names) or len(set(prefixes)) != len(prefixes):
        raise ValueError("duplicate scope value")
    for key in SCOPE_FLAGS:
        if type(value.get(key, False)) is not bool:
            raise ValueError(f"invalid {key} setting")


def narrow_parameters(seat, caller):
    effective = {**seat, **caller}
    validate_parameters(effective)
    if not set(seat.get("merge_checks", ())).issubset(effective.get("merge_checks", ())):
        raise ValueError("caller cannot remove merge checks")
    if "repositories" in seat:
        repositories = {item.lower() for item in seat["repositories"]}
        if any(item.lower() not in repositories for item in effective["repositories"]):
            raise ValueError("caller repository outside seat scope")
    prefixes = tuple(seat["branch_prefixes"])
    if "branch_prefixes" in caller and (not caller["branch_prefixes"]
            or any(not item.startswith(prefixes) for item in caller["branch_prefixes"])):
        raise ValueError("caller branch prefix outside seat scope")
    for key in SCOPE_FLAGS:
        if effective.get(key, False) and not seat.get(key, False):
            raise ValueError(f"caller cannot enable {key}")
    return effective


def require_repository(value, scope):
    name = repository(value["owner"], value["repo"])
    if "repositories" in scope and name not in {item.lower() for item in scope["repositories"]}:
        raise ProviderFailure(ErrorCode.INVALID_REQUEST, details={"reason": "repository_not_allowed"})


def invalid_state(reason, **details):
    return ProviderFailure(ErrorCode.INVALID_STATE, details={"reason": reason, **details})


def allowed_head(value, scope):
    path_name(value, BRANCH)
    if not value.startswith(tuple(scope["branch_prefixes"])):
        raise invalid_state("branch_not_allowed", allowed_prefixes=scope["branch_prefixes"])


def text(value, maximum, *, nonempty=False):
    if (type(value) is not str or len(value.encode("utf-8")) > maximum
            or "\x00" in value or nonempty and not value.strip()):
        raise ValueError("invalid text")


def labels(value):
    if type(value) is not list or len(value) > 20:
        raise ValueError("invalid label list")
    for label in value:
        text(label, 50, nonempty=True)
        if (label.startswith(("/", "refs/")) or any(char in label for char in ("..", "%", ","))
                or not all(char.isprintable() for char in label)):
            raise ValueError("invalid label")


def validate_input(value, scope, *, name, push_limits=None):
    required, optional = INPUTS[name]
    fields(value, ("owner", "repo", *required), optional)
    require_repository(value, scope)
    for key in ("branch", "head", "base", "ref"):
        if key in value:
            path_name(value[key], BRANCH)
    if "path" in value:
        path_name(value["path"], PATH)
    for key, maximum in (("number", 2**31 - 1), ("run_id", 2**63 - 1),
                         ("job_id", 2**63 - 1), ("tail_lines", 2000),
                         ("page", MAX_PAGE), ("per_page", MAX_PAGE_SIZE)):
        if key in value and (type(value[key]) is not int or not 1 <= value[key] <= maximum):
            raise ValueError("invalid integer")
    if name == "pr.ready":
        match(value["node_id"], NODE_ID)
    if "head_sha" in value:
        match(value["head_sha"], SHA)
    if "event" in value:
        match(value["event"], EVENT)
    if "status" in value and value["status"] not in RUN_STATUSES:
        raise ValueError("invalid run status")
    if "filter" in value and value["filter"] not in ("latest", "all"):
        raise ValueError("invalid job filter")
    if "labels" in value:
        labels(value["labels"])
    if "title" in value:
        text(value["title"], 256, nonempty=True)
        if not value["title"].isprintable():
            raise ValueError("invalid title")
    if "body" in value:
        text(value["body"], BODY_BYTES, nonempty=name == "issue.comment")
        if any(ord(char) < 32 and char not in "\n\r\t" for char in value["body"]):
            raise ValueError("invalid body control character")
    if "state" in value and value["state"] not in (
            ("open", "closed", "all") if name.endswith(".list") else ("open", "closed")):
        raise ValueError("invalid state")
    if "state_reason" in value and value["state_reason"] not in ("completed", "not_planned", "reopened"):
        raise ValueError("invalid state reason")
    if "draft" in value and type(value["draft"]) is not bool:
        raise ValueError("invalid draft flag")
    if name.endswith(".update") and not value.keys() & set(optional):
        raise ValueError("empty update")
    if name == "pr.create":
        allowed_head(value["head"], scope)
    if name == "pr.merge":
        if any(type(value.get(key, False)) is not bool for key in optional):
            raise ValueError("invalid merge flag")
        if value.get("skip_checks") and not scope.get("allow_merge_check_bypass"):
            raise ValueError("merge check bypass disabled")
        if not scope.get("allow_merge", False) or value["method"] not in ("merge", "squash", "rebase"):
            raise ValueError("merge outside seat scope")
        match(value["sha"], SHA)

    if name == "tag.create":
        if not scope.get("allow_release_tag", False):
            raise invalid_state("release_tag_disabled")
        match(value["tag"], RELEASE_TAG)
        match(value["sha"], SHA)
    if name == "branch.delete":
        allowed_head(value["branch"], scope)
        match(value["sha"], SHA)
    if name == "push":
        if not scope.get("default_branch_push", False):
            allowed_head(value["branch"], scope)
        from .git_data import validate_push
        validate_push(value, push_limits)
