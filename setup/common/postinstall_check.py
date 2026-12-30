"""Check a running Portico deployment from its unprivileged caller account."""

from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess

from portico.broker import local_token_from_env
from portico.callers import is_caller, valid_callers
from lanes.hooks import deploy_hooks, for_lane
from lanes.api.jwt_credentials import TOKEN_AUTH_FORMATS
from portico.passthrough import STREAM_LIMIT, TOTAL_SECONDS
from lanes.passthrough import ROUTES

from runtime.common import CREDENTIAL_CHARACTERS, CREDENTIAL_PREFIX_PATTERN


TIMEOUT = 5
OUTPUT_LIMIT = 64 * 1024
INVALID_CLI = (
    b'{"operation":"session.list"}',
    b'{"operation":"","model":"invalid","input":{}}',
    b'{"operation":"session.list","model":null,"input":{}}',
)
INVALID_HTTP = (b'{', b'[]')


# A coding agent puts its own session token in the environment of its child processes.
# A short credential prefix such as "sk-" also matches it. No lane uses this token.
AGENT_SESSION = re.compile(rb"(?<![^\s])CLAUDE_CODE_SESSION_ACCESS_TOKEN=sk-ant-si-[A-Za-z0-9._-]+")


def credential_pattern(prefixes):
    patterns = [rb"0\.[0-9a-fA-F-]{36}\.[A-Za-z0-9_-]+:[A-Za-z0-9+/=]+"]
    suffix = (CREDENTIAL_CHARACTERS + "{16,}").encode("ascii")
    patterns.extend(re.escape(prefix.encode("ascii")) + suffix
                    for prefix in sorted(set(prefixes)))
    return re.compile(b"|".join(patterns))


def check_lanes(root, runtime, uid, *, run, cli, verify_directory, directories, pattern=None):
    """Run registered probes with the same output and credential checks on both OSes."""
    def query(payload):
        status, output, errors = cli(root, json.dumps(payload).encode())
        secrets = pattern or credential_pattern(row["credential_prefix"] for row in runtime.values()
                                                if row["credential_prefix"] is not None)
        if status or errors or len(output) > OUTPUT_LIMIT or secrets.search(output):
            return None
        return json.loads(output)

    def scratch(lane):
        verify_directory(root / "jobs" / lane, directories[f"state/sessions/{lane}"])
        return True

    for lane, hooks in deploy_hooks():
        if lane in runtime and hooks.postinstall:
            hooks.postinstall(runtime[lane], uid, run=run, query=query, scratch=scratch)


def key_channel_result(path, *, timeout):
    # A missing listener or a hung bridge cannot attest to access denial.
    try:
        if not stat.S_ISSOCK(path.lstat().st_mode):
            return "unexpected"
    except PermissionError:
        # The caller cannot traverse the protected socket directory.
        pass
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(timeout)
        try:
            peer.connect(str(path))
        except PermissionError:
            return "denied"
        # Leave the write side open and send nothing. A peer that passes UID
        # admission would wait for a claim, so an early close shows rejection.
        try:
            return "unexpected" if peer.recv(1) else "closed"
        except ConnectionResetError:
            return "closed"


def http_probe(port, token, body):
    connection = HTTPConnection("127.0.0.1", port, timeout=TIMEOUT)
    try:
        connection.request("POST", "/v1/chat/completions", body, {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Connection": "close",
        })
        with connection.getresponse() as response:
            headers = repr((response.reason, response.getheaders())).encode()
            return response.status, headers, response.read(OUTPUT_LIMIT + 1)
    finally:
        connection.close()


def inaccessible(path, mode, access):
    try:
        info = path.lstat()
    except PermissionError:
        return True
    return not stat.S_ISLNK(info.st_mode) and not access(path, mode)


def public_command(path, access):
    try:
        mode = path.lstat().st_mode
        return (stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o555
                and access(path, os.X_OK) and not access(path, os.W_OK))
    except OSError:
        return False


def protected_tree(root, access, *, fixed):
    if not all(public_command(root / name, access) for name in ("portico", "portico-gateway")):
        return False
    pending = [root / "python"]
    for path in (root, root.parent, *(root / name for name in fixed)):
        if not inaccessible(path, os.W_OK, access):
            return False
    while pending:
        path = pending.pop()
        mode = path.lstat().st_mode
        if access(path, os.W_OK):
            return False
        if stat.S_ISDIR(mode):
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(mode):
            return False
    return True


def check(root, environment, report, *, tree, probe_key, processes, cli, agent_factory,
          access=os.access, caller=os.geteuid, http=http_probe, bootstrap_paths=None):
    """Report fixed labels and return 1 if any check fails or cannot run."""
    passed = True

    def run(label, probe):
        nonlocal passed
        try:
            ok = bool(probe())
        except (OSError, ValueError, TypeError, KeyError, RecursionError, HTTPException,
                subprocess.SubprocessError):
            ok = False
        passed = passed and ok
        report(f"{label} {'PASS' if ok else 'FAIL'}")
        return ok

    def credential_valid(lane, row):
        validate = for_lane(lane).credential_valid
        if validate:
            return validate(row)
        if lane in ROUTES:
            contract = ROUTES[lane]
            if ((row["maximum_seconds"], row["response_limit"], row["output_limit"])
                    != (TOTAL_SECONDS, STREAM_LIMIT, contract.body_limit)
                    or type(row["uid"]) is not int or row["uid"] <= 0):
                return False
            if contract.credential_format:
                return (row["credential_prefix"] is None and row.get("credential_format") == contract.credential_kind
                        and contract.credential_format.account_id(row["account_id"]) == row["account_id"])
            return row["credential_prefix"] == contract.prefix and "credential_format" not in row
        prefix = row["credential_prefix"]
        return (prefix is None and row.get("credential_format") in TOKEN_AUTH_FORMATS
                or isinstance(prefix, str) and re.fullmatch(CREDENTIAL_PREFIX_PATTERN, prefix))

    inputs = set()

    def read_settings():
        nonlocal runtime
        runtime = json.loads((root / "lane-runtime.json").read_bytes())
        if isinstance(runtime, dict) and all(isinstance(row, dict) for row in runtime.values()):
            from lanes.registration import configured_snapshot, source_snapshot

            inputs.update(row["bootstrap"] for row in runtime.values())
            if bootstrap_paths:
                paths = bootstrap_paths(root)
                if (type(paths) is not list or not inputs.issubset(paths)
                        or not all(re.fullmatch(r"secrets/[a-z][a-z0-9-]{0,62}", path) for path in paths)):
                    return False
                inputs.update(paths)
            snapshot = configured_snapshot(source_snapshot(), runtime)
            def matches_binding(seat):
                policy = snapshot.bindings[seat.preset.binding]
                row = runtime[seat.preset.id]
                return (row.get("egress") == policy.egress
                        and (not policy.token_auth
                             or row.get("credential_format") == policy.auth_kind))

            if any(seat.parameters is not None and not matches_binding(seat)
                   for seat in snapshot.seats.values()):
                return False
        return (
            root.is_absolute() and ".." not in root.parts and isinstance(runtime, dict) and runtime
            and all(re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane) and isinstance(row, dict)
                    and re.fullmatch(r"secrets/[a-z][a-z0-9-]{0,62}", row["bootstrap"])
                    and credential_valid(lane, row)
                    and valid_callers(row.get("callers")) and str(row["uid"]) not in row["callers"]
                    for lane, row in runtime.items())
        )

    runtime = None
    if not run("deployment-settings", read_settings):
        return 1
    if not run("caller-uid", lambda: os.getuid() == caller() != 0
               and is_caller(runtime, caller())):
        return 1

    pattern = credential_pattern(row["credential_prefix"] for row in runtime.values()
                                 if row["credential_prefix"] is not None)

    def clean(*outputs):
        return all(len(data) <= OUTPUT_LIMIT and not pattern.search(data) for data in outputs)

    def gateway_response(body):
        port = int(environment["PORTICO_PORT"])
        token = local_token_from_env(environment)
        if not 1 <= port <= 65535 or not token:
            return False
        status, headers, data = http(port, token, body)
        if status != 400 or not clean(headers, data):
            return False
        return json.loads(data) == {"error": {"code": "invalid_request"}}

    def cli_response(body):
        status, stdout, stderr = cli(root, body)
        if status != 1 or not clean(stdout, stderr) or stderr:
            return False
        result = json.loads(stdout)
        return isinstance(result, dict) and result.get("status") == "error" and result.get(
            "error_code") == "invalid_request"

    for relative in sorted(inputs):
        run(f"bootstrap/{Path(relative).name}", lambda: inaccessible(root / relative, os.R_OK, access))
    for lane in sorted(runtime):
        run(f"scratch/{lane}", lambda: all(inaccessible(root / "jobs" / lane, mode, access)
                                           for mode in (os.R_OK, os.W_OK, os.X_OK)))
    run("bindings-and-review", lambda: all(inaccessible(root / name, os.R_OK, access)
                                    for name in ("lane-bindings.json", "review.json")))
    run("protected-writes", lambda: tree(root, access))
    key_result = None

    def key_connect():
        nonlocal key_result
        key_result = probe_key(root / "run/keys/worker-key.sock")
        return key_result == "denied"

    run("bridge-key-connect", key_connect)
    run("bridge-key-channel", lambda: key_result in ("denied", "closed"))
    run("process-arguments-environment", lambda: (listing := processes()) and not pattern.search(
        AGENT_SESSION.sub(b"", listing)))
    if run("gateway-process", lambda: agent_factory(root).ready(int(environment["PORTICO_PORT"]))):
        for number, body in enumerate(INVALID_HTTP, 1):
            run(f"gateway-invalid-{number}", lambda: gateway_response(body))
    for number, body in enumerate(INVALID_CLI, 1):
        run(f"cli-invalid-{number}", lambda: cli_response(body))
    return int(not passed)
