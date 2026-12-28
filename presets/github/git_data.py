"""Git Data API validation and staged ref writes."""

from base64 import b64decode
from dataclasses import asdict
from datetime import datetime
import re

from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import fields
from portico.managed_worker import decode
from portico.operation import OperationResult, object_bytes

from .inputs import SHA, allowed_head, invalid_state, match, text

DATE = re.compile(
    r"(?P<clock>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.[0-9]+)?(?P<offset>Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
MODES = {"100644": "blob", "100755": "blob", "120000": "blob", "040000": "tree"}
OPERATIONS = {"push", "branch.delete", "tag.create"}
LIMITS = ("blobs", "blob_bytes", "trees", "tree_entries", "commits", "parents")


def items(value, limit):
    if type(value) is not list or len(value) > limit:
        raise ValueError("invalid object list")
    return value


def object_list(value, limit, *keys, optional=()):
    seen = set()
    for item in items(value, limit):
        fields(item, ("sha", *keys), optional)
        match(item["sha"], SHA)
        sha = item["sha"].lower()
        if sha in seen:
            raise ValueError("duplicate object")
        seen.add(sha)
        yield item


def external_parents(inputs):
    known = {inputs["expected"].lower()} if inputs["expected"] is not None else set()
    for commit in inputs["commits"]:
        for parent in commit["parents"]:
            parent = parent.lower()
            if parent not in known:
                known.add(parent)
                yield parent
        known.add(commit["sha"].lower())


def validate_push(value, limits):
    match(value["tip"], SHA)
    if value["expected"] is not None:
        match(value["expected"], SHA)
    blob_bytes = 0
    for blob in object_list(value["blobs"], limits["blobs"], "content"):
        text(blob["content"], 4 * ((limits["blob_bytes"] + 2) // 3))
        blob_bytes += len(b64decode(blob["content"], validate=True))
        if blob_bytes > limits["blob_bytes"]:
            raise ValueError("oversize blobs")
    tree_shas = {tree["sha"].lower() for tree in object_list(value["trees"], limits["trees"], "entries")}
    tree_entries = 0
    for tree in value["trees"]:
        entries = items(tree["entries"], limits["tree_entries"])
        tree_entries += len(entries)
        if tree_entries > limits["tree_entries"]:
            raise ValueError("too many tree entries")
        names = set()
        for entry in entries:
            fields(entry, ("path", "mode", "type", "sha"))
            path = entry["path"]
            text(path, 255)
            match(entry["sha"], SHA)
            if (path.lower() in {"", ".", "..", ".git"} or "/" in path or path in names
                    or entry["mode"] not in MODES or MODES[entry["mode"]] != entry["type"]
                    or entry["type"] == "tree" and entry["sha"].lower() in tree_shas):
                raise ValueError("invalid tree entry")
            names.add(path)
        tree_shas.remove(tree["sha"].lower())
    commit_shas = {commit["sha"].lower() for commit in object_list(
        value["commits"], limits["commits"], "tree", "parents", "author", "committer", "message",
        optional=("signature",))}
    if not commit_shas or value["commits"][-1]["sha"].lower() != value["tip"].lower():
        raise ValueError("invalid commit tip")
    for commit in value["commits"]:
        match(commit["tree"], SHA)
        for parent in items(commit["parents"], limits["parents"]):
            match(parent, SHA)
            if parent.lower() in commit_shas:
                raise ValueError("invalid parent order")
        commit_shas.remove(commit["sha"].lower())
        for role in ("author", "committer"):
            person = fields(commit[role], ("name", "email", "date"))
            for key in ("name", "email"):
                text(person[key], 1024)
                if any(char in person[key] for char in "\r\n<>"):
                    raise ValueError("invalid identity")
            match(person["date"], DATE)
            parts = DATE.fullmatch(person["date"])
            datetime.fromisoformat(parts["clock"] + parts["offset"].replace("Z", "+00:00"))
        text(commit["message"], 65536)
        if "signature" in commit:
            text(commit["signature"], 16384, nonempty=True)
    if len(set(external_parents(value))) > limits["parents"]:
        raise ValueError("too many external parents")


def plans(name, inputs, branch):
    ref = f"/git/ref/heads/{branch}"
    yield "GET", "", None
    yield "GET", ref, None
    if name == "tag.create":
        tag = inputs["tag"]
        yield "GET", "/git/ref/tags/" + tag, None
        yield "POST", "/git/refs", {"ref": "refs/tags/" + tag, "sha": inputs["sha"].lower()}
        return
    write_ref = f"/git/refs/heads/{branch}"
    if name == "branch.delete":
        yield "DELETE", write_ref, None
        return
    for parent in external_parents(inputs):
        yield "GET", f"/git/commits/{parent}", None
    for blob in inputs["blobs"]:
        yield "POST", "/git/blobs", {"content": blob["content"], "encoding": "base64"}
    for tree in inputs["trees"]:
        yield "POST", "/git/trees", {"tree": [dict(entry, sha=entry["sha"].lower())
                                             for entry in tree["entries"]]}
    for commit in inputs["commits"]:
        yield "POST", "/git/commits", {key: value for key, value in dict(
            commit, tree=commit["tree"].lower(), parents=[sha.lower() for sha in commit["parents"]]
        ).items() if key != "sha"}
    yield "GET", ref, None
    tip = inputs["tip"].lower()
    if inputs["expected"] is None:
        yield "POST", "/git/refs", {"ref": "refs/heads/" + inputs["branch"], "sha": tip}
    else:
        yield "PATCH", write_ref, {"sha": tip, "force": False}


def result_for(name, inputs):
    if name == "tag.create":
        return {"tag": inputs["tag"], "sha": inputs["sha"].lower(), "created": True}
    if name == "branch.delete":
        return {"branch": inputs["branch"], "sha": inputs["sha"].lower(), "deleted": True}
    return {"branch": inputs["branch"], "sha": inputs["tip"].lower(),
            "created": inputs["expected"] is None,
            "commits": len(inputs["commits"]), "blobs": len(inputs["blobs"])}


def create_tag(auth, requests, branch, result, classify):
    repo, head, lookup, create = requests
    tag, sha = result.result["tag"], result.result["sha"]

    def check_default(body):
        if decode(body.decode("utf-8"))["default_branch"] != branch:
            raise invalid_state("tag_not_default_head")
        return OperationResult({}, {})

    def verify(body, ref):
        raw = decode(body.decode("utf-8"))
        actual = raw["object"]["sha"]
        match(actual, SHA)
        return raw["ref"] == ref and actual.lower() == sha

    def check_head(body):
        if not verify(body, "refs/heads/" + branch):
            raise invalid_state("tag_not_default_head")
        return OperationResult({}, {})

    def check_created(body):
        if not verify(body, "refs/tags/" + tag):
            raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN)
        return result

    try:
        auth.exchange(repo, check_default)
        auth.exchange(head, check_head)
        try:
            auth.exchange(lookup, lambda _: OperationResult({}, {}))
        except ProviderFailure as failure:
            if failure.status != 404:
                raise
        else:
            raise invalid_state("tag_exists")
        return auth.exchange(create, check_created, mutation=True)
    except ProviderFailure as failure:
        raise classify(failure) from None


def complete(auth, requests, name, inputs, scope, limit, classify):
    result = OperationResult(result_for(name, inputs), {})
    if len(object_bytes(asdict(result))) > limit:
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    if name == "tag.create":
        return create_tag(auth, requests, inputs["branch"], result, classify)
    requests = iter(requests)
    branch = inputs["branch"]
    ref = "refs/heads/" + branch
    expected = inputs["expected"] if name == "push" else inputs["sha"]

    def exchange(check, *, missing=False, mutation=False):
        def inspect(body):
            check(decode(body.decode("utf-8")) if body else None)
            return result if mutation else OperationResult({}, {})

        try:
            return auth.exchange(next(requests), inspect, mutation=mutation)
        except ProviderFailure as failure:
            if failure.status == 404 and missing:
                return None
            raise classify(failure) from None

    def check_default(repo):
        default = repo["default_branch"]
        text(default, 255, nonempty=True)
        if default != branch:
            allowed_head(branch, scope)
        elif name != "push":
            raise invalid_state("default_branch_delete")
        elif not scope.get("default_branch_push", False):
            raise invalid_state("default_branch_push_disabled")
        elif expected is None:
            raise invalid_state("default_branch_create")

    def ref_reason(raw, sha):
        actual = raw["object"]["sha"]
        match(actual, SHA)
        if raw["ref"] != ref:
            return "ref_mismatch"
        if sha is None or actual.lower() != sha.lower():
            return "head_mismatch"
        return None

    def check_expected(raw):
        reason = ref_reason(raw, expected)
        if reason:
            raise invalid_state(reason)

    def verify_expected():
        if exchange(check_expected, missing=True) is None and expected is not None:
            raise invalid_state("head_mismatch")

    def verify_updated(raw):
        if ref_reason(raw, inputs["tip"]):
            raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN)

    def verify_sha(raw, sha):
        actual = raw["sha"]
        match(actual, SHA)
        if actual.lower() != sha.lower():
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)

    def verify_deleted(raw):
        if raw is not None:
            raise ValueError("unexpected delete response")

    exchange(check_default)
    verify_expected()
    if name == "branch.delete":
        return exchange(verify_deleted, mutation=True)
    for parent in external_parents(inputs):
        if exchange(lambda raw: verify_sha(raw, parent), missing=True) is None:
            raise invalid_state("parent_not_found")
    for group in ("blobs", "trees", "commits"):
        for entry in inputs[group]:
            exchange(lambda raw: verify_sha(raw, entry["sha"]))
    verify_expected()
    return exchange(verify_updated, mutation=True)
