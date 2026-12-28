"""Relative Unix socket layout shared by dedicated lanes."""

import re

KEY_SOCKET = "run/keys/worker-key.sock"


def lane_socket_path(root, lane):
    return str(root / "run" / (lane + ".sock"))


def valid_script(script):
    return type(script) is str and re.fullmatch(r"(?:runtime|presets)(?:/[a-z][a-z0-9_]*)+\.py", script) is not None
