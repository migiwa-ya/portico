"""Check the verified PR head before merging and optionally remove its ref."""

from dataclasses import replace
from urllib.parse import quote

from portico.contracts import ProviderFailure
from portico.managed_worker import decode
from portico.operation import OperationResult

from .inputs import MAX_PAGE_SIZE, SHA, invalid_state, match, text
from .results import ATTACHMENTS, RESULT_BYTES, bounded


def repository_request(read, path, method="GET"):
    # Reuse the sealed, empty PR GET and its dynamic binding. Only code-owned
    # paths, validated names, SHAs and integer IDs enter the suffix.
    url = read.url.rsplit("/pulls/", 1)[0] + path
    return replace(read, method=method, url=url, binding=replace(read.binding, method=method, url=url))


def newer(run, previous):
    if run["id"] == previous["id"]:
        return (run["run_attempt"] or 1) > (previous["run_attempt"] or 1)
    return (run["created_at"], run["id"]) > (previous["created_at"], previous["id"])


def failed_checks(auth, read, sha):
    def page(name, path):
        def project(body):
            raw = decode(body.decode("utf-8"))
            result = bounded(name, [raw], {}, RESULT_BYTES)
            if result.result["truncated"]:
                raise ValueError("truncated checks")
            if name == "checks.get" and "total_count" in raw:
                total = raw["total_count"]
                if type(total) is not int or total != len(raw["statuses"]):
                    raise ValueError("incomplete statuses")
            return result

        return auth.exchange(repository_request(read, path), project).result

    statuses = page("checks.get", f"/commits/{sha}/status?per_page={ATTACHMENTS + 1}")
    failed = {row["context"] for row in statuses["statuses"] if row["state"] != "success"}
    runs = page("actions.runs", f"/actions/runs?head_sha={sha}&per_page={MAX_PAGE_SIZE}")
    latest = {}
    for run in runs["runs"]:
        if not run["id"] or run["head_sha"].lower() != sha.lower():
            raise ValueError("invalid workflow run")
        key = run["name"] if run["name"] is not None else run["workflow_id"]
        if key not in latest or newer(run, latest[key]):
            latest[key] = run

    for run in latest.values():
        run_id = run["id"]  # bounded validates the exact integer type and range.
        jobs = page("actions.jobs", f"/actions/runs/{run_id}/jobs?filter=latest&per_page={MAX_PAGE_SIZE}")
        if any(job["run_id"] != run_id for job in jobs["jobs"]):
            raise ValueError("unexpected job run")
        for row in jobs["jobs"] or [run]:
            if row["status"] != "completed" or row["conclusion"] != "success":
                failed.add((run["name"] or str(run["workflow_id"])) if row is run else row["name"])
    return failed


def delete_head(auth, read, branch, sha):
    def project(body):
        return OperationResult(decode(body.decode("utf-8")), {})

    def deleted(body):
        if body:
            raise ValueError("unexpected deletion response")
        return OperationResult({}, {})

    try:
        repo = auth.exchange_cleanup(repository_request(read, ""), project).result
        default = repo["default_branch"]
        text(default, 255, nonempty=True)
        if default == branch:
            return "default_branch"
        suffix = "/heads/" + quote(branch, safe="/")
        try:
            ref = auth.exchange_cleanup(repository_request(read, "/git/ref" + suffix), project).result
            if ref["ref"] != "refs/heads/" + branch:
                return "delete_failed"
            tip = ref["object"]["sha"]
            match(tip, SHA)
            if tip.lower() != sha.lower():
                return "head_moved"
            auth.exchange_cleanup(repository_request(read, "/git/refs" + suffix, "DELETE"), deleted, mutation=True)
        except ProviderFailure as failure:
            if failure.status == 404:
                return "already_deleted"
            raise
    except (ProviderFailure, ValueError, KeyError, TypeError):
        return "delete_failed"
    return None


def complete(auth, plans, inputs, scope, branch, limit, classify):
    read, write = plans
    checks = scope.get("merge_checks")
    if checks and not inputs.get("skip_checks"):
        try:
            failed = failed_checks(auth, read, inputs["sha"])
        except (ProviderFailure, ValueError):
            raise invalid_state("checks_unavailable") from None
        blocked = [name for name in checks if name in failed]
        if blocked:
            raise invalid_state("checks_not_passed", checks=blocked)

    def project(body):
        raw = decode(body.decode("utf-8"))
        head = None
        if inputs.get("delete_branch"):
            reason = "delete_failed" if raw["merged"] else "not_merged"
            head = {"ref": branch, "deleted": False, "reason": reason}
        return bounded("pr.merge", [raw], inputs, limit, head_branch=head)

    try:
        result = auth.exchange(write, project, mutation=True)
    except ProviderFailure as failure:
        raise classify(failure) from None
    if inputs.get("delete_branch") and result.result["merge"]["merged"]:
        reason = delete_head(auth, read, branch, inputs["sha"])
        result.result["head_branch"].update(deleted=reason is None, reason=reason)
    return result
