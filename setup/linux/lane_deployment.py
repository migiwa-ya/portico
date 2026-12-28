"""Pure Linux component renderer; no root, service or firewall operations."""

from hashlib import sha256
import json
import re

import adapters
from lanes.hooks import reject_linux_worker_state, deploy_hooks, section_lanes
from setup.common import entries
from setup.common.lane_deployment import lane_inputs
from setup.common.settings import settings_callers
from setup.common.shapes import description

from runtime.linux.bridge import validate_bindings
from runtime.linux.identity import absolute_path, validate_python
from .sections import bindings as worker_bindings, check_identities, finalize, project, registered
from .nftables import FixedIntent, RelayIntent, render_rules, scoped_authorities
from .systemd import ACCOUNT, lane_service_name, render_units

CALLER_GROUP_FIELDS = {"caller_group", "caller_group_gid"}


def caller_settings(settings):
    """Resolve caller grants and the single numeric GID for all Requests sockets."""
    callers = settings_callers(settings, check_item=adapters.check_item)
    extra = validate_sections(settings, callers)
    fields = CALLER_GROUP_FIELDS & settings.keys()
    if not fields and len(callers) == 1:
        return callers, next(iter(callers.values()))["gid"]
    if fields != CALLER_GROUP_FIELDS:
        raise ValueError("caller_group and caller_group_gid required")
    group, gid = settings["caller_group"], settings["caller_group_gid"]
    dedicated = list(settings["accounts"].values())
    dedicated.extend(extra)
    names = {settings["bridge_user"], settings.get("bridge_group"), *(row["user"] for row in dedicated)}
    ids = {settings["bridge_uid"], settings.get("bridge_gid"), *(row["uid"] for row in dedicated)}
    ids.update(row[key] for row in callers.values() for key in ("uid", "gid"))
    if (type(group) is not str or not re.fullmatch(ACCOUNT, group) or group in names
            or type(gid) is not int or not 0 < gid < 2**32 - 1 or gid in ids):
        raise ValueError("caller group must have a distinct identity")
    return callers, gid


def validate_sections(settings, callers):
    accounts = settings["accounts"]
    bridge = {key: settings.get("bridge_" + key) for key in ("uid", "user", "gid", "group")}
    for name, hooks in registered(settings):
        if hooks.validate:
            hooks.validate(settings[name], accounts, callers, bridge)
    extra = [row for name, hooks in registered(settings) if hooks.accounts and not hooks.finalize
             for row in hooks.accounts(settings[name])]
    check_identities(settings, callers, extra, settings.get("caller_group_gid"))
    return extra


def validate_sources(settings):
    accounts = settings["accounts"]
    for lane, hooks in deploy_hooks():
        if lane in accounts and hooks.validate_sources:
            hooks.validate_sources("linux", accounts)
    return adapters.deployment(settings)


def validate_registered(bindings):
    validate_bindings(bindings)
    for row in bindings:
        if json.dumps(row["credential_shape"], sort_keys=True) != json.dumps(description(row), sort_keys=True):
            raise ValueError("credential shape differs from registration")


def render(root, label, accounts, *, bridge_user, bridge_uid, presets=None,
           snapshot, limits, python, resolvers, nftables_flush_units=(),
           bridge_group=None, bridge_gid=None, nft_table="portico", lane_addresses=None,
           **caller_fields):
    reject_linux_worker_state(accounts)
    absolute_path(str(root))
    validate_python(python)
    settings = dict(caller_fields, root=root, label=label, accounts=accounts, lane_addresses=lane_addresses,
                    bridge_user=bridge_user, bridge_uid=bridge_uid, bridge_group=bridge_group, bridge_gid=bridge_gid)
    for adapter in adapters.selected(settings):
        for key in adapter.fields:
            caller_fields.pop(key, None)
    for name, _ in registered(settings):
        caller_fields.pop(name)
    callers, socket_gid = caller_settings(settings)
    for key in CALLER_GROUP_FIELDS:
        caller_fields.pop(key, None)
    if caller_fields.keys() - {"caller_uid", "caller_gid", "callers"}:
        raise TypeError("unexpected Linux settings")
    runtime, bindings = lane_inputs(
        accounts, callers=callers, legacy="callers" not in caller_fields, bridge_user=bridge_user,
        describe=adapters.describe, caller_item=adapters.caller_item,
        bridge_uid=bridge_uid, snapshot=snapshot, limits=limits, interpreter=python["executable"],
        account_name_pattern=ACCOUNT)
    for lane, hooks in deploy_hooks():
        if lane in runtime and hooks.validate_runtime:
            hooks.validate_runtime(accounts[lane], runtime[lane])
    if any(re.fullmatch(ACCOUNT, row["user"]) is None for row in accounts.values()):
        raise ValueError("invalid Linux account name")
    for row in bindings:
        row["credential_shape"] = description(row)
        row["cgroup"] = "/system.slice/" + lane_service_name(label, row["lane"])
    sections = finalize(settings, callers, socket_gid)
    for name, hooks in registered(sections):
        config = sections[name]
        project(name, hooks, config, runtime, snapshot)
        if hooks.bindings:
            for row in worker_bindings(name, hooks, config):
                cgroup = "/system.slice/" + lane_service_name(label, row["lane"])
                bindings.append(dict(row, credential_shape=description(row), cgroup=cgroup))
    if bindings or snapshot.seats:
        validate_registered(bindings)
    plan = validate_sources(settings)
    # Only annotate existing grants for postinstall checks. Never add a seat or UID.
    privileged = {str(caller["uid"]) for caller in callers.values() if caller["privileged"]}
    for row in runtime.values():
        row["bridge_uid"] = bridge_uid
        for uid in privileged & row["callers"].keys():
            row["callers"][uid]["privileged"] = True
    reviewed = section_lanes(sections)
    if any(seat["state"] == "enabled" for lane, row in runtime.items()
           if "sessions" in row and lane not in reviewed
           for seat in row["seats"].values()):
        raise ValueError("Linux session seats require the reviewed session egress deployment")
    units = render_units(root, label, accounts, socket_gid=socket_gid,
                         bridge_user=bridge_user, python=python, sources=plan,
                         bridge_group=bridge_group, sections=sections)
    for name, hooks in registered(sections):
        if hooks.worker_units:
            extra = hooks.worker_units(root, label, sections[name], python["executable"], bridge_group or bridge_user)
            if units.keys() & extra.keys():
                raise ValueError("invalid section units")
            units.update(extra)
    files = {"systemd/" + name: (0o644, value.encode("ascii")) for name, value in units.items()}
    files.update(entries.gateway_entries(python["executable"], "linux"))
    scoped = {row["uid"]: hosts for lane, row in runtime.items()
              if (hosts := scoped_authorities(lane, row["egress"]))}
    lane_addresses = {} if lane_addresses is None else lane_addresses
    expected = {host for hosts in scoped.values() for host in hosts}
    intents = []
    for name, hooks in registered(sections):
        config = sections[name]
        if hooks.files:
            additional = hooks.files(config, python["executable"])
            if files.keys() & additional.keys():
                raise ValueError("duplicate section file")
            files.update(additional)
        if hooks.network:
            owners = {row["uid"] for row in hooks.accounts(config)} if hooks.accounts else set()
            declared = tuple(hooks.network(config, runtime))
            for intent in declared:
                if (type(intent) not in (FixedIntent, RelayIntent) or type(intent.uid) is not int
                        or intent.uid not in owners):
                    raise ValueError("unregistered network identity")
                if type(intent) is FixedIntent and intent.authority is not None:
                    if type(intent.authority) is not str:
                        raise ValueError("invalid lane authority")
                    expected.add(intent.authority)
                intents.append(intent)
            if {intent.uid for intent in declared} != owners:
                raise ValueError("missing network identity")
    if type(lane_addresses) is not dict or lane_addresses.keys() != expected:
        raise ValueError("lane addresses must match reviewed scoped bindings")
    for name, hooks in registered(sections):
        if hooks.configure:
            additional = hooks.configure(sections[name], runtime, scoped, lane_addresses)
            if files.keys() & additional.keys():
                raise ValueError("duplicate section file")
            files.update(additional)
    for name, mode, data in (("python-release.json", 0o444, python),
                             *((name, 0o440, value) for name, value in plan.configs.items()),
                             ("bridge-identity.json", 0o444, {"uid": bridge_uid}),
                             ("lane-runtime.json", 0o444, runtime), ("lane-bindings.json", 0o440, bindings)):
        files[name] = (mode, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("ascii"))
    rules = render_rules([row["uid"] for row in runtime.values()], bridge_uid, resolvers, plan.destinations, table=nft_table,
                         lane_destinations={uid: {host: lane_addresses[host] for host in hosts}
                                            for uid, hosts in scoped.items()},
                         lane_addresses=lane_addresses, empty_registry=not snapshot.seats,
                         intents=intents)
    files["portico.nft"] = (0o644, rules.encode("ascii"))
    manifest = {name: {"mode": mode, "sha256": sha256(data).hexdigest()}
                for name, (mode, data) in files.items()}
    return files, manifest
