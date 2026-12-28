"""Exercise a disposable Colab session through the deployed entry CLI."""

import argparse
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic, sleep
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from portico.broker import MAX_TIMEOUT
from portico.callers import MAX_ACTIVE, caller_seats
from portico.contracts import ErrorCode
from portico.operation import ID

CPU = "colab-cpu"
GPU_NAMES = {"colab-t4": "T4", "colab-l4": "L4", "colab-a100": "A100"}
MIB = 1024 * 1024
TRANSFER_BLOCK = 8 * MIB
TRANSFER = bytes(range(256)) * (9 * MIB // 256)
JOB_LOG = b"portico-acceptance\n" * 1000
SWEEP_TIMEOUT = 240
ERROR_CODES = frozenset(code.value for code in ErrorCode)


class Failed(Exception):
    def __init__(self, reason, *, operation=None):
        super().__init__(reason)
        self.reason = reason
        self.operation = operation


class Rejected(Failed):
    def __init__(self, code):
        super().__init__(code if type(code) is str and code in ERROR_CODES else "invalid-error-code")


def require(condition, reason):
    if not condition:
        raise Failed(reason)


def failure_line(label, elapsed, reason, operation):
    return f"{label} FAIL {elapsed:.3f}s reason={reason} operation={operation}"


def gateway(root, operation, model, inputs, *, timeout=MAX_TIMEOUT + 5):
    entry = root / "portico"
    require(entry.is_file() and os.access(entry, os.X_OK), "entry-gateway")
    command = [str(entry)]
    request = json.dumps({"operation": operation, "model": model, "input": inputs}).encode("ascii")
    reply = subprocess.run(command, input=request, capture_output=True, timeout=timeout,
                           env={"PATH": "/usr/bin:/bin"})
    require(not reply.stderr, "gateway-stderr")
    require(reply.returncode == 0 or (reply.returncode == 1 and reply.stdout), "gateway-exit")
    require(len(reply.stdout) <= 16 * MIB, "gateway-output-size")
    try:
        value = json.loads(reply.stdout)
    except (ValueError, RecursionError):
        raise Failed("invalid-json") from None
    require(type(value) is dict, "gateway-envelope")
    if reply.returncode == 1 and value.get("status") == "error":
        raise Rejected(value.get("error_code"))
    require(reply.returncode == 0, "gateway-exit")
    require(value.get("operation") == operation and value.get("model") == model
            and type(value.get("result")) is dict, "gateway-envelope")
    return value["result"]


def accept(call, report=print, *, seat=CPU, clock=monotonic, pause=sleep):
    sessions = set()
    session_id = None
    initial_idle_expiry = None
    directory = "content/portico-acceptance-" + uuid4().hex
    last_operation = "entry"

    def request(operation, model, inputs):
        nonlocal last_operation
        last_operation = operation
        return call(operation, model, inputs)

    def stage(label, function):
        nonlocal last_operation
        last_operation = "entry"
        start = clock()
        try:
            detail = function()
        except Failed as error:
            if (isinstance(error, Rejected) and error.reason == "capacity_unavailable"
                    and last_operation == "session.create"):
                report("session-create SKIP reason=capacity_unavailable")
                return 3
            reason = error.reason
            last_operation = error.operation or last_operation
        except (TimeoutError, subprocess.TimeoutExpired):
            reason = "timeout"
        except (OSError, subprocess.SubprocessError):
            reason = "gateway-exit"
        except (ValueError, TypeError, KeyError, RecursionError):
            reason = "invalid-result"
        else:
            suffix = f" {detail}" if detail else ""
            report(f"{label} PASS {clock() - start:.3f}s{suffix}")
            return 0
        report(failure_line(label, clock() - start, reason, last_operation))
        return 1

    def create(request_id, **options):
        value = request("session.create", seat, {"client_request_id": request_id, **options})
        ident = value.get("session_id")
        require(type(ident) is str and ID.fullmatch(ident), "session-create-id")
        if value.get("state") != "deleted":
            sessions.add(ident)
        return value

    def use(operation, **inputs):
        return request(operation, seat, {"session_id": session_id, **inputs})

    def active_session():
        nonlocal session_id, initial_idle_expiry
        key = str(uuid4())
        first = create(key)
        session_id = first["session_id"]
        initial_idle_expiry = first["idle_expires_at"]
        require(first["state"] == "ready", "session-create-state")
        require(create(key) == first, "session-create-idempotency")
        for active_count in range(1, MAX_ACTIVE + 1):
            try:
                extra = create(str(uuid4()))
            except Rejected as error:
                if error.reason != "busy":
                    raise
                delete_sessions(sessions - {session_id})
                return f"max_active={active_count}"
            require(extra["state"] == "ready", "session-create-state")
        raise Failed("expected-rejection")

    def session_reads():
        cursors = set()
        options = {"limit": 50}
        while True:
            page = request("session.list", seat, options)
            if any(item["session_id"] == session_id and item["state"] == "ready" for item in page["items"]):
                break
            cursor = page["next_cursor"]
            require(type(cursor) is str and cursor and cursor not in cursors, "session-list-cursor")
            cursors.add(cursor)
            options["cursor"] = cursor
        before = use("session.status")
        pause(2)
        after = use("session.status")
        require(before["state"] == after["state"] == "ready", "session-status-state")
        require(after["session_id"] == session_id, "session-status-id")
        require(type(before["idle_expires_at"]) is str
                and before["idle_expires_at"] == after["idle_expires_at"] == initial_idle_expiry,
                "session-status-idle-expiry")
        require(type(before["last_active_at"]) is str and before["last_active_at"] == after["last_active_at"],
                "session-status-last-active")

    def execute():
        result = use("colab.exec", code="print('portico-acceptance')")
        require(result["state"] == "ok", "exec-success-state")
        require(result["stdout"] == "portico-acceptance\n", "exec-stdout")
        result = use("colab.exec", code="raise RuntimeError('portico-acceptance')")
        require(result["state"] == "failed", "exec-failure-state")
        require("RuntimeError" in result["stderr"] and "portico-acceptance" in result["stderr"],
                "exec-failure-stderr")
        if seat in GPU_NAMES:
            result = use("colab.exec", code=(
                "import subprocess\n"
                "print(subprocess.check_output(['nvidia-smi', '--query-gpu=name', "
                "'--format=csv,noheader'], text=True), end='')"
            ))
            require(result["state"] == "ok", "exec-gpu-state")
            require(GPU_NAMES[seat] in result["stdout"], "exec-gpu-name")
        result = use("colab.exec", code=f"from pathlib import Path\nPath('/{directory}').mkdir()")
        require(result["state"] == "ok", "exec-mkdir-state")

    def round_trip(path, payload, upload_block):
        transfer_id = str(uuid4())
        for index, offset in enumerate(range(0, len(payload), upload_block), 1):
            end = min(offset + upload_block, len(payload))
            final = end == len(payload)
            data = base64.b64encode(payload[offset:end]).decode("ascii")
            reply = use("colab.upload", path=path, transfer_id=transfer_id, index=index, final=final, data_base64=data)
            require(reply["next_index"] == index + 1 and reply["bytes_received"] == end
                    and reply["complete"] is final, "upload-progress")
        actual = sha256()
        for offset in range(0, len(payload), TRANSFER_BLOCK):
            end = min(offset + TRANSFER_BLOCK, len(payload))
            reply = use("colab.download", path=path, offset=offset, length=end - offset)
            block = base64.b64decode(reply["data_base64"], validate=True)
            require(len(block) == end - offset and reply["next_offset"] == end
                    and reply["total_bytes"] == len(payload) and reply["eof"] is (end == len(payload)),
                    "download-progress")
            actual.update(block)
        require(actual.digest() == sha256(payload).digest(), "download-sha256")

    def files():
        small = TRANSFER[:1024]
        round_trip(directory + "/small.bin", small, len(small))
        round_trip(directory + "/data.bin", TRANSFER, TRANSFER_BLOCK)

    def job():
        path = directory + "/job.py"
        script = "print('portico-acceptance\\n' * 1000, end='')\nraise SystemExit(7)\n"
        written = use("colab.exec", code=f"from pathlib import Path\nPath('/{path}').write_text({script!r})")
        require(written["state"] == "ok", "job-script-state")
        args = {"client_request_id": str(uuid4()), "script_path": path}
        first = use("colab.job.start", **args)
        ident = first.get("job_id")
        require(type(ident) is str and ident, "job-start-id")
        require(first.get("state") == "running", "job-start-state")
        require(use("colab.job.start", **args).get("job_id") == ident, "job-start-idempotency")
        log = bytearray()
        status_operation = "colab.job.status"
        end = clock() + 90
        while clock() < end:
            reply = use(status_operation, job_id=ident, log_offset=len(log))
            log.extend(base64.b64decode(reply["log_base64"], validate=True))
            require(reply.get("next_offset") == len(log) <= len(JOB_LOG), "job-status-offset")
            require(reply.get("log_truncated") is False, "job-log-truncated")
            state = reply.get("state")
            require(state in ("running", "exited"), "job-status-state")
            if state == "exited" and reply["eof"] is True:
                require(reply.get("exit_code") == 7, "job-exit-code")
                require(log == JOB_LOG, "job-log-mismatch")
                return
            pause(3)
        raise Failed("timeout", operation=status_operation)

    def delete():
        expected = {"session_id": session_id, "state": "deleted"}
        require(use("session.delete") == expected, "session-delete-result")
        require(use("session.delete") == expected, "session-delete-idempotency")
        sessions.remove(session_id)

    def idle_sweep():
        nonlocal session_id
        value = create(str(uuid4()), idle_timeout_s=60)
        session_id = value["session_id"]
        require(value["state"] == "ready", "session-create-state")
        start = clock()
        pause(60)
        while clock() - start < SWEEP_TIMEOUT:
            status = use("session.status")
            require(status["session_id"] == session_id, "session-status-id")
            require(status["idle_expires_at"] == value["idle_expires_at"], "session-status-idle-expiry")
            if status["state"] == "deleted":
                sessions.remove(session_id)
                return
            pause(5)
        raise Failed("timeout", operation="session.status")

    def delete_sessions(ids):
        first_error = None
        for ident in sorted(ids):
            try:
                value = request("session.delete", seat, {"session_id": ident})
                require(value == {"session_id": ident, "state": "deleted"}, "session-delete-result")
            except (Failed, OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError,
                    RecursionError) as error:
                if first_error is None:
                    first_error = error
            else:
                sessions.remove(ident)
        return first_error

    def cleanup():
        first_error = delete_sessions(sessions)
        if first_error is not None:
            raise first_error

    stages = (("session-create", active_session), ("session-status-list", session_reads),
              ("colab-exec", execute), ("colab-transfer-sha256", files), ("colab-job", job),
              ("session-delete", delete), ("session-idle-sweep", idle_sweep))
    status = 0
    cleanup_status = 0
    try:
        for label, function in stages:
            status = stage(label, function)
            if status:
                break
    finally:
        if sessions:
            cleanup_status = stage("session-cleanup", cleanup)
    return status or cleanup_status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deployment_root", type=Path)
    parser.add_argument("--seat", choices=(CPU, *GPU_NAMES), default=CPU)
    args = parser.parse_args()
    start = monotonic()
    try:
        require(args.deployment_root.is_absolute(), "entry-root")
        require(os.getuid() == os.geteuid() != 0, "entry-uid")
        runtime = json.loads((args.deployment_root / "lane-runtime.json").read_bytes())["colab-gpu"]
        require(args.seat in caller_seats(runtime, os.geteuid()), "entry-caller-uid")
    except Failed as error:
        reason = error.reason
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        reason = "entry-runtime"
    else:
        print(f"entry-uid PASS {monotonic() - start:.3f}s", flush=True)
        return accept(lambda *request: gateway(args.deployment_root, *request),
                      lambda line: print(line, flush=True), seat=args.seat)
    print(failure_line("entry-uid", monotonic() - start, reason, "entry"), flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
