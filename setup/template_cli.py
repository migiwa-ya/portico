"""Source checkout only. Parse template arguments and optional site defaults."""

import argparse
from functools import wraps
from importlib import import_module
import json
from pathlib import Path

from adapters import ENABLED
from lanes.hooks import deploy_hooks, request_hooks
from lanes.presets import current, using


def selected_template(platform):
    return lambda fn: _selected_template(fn, platform)


def _selected_template(fn, platform):
    @wraps(fn)
    def template(*args, site=None, extra_lanes=(), **kwargs):
        options = current().options.copy()
        if site is not None:
            data = json.loads(Path(site).read_text(encoding="utf-8"), object_pairs_hook=unique_object)
            if type(data) is not dict or type(data.get("presets", {})) is not dict:
                raise ValueError("invalid site settings")
            options.update(data.get("presets", {}))
        with using(options) as selected:
            extras = tuple(selected.aliases.get(lane, lane) for lane in extra_lanes)
            settings = fn(*args, site=site, extra_lanes=extras, **kwargs)
            needed = set()
            for name in selected.options:
                preset = selected.available[name]
                if any(selected.aliases.get(row["id"], row["id"]) in settings["accounts"] for _, row in preset.lanes):
                    needed.add(name)
                if any(s.platform == platform and s.name in settings for _, s in preset.sections):
                    needed.add(name)
                    needed.update(preset.requires.get(platform, ()))
                if preset.mobile and platform == "mac":
                    if any(kwargs.get(key) for row in preset.mobile
                           for key in import_module(row["module"]).SOURCE.options):
                        needed.add(name)
            if needed - selected.options.keys():
                raise ValueError("missing required preset")
            settings["presets"] = {name: selected.options[name] for name in sorted(needed)}
            return settings
    return template


def extend_accounts(accounts):
    for lane, hooks in deploy_hooks():
        if lane in accounts and hooks.extend_account:
            hooks.extend_account(accounts[lane])


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate site field")
    return result


def check_ids(ids):
    if any(type(uid) is not int or not 0 < uid < 2**32 - 1 for uid in ids):
        raise ValueError("invalid site identity")
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate site UID")


def site_values(path, snapshot, first_uid, **defaults):
    # Allocate worker-owned state lanes after the existing UID range.
    lanes = sorted({seat.preset.id for seat in snapshot.seats.values()},
                   key=lambda lane: (request_hooks(lane).worker_state, lane))
    defaults["lane_uids"] = {lane: first_uid + i for i, lane in enumerate(lanes)}
    if path is None:
        return defaults
    data = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    data.pop("presets", None)
    if type(data) is not dict or data.keys() - defaults.keys():
        raise ValueError("unknown site field or invalid object")
    for key, value in data.items():
        if type(value) is not type(defaults[key]) or (not value and key not in ("lane_uids", "nftables_flush_units")):
            raise ValueError("invalid site field: " + key)
        if key == "lane_uids":
            if value.keys() - defaults[key].keys():
                raise ValueError("unknown site lane")
            defaults[key].update(value)
        elif key == "nftables_flush_units":
            from setup.linux.systemd import flush_units

            defaults[key] = flush_units(value)
        elif key == "resolvers":
            from runtime.linux.egress_dns import resolver_addresses

            resolver_addresses(value)
            defaults[key] = value
        else:
            defaults[key] = value
    ids = [value for key, value in defaults.items() if key.endswith("_uid")]
    check_ids([*ids, *defaults["lane_uids"].values()])
    for key in defaults:
        if key.endswith("_gid"):
            check_ids([defaults[key]])
    return defaults


def check_template(settings, sections):
    rows = [*settings["accounts"].values(), *settings["callers"].values()]
    for name, hooks in sections:
        if name in settings and hooks.accounts:
            rows.extend(hooks.accounts(settings[name]))
    # A section may emit caller placeholders for manual completion.
    check_ids([settings["bridge_uid"], *(row["uid"] for row in rows if type(row["uid"]) is int)])


def arguments(platform, sections):
    # One declaration per implementation, including drivers shared by several lanes.
    for _, hooks in sections:
        yield from hooks.arguments
    seen = set()
    for _, hooks in deploy_hooks():
        if id(hooks) in seen or platform == "mac" and hooks.linux_only:
            continue
        seen.add(id(hooks))
        if hooks.account_template or getattr(hooks, platform + "_template"):
            yield from hooks.arguments


def run(description, platform, sections, template, *positional):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("command", choices=["template"])
    parser.add_argument("--source", choices=tuple(ENABLED), default="file")
    parser.add_argument("--enabled-only", action="store_true", help="omit pending lanes" if platform == "mac" else None)
    options = {}
    declarations = list(arguments(platform, sections))
    for arg in sorted(declarations, key=lambda arg: arg.order):
        kwargs = (dict(type=int, choices=arg.choices, default=arg.choices[0]) if arg.choices
                  else dict(action="store_true"))
        key = arg.name.removeprefix("--").replace("-", "_")
        if key in options:
            raise ValueError("duplicate template argument")
        parser.add_argument(arg.name, help=arg.help, **kwargs)
        options[key] = arg
    parser.add_argument("--site", metavar="JSON", help="overlay site defaults from this file")
    args = vars(parser.parse_args())
    del args["command"]
    extras = []
    for key, arg in options.items():
        if args[key] and arg.requires:
            field, expected, name = arg.requires
            matches = expected(args[field]) if callable(expected) else args[field] == expected
            if not matches:
                parser.error(f"{name} does not support --{field} {args[field]}")
        if arg.lanes and args.pop(key):
            extras.extend(arg.lanes)
    try:
        result = template(*positional, extra_lanes=extras, **args)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
