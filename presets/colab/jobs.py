"""Kernel-side job launcher and bounded log reader."""

from base64 import b64encode
import json
from time import monotonic, time

from lanes.api.worker_http import ResponseFailure
from portico.contracts import ErrorCode, ProviderFailure
from portico.public import read_json

from .mcp import ToolFailure, runtime_absent

# Each invocation uses fresh locals in the kernel. Inputs are JSON strings,
# and the only executable content in these helpers is owned by the lane.
KERNEL_COMMON = """
import json, os, sys
from pathlib import Path
from tempfile import NamedTemporaryFile

def write_atomic(path, value):
    with NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                            prefix=path.name + '.next-', delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(value)
            stream.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)

def public_file(path):
    content = Path('/content')
    target = Path('/') / path
    parent = target.parent.resolve()
    if content not in (parent, *parent.parents) or '.portico' in parent.relative_to(content).parts[:1]:
        raise ValueError('invalid path')
    if target.is_symlink():
        raise ValueError('invalid path')
    return target
"""

JOB_STATE = KERNEL_COMMON + """
import time

def save_state(directory, code, truncated):
    write_atomic(directory / 'state.json', json.dumps({
        'job_id': directory.name, 'exit_code': code, 'updated_at': time.time(),
        'log_truncated': truncated,
    }))
"""

# Capture the cgroup inherited by the runner and compare that same counter
# during diagnosis. v1 memory.failcnt counts allocation failures, not kills.
JOB_IDENTITY = """
def boot_id():
    try:
        return Path('/proc/sys/kernel/random/boot_id').read_text().strip() or None
    except OSError:
        return None

def proc_stat(pid):
    try:
        row = Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()
        return row[0], row[19]
    except (OSError, IndexError):
        return None, None

def oom_counter():
    try:
        for line in Path('/proc/self/cgroup').read_text().splitlines():
            _, controllers, path = line.split(':', 2)
            if not controllers:
                base, file = Path('/sys/fs/cgroup'), 'memory.events'
            elif 'memory' in controllers.split(','):
                base, file = Path('/sys/fs/cgroup/memory'), 'memory.oom_control'
            else:
                continue
            relative = Path(path.lstrip('/'))
            if '..' in relative.parts:
                continue
            try:
                for row in (base / relative / file).read_text().splitlines():
                    key, value = row.split()
                    if key == 'oom_kill':
                        return str(base / relative / file), int(value)
            except (OSError, ValueError):
                continue
    except (OSError, ValueError):
        pass
    return None, None
"""

LOST_REASONS = frozenset(("runtime_restarted", "oom_killed", "runner_terminated",
                          "runtime_unavailable", "unknown"))
CACHED_REASONS = LOST_REASONS - {"unknown", "runtime_unavailable"}

DIAGNOSE = KERNEL_COMMON + JOB_IDENTITY + """
def run(data):
    directory = Path('/content/.portico/jobs') / data['id']
    try:
        start = json.loads((directory / 'start.json').read_text())
        if start['job_id'] != data['id']:
            return {'reason': 'unknown'}
        current_boot = boot_id()
        if not current_boot or not start['boot_id']:
            return {'reason': 'unknown'}
        if start['boot_id'] != current_boot:
            reason = 'runtime_restarted'
        else:
            pid = start['pid']
            if type(pid) is not int or pid <= 0:
                return {'reason': 'unknown'}
            state, ticks = proc_stat(pid)
            if state not in (None, 'Z', 'X'):
                if start['pid_start'] is None:
                    return {'reason': 'unknown'}
                if ticks == start['pid_start']:
                    return {'reason': 'alive'}
            if state is None:
                # An unreadable /proc entry alone does not establish death.
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    pass
                except OSError:
                    return {'reason': 'unknown'}
                else:
                    return {'reason': 'unknown'}
            group, count = oom_counter()
            reason = 'runner_terminated'
            if group is not None and group == start['oom_group'] and type(start['oom_kill']) is int:
                if count > start['oom_kill']:
                    reason = 'oom_killed'
        try:
            write_atomic(directory / 'lost.json', json.dumps({'job_id': data['id'], 'reason': reason}))
        except OSError:
            pass
        return {'reason': reason}
    except (OSError, ValueError, TypeError, KeyError):
        return {'reason': 'unknown'}
"""


JOB_RUNNER = JOB_STATE + """
import subprocess, threading

directory = Path(sys.argv[1])
script = sys.argv[2]
args = json.loads(sys.argv[3])
lock_fd = int(sys.argv[4])
finished = threading.Event()
truncated = threading.Event()

def heartbeat():
    while not finished.wait(5):
        try:
            save_state(directory, None, truncated.is_set())
        except OSError:
            # A temporary filesystem error should not stop later heartbeats.
            continue

pulse = threading.Thread(target=heartbeat, daemon=True)
pulse.start()
code = 1
try:
    with (directory / 'log').open('ab') as log:
        with subprocess.Popen([sys.executable, script, *args], cwd='/content',
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, pass_fds=(lock_fd,)) as child:
            left = 64 * 1024 * 1024
            while True:
                block = child.stdout.read1(65536)
                if not block:
                    break
                if left:
                    log.write(block[:left])
                    log.flush()
                if len(block) > left:
                    truncated.set()
                left = max(0, left - len(block))
            code = child.wait()
finally:
    finished.set()
    pulse.join()
    save_state(directory, code, truncated.is_set())
"""

START = JOB_STATE + JOB_IDENTITY + """
import fcntl, subprocess, threading

def run(data):
    root = Path('/content/.portico/jobs')
    directory = root / data['id']
    started = directory / 'started'
    active = root / 'active.lock'
    if root.is_symlink() or root.parent.is_symlink() or directory.is_symlink() or active.is_symlink():
        return {'error': 'invalid_state'}
    root.mkdir(parents=True, exist_ok=True)
    if started.exists():
        return {'job_id': data['id'], 'state': 'running'}
    with active.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if started.exists():
                return {'job_id': data['id'], 'state': 'running'}
            return {'error': 'busy'}
        if started.exists():
            return {'job_id': data['id'], 'state': 'running'}
        try:
            script = public_file(data['script'])
        except ValueError:
            return {'error': 'invalid_state'}
        if not script.is_file():
            return {'error': 'invalid_state'}
        directory.mkdir(exist_ok=True)
        log = directory / 'log'
        if log.is_symlink():
            return {'error': 'invalid_state'}
        log.write_bytes(data['id'].encode('ascii'))
        save_state(directory, None, False)
        boot = boot_id()
        group, count = oom_counter()
        write_atomic(started, '2')
        try:
            child = subprocess.Popen(
                [sys.executable, '-c', data['runner'], str(directory), str(script),
                 json.dumps(data['args']), str(lock.fileno())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd='/content', start_new_session=True, pass_fds=(lock.fileno(),),
            )
        except OSError:
            save_state(directory, 1, False)
            return {'error': 'invalid_state'}
        threading.Thread(target=child.wait, daemon=True).start()
        write_atomic(directory / 'start.json', json.dumps({
            'job_id': data['id'], 'boot_id': boot, 'pid': child.pid,
            'pid_start': proc_stat(child.pid)[1], 'oom_group': group, 'oom_kill': count,
        }))
    return {'job_id': data['id'], 'state': 'running'}
"""


def helper(kernel, source, data, *, mutation=False, probe=False):
    encoded = json.dumps(data, ensure_ascii=True)
    program = source + "\nprint(json.dumps(run(json.loads(" + repr(encoded) + "))))"
    code = "exec(" + repr(program) + ", {})"
    result = kernel.probe(code) if probe else kernel.execute(code, mutation=mutation)
    failure = ErrorCode.OUTCOME_UNKNOWN if mutation else ErrorCode.UPSTREAM_FAILURE
    kernel.mcp.use_stage("kernel_helper")
    if result.get("outputTruncated"):
        raise ResponseFailure(failure, "limit")
    if result.get("executionError"):
        raise ResponseFailure(failure, "unexpected_result")
    try:
        value = read_json(result["stdout"].encode())
        if type(value) is not dict:
            raise ValueError()
    except (AttributeError, KeyError, ValueError):
        raise ResponseFailure(failure, "unexpected_result") from None
    if "error" in value:
        errors = {error.value: error for error in (ErrorCode.BUSY, ErrorCode.INVALID_STATE,
                                                   ErrorCode.OUTCOME_UNKNOWN, ErrorCode.INVALID_REQUEST)}
        code = errors.get(value["error"])
        if code is not None:
            raise ProviderFailure(code)
        raise ResponseFailure(failure, "unexpected_result")
    return value


def start(kernel, inputs, job_id):
    return helper(kernel, START, {"id": job_id, "script": inputs["script_path"],
                                  "args": inputs.get("args", []), "runner": JOB_RUNNER},
                  mutation=True)


LOG_CHUNK = 16 * 1024
JOB_ID_BYTES = 36  # Canonical ASCII UUID.


def unavailable(inputs):
    return {"state": "lost", "exit_code": None, "log_base64": "",
            "next_offset": inputs.get("log_offset", 0), "eof": True,
            "log_truncated": False, "lost_reason": "runtime_unavailable"}


def status(mcp, runtime, inputs, job_id, get_kernel):
    # UUID normalization at dispatch prevents caller-controlled path components.
    from .files import read_range

    origin = mcp.connection(runtime)
    directory = "content/.portico/jobs/" + job_id
    offset = inputs.get("log_offset", 0)
    log_limit = 64 * 1024 * 1024

    def get(file, start, length, maximum, project, *, missing=False, overlap=False):
        return read_range(mcp, origin, directory + "/" + file, start, length, maximum,
                          project, stage="job_" + file, missing=missing, overlap=overlap)

    def state(body, _total):
        value = read_json(body)
        if (type(value) is not dict or value.keys() != {"job_id", "exit_code", "updated_at", "log_truncated"}
                or value["job_id"] != job_id or type(value["updated_at"]) not in (int, float)
                or not 0 < value["updated_at"] < 2**53 or type(value["log_truncated"]) is not bool
                or value["exit_code"] is not None and
                (type(value["exit_code"]) is not int or not -255 <= value["exit_code"] <= 255)):
            raise ValueError("invalid job state")
        return value

    read_started = monotonic()
    requested_at = time()
    snapshot = get("state.json", 0, 1024, 1024, state, missing=True)
    read_ms = int((monotonic() - read_started) * 1000)
    if snapshot is None:
        return legacy_status(get, offset, log_limit)

    code = snapshot["exit_code"]
    phase = "exited" if code is not None else "running"
    if code is None and requested_at - snapshot["updated_at"] >= 30:
        phase = "lost"
    prefix = job_id.encode("ascii")
    if offset:
        def verify_prefix(body, _total):
            if body != prefix:
                raise ValueError("unexpected job log")
            return {}

        get("log", 0, len(prefix), log_limit + len(prefix), verify_prefix)

    def log(body, total):
        if not offset:
            if not body.startswith(prefix):
                raise ValueError("unexpected job log")
            body = body[len(prefix):]
        return log_result(body, total - len(prefix), offset, phase, code, snapshot["log_truncated"])

    result = get("log", offset + len(prefix) if offset else 0,
                 LOG_CHUNK if offset else LOG_CHUNK + len(prefix), log_limit + len(prefix), log, overlap=True)
    if phase == "lost":
        reason = diagnose(get, get_kernel, job_id)
        outcome = "dead" if reason in CACHED_REASONS else "unknown"
        if reason == "alive":
            outcome = "alive"
            result.update(state="running", eof=False, lost_reason=None)
        else:
            result["lost_reason"] = reason
            mcp.auth.observe("colab_job_lost", details=f"reason={reason}")
        mcp.auth.observe("colab_job_stale", details=f"result={outcome} read_ms={read_ms}")
    return result


def diagnose(get, get_kernel, job_id):
    def cached(body, _total):
        value = read_json(body)
        if (type(value) is dict and value.keys() == {"job_id", "reason"} and value["job_id"] == job_id
                and type(value["reason"]) is str and value["reason"] in CACHED_REASONS):
            return {"reason": value["reason"]}
        return None

    try:
        saved = get("lost.json", 0, 256, 256, cached, missing=True)
    except ProviderFailure as failure:
        if failure.code in (ErrorCode.REQUEST_TIMEOUT, ErrorCode.RATE_LIMITED):
            return "unknown"
        saved = None
    if saved is not None:
        return saved["reason"]

    try:
        result = helper(get_kernel(), DIAGNOSE, {"id": job_id}, probe=True)
        value = result.get("reason")
        reason = value if type(value) is str and (value == "alive" or value in CACHED_REASONS) else "unknown"
    except ProviderFailure as failure:
        reason = "unknown"
        if failure.code != ErrorCode.RATE_LIMITED and (
                runtime_absent(failure) or failure.status in (502, 503)
                or isinstance(failure, ToolFailure) and failure.grpc == "UNAVAILABLE"):
            reason = "runtime_unavailable"
    return reason


def log_result(body, total, offset, phase, code, truncated):
    return {"state": phase, "exit_code": code, "log_base64": b64encode(body).decode("ascii"),
            "next_offset": offset + len(body), "eof": phase != "running" and offset + len(body) >= total,
            "log_truncated": truncated, "lost_reason": "unknown" if phase == "lost" else None}


def legacy_status(get, offset, log_limit):
    def marker(_body, _total):
        return {}

    def started(_body, total):
        return {"legacy": total == 0}

    if get("started", 0, 1, 1, started, missing=True) != {"legacy": True}:
        raise ProviderFailure(ErrorCode.INVALID_STATE)
    exit_status = get("exit", 0, 8, 8, lambda body, _: {"code": int(body)}, missing=True)
    code = exit_status["code"] if exit_status is not None else None
    truncated = get("truncated", 0, 1, 0, marker, missing=True) is not None
    phase = "exited" if code is not None else "lost"
    result = get("log", offset, LOG_CHUNK, log_limit,
                 lambda body, size: log_result(body, size, offset, phase, code, truncated), missing=True, overlap=True)
    return result if result is not None else log_result(b"", 0, offset, phase, code, truncated)
