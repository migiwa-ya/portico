"""Fixed CLI diagnostics for deployment review failures."""

import json
import subprocess


VERIFICATION_ERRORS = (ValueError, subprocess.CalledProcessError, FileNotFoundError,
                       NotADirectoryError, IsADirectoryError, PermissionError)
INVALID_DATA = "invalid deployment configuration or verification data"


def reason(error, commands, value_reason):
    if isinstance(error, json.JSONDecodeError):
        return "invalid JSON in verification data"
    if isinstance(error, UnicodeError):
        return "invalid text encoding in verification data"
    if isinstance(error, ValueError):
        # Validators may append paths or lists. The caller must also allowlist the prefix.
        return value_reason(str(error).partition(": ")[0])
    if isinstance(error, subprocess.CalledProcessError):
        command = error.cmd[0] if error.cmd else None
        return commands.get(command, "runtime or library inspection failed")
    if isinstance(error, FileNotFoundError):
        return "required verification file or command not found"
    if isinstance(error, (NotADirectoryError, IsADirectoryError)):
        return "unexpected verification path type"
    if isinstance(error, PermissionError):
        return "permission denied during deployment verification"
    raise error
