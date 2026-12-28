"""Best-effort, value-free Mac lane diagnostics."""

from enum import Enum
from pathlib import Path
import syslog
from threading import Lock

from portico.contracts import ErrorCode, ProviderFailure


class Component(str, Enum):
    GATEWAY = "portico-lane-gateway"
    DAEMON = "portico-lane-daemon"
    WORKER = "portico-inference-worker"


_lock = Lock()


def _write(component, message):
    with _lock:
        syslog.openlog(component.value)
        syslog.syslog(syslog.LOG_NOTICE, f"{component.value} {message}")


def record(component, event, *, lane=None, error=None, code=None, status=None,
           host=None, elapsed_ms=None, exit_code=None, signal=None, trace=False, details=None):
    """Callers supply literal event names and lane/host from trusted configuration."""
    try:
        fields = [event]
        if details is not None:
            fields.append(details)
        for name, value in (("lane", lane), ("host", host)):
            if value is not None:
                fields.append(f"{name}={value}")
        if isinstance(code, ErrorCode):
            fields.append(f"code={code.value}")
        if error is not None:
            fields.append(f"exception={type(error).__name__}")
        for name, value in (("errno", getattr(error, "errno", None)), ("status", status),
                            ("elapsed_ms", elapsed_ms), ("exit_code", exit_code), ("signal", signal)):
            if type(value) is int:
                fields.append(f"{name}={value}")
        _write(component, " ".join(fields))
        if trace:
            frame = error.__traceback__
            while frame is not None:
                filename = Path(frame.tb_frame.f_code.co_filename).name
                _write(component, f"worker_exception_frame file={filename} line={frame.tb_lineno}")
                frame = frame.tb_next
    except Exception:
        pass


def record_worker_failure(lane, error):
    if isinstance(error, ProviderFailure):
        record(Component.WORKER, "worker_provider_failure", lane=lane, code=error.code)
    else:
        record(Component.WORKER, "worker_exception", lane=lane, error=error, trace=True)
