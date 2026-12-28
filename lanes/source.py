"""Read approved definitions without importing drivers."""

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def checked_path(name):
    path = ROOT / name
    if not path.is_relative_to(ROOT) or ".." in path.parts:
        raise ValueError("invalid lane registration path")
    for entry in (path, *path.parents):
        if entry == ROOT:
            break
        if entry.is_symlink():
            raise ValueError("symlink in lane registration")
    return path


def read_source(name):
    return checked_path(name).read_bytes()


def checkout():
    return (ROOT / "setup/template_cli.py").is_file()


def with_site(defaults, name):
    from portico.managed import definition_json

    path = checked_path("site/" + name)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return defaults
    extra = definition_json(raw)
    if type(extra) is not dict or defaults.keys() & extra.keys():
        raise ValueError("invalid or duplicate site registration")
    return defaults | extra


SHARED_FILES = {
    "lanes/" + path for path in (
        "__init__.py", "hook_index.py", "hooks.py", "discovery.py", "plugins.py", "presets.py",
        "registration.py", "source.py", "api/__init__.py", "api/google_oauth.py", "api/http_transport.py",
        "api/jwt_credentials.py", "api/jwt_signing.py", "api/oauth.py", "passthrough.py",
        "api/passthrough_worker.py",
        "api/worker_http.py",
    )
}
