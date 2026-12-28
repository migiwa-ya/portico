"""Mac section contracts. Build and administration only."""

from dataclasses import dataclass, replace
import re
from typing import Callable, Optional

from lanes.hooks import SectionHooks, section_hooks


@dataclass(frozen=True)
class BridgeJob:
    lane: str
    uid: int
    script: str
    item: Optional[str] = None
    concurrency: int = 1
    lease_seconds: int = 600
    keys: tuple = ("lane_id", "request_id", "expires_at")


@dataclass(frozen=True)
class BridgeRule:
    shape: str
    format: str
    script: str
    accepts: Callable
    fields: tuple = ()
    prefix: str = ""
    fixed: tuple = ()
    exclusive: bool = True
    on_invalid: str = "eof"


@dataclass(frozen=True)
class RunnerGroup:
    field: str
    name: Optional[str]
    invalid: str
    inconsistent: str
    membership: str

    def members(self, callers):
        return {name: row for name, row in callers.items() if self.field in row}

    def gid(self, callers):
        ids = {row[self.field] for row in self.members(callers).values()}
        if len(ids) != 1:
            raise ValueError(self.inconsistent)
        return ids.pop()


@dataclass(frozen=True)
class CallerGroup:
    name: str
    gid: int
    members: tuple
    invalid: str


@dataclass(frozen=True)
class MacSection(SectionHooks):
    template: Optional[Callable] = None
    options: tuple = ()
    extra_options: Optional[Callable] = None
    arguments: tuple = ()
    runner: Optional[RunnerGroup] = None
    reserved_names: tuple = ()
    jobs: Optional[Callable] = None
    shapes: Optional[Callable] = None
    bindings: Optional[Callable] = None
    file_groups: Optional[Callable] = None
    scratch: Optional[Callable] = None
    intakes: tuple = ()
    states: Optional[Callable] = None
    payload: Optional[Callable] = None
    tools: Optional[Callable] = None
    unexpected_archive: str = "unexpected tool archive"
    uninstall: Optional[Callable] = None
    installed_reasons: tuple = ()
    project: Optional[Callable] = None
    finalize: Optional[Callable] = None
    caller_group: Optional[Callable] = None
    discovery: Optional[Callable] = None
    installed_check: Optional[Callable] = None
    non_worker_uids: tuple = ()
    reservations: Optional[Callable] = None
    rules: Optional[Callable] = None
    reason_name: str = ""  # Keep diagnostics stable across section renames.
    identity_error: str = "duplicate section identity"
    package: tuple = ()
    compile_files: Optional[Callable] = None
    check_file: Optional[Callable] = None
    preflight: Optional[Callable] = None
    private_groups: Optional[Callable] = None
    directories: Optional[Callable] = None
    retained: Optional[Callable] = None
    prepare: Optional[Callable] = None
    cleanup: Optional[Callable] = None
    check_caller: Optional[Callable] = None
    listeners: Optional[Callable] = None


def registered(settings=None):
    reserved = set()
    for name, hooks in section_hooks(settings, platform="mac"):
        if not isinstance(hooks, MacSection) or hooks == MacSection():
            raise ValueError("invalid Mac section")
        for key in ("template", "jobs", "shapes", "bindings", "file_groups", "scratch", "states",
                    "project", "finalize", "caller_group", "discovery", "installed_check",
                    "reservations", "rules", "compile_files", "check_file", "preflight",
                    "private_groups", "directories", "retained", "prepare", "cleanup", "check_caller", "listeners",
                    "payload", "tools", "uninstall", "extra_options"):
            value = getattr(hooks, key)
            if value is not None and not callable(value):
                raise ValueError("invalid Mac section callback")
        if hooks.extra_options:
            hooks = replace(hooks, options=hooks.options + hooks.extra_options())
        for names in (hooks.package, hooks.options, hooks.intakes,
                      hooks.reserved_names, hooks.installed_reasons):
            if type(names) is not tuple or any(type(value) is not str or not value for value in names):
                raise ValueError("invalid Mac section metadata")
        if (type(hooks.reason_name) is not str or type(hooks.identity_error) is not str or not hooks.identity_error
                or hooks.reservations and (not hooks.project or not hooks.accounts or hooks.finalize or hooks.caller_group)
                or hooks.discovery and not hooks.caller_group):
            raise ValueError("invalid Mac section metadata")
        ids = hooks.non_worker_uids
        if (type(ids) is not tuple
                or any(type(uid) is not int or not 0 < uid < 2**32 - 1 for uid in ids)
                or len(set(ids)) != len(ids) or reserved.intersection(ids)):
            raise ValueError("invalid Mac section metadata")
        reserved.update(ids)
        group = hooks.runner
        if group is not None and (not isinstance(group, RunnerGroup)
                                  or any(type(x) is not str or not x for x in (
                                      group.field, group.invalid, group.inconsistent, group.membership))
                                  or group.name is not None and (type(group.name) is not str or not group.name)):
            raise ValueError("invalid runner group")
        yield name, hooks


def runners(settings=None):
    result = {}
    for name, hooks in registered(settings):
        if group := hooks.runner:
            if (not group.field.isidentifier() or group.field in result
                    or group.name is not None and any(other.name == group.name for _, other in result.values())):
                raise ValueError("invalid runner group")
            result[group.field] = name, group
    return result


def caller_groups(settings):
    from runtime.mac import ACCOUNT_NAME_PATTERN
    from .callers import NAME

    result = {}
    for _, hooks in registered(settings):
        if not hooks.caller_group:
            continue
        group = hooks.caller_group()
        if (type(group) is not CallerGroup or type(group.name) is not str
                or not re.fullmatch(ACCOUNT_NAME_PATTERN, group.name) or group.name in result
                or type(group.gid) is not int or not 0 < group.gid < 2**32 - 1
                or any(other.gid == group.gid for other in result.values())
                or type(group.invalid) is not str or not group.invalid
                or type(group.members) is not tuple or not group.members):
            raise ValueError("invalid fixed caller group")
        names, ids = set(), set()
        for pair in group.members:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("invalid fixed caller group")
            name, uid = pair
            if (type(name) is not str or not re.fullmatch(NAME, name) or name in names
                    or type(uid) is not int or not 0 < uid < 2**32 - 1 or uid in ids or uid == group.gid):
                raise ValueError("invalid fixed caller group")
            names.add(name)
            ids.add(uid)
        result[group.name] = group
    return result


def accounts(settings):
    return [row for name, hooks in registered(settings) if hooks.accounts for row in hooks.accounts(settings[name])]


def bindings(settings):
    return [row for name, hooks in registered(settings) if hooks.bindings for row in hooks.bindings(settings[name])]


def scratch_workers(settings):
    return {row["lane"]: row for name, hooks in registered(settings) if hooks.scratch
            for row in hooks.scratch(settings[name])}


@dataclass(frozen=True)
class ToolArchive:
    path: str
    digest: str
    review: Callable
    invalid: str


def archives(settings):
    for name, hooks in registered(settings):
        if hooks.tools:
            yield hooks.tools(settings[name])


def preflight(settings):
    for name, hooks in registered(settings):
        if hooks.preflight:
            hooks.preflight(settings[name])


def secret_inputs(settings):
    from adapters import caller_ref, source

    refs = [row["binding"] for row in settings["accounts"].values()]
    for caller in settings.get("callers", {}).values():
        for lane, entry in caller.get("credentials", {}).items():
            if lane not in settings["accounts"]:
                raise ValueError("unknown caller credential lane")
            refs.append(caller_ref(settings["accounts"][lane]["binding"], entry["item"])[0])
    inputs = {}
    refs.extend(row["binding"] for row in bindings(settings))
    for ref in refs:
        adapter = source(ref)
        if inputs.setdefault(adapter.relative(ref), adapter) is not adapter:
            raise ValueError("conflicting credential sources")
    return inputs


def all_bootstrap_paths(settings):
    return sorted(secret_inputs(settings))
