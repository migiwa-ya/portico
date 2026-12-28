"""Retrieve one bounded job log from GitHub's signed download URL."""

from dataclasses import asdict
import json
import re
from urllib.parse import parse_qs, urlsplit

from presets.github.github_logs import approved_host
from lanes.api.worker_http import checked_operation_result
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import dns_labels, fields, https_target
from portico.operation import OperationResult

RECEIVE_LIMIT = 8 * 1024 * 1024
LOG_LIMIT = 256 * 1024
RESULT_LIMIT = LOG_LIMIT + 4096
DEFAULT_TAIL = 200
EMPTY = OperationResult({}, {})


def download_url(url, secrets):
    hostname = None
    try:
        if not re.fullmatch(r"[!-~]{1,16384}", url) or "#" in url or "\\" in url:
            raise ValueError()
        target = urlsplit(url)
        if target.hostname:
            dns_labels(target.hostname)
            hostname = target.hostname
        # The shared HTTPS validator handles the authority and path. The query
        # is opaque to the request builder and stays byte-for-byte intact.
        https_target(url.partition("?")[0], fixed_port=443, allow_encoded_semicolon=True)
        if approved_host(hostname):
            return target
    except (TypeError, ValueError):
        pass
    details = {"reason": "log_host_not_allowed"}
    if hostname is not None and len(hostname) <= 253:
        checked_operation_result(EMPTY, hostname.encode("ascii"), secrets)
        details["host"] = hostname
    raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE, details=details)


def tail(text, count):
    # Treat LF as the line separator and preserve the original line endings.
    suffix = "\n" if text.endswith("\n") else ""
    parts = text.removesuffix("\n").rsplit("\n", count)
    return "\n".join(parts[-count:]) + suffix


def project(body, start, total, count, limit):
    log = body.decode("utf-8", errors="replace")
    if start and "\n" in log.removesuffix("\n"):
        log = log.partition("\n")[2]
    selected = tail(log, count)
    truncated = bool(start or selected != log or (
        total is None and len(body) == RECEIVE_LIMIT or total is not None and len(body) < total))
    raw = selected.encode("utf-8")
    if len(raw) > LOG_LIMIT:
        selected = raw[-LOG_LIMIT:].decode("utf-8", errors="ignore")
        truncated = True

    def result(text, clipped):
        return OperationResult({"log": text, "truncated": clipped, "total_bytes": total}, {})

    answer = result(selected, truncated)
    # Worker IPC escapes non-ASCII text. Budget for that representation too.
    limit = min(limit, RESULT_LIMIT)
    if len(json.dumps(asdict(answer))) <= limit:
        return answer
    low, high = 0, len(selected)
    while low < high:
        middle = (low + high) // 2
        if len(json.dumps(asdict(result(selected[middle:], True)))) <= limit:
            high = middle
        else:
            low = middle + 1
    return result(selected[low:], True)


def complete(auth, parent, inputs, limit, classify):
    locations = []

    def redirect(status, headers):
        if status == 302:
            locations.extend(headers.get_all("Location", []))

    try:
        secrets = auth.read_redirect(parent, redirect)
    except ProviderFailure as failure:
        raise classify(failure) from None
    if len(locations) != 1:
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    url = locations[0]
    target = download_url(url, secrets)
    # Scan the downloaded text for reflected URL credentials as well as the PAT.
    signatures = parse_qs(target.query, max_num_fields=128).get("sig", [])
    start, total, end = 0, None, None

    def receipt(status, headers):
        nonlocal start, total, end
        start, total, end = 0, None, None
        if headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if status == 206:
            match = re.fullmatch(r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})",
                                 headers.get("Content-Range", ""))
            if match:
                start, end, total = map(int, match.groups())
                if 0 <= start <= end == total - 1 < 2**63 - 1 and end - start < RECEIVE_LIMIT:
                    return
        elif status == 200:
            length = headers.get("Content-Length", "")
            if re.fullmatch(r"[0-9]{1,19}", length) and int(length) < 2**63:
                total = int(length)
            return
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)

    def decode(body):
        expected = end - start + 1 if end is not None else total
        if expected is not None and len(body) != min(expected, RECEIVE_LIMIT):
            raise ValueError("incomplete log response")
        if total is None and len(body) < RECEIVE_LIMIT:
            known = len(body)
        else:
            known = total
        result = project(body, start, known, inputs.get("tail_lines", DEFAULT_TAIL), limit)
        return checked_operation_result(result, body.decode("utf-8", errors="replace").encode("utf-8"),
                                        tuple(value for value in (target.query, *signatures) if value))

    identity = (("accept-encoding", "identity"),)
    try:
        return auth.read_signed_url(parent, url, (*identity, ("range", f"bytes=-{RECEIVE_LIMIT}")),
                                    receipt, decode, secrets, RECEIVE_LIMIT)
    except ProviderFailure as failure:
        if failure.status not in (400, 416):
            code = failure.code if failure.status is None else ErrorCode.UPSTREAM_FAILURE
            raise ProviderFailure(code) from None
    try:
        return auth.read_signed_url(parent, url, identity, receipt, decode, secrets, RECEIVE_LIMIT)
    except ProviderFailure as failure:
        code = failure.code if failure.status is None else ErrorCode.UPSTREAM_FAILURE
        raise ProviderFailure(code) from None


def validate_result(inputs, result):
    data = fields(result.result, ("log", "truncated", "total_bytes"))
    log, truncated, total = data["log"], data["truncated"], data["total_bytes"]
    if (result.usage != {} or type(log) is not str or len(log.encode("utf-8")) > LOG_LIMIT
            or type(truncated) is not bool or total is not None and (type(total) is not int or not 0 <= total < 2**63)
            or tail(log, inputs.get("tail_lines", DEFAULT_TAIL)) != log
            or len(json.dumps(asdict(result))) > RESULT_LIMIT):
        raise ValueError("invalid job log result")
