"""Apply the worker sandbox after the isolated interpreter has started."""

import ctypes
import os
from pathlib import Path


# Name resolution goes through mDNSResponder. The worker binding checks each
# approved HTTPS origin over the port permitted by this profile. SESSION_STATE
# covers session state and all daemon-owned ledgers.
PROFILE = """(version 1)
(allow default)
(deny process-fork)
(deny process-exec*)
(deny file-write*)
(allow file-write* (subpath (param "WORKER_SCRATCH")))
(deny file-read* file-write* (subpath (param "SESSION_STATE")))
(deny file-write-flags)
(deny network*)
(allow network-outbound
    (remote tcp "*:443")
    (remote unix-socket (path-literal "/private/var/run/mDNSResponder"))
    (remote unix-socket (path-literal (param "BRIDGE_SOCKET"))))
"""


def apply_worker_seatbelt(scratch: Path, bridge: Path, session_state: Path, *, worker_state=None):
    if not all(path.is_absolute() for path in (scratch, bridge, session_state)):
        raise ValueError("sandbox paths must be absolute")
    params = dict(WORKER_SCRATCH=scratch, BRIDGE_SOCKET=bridge, SESSION_STATE=session_state)
    profile = PROFILE
    if worker_state is not None:
        if worker_state.parent != session_state or worker_state.name == "..":
            raise ValueError("invalid worker state path")
        params["WORKER_STATE"] = worker_state
        profile += '(allow file-read* file-write* (subpath (param "WORKER_STATE")))\n'
        profile += "(deny file-write-flags)\n"
    _apply(profile, **params)


INTAKE_PROFILE = """(version 1)
(allow default)
(deny process-fork)
(deny process-exec*)
(deny file-write*)
(allow file-write* (subpath (param "INTAKE_STATE")))
(deny file-write-flags)
(deny network*)
(allow network-inbound (local unix-socket (path-literal (param "INTAKE_SOCKET"))))
(allow network-outbound
    (remote tcp "*:443")
    (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))
"""


def apply_intake_seatbelt(state: Path, listener: Path, team_sockets=(), internal=None):
    paths = {f"TEAM_SOCKET_{index}": path for index, path in enumerate(team_sockets)}
    rules = "".join(f'(allow network-outbound (remote unix-socket (path-literal (param "{key}"))))\n'
                    for key in paths)
    if internal:
        name, path = internal
        paths[name] = path
        rules += f'(allow network-inbound (local unix-socket (path-literal (param "{name}"))))\n'
    _apply(INTAKE_PROFILE + rules, INTAKE_STATE=state.resolve(), INTAKE_SOCKET=listener, **paths)


def _apply(profile, **paths):
    library = ctypes.CDLL("/usr/lib/libsandbox.1.dylib")
    initialize = library.sandbox_init_with_parameters
    initialize.argtypes = (ctypes.c_char_p, ctypes.c_uint64,
                           ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p))
    initialize.restype = ctypes.c_int
    free_error = library.sandbox_free_error
    free_error.argtypes = (ctypes.c_char_p,)
    free_error.restype = None
    values = [value for name, path in paths.items() for value in (name.encode("ascii"), os.fsencode(path))]
    parameters = (ctypes.c_char_p * (len(values) + 1))(*values, None)
    error = ctypes.c_char_p()
    try:
        if initialize(profile.encode("utf-8"), 0, parameters, ctypes.byref(error)):
            detail = error.value or b""
            if detail.rstrip().endswith(b"Operation not permitted"):
                raise PermissionError("worker sandbox initialization failed: Operation not permitted")
            raise OSError("worker sandbox initialization failed")
    finally:
        if error:
            free_error(error)


def apply_upload_seatbelt(state, bridge, control, listener, session_state, *, extra_listener=None):
    extra = """
(allow network-inbound (local unix-socket (path-literal (param "UPLOAD_SOCKET"))))
(allow network-outbound (remote unix-socket (path-literal (param "CONTROL_SOCKET"))))
"""
    paths = {}
    if extra_listener:
        paths["AWS"] = extra_listener
        extra += '(allow network-inbound (local unix-socket (path-literal (param "AWS"))))\n'
    _apply(PROFILE + extra, WORKER_SCRATCH=state.resolve(), BRIDGE_SOCKET=bridge,
           SESSION_STATE=session_state, CONTROL_SOCKET=control, UPLOAD_SOCKET=listener, **paths)


_REQUEST_FILES = """(allow sysctl-read)
(allow file-read* (subpath (param "REQUEST"))
    (subpath "/usr/lib") (subpath "/System/Library")
    (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom")
    (literal "/private/etc/localtime"))
(allow file-write* (subpath (param "REQUEST")) (literal "/dev/null"))
"""


def _ancestor_metadata(*paths):
    """The JVM aborts at startup unless it can read "/" and stat each parent of its paths."""
    parents = sorted({str(parent) for path in paths for parent in Path(path).parents})
    names = {f"PARENT_{index}": parent for index, parent in enumerate(parents)}
    rules = " ".join(f'(literal (param "{name}"))' for name in names)
    return f'(allow file-read-metadata {rules})\n', names
