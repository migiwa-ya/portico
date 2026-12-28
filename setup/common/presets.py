"""Deployment checks shared by both review pipelines."""

from pathlib import Path
import sys

from lanes.presets import current
from lanes.source import SHARED_FILES


def validate(settings, platform):
    selected = current()
    for name, preset in selected.available.items():
        if name in selected.options:
            if any(s.platform == platform and s.name in settings for _, s in preset.sections):
                missing = set(preset.requires.get(platform, ())) - selected.options.keys()
                if missing:
                    raise ValueError(f"{name} requires {', '.join(sorted(missing))}")
            continue
        if any(s.platform == platform and s.name in settings for _, s in preset.sections):
            raise ValueError("section requires an enabled preset")
        names = {item.lower() for rule in preset.rules for _, item in rule.items}
        ids = set(preset.uids.get(platform, ()))
        if platform == "mac":
            for row in preset.mobile:
                names.update(v.lower() for v in (row["team"], *row["packages"], *row["lanes"], row["socket"]))
                ids.update((*row["lanes"].values(), row["peer_uid"]))
        if names or ids:
            _reserved(settings, names, ids)
        if platform == "mac" and preset.mobile:
            # The parent section shares the source's intake UID.
            shared = {s.name for dep in preset.requires.get(platform, ()) if dep in selected.options
                      for _, s in selected.available[dep].sections if s.platform == platform}
            intake_ids = {row["intake_uid"] for row in preset.mobile}
            for key, value in settings.items():
                if key in shared and type(value) is dict and type(value.get("intake")) is dict:
                    value = dict(value, intake={k: v for k, v in value["intake"].items() if k != "uid"})
                _reserved(value, set(), intake_ids, key)


def report_omissions(settings):
    from lanes.registration import source_snapshot

    enabled = {seat.preset.id for seat in source_snapshot().enabled.values()}
    omitted = enabled - settings["accounts"].keys()
    if omitted:
        print("Enabled lanes omitted from deployment: " + ", ".join(sorted(omitted)), file=sys.stderr)


def check_accounts(settings, snapshot):
    unowned = settings["accounts"].keys() - {seat.preset.id for seat in snapshot.seats.values()}
    if unowned:
        raise ValueError("no enabled preset or alias for accounts: " + ", ".join(sorted(unowned)))


def _reserved(value, names, ids, key=""):
    if isinstance(value, dict):
        for field, item in value.items():
            _reserved(field, names, ids)
            _reserved(item, names, ids, field)
    elif isinstance(value, list):
        for item in value:
            _reserved(item, names, ids, key)
    elif ((type(value) is int and key.endswith(("uid", "uids", "gid")) and value in ids)
          or (type(value) is str and value.lower() in names)):
        raise ValueError("identity reserved by disabled preset")


def payload(platform):
    selected = current()
    required = {f"presets/{name}/preset.json" for name in selected.available}
    required.update(SHARED_FILES)
    modules = [*selected.plugins, *selected.discovery]
    if platform == "mac":
        modules.extend(selected.sources)
    for entry in selected.sections:
        if entry.platform == platform:
            modules.append(entry.module)
    for preset in selected.active:
        required.update(preset.files)
        required.update(preset.platform_files.get(platform, ()))
    for row in selected.rows:
        path = Path(row["definition"])
        required.update((str(path), str(path.with_name("help.json"))))
    for module in modules:
        path = module.replace(".", "/")
        required.add(path + ".py")
        if not path.startswith("presets/"):
            required.add(path.rsplit("/", 1)[0] + "/__init__.py")
    return required


def generated(prefix):
    selected = current()
    return {prefix + "presets/enabled.json": (0o444, selected.encoded),
            **{prefix + f"presets/{name}/preset.json": (0o444, preset.raw)
               for name, preset in selected.available.items()}}
