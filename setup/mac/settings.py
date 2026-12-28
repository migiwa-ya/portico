"""Print a deployment settings template for the registered Mac lanes."""

import os
from functools import partial

from adapters import ENABLED, by_kind
from lanes.hooks import deploy_hooks
from lanes.registration import source_snapshot
from setup.template_cli import selected_template, check_template, extend_accounts, run, site_values
from runtime.common.limits import DEFAULT_LIMITS
from setup.common.settings import extra_accounts, template_accounts

from .sections import registered


@selected_template("mac")
def template(environment, *, enabled_only=False, extra_lanes=(), source="file", site=None, **section_options):
    if type(source) is not str or source not in ENABLED:
        raise ValueError("unknown credential source")
    adapter = by_kind(source)
    snapshot = source_snapshot()
    values = site_values(site, snapshot, 470, root="/Library/Portico", label="local.portico.example",
                         bootstrap=getattr(adapter, "default_bootstrap", {}).get("mac", ""), caller_uid=501, caller_gid=20,
                         caller_group_gid=491, bridge_uid=490)

    def identity(lane, _index):
        return values["lane_uids"][lane], "_portico_" + lane.replace("-", "_")

    template_ref = partial(adapter.template_ref, bootstrap=values["bootstrap"])
    options = dict(identity=identity, template_ref=template_ref, pending_shapes=("chat", "op", "passthrough"))
    accounts = template_accounts(snapshot, enabled_only=enabled_only, **options)
    extend_accounts(accounts)
    templates = {lane: hooks.mac_template for lane, hooks in deploy_hooks() if hooks.mac_template}
    python = {key: environment.get(variable, "REPLACE") for key, variable in {
        "version": "PYTHON_VERSION", "executable": "PYTHON_EXEC",
        "sha256": "PYTHON_EXEC_SHA256", "team_id": "PYTHON_TEAM",
    }.items()}
    settings = dict(python=python, root=values["root"], label=values["label"],
                    accounts=accounts, callers={"default": {"uid": values["caller_uid"], "gid": values["caller_gid"]}},
                    bridge_user="_portico_bridge",
                    caller_group="portico_callers", caller_group_gid=values["caller_group_gid"], bridge_uid=values["bridge_uid"],
                    limits=dict(DEFAULT_LIMITS))
    for lane, extend in templates.items():
        if lane in extra_lanes:
            extend(settings, snapshot, identity, template_ref)
    extra_accounts(accounts, snapshot, set(extra_lanes) - templates.keys(), identity=identity,
                   template_ref=template_ref, platform="mac")
    accepted = set()
    for _, hooks in registered():
        if hooks.template:
            accepted.update(hooks.options)
            hooks.template(settings, **{key: section_options.get(key, False) for key in hooks.options})
    if section_options.keys() - accepted:
        raise TypeError("unknown section options")
    if site is not None:
        check_template(settings, registered())
    return settings


def main():
    run(__doc__, "mac", registered(), template, os.environ)


if __name__ == "__main__":
    main()
