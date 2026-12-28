"""Fixed deployment order and lazy, lane-local runtime imports."""

from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Optional

from lanes.presets import Table, valid_module
from lanes.hook_index import Registration, RuntimeHooks, SectionRegistration


@dataclass(frozen=True)
class SectionHooks:
    validate: Optional[Callable] = None
    accounts: Optional[Callable] = None
    configure: Optional[Callable] = None
    units: Optional[Callable] = None
    activation: Optional[Callable] = None
    shutdown: Optional[Callable] = None
    listeners: Optional[Callable] = None
    verify: Optional[Callable] = None
    network: Optional[Callable] = None
    postinstall: Optional[Callable] = None
    reasons: tuple = ()
    reviewed_lanes: tuple = ()


@dataclass(frozen=True)
class TemplateArgument:
    name: str
    order: int
    help: Optional[str] = None
    lanes: tuple = ()
    requires: tuple = ()
    choices: tuple = ()


@dataclass(frozen=True)
class DeployHooks:
    arguments: tuple = ()
    linux_section_uids: tuple = ()
    extend_account: Optional[Callable] = None
    mac_template: Optional[Callable] = None
    account_fields: tuple = ()
    runtime_fields: Optional[Callable] = None
    validate_sources: Optional[Callable] = None
    validate_runtime: Optional[Callable] = None
    retain_ledger: bool = False
    scoped_egress: bool = False
    linux_template: Optional[Callable] = None
    postinstall: Optional[Callable] = None
    mac_reasons: tuple = ()
    account_template: Optional[Callable] = None
    configure_account: Optional[Callable] = None
    credential_valid: Optional[Callable] = None
    distinct_item: bool = False
    linux_only: bool = False


def build_registry(entries, known):
    names = set()
    result = {}
    for entry in entries:
        if not isinstance(entry.name, str) or not entry.name or entry.name in names:
            raise ValueError("missing or duplicate hook name or lane")
        if (type(entry.lane) is not str or type(entry.driver) is not str
                or bool(entry.lane) == bool(entry.driver) or not (entry.deploy or entry.runtime)):
            raise ValueError("expected one hook target and an implementation")
        if entry.driver:
            targets = [lane for lane, driver in known.items() if driver == entry.driver]
        else:
            targets = [entry.lane] if entry.lane in known else []
        if not targets or any(lane in result for lane in targets):
            raise ValueError("unknown or duplicate lane or driver")
        if (type(entry.shared_owner_field) is not str or entry.shared_owner_field
                and (not entry.deploy or not entry.shared_owner_field.isidentifier())):
            raise ValueError("invalid shared directory registration")
        if type(entry.bridge_capacity) is not int or entry.bridge_capacity < 1:
            raise ValueError("invalid hook metadata")
        names.add(entry.name)
        for lane in targets:
            result[lane] = replace(entry, lane=lane)
    return MappingProxyType(result)


def _load(module, kind):
    try:
        hooks = getattr(import_module(module), "HOOKS", None)
    except ModuleNotFoundError as error:
        raise ValueError("missing hook implementation") from error
    if not isinstance(hooks, kind) or hooks == kind():
        raise ValueError("missing hook implementation")
    callbacks = ((hooks.runtime_fields, hooks.validate_sources, hooks.validate_runtime,
                  hooks.linux_template, hooks.mac_template, hooks.postinstall, hooks.account_template,
                  hooks.configure_account, hooks.credential_valid, hooks.extend_account) if kind is DeployHooks else
                 (hooks.completion, hooks.validate_target, hooks.notifications, hooks.started,
                  hooks.session_process, hooks.prepare_worker, hooks.transport_options))
    if any(value is not None and not callable(value) for value in callbacks):
        raise ValueError("invalid hook callback")
    return hooks


def request_hooks(lane):
    entry = REGISTRY.get(lane)
    return entry.request if entry else RuntimeHooks()


def reject_linux_worker_state(lanes):
    if any(request_hooks(lane).worker_state for lane in lanes):
        raise ValueError("worker_state requires macOS Seatbelt and cannot be deployed on Linux")


def reserved_ports():
    return {port for entry in REGISTRY.values() for port in entry.reserved_ports}


def build_sections(entries):
    result = {}
    for entry in entries:
        if (not isinstance(entry, SectionRegistration) or type(entry.name) is not str
                or not entry.name.isidentifier() or type(entry.platform) is not str or (entry.platform, entry.name) in result
                or entry.platform not in ("mac", "linux") or type(entry.module) is not str
                or not valid_module(entry.module)):
            raise ValueError("invalid or duplicate deployment section")
        result[entry.platform, entry.name] = entry
    return MappingProxyType(result)


SECTION_REGISTRY = Table(lambda selected: build_sections(selected.sections))


def section_names(platform="linux"):
    return {entry.name for entry in SECTION_REGISTRY.values() if entry.platform == platform}


def section_lanes(settings):
    return {lane for _, hooks in section_hooks(settings) for lane in hooks.reviewed_lanes}


def section_hooks(settings=None, *, platform="linux"):
    for entry in SECTION_REGISTRY.values():
        if entry.platform != platform or settings is not None and entry.name not in settings:
            continue
        try:
            hooks = getattr(import_module(entry.module), "SECTION", None)
        except ModuleNotFoundError as error:
            raise ValueError("missing deployment section") from error
        if not isinstance(hooks, SectionHooks) or hooks == SectionHooks():
            raise ValueError("invalid deployment section")
        callbacks = (getattr(hooks, key) for key in vars(SectionHooks()) if key not in ("reasons", "reviewed_lanes"))
        if (any(value is not None and not callable(value) for value in callbacks)
                or any(type(items) is not tuple or any(type(item) is not str or not item for item in items)
                       for items in (hooks.reasons, hooks.reviewed_lanes))):
            raise ValueError("invalid deployment section")
        yield entry.name, hooks


def section_accounts(settings):
    return tuple(row for name, hooks in section_hooks(settings) if hooks.accounts
                 for row in hooks.accounts(settings[name]))


def activation_order(settings):
    return [(sockets, service) for name, hooks in section_hooks(settings) if hooks.activation
            for sockets, service in hooks.activation(settings[name], settings["label"])]


def runtime_hooks(lane):
    entry = REGISTRY.get(lane)
    hooks = _load(entry.runtime, RuntimeHooks) if entry and entry.runtime else RuntimeHooks()
    if entry and entry.request.worker_state:
        return replace(hooks, worker_state=True)
    if hooks.worker_state:
        raise ValueError("worker_state must be declared in the request registration")
    return hooks


def notifications(lane, platform):
    factory = runtime_hooks(lane).notifications
    return factory(platform) if factory else {}


def deploy_hooks():
    for lane, entry in REGISTRY.items():
        if entry.deploy:
            yield lane, for_lane(lane)


def for_lane(lane):
    entry = REGISTRY.get(lane)
    if not entry or not entry.deploy:
        return DeployHooks()
    hooks = _load(entry.deploy, DeployHooks)
    if hooks.account_fields and not (hooks.runtime_fields or hooks.configure_account):
        raise ValueError("missing account field validation")
    return hooks


def required_files():
    yield "lanes/hooks.py"
    yield "lanes/hook_index.py"
    yield "lanes/source.py"
    for entry in REGISTRY.values():
        for module in (entry.deploy, entry.runtime):
            if module:
                path = module.replace(".", "/")
                yield path + ".py"
                if not path.startswith("presets/"):
                    yield path.rsplit("/", 1)[0] + "/__init__.py"
        yield from entry.files


STAGING_ROOT = Path("/var/lib/portico/staging")


def shared_owner_field(lane):
    entry = REGISTRY.get(lane)
    return entry.shared_owner_field if entry else ""


def shared_directory(lane):
    entry = REGISTRY.get(lane)
    if entry and entry.shared_owner_field:
        return STAGING_ROOT / lane
    return None


def shared_directories(accounts):
    for lane, account in accounts.items():
        path = shared_directory(lane)
        if path is not None:
            yield path, account[REGISTRY[lane].shared_owner_field], account["uid"]


def _registered(selected):
    entries = [replace(h, lane=selected.aliases.get(h.lane, h.lane)) for h in selected.hooks]
    return build_registry(entries, {r["id"]: r["driver"] for r in selected.rows})


REGISTRY = Table(_registered)
