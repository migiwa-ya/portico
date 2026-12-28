"""Render the install-time inputs for a reviewed Mac lane deployment."""

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import plistlib
import re

import adapters
from lanes.api.jwt_credentials import ASC_FORMAT, GOOGLE_FORMAT
from lanes.hook_index import bridge_capacity
from lanes.hooks import deploy_hooks, for_lane, request_hooks, section_names
from lanes.passthrough import ROUTES
from lanes.presets import current
from portico.credential_shapes import compile_shape
from portico.credentials import OAUTH_FORMAT
from runtime.common import CREDENTIAL_PREFIX_PATTERN, simple_credential, subscription_concurrency
from setup.common import entries
from setup.common.lane_deployment import lane_inputs
from setup.common.settings import CALLER_FIELDS
from setup.common.shapes import SHAPES, description as describe_shape

from . import sections
from runtime.mac import ACCOUNT_NAME_PATTERN
from .callers import CALLER_GROUP_FIELDS, NAME, TOKEN_PATH, lane_callers, settings_callers
from .lane_plist import KEY_SOCKET, gateway_plist, lane_plist, sweep_plist, valid_script
from runtime.mac.launcher import launcher
from .session_deployment import sweep_label


BINDINGS_LIMIT = 65_536


def _location(account):
    ref = account["binding"]
    return adapters.describe(ref)[0], ref.get("region")


def _jobs():
    result = {}
    items = set()
    jobs = []
    for _, hooks in sections.registered():
        if hooks.jobs:
            jobs.extend(hooks.jobs())
    for job in jobs:
        if (not isinstance(job, sections.BridgeJob) or type(job.uid) is not int or not 0 < job.uid < 2**32 - 1
                or type(job.lane) is not str or not re.fullmatch("[a-z0-9_-]+", job.lane)
                or not valid_script(job.script)
                or type(job.concurrency) is not int or job.concurrency != 1
                or type(job.lease_seconds) is not int or job.lease_seconds != 600
                or job.keys != ("lane_id", "request_id", "expires_at")
                or job.item is not None and (type(job.item) is not str or not job.item or job.item.lower() in items)
                or job.lane in result or any(spec.uid == job.uid for spec in result.values())):
            raise ValueError("invalid Mac bridge job")
        if job.item is not None:
            items.add(job.item.lower())
        result[job.lane] = job
    return result


def credential_shapes():
    shapes = SHAPES.copy()
    for _, hooks in sections.registered():
        if hooks.shapes:
            extra = hooks.shapes()
            shared = extra.keys() & shapes.keys()
            if any(k not in (ASC_FORMAT, GOOGLE_FORMAT) or shapes[k] != extra[k] for k in shared):
                raise ValueError("duplicate credential format")
            shapes.update(extra)
    return shapes


def description(row):
    return describe_shape(row, shapes=credential_shapes())


def _reserved_identity(lane, uid, reserved):
    return reserved.get(lane) == uid if lane in reserved else uid not in reserved.values()


def _rules(jobs):
    rules, fixed = {}, {}
    formats = set()
    reserved = {}
    shapes = credential_shapes()
    for _, hooks in sections.registered():
        if not hooks.rules:
            continue
        for rule in hooks.rules():
            if (type(rule) is not sections.BridgeRule or not callable(rule.accepts)
                    or type(rule.shape) is not str or not re.fullmatch("[a-z0-9_-]+", rule.shape)
                    or rule.shape in {"chat", "op", "passthrough", *jobs, *rules}
                    or type(rule.format) is not str or not rule.format or rule.format not in shapes
                    or rule.format in formats or rule.format in jobs
                    or rule.format in SHAPES and (rule.format not in (ASC_FORMAT, GOOGLE_FORMAT)
                                                  or not rule.exclusive or rule.on_invalid != "eof")
                    or not valid_script(rule.script)
                    or type(rule.fields) is not tuple
                    or any(type(k) is not str or not k.isidentifier() for k in rule.fields)
                    or len(set(rule.fields)) != len(rule.fields)
                    or set(rule.fields) & {"lane", "uid", "shape", "binding", "credential_shape", "credential_format",
                                           "prefix", "caller_items", "account_id", "concurrency", "lease_seconds",
                                           "job", "assignment", "exclusive", "on_invalid"}
                    or type(rule.prefix) is not str or not re.fullmatch("[a-z0-9_-]*", rule.prefix)
                    or type(rule.fixed) is not tuple or type(rule.on_invalid) is not str
                    or type(rule.exclusive) is not bool or rule.on_invalid not in ("eof", "empty")):
                raise ValueError("invalid Mac bridge rule")
            if rule.prefix and any(other.prefix and (other.prefix.startswith(rule.prefix)
                                                     or rule.prefix.startswith(other.prefix)) for other in rules.values()):
                raise ValueError("invalid Mac bridge rule")
            rules[rule.shape] = rule
            formats.add(rule.format)
            for pair in rule.fixed:
                if type(pair) is not tuple or len(pair) != 2:
                    raise ValueError("invalid Mac bridge rule")
                lane, uid = pair
                if (type(lane) is not str or not re.fullmatch("[a-z0-9_-]+", lane)
                        or type(uid) is not int or not 0 < uid < 2**32 - 1
                        or not lane.startswith(rule.prefix) or lane in current().reserved_routes
                        or lane in fixed or lane in jobs or uid in fixed.values()
                        or any(job.uid == uid for job in jobs.values())):
                    raise ValueError("invalid Mac bridge rule")
                fixed[lane] = uid
                reserved.setdefault(hooks.identity_error, {})[lane] = uid
    return rules, fixed, reserved


def bridge_row(row):
    """Project a validated deployment binding into the closed bridge schema."""

    def require(condition):
        if not condition:
            raise ValueError("invalid Mac bridge binding")

    fields = {"lane", "uid", "shape", "binding", "credential_shape"}
    require(type(row) is dict and fields <= row.keys())
    lane, uid, shape = row["lane"], row["uid"], row["shape"]
    require(type(lane) is str and lane and type(shape) is str)
    fmt = row.get("credential_format")
    jobs = _jobs()
    route = ROUTES.get(lane)
    require(route is not None or lane not in current().reserved_routes)
    credential = route and route.credential_format
    rules, reserved, _ = _rules(jobs)
    rule = rules.get(shape)
    for candidate in rules.values():
        if (candidate.prefix and lane.startswith(candidate.prefix)) or lane in dict(candidate.fixed):
            require(rule is candidate)
    if rule:
        require(type(fmt) is str)
        require(not route and lane not in jobs and fmt == rule.format and lane.startswith(rule.prefix))
        require(re.fullmatch("[a-z0-9_-]+", lane))
        fields.update(rule.fields)
    fields.add("credential_format" if fmt else "prefix")
    if route:
        fields.add("concurrency")
    if credential:
        fields.add("account_id")
    if simple_credential(row) and "caller_items" in row:
        fields.add("caller_items")
    require(row.keys() == fields)
    require(type(uid) is int and 0 < uid < 2**32 - 1)
    require(all(uid not in hooks.non_worker_uids for _, hooks in sections.registered()))
    require(_reserved_identity(lane, uid, reserved))
    require(_reserved_identity(lane, uid, {name: spec.uid for name, spec in jobs.items()}))

    adapter = adapters.source(row["binding"])
    item = adapter.identity(row["binding"])
    job_items = getattr(adapter, "mac_job_items", False) is True
    overrides = row.get("caller_items", {})
    require(type(overrides) is dict and all(type(value) is str for value in overrides.values()))
    for name, spec in jobs.items():
        if fixed := spec.item:
            require((lane == name) == (job_items and item == fixed))
            require(not job_items or all(value.lower() != fixed for value in overrides.values()))

    job = None
    values, keys = {}, None
    concurrency = bridge_capacity(lane)
    lease = 1800 if route else 600
    if lane in jobs:
        require(job_items and shape == fmt == lane)
        job = dict(label=lane, script=jobs[lane].script, config=lane + ".json")
        values = dict(lane_id=lane)
        keys = list(jobs[lane].keys)
        concurrency, lease = jobs[lane].concurrency, jobs[lane].lease_seconds
    elif route:
        require(shape == "passthrough")
        if credential:
            require(fmt == route.credential_kind)
        else:
            require(fmt is None and row["prefix"] == route.prefix)
        concurrency = subscription_concurrency(row["concurrency"])
        values = dict(lane_id=lane, seat=lane, driver=lane, operation=route.operation)
    elif rule:
        require(concurrency == 1)
        require(rule.accepts(lane, uid, **{key: row[key] for key in rule.fields}) is True)
    else:
        if request_hooks(lane).worker_state:
            from lanes.registration import source_snapshot
            snapshot = source_snapshot()
            policies = {s.preset.binding for s in snapshot.seats.values()
                        if s.preset.id == lane and s.shape == shape}
            require(len(policies) == 1 and fmt == snapshot.bindings[policies.pop()].auth_kind)
        else:
            require(shape in ("chat", "op") and fmt in (None, OAUTH_FORMAT, ASC_FORMAT, GOOGLE_FORMAT))
        require(fmt != GOOGLE_FORMAT or shape == "op")
    if fmt is None:
        require(re.fullmatch(CREDENTIAL_PREFIX_PATTERN, row["prefix"]))

    spec = description(row)
    if _json(row["credential_shape"]) != _json(spec):
        raise ValueError("invalid credential shape")
    if credential:
        spec["fields"]["account_id"] = {"equals": credential.account_id(row["account_id"])}
    compile_shape(spec)
    result = {key: row[key] for key in ("lane", "uid", "binding", "prefix", "caller_items") if key in row}
    exclusive = (job is not None or lane in reserved or (rule is not None and rule.exclusive)
                 or request_hooks(lane).worker_state and for_lane(lane).distinct_item)
    return dict(result, credential_shape=spec, exclusive=exclusive,
                concurrency=concurrency, lease_seconds=lease,
                assignment=dict(values=values, keys=keys), job=job,
                on_invalid="empty" if credential else rule.on_invalid if rule else "eof")


def binding_bytes(rows):
    projected = [bridge_row(row) for row in rows]
    reserved = {}
    for row in projected:
        if row["exclusive"]:
            item = adapters.describe(row["binding"])[0][1]
            if item.lower() in reserved:
                raise ValueError("invalid Mac bridge binding")
            reserved[item.lower()] = row["lane"]
    for row in projected:
        item = adapters.describe(row["binding"])[0][1].lower()
        if (reserved.get(item, row["lane"]) != row["lane"]
                or any(value.lower() in reserved for value in row.get("caller_items", {}).values())):
            raise ValueError("invalid Mac bridge binding")
    data = _json(projected)
    if len(data) > BINDINGS_LIMIT:
        raise ValueError("oversized lane bindings")
    if any(len({row[key] for row in projected}) != len(projected) for key in ("lane", "uid")):
        raise ValueError("duplicate Mac bridge binding")
    return data


def _json(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("ascii")


def caller_settings(settings):
    """Return lane callers and the Requests socket GID, excluding dedicated runners."""
    callers, gid, _ = _deployment_settings(settings)
    return callers, gid


def _deployment_settings(settings):
    callers = settings_callers(settings)
    lanes = lane_callers(callers)
    settings = settings.copy()
    dedicated = list(settings["accounts"].values())
    _, _, reserved = _rules(_jobs())
    for name, hooks in sections.registered():
        if hooks.project:
            config = hooks.project(settings, callers, lanes)
            if name in settings:
                settings[name] = config
        if hooks.reservations and name in settings:
            _reserve(hooks, settings[name], dedicated)
    fields = CALLER_GROUP_FIELDS & settings.keys()
    if fields and fields != CALLER_GROUP_FIELDS:
        raise ValueError("caller_group and caller_group_gid required")
    for service in dedicated:
        for reason, fixed in reserved.items():
            if not _reserved_identity(service.get("lane"), service["uid"], fixed):
                raise ValueError(reason)
    _validate_sections(settings, callers, dedicated)
    if not fields:
        if len(lanes) != 1:
            raise ValueError("caller_group and caller_group_gid required")
        return lanes, next(iter(lanes.values()))["gid"], settings
    group, gid = settings["caller_group"], settings["caller_group_gid"]
    names = {settings["bridge_user"], *(row["user"] for row in dedicated)}
    ids = {settings["bridge_uid"], *(row["uid"] for row in dedicated)}
    ids.update(row["uid"] for row in lanes.values())
    ids.update(row["gid"] for row in callers.values())
    ids.update(row[field] for field, (_, group) in sections.runners(settings).items()
               if group.name is None for row in group.members(callers).values())
    if (type(group) is not str or not re.fullmatch(NAME, group) or group in names
            or type(gid) is not int or not 0 < gid < 2**32 - 1 or gid in ids):
        raise ValueError("caller group must have a distinct identity")
    return lanes, gid, settings


def _reserve(hooks, config, dedicated):
    rows = list(hooks.reservations(config))
    active = {(row["user"], row["uid"]) for row in hooks.accounts(config)}
    if not active <= {(row["user"], row["uid"]) for row in rows}:
        raise ValueError(hooks.identity_error)
    for field in ("user", "uid", "lane", "reserved_item"):
        values = [row[field] for row in rows if field in row]
        if field == "reserved_item":
            values = [item.lower() for item in values]
        if len(set(values)) != len(values) or set(values).intersection(row.get(field) for row in dedicated):
            raise ValueError(hooks.identity_error)
    dedicated.extend(rows)


def _validate_sections(settings, callers, dedicated):
    if not section_names("mac").intersection(settings):
        return
    names = {settings["bridge_user"], settings.get("caller_group"), *(row["user"] for row in dedicated)}
    lanes = set(settings["accounts"]) | {row.get("lane") for row in dedicated}
    identities = {settings["bridge_uid"], settings.get("caller_group_gid"), *(row["uid"] for row in dedicated)}
    caller_ids = ("uid", *sections.runners())
    items = {entry["item"].lower() for row in callers.values() for entry in row.get("credentials", {}).values()}
    items.update(adapters.describe(row["binding"])[0][1].lower() for row in settings["accounts"].values())
    items.update(row["reserved_item"].lower() for row in dedicated if "reserved_item" in row)
    fixed_items = {job.item: job.lane for job in _jobs().values() if job.item}
    for name, hooks in sections.registered(settings):
        if hooks.finalize:
            settings[name] = hooks.finalize(settings, callers, dedicated)
        config = settings[name]
        runners = hooks.runner.members(callers) if hooks.runner else {}
        if hooks.validate:
            hooks.validate(config, runners)
        # Projected services already participate in the shared reservation sets.
        if hooks.reservations:
            continue
        services = list(hooks.accounts(config)) if hooks.accounts else []
        groups = [hooks.runner.gid(callers)] if hooks.runner and (runners or hooks.runner.name) else []
        fixed_group = hooks.caller_group() if hooks.caller_group else None
        if fixed_group:
            groups.append(fixed_group.gid)
        reserved = identities.copy()
        for caller, row in callers.items():
            if caller not in runners:
                reserved.update(row.get(key) for key in caller_ids)
        # Primary groups can be shared by runners, but never with private service or socket groups.
        service_ids = [row["uid"] for row in services]
        ids = [*service_ids, *groups, *(row["uid"] for row in runners.values())]
        users = [row["user"] for row in services]
        if hooks.runner and hooks.runner.name:
            users.append(hooks.runner.name)
        if fixed_group:
            users.append(fixed_group.name)
        paths = {*hooks.reserved_names, *(row["lane"] for row in services if "lane" in row)}
        if (any(type(uid) is not int or not 0 < uid < 2**32 - 1 or 431 <= uid <= 450 for uid in ids)
                or len(ids) != len(set(ids)) or reserved.intersection(ids)
                or {row["gid"] for row in callers.values()} & {*service_ids, *groups}
                or any(type(user) is not str or not re.fullmatch(ACCOUNT_NAME_PATTERN, user) for user in users)
                or len(users) != len(set(users)) or names.intersection(users) or lanes & paths):
            raise ValueError(f"duplicate_{hooks.reason_name or name}_identity")
        for row in hooks.bindings(config) if hooks.bindings else ():
            item = adapters.describe(row["binding"])[0][1].lower()
            if item in items or item in fixed_items and fixed_items[item] != row["lane"]:
                raise ValueError(f"duplicate_{hooks.reason_name or name}_binding")
            items.add(item)
        identities.update(ids)
        names.update(users)
        lanes.update(paths)


def _section_files(root, label, interpreter, settings, gateway, bindings, files, read_input):
    # Discovery clients follow the ordinary lane jobs in the reviewed file list.
    clients = {}
    for name, hooks in sections.registered(settings):
        config = settings[name]
        jobs = {job.lane: job for job in hooks.jobs()} if hooks.jobs else {}
        rules = {rule.shape: rule for rule in hooks.rules()} if hooks.rules else {}
        extra = {}
        if hooks.configure:
            extra = hooks.configure(root, label, interpreter, settings, gateway, jobs, _json, read_input)
        if extra.keys() & (files.keys() | clients.keys()):
            raise ValueError("duplicate section file")
        services = {row.get("lane"): row for row in hooks.accounts(config)} if hooks.accounts else {}
        rows = list(hooks.bindings(config)) if hooks.bindings else []
        if {row["lane"] for row in rows if row["shape"] not in rules} != jobs.keys():
            raise ValueError("invalid Mac bridge job")
        for row in rows:
            lane = row["lane"]
            service = services.get(lane)
            job = jobs.get(lane)
            rule = rules.get(row["shape"])
            key = f"{label}.{lane}"
            plist = extra.get(key + ".plist")
            if (not service or row["uid"] != service["uid"] or (job is None) == (rule is None)
                    or job and job.uid != row["uid"]
                    or not plist or lane + ".json" not in extra):
                raise ValueError("invalid Mac bridge job")
            definition = plistlib.loads(plist[1])
            args = [str(interpreter), "-I", "-B", str(root / "python" / (job or rule).script),
                    str(root), str(root / (lane + ".json"))]
            if (definition.get("Label") != key or definition.get("ProgramArguments") != args
                    or definition.get("UserName") != service["user"] or definition.get("GroupName") != service["user"]):
                raise ValueError("invalid Mac bridge job")
        bindings.extend(rows)
        (clients if hooks.discovery else files).update(extra)
    return clients


def _discovery(settings, runtime):
    for name, hooks in sections.registered(settings):
        if not hooks.discovery:
            continue
        grants = hooks.discovery(settings[name])
        key = name + "_operations"
        members = set(dict(hooks.caller_group().members).values())
        if type(grants) is not dict or grants.keys() - members:
            raise ValueError("invalid section discovery")
        for uid, operations in grants.items():
            if type(uid) is not int or type(operations) is not dict:
                raise ValueError("invalid section discovery")
            targets = [row["callers"][str(uid)] for row in runtime.values()
                       if row["callers"].get(str(uid), {}).get("seats")]
            if not targets:
                raise ValueError(hooks.identity_error)
            for target in targets:
                if key in target:
                    raise ValueError("duplicate section discovery")
                target[key] = operations


def render(root, label, accounts, *, bridge_user, bridge_uid, presets=None, snapshot, limits, python,
           read_input=None, **caller_fields):
    """Return protected file modes, contents and digests without changing the system."""
    root = PurePosixPath(root)
    interpreter = launcher(python)
    if caller_fields.keys() - CALLER_FIELDS - CALLER_GROUP_FIELDS - section_names("mac"):
        raise ValueError("invalid Mac caller fields")
    settings = dict(caller_fields, accounts=accounts, bridge_user=bridge_user, bridge_uid=bridge_uid)
    callers, socket_gid, settings = _deployment_settings(settings)
    runtime, bindings = lane_inputs(
        accounts, callers=callers, legacy="callers" not in caller_fields, bridge_user=bridge_user,
        bridge_uid=bridge_uid, snapshot=snapshot, limits=limits, interpreter=interpreter,
        account_name_pattern=ACCOUNT_NAME_PATTERN,
    )
    for lane, hooks in deploy_hooks():
        if lane in runtime and hooks.validate_sources:
            hooks.validate_sources("mac", accounts)
        if lane in runtime and hooks.validate_runtime:
            hooks.validate_runtime(accounts[lane], runtime[lane])
    files = entries.gateway_entries(interpreter, "mac")
    gateway = {"label": label, "daemon_gateways": {}}
    for name, caller in callers.items():
        if "gateway" in caller:
            spec = caller["gateway"]
            job = f"{label}.gateway.{name}"
            token = str(PurePosixPath(spec["home"]) / TOKEN_PATH)
            gateway["daemon_gateways"][str(caller["uid"])] = {"label": job, "port": spec["port"], "token": token}
            files[job + ".plist"] = (0o644, gateway_plist(root, job, name, spec["port"], token))
    clients = _section_files(root, label, interpreter, settings, gateway, bindings, files, read_input)
    users = {lane: account["user"] for lane, account in accounts.items()}
    privileged = {str(caller["uid"]) for caller in callers.values() if caller["privileged"]}
    for lane, row in sorted(runtime.items()):
        for uid in privileged & row["callers"].keys():
            row["callers"][uid]["privileged"] = True
        session_lane = "sessions" in row
        files[label + "." + lane + ".plist"] = (
            0o644, lane_plist(
                root, lane, label, socket_gid, "runtime/mac/lane_entry.py",
                lane_users=users, python=interpreter, socket_owner=row["uid"] if session_lane else 0,
            ),
        )
        if session_lane:
            if sum(_location(account) == _location(accounts[lane])
                   for account in accounts.values()) != 1:
                raise ValueError("session lane requires a distinct credential item")
            job = sweep_label(label, lane)
            files[job + ".plist"] = (0o644, sweep_plist(root, lane, job, users[lane], interpreter))

    if clients.keys() & files.keys():
        raise ValueError("duplicate section file")
    files.update(clients)
    _discovery(settings, runtime)
    sockets = {}
    for name, filename in (("WorkerControl", "run/worker-control.sock"), ("WorkerKey", KEY_SOCKET)):
        path = str(root / filename)
        if len(path.encode()) >= 104:
            raise ValueError("invalid bridge socket path")
        sockets[name] = {"SockType": "stream", "SockPathName": path, "SockPathOwner": 0, "SockPathMode": 0o666}
    files[label + ".worker-bridge.plist"] = (0o644, plistlib.dumps({
        "Label": label + ".worker-bridge",
        "UserName": bridge_user,
        "GroupName": bridge_user,
        "ProgramArguments": [str(root / "worker-bridge")],
        "WorkingDirectory": str(root),
        "Umask": 0o077,
        "Sockets": sockets,
    }))
    gateway["bootstrap_paths"] = sections.all_bootstrap_paths(settings)
    files["gateway-settings.json"] = (0o444, _json(gateway))
    files["python-release.json"] = (0o444, _json(python))
    files["bridge-identity.json"] = (0o444, _json({"uid": bridge_uid}))
    files["lane-runtime.json"] = (0o444, _json(runtime))
    for row in bindings:
        row["credential_shape"] = description(row)
    files["lane-bindings.json"] = (0o440, binding_bytes(bindings))
    manifest = {name: {"mode": mode, "sha256": sha256(data).hexdigest()}
                for name, (mode, data) in files.items()}
    return files, manifest


def read_settings(path):
    from portico.public import read_json

    raw = path.read_bytes()
    return read_json(raw)


def main():
    import argparse
    from pathlib import Path
    from runtime.mac import lane_entry
    from lanes.registration import source_snapshot

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("settings", type=Path)
    parser.add_argument("output", type=Path, help="new directory used for review only")
    args = parser.parse_args()
    settings = read_settings(args.settings)
    from lanes.presets import using
    with using(settings.get("presets")):
        files, manifest = render(**settings, snapshot=source_snapshot())
    source = Path(lane_entry.__file__)
    manifest["python/runtime/mac/lane_entry.py"] = {
        "mode": 0o444, "sha256": sha256(source.read_bytes()).hexdigest(),
    }
    args.output.mkdir(mode=0o700)
    for name, (mode, data) in files.items():
        path = args.output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(mode)
    (args.output / "review.json").write_bytes(_json(manifest))


if __name__ == "__main__":
    main()
