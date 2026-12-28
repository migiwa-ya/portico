"""Deployment secret sources. Only import implementations selected by fixed references."""

from dataclasses import dataclass, field
from importlib import import_module
import re
from typing import Callable

from lanes import source as tree
from portico.managed import definition_json
from .enabled import ENABLED as DEFAULTS


def registered():
    if tree.checkout():
        entries = tree.with_site(DEFAULTS, "adapters.json")
    else:
        entries = definition_json(tree.read_source("adapters/selected.json"))
    if type(entries) is not dict:
        raise ValueError("invalid adapter registration")
    for kind, package in entries.items():
        if (not re.fullmatch(r"[a-z][a-z0-9_-]*", kind) or type(package) is not str
                or not re.fullmatch(r"[a-z][a-z0-9_]*", package)
                or not tree.checked_path(f"adapters/{package}/__init__.py").is_file()):
            raise ValueError("invalid adapter registration")
    return entries


ENABLED = registered()


@dataclass(frozen=True)
class Input:
    maximum: int
    decode: Callable[[bytes], str]


@dataclass
class Deployment:
    inputs: dict[str, Input]
    configs: dict = field(default_factory=dict)
    destinations: list = field(default_factory=list)
    native: object = None


def by_kind(kind):
    if type(kind) is not str or kind not in ENABLED:
        raise ValueError("unknown credential binding kind")
    adapter = import_module("." + ENABLED[kind], __name__)
    if adapter.kind != kind:
        raise ValueError("adapter kind mismatch")
    return adapter


def source(ref):
    adapter = by_kind(ref.get("kind") if type(ref) is dict else None)
    adapter.validate_ref(ref)
    return adapter


def describe(ref):
    adapter = source(ref)
    return (adapter.kind, adapter.identity(ref)), adapter.relative(ref)


def caller_ref(ref, item):
    adapter = source(ref)
    try:
        result, normalized = adapter.caller_ref(ref, item)
    except ValueError:
        raise ValueError("invalid caller credential item") from None
    if result == ref:
        raise ValueError("caller credential matches default item")
    return result, normalized


def check_item(item):
    if type(item) is not str:
        raise ValueError("invalid caller credential item")


def caller_item(ref, item):
    return caller_ref(ref, item)[1]


def references(settings):
    accounts = settings["accounts"]
    for account in accounts.values():
        yield account.get("binding")
    for caller in settings.get("callers", {}).values():
        for lane, entry in caller.get("credentials", {}).items():
            if lane not in accounts:
                raise ValueError("unknown caller credential lane")
            yield caller_ref(accounts[lane]["binding"], entry["item"])[0]
    from setup.linux.sections import registered
    for name, hooks in registered(settings):
        if hooks.references and settings[name] is not None:
            yield from hooks.references()


def selected(settings):
    groups = {}
    for ref in references(settings):
        groups.setdefault(source(ref), []).append(ref)
    return groups


def deployment(settings):
    plan = Deployment({})
    for adapter, refs in selected(settings).items():
        if not adapter.fields <= settings.keys():
            raise ValueError("missing adapter settings")
        part = adapter.deployment(settings, refs)
        if part.inputs.keys() & plan.inputs.keys() or part.configs.keys() & plan.configs.keys():
            raise ValueError("conflicting credential sources")
        plan.inputs.update(part.inputs)
        plan.configs.update(part.configs)
        plan.destinations.extend(part.destinations)
        if part.native:
            if plan.native:
                raise ValueError("multiple native builds")
            plan.native = part.native
    return plan


def resolver(base, rows):
    clients = {adapter.kind: adapter.open(base) for adapter in {source(row["binding"]) for row in rows}}

    def resolve(row, expires):
        return clients[row["binding"]["kind"]].resolve(row, expires)

    return resolve
