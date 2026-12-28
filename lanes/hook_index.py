"""Code-owned metadata shared with the credential bridge. No driver imports."""

from dataclasses import dataclass
from typing import Callable, Optional


@dataclass(frozen=True)
class RuntimeHooks:
    issued_at: bool = False
    separate_sweep: bool = False
    started: Optional[Callable] = None
    session_process: Optional[Callable] = None
    prepare_worker: Optional[Callable] = None
    transport_options: Optional[Callable] = None
    completion: Optional[Callable] = None
    validate_target: Optional[Callable] = None
    notifications: Optional[Callable] = None
    restrict_reads: bool = False
    worker_state: bool = False


@dataclass(frozen=True)
class Registration:
    name: str
    lane: str = ""
    deploy: str = ""
    runtime: str = ""
    files: tuple = ()
    request: RuntimeHooks = RuntimeHooks()
    bridge_capacity: int = 1
    reserved_ports: tuple = ()
    driver: str = ""
    shared_owner_field: str = ""
    relay: str = ""


@dataclass(frozen=True)
class SectionRegistration:
    name: str
    platform: str
    module: str


@dataclass(frozen=True)
class BridgeRule:
    section: str
    title: str
    items: tuple
    bootstrap: str
    keyless: tuple = ()
    limit: int = 4096


def bridge_capacity(lane):
    from lanes.presets import current
    return current().capacities.get(lane, 1)


def relay_module(name):
    """Resolve only the relay code of an enabled hook, without loading its runtime or deployment."""
    from importlib import import_module
    from lanes.presets import current

    for hook in current().hooks:
        if hook.name == name and hook.relay:
            return import_module(hook.relay)
    raise ValueError("missing relay hook")
