"""Print Linux deployment settings without reading credentials."""

from functools import partial

from adapters import ENABLED, by_kind
from lanes.hooks import reject_linux_worker_state, deploy_hooks, shared_directories, shared_owner_field
from lanes.registration import source_snapshot
from setup.template_cli import selected_template, check_template, extend_accounts, run, site_values
from runtime.common.limits import DEFAULT_LIMITS
from setup.common.settings import extra_accounts, linux_user, template_accounts

from .nftables import scoped_authorities
from .sections import registered


@selected_template("linux")
def template(*, enabled_only=False, extra_lanes=(), source="file", site=None, **section_options):
    if type(source) is not str or source not in ENABLED:
        raise ValueError("unknown credential source")
    reject_linux_worker_state(extra_lanes)
    adapter = by_kind(source)
    snapshot = source_snapshot()
    auxiliary = {name: uid for _, hooks in deploy_hooks() for name, uid in hooks.linux_section_uids}
    values = site_values(site, snapshot, 63100, root="/usr/local/lib/portico-main", label="portico-main",
                         bootstrap=getattr(adapter, "default_bootstrap", {}).get("linux", ""), caller_uid=1000, caller_gid=1000,
                         bridge_uid=63200, bridge_gid=63201,
                         nftables_flush_units=[], resolvers=["192.0.2.53", "2001:db8::53"],
                         **{name + "_uid": uid for name, uid in auxiliary.items()},
                         **{field: "default" for lane, _ in deploy_hooks() if (field := shared_owner_field(lane))})

    def identity(lane, _index):
        return values["lane_uids"][lane], linux_user(lane)

    template_ref = partial(adapter.template_ref, bootstrap=values["bootstrap"])
    options = dict(identity=identity, template_ref=template_ref, pending_shapes=("chat", "op", "passthrough"))
    accounts = template_accounts(snapshot, enabled_only=enabled_only, **options)
    extend_accounts(accounts)
    templates = {lane: hooks.linux_template for lane, hooks in deploy_hooks() if hooks.linux_template}
    extra_accounts(accounts, snapshot, set(extra_lanes) - templates.keys(), identity=options["identity"],
                   template_ref=template_ref, platform="linux")
    for lane, account in accounts.items():
        if field := shared_owner_field(lane):
            account[field] = values[field]
    authorities = sorted({authority for seat in snapshot.seats.values()
                          if seat.preset.id in accounts
                          for authority in scoped_authorities(
                              seat.preset.id, snapshot.bindings[seat.preset.binding].egress)})
    result = dict(
        root=values["root"], label=values["label"],
        callers={"default": {"uid": values["caller_uid"], "gid": values["caller_gid"]}},
        bridge_user="portico_bridge", bridge_uid=values["bridge_uid"],
        bridge_group="portico_connect", bridge_gid=values["bridge_gid"],
        accounts=accounts,
        lane_addresses={authority: [f"192.0.2.{20 + index}"] for index, authority in enumerate(authorities)},
        python=dict(version="3.13.18", executable="/usr/local/lib/portico-python/3.13.18/bin/python3.13",
                    sha256="0" * 64, device=0, inode=0),
        resolvers=values["resolvers"], nftables_flush_units=values["nftables_flush_units"])
    if hasattr(adapter, "linux_template"):
        adapter.linux_template(result)
    result["limits"] = dict(DEFAULT_LIMITS)
    for lane, extend in templates.items():
        if lane in extra_lanes:
            extend(result, snapshot, options, source)
    for name in auxiliary:
        if name in result:
            result[name]["uid"] = values[name + "_uid"]
    accepted = set()
    for _, hooks in registered():
        if hooks.template:
            accepted.update(hooks.options)
            hooks.template(result, source=source, **{k: section_options[k] for k in hooks.options if k in section_options})
    if section_options.keys() - accepted:
        raise TypeError("unknown section options")
    if "default" in result["callers"]:
        for _, owner, _ in shared_directories(accounts):
            if owner not in result["callers"]:
                result["callers"][owner] = result["callers"].pop("default")
    if site is not None:
        check_template(result, registered())
    return result


def main():
    run(__doc__, "linux", registered(), template)


if __name__ == "__main__":
    main()
