"""Value-only preset catalog. No plugin imports on the bridge path."""

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
from pathlib import PurePosixPath
import re
from threading import RLock

from portico.managed import definition_json, fields, registration_index, strings
from portico.operation import PORTICO_SEAT
from . import source
from .hook_index import BridgeRule, Registration, RuntimeHooks, SectionRegistration

ENABLED = "presets/enabled.json"
_NAME = r"[a-z][a-z0-9-]*"
_PRESET = r"[a-z][a-z0-9_]*"
_MODULE = rf"(?:lanes|(?:setup|runtime)\.(?:mac|linux|common)|presets\.{_PRESET})(?:\.[a-z_][a-z0-9_]*)+"
_RESERVED = {PORTICO_SEAT, "bridge", "worker-bridge", "gateway", "admin", "default", "chat", "op",
             "passthrough", "secrets", "jobs", "state", "run", "python", "lane-runtime", "lane-bindings"}


def valid_module(value):
    return type(value) is str and re.fullmatch(_MODULE, value) is not None


def check(ok):
    if not ok:
        raise ValueError("invalid or duplicate preset registration")


def match(pattern, value):
    check(type(value) is str and re.fullmatch(pattern, value))
    return value


def unique(values):
    values = tuple(values)
    check(len(set(values)) == len(values))
    return values


def paths(values):
    return tuple(match(r"(?:lanes|presets|setup|runtime)/(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+\.(?:py|json)", path)
                 for path in strings(values))


def hook(row):
    fields(row, ("name",), ("driver", "lane", "deploy", "runtime", "relay", "files", "request",
                            "bridge_capacity", "reserved_ports", "shared_owner_field"))
    match(_NAME, row["name"])
    check(("lane" in row) != ("driver" in row) and ("deploy" in row or "runtime" in row))
    for key in ("lane", "driver", "shared_owner_field"):
        if key in row:
            match(r"[a-z][a-z0-9_-]*", row[key])
    for key in ("deploy", "runtime", "relay"):
        if key in row:
            match(_MODULE, row[key])
    request = fields(row.get("request", {}), (), ("issued_at", "separate_sweep", "restrict_reads", "worker_state"))
    check(all(type(v) is bool for v in request.values()))
    ports = row.get("reserved_ports", [])
    check(type(ports) is list and all(type(p) is int and 0 < p <= 65535 for p in ports))
    capacity = row.get("bridge_capacity", 1)
    check(type(capacity) is int and capacity > 0)
    return Registration(**dict(row, request=RuntimeHooks(**request), files=paths(row.get("files", [])),
                               reserved_ports=unique(ports)))


def bridge(row):
    fields(row, ("section", "title", "items", "bootstrap"), ("keyless", "limit"))
    match(r"[a-z][a-z0-9_]*", row["section"])
    match(r"secrets/[A-Za-z0-9_-]+", row["bootstrap"])
    check(type(row["title"]) is str and row["title"])
    limit = row.get("limit", 4096)
    check(type(limit) is int and 0 < limit <= 4096)
    check(type(row["items"]) is list and row["items"])
    for pair in row["items"]:
        check(type(pair) is list and len(pair) == 2)
        match(_NAME, pair[0])
        match(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", pair[1])
    return BridgeRule(**dict(row, items=tuple(map(tuple, row["items"])),
                             keyless=tuple(match(_NAME, key) for key in strings(row.get("keyless", [])))))


def uids(values):
    check(type(values) is list and all(type(v) is int and 0 < v < 2**32 - 1 for v in values))
    return unique(values)


def mobile(row):
    fields(row, ("module", "team", "packages", "lanes", "socket", "peer_uid", "intake_uid"))
    match(_MODULE, row["module"])
    match("[A-Z0-9]{10}", row["team"])
    match(_NAME, row["socket"])
    check(strings(row["packages"]) and type(row["lanes"]) is dict and row["lanes"])
    for package in row["packages"]:
        match(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", package)
    for lane in row["lanes"]:
        match(_NAME, lane)
    uids([row["peer_uid"], row["intake_uid"], *row["lanes"].values()])
    return row


def descriptor(rows):
    data = json.dumps(dict(schema_version=1, lanes=rows), separators=(",", ":")).encode()
    registration_index(data)
    return data


def ordered(row):
    check(type(row) is dict)
    order = row.get("order", 0)
    check(type(order) is int and order >= 0)
    return order, {k: v for k, v in row.items() if k != "order"}


class Preset:
    def __init__(self, name, raw):
        data = fields(definition_json(raw), ("name",), ("lanes", "rename", "plugins", "route_plugins", "hooks", "sections",
                      "deployment_shapes", "discovery", "bridge", "mobile", "files", "reserved_uids", "reserved_names", "platform_files", "requires"))
        check(data["name"] == match(_PRESET, name))
        for k, value in data.items():
            if k not in ("name", "reserved_uids", "platform_files", "requires"):
                check(type(value) is list and value)
        self.requires = {os: tuple(match(_PRESET, dep) for dep in strings(deps)) for os, deps in fields(data.get("requires", {}), (), ("mac", "linux")).items()}
        self.raw = raw
        self.lanes = [ordered(row) for row in data.get("lanes", [])]
        descriptor([row for _, row in self.lanes])
        for _, row in self.lanes:
            if "sessions" in row:
                roles = fields(row["sessions"], ("create", "status", "delete", "reconcile", "uses"), ("keepalive",))
                check(type(roles["uses"]) is dict)
                check(all(type(op) is str and op in row["operations"] for k, op in roles.items() if k != "uses"))
                check(all(k in row["operations"] and v in row["operations"] for k, v in roles["uses"].items()))
                unique([v for k, v in roles.items() if k != "uses"] + list(roles["uses"].values()))
        self.plugins = tuple(match(_MODULE, m) for m in strings(data.get("plugins", [])))
        self.route_plugins = tuple(match(_MODULE, m) for m in strings(data.get("route_plugins", [])))
        check(not self.lanes or self.plugins)
        self.discovery = tuple(match(_MODULE, m) for m in strings(data.get("discovery", [])))
        self.platform_files = {k: paths(v) for k, v in fields(data.get("platform_files", {}), (), ("mac", "linux")).items()}
        self.files = paths(data.get("files", []))
        self.hooks = tuple(map(hook, data.get("hooks", [])))
        self.sections = []
        for entry in data.get("sections", []):
            order, row = ordered(entry)
            fields(row, ("name", "platform", "module"))
            match(r"[a-z][a-z0-9_]*", row["name"])
            match("linux|mac", row["platform"])
            match(_MODULE, row["module"])
            self.sections.append((order, SectionRegistration(**row)))
        self.rules = tuple(map(bridge, data.get("bridge", [])))
        self.deployment_shapes = {}
        for row in data.get("deployment_shapes", []):
            fields(row, ("lane", "format"))
            lane = match(_NAME, row["lane"])
            check(lane not in self.deployment_shapes and any(lane in dict(rule.items) for rule in self.rules))
            check(row["format"] in ("aws-keys", "git-credentials"))
            self.deployment_shapes[lane] = row["format"]
        self.mobile = tuple(map(mobile, data.get("mobile", [])))
        self.uids = {os: uids(ids) for os, ids in fields(data.get("reserved_uids", {}), (), ("mac", "linux")).items()}
        self.reserved = strings(data.get("reserved_names", []))
        self.rename = set(strings(data.get("rename", [])))
        check(self.rename <= {r["id"] for _, r in self.lanes if r.get("shape") == "op"})
        check(self.lanes or self.sections or self.plugins or self.discovery or self.rules or self.mobile)


def catalog():
    root = source.ROOT / "presets"
    check(root.is_dir() and not root.is_symlink())
    result = {}
    for folder in sorted(root.iterdir()):
        if folder.name == "enabled.json":
            continue
        check(not folder.is_symlink())
        path = folder / "preset.json"
        if path.is_symlink() or path.is_file():
            result[folder.name] = Preset(folder.name, source.read_source(str(path.relative_to(source.ROOT))))
    return result


def selection(data, available):
    if type(data) is not dict:
        raise ValueError("presets must be an object")
    if data.keys() - available.keys():
        raise ValueError("unknown preset or missing preset.json")
    result = {}
    for name, options in sorted(data.items()):
        lanes = fields(options, (), ("lanes",)).get("lanes", {})
        check(type(lanes) is dict and lanes.keys() <= available[name].rename)
        for lane in lanes.values():
            match("[a-z][a-z0-9-]{0,23}", lane)
        changes = {k: v for k, v in lanes.items() if k != v}
        result[name] = {"lanes": changes} if changes else {}
    return result


def encode_options(options):
    return (json.dumps(options, sort_keys=True, indent=2) + "\n").encode()


class Selection:
    def __init__(self, data, *, checkout_defaults=False):
        self.available = catalog()
        if checkout_defaults and type(data) is dict:
            data = data.copy()
            for name in data.keys() - self.available.keys():
                directory = source.ROOT / "presets" / match(_PRESET, name)
                if data[name] == {} and not directory.exists():
                    del data[name]
        self.options = selection(data, self.available)
        self.encoded = encode_options(self.options)
        self.active = [self.available[k] for k in self.options]
        self.cache = {}
        all_presets = self.available.values()
        rows = [r for p in all_presets for _, r in p.lanes]
        descriptor(rows)
        self.reserved_routes = frozenset(r["id"] for r in rows if r["shape"] == "passthrough")
        self.rules = tuple(r for p in all_presets for r in p.rules)
        unique(r.section for r in self.rules)
        unique(item for r in self.rules for _, item in r.items)
        self.mobile = [m for p in all_presets for m in p.mobile]
        unique(m["module"] for m in self.mobile)
        unique(m["team"] for m in self.mobile)
        unique(pkg.lower() for m in self.mobile for pkg in m["packages"])
        unique(uid for m in self.mobile for uid in (*m["lanes"].values(), m["peer_uid"], m["intake_uid"]))
        sections = unique((s.platform, s.name) for p in all_presets for _, s in p.sections)
        reserved = _RESERVED | {name for _, name in sections} | {n for p in all_presets for n in p.reserved}
        reserved.update(unique(n for rule in self.rules for n in (*(lane for lane, _ in rule.items), *rule.keyless)))
        reserved.update(unique(n for m in self.mobile for n in (*m["lanes"], m["socket"])))
        defaults = {row["id"] for row in rows}
        check(not defaults & reserved)
        self.aliases = {k: v for opts in self.options.values() for k, v in opts.get("lanes", {}).items()}
        check(not (set(unique(self.aliases.values())) & (reserved | defaults)))
        self.definitions = {}
        self.resources = {}
        self.rows = []
        for _, row in sorted((e for p in self.active for e in p.lanes), key=lambda e: e[0]):
            lane = row["id"]
            if lane in self.aliases:
                row = dict(row, id=self.aliases[lane])
            self.rows.append(row)
        self.registry = descriptor(self.rows)
        self.sections = tuple(s for _, s in sorted((e for p in self.active for e in p.sections), key=lambda e: e[0]))
        self.hooks = tuple(h for p in self.active for h in p.hooks)
        self.capacities = {}
        unique(h.name for p in all_presets for h in p.hooks)
        unique(m for p in all_presets for m in p.discovery)
        for p in all_presets:
            claimed = set()
            for h in p.hooks:
                targets = [r["id"] for _, r in p.lanes if r["id"] == h.lane or r["driver"] == h.driver]
                check(targets and not claimed.intersection(targets))
                claimed.update(targets)
                if p in self.active:
                    for lane in targets:
                        key = self.aliases.get(lane, lane)
                        check(key not in self.capacities)
                        self.capacities[key] = h.bridge_capacity
        self.route_plugins = unique(m for p in self.active for m in p.route_plugins)
        self.plugins = tuple(dict.fromkeys(m for p in self.active for m in (*p.plugins, *p.route_plugins)))
        self.discovery = tuple(m for p in self.active for m in p.discovery)
        self.sources = tuple(m["module"] for p in self.active for m in p.mobile)

    def definition(self, path, data):
        if path not in self.definitions:
            return data
        old, new = self.definitions[path]
        value = definition_json(data)
        check(type(value) is dict and value.get("id") == old and value.get("shape") == "op"
              and type(value.get("seats")) is list and len(value["seats"]) == 1)
        seat, = value["seats"]
        check(type(seat) is dict and seat.get("id") == old)
        if old == new:
            return data
        value["id"] = seat["id"] = new
        if seat.get("upstream_model") == old:
            seat["upstream_model"] = new
        return json.dumps(value).encode()

    def read(self, path, reader):
        if path in self.resources:
            return self.resources[path]
        return reader(path)

    def prepare(self):
        modules = [*self.plugins, *self.discovery, *self.sources, *(s.module for s in self.sections)]
        modules.extend(m for h in self.hooks for m in (h.deploy, h.runtime, h.relay) if m)
        for module in modules:
            source.checked_path(module.replace(".", "/") + ".py")
        for p in self.active:
            for _, row in p.lanes:
                lane = row["id"]
                path = row["definition"]
                help_path = str(PurePosixPath(path).with_name("help.json"))
                if path.startswith("presets/"):
                    for resource in (path, help_path):
                        self.resources[resource] = source.read_source(resource)
                if lane in p.rename:
                    self.definitions[path] = lane, self.aliases.get(lane, lane)
                    self.definition(path, self.read(path, source.read_source))
        return self


_scope = ContextVar("preset_selection", default=None)
_lock = RLock()
_runtime = None
_command = ContextVar("deployment_command", default=False)


def command(fn):
    """Keep the first reviewed selection through the entire administration command."""
    @wraps(fn)
    def run(*args, **kwargs):
        scope = _scope.set(None)
        token = _command.set(True)
        try:
            return fn(*args, **kwargs)
        finally:
            _command.reset(token)
            _scope.reset(scope)
    return run


def runtime_loaded():
    return _runtime is not None and _scope.get() is None


def current():
    selected = _scope.get()
    if selected is not None:
        return selected
    global _runtime
    with _lock:
        if _runtime is None:
            raw = source.read_source(ENABLED)
            options = definition_json(raw)
            # Installed selections must match the reviewed bytes exactly.
            checkout = source.checkout()
            if checkout:
                check(type(options) is dict and raw == encode_options(options))
                options = source.with_site(options, "presets.json")
            selected = Selection(options, checkout_defaults=checkout).prepare()
            if not checkout:
                check(raw == selected.encoded)
            _runtime = selected
        return _runtime


@contextmanager
def using(options):
    previous = _scope.get()
    if previous is not None:
        if previous.options == selection(options, previous.available):
            yield previous
            return
        if _command.get():
            raise ValueError("deployment preset selection changed")
    selected = Selection(options).prepare()
    token = _scope.set(selected)
    try:
        yield selected
    finally:
        if not _command.get():
            _scope.reset(token)


def deployment(fn):
    @wraps(fn)
    def call(settings, *args, **kwargs):
        with using(settings.get("presets")):
            return fn(settings, *args, **kwargs)
    return call


def cached(factory):
    def get():
        selected = current()
        if factory not in selected.cache:
            selected.cache[factory] = factory(selected)
        return selected.cache[factory]
    return get


class Table(Mapping):
    def __init__(self, factory):
        self.get_table = cached(factory)

    def __iter__(self):
        return iter(self.get_table())

    def __getitem__(self, key):
        return self.get_table()[key]

    def __len__(self):
        return len(self.get_table())

    def copy(self):
        return dict(self.get_table())


class Entries(Sequence):
    def __init__(self, factory):
        self.entries = cached(factory)

    def __getitem__(self, key):
        return self.entries()[key]

    def __len__(self):
        return len(self.entries())


def registry_bytes():
    return current().registry


def empty_deployment(runtime):
    return runtime == {} and not current().rows
