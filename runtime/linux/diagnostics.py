"""Best-effort stderr diagnostics with a fixed set of output fields."""

from enum import Enum
import re
import sys

from portico.contracts import ErrorCode, ProviderFailure


class Code(str, Enum):
    PEER_UID_MISMATCH = "peer_uid_mismatch"
    PEER_CGROUP_MISMATCH = "peer_cgroup_mismatch"
    PEER_PROCESS_CHANGED = "peer_process_changed"
    PEER_PROCESS_EXITED = "peer_process_exited"
    MISSING_DIRECTORY = "missing_directory"
    INVALID_NAME = "invalid_name"
    INVALID_DIRECTORY = "invalid_directory"
    UNPROTECTED_DIRECTORY = "unprotected_directory"
    UNPROTECTED_COPY = "unprotected_copy"
    INVALID_FORMAT = "invalid_format"
    IO_FAILED = "io_failed"
    SIGNALLED = "signalled"


_enabled = True


def silence():
    """Keep stderr empty, e.g. for the single-shot CLI whose callers parse stdout and expect no stderr."""
    global _enabled
    _enabled = False


def record(event, *, lane=None, code=None, error=None, elapsed_ms=None, exit_code=None, signal=None, count=None, details=None, **_):
    """Use literal events and lane names from approved configuration."""
    if not _enabled:
        return
    try:
        fields = [event]
        if details is not None:
            fields.append(details)
        if isinstance(lane, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]*", lane):
            fields.append(f"lane={lane}")
        if type(signal) is int:
            code = Code.SIGNALLED
        if isinstance(code, (Code, ErrorCode)):
            fields.append(f"code={code.value}")
        errno = error.errno if isinstance(error, OSError) else None
        for name, value in (("errno", errno), ("elapsed_ms", elapsed_ms), ("exit_code", exit_code), ("count", count)):
            if type(value) is int:
                fields.append(f"{name}={value}")
        sys.stderr.write(" ".join(fields) + "\n")
        sys.stderr.flush()
    except Exception:
        # A closed or unavailable log stream must not change the request outcome.
        pass


def record_worker_failure(lane, error):
    if isinstance(error, ProviderFailure):
        record("worker_provider_failure", lane=lane, code=error.code)
    else:
        record("worker_exception", lane=lane, error=error)
