"""Session templates and Linux egress deployment."""

from ipaddress import ip_address
import json

from lanes.hooks import DeployHooks, TemplateArgument, SectionHooks
from portico.credentials import OAUTH_FORMAT
from . import LANE
from .colab_policy import CONFIG, CONNECT_FD, CONTROL_FD, LISTEN, colab_policy, control_path


EGRESS_UID = 63202


def colab_account_template(snapshot, lane, *, uid, user, ref, max_active):
    seats = {seat.id: seat for seat in snapshot.seats.values() if seat.preset.id == lane}
    binding = snapshot.bindings[next(iter(seats.values())).preset.binding]
    return {
        "uid": uid, "user": user,
        "binding": ref,
        "credential_format": OAUTH_FORMAT,
        "credential_headers": {binding.additional_header: "REPLACE"},
        "seats": {name: {"state": "pending-verification", "parameters": {}} for name in seats},
        "sessions": {"deployment_id": "REPLACE-DEPLOYMENT-UUID", "subject_id": "REPLACE-SUBJECT-UUID",
                     "max_active": max_active,
                     "seats": {name: {"scope_id": "REPLACE-SCOPE-UUID", "max_age_s": 21600,
                                      "idle_timeout_s": 1800, "create_enabled": False}
                               for name in seats}},
    }


def mac_template(result, snapshot, identity, template_ref):
    uid, user = identity(LANE, len(result["accounts"]))
    result["accounts"][LANE] = colab_account_template(
        snapshot, LANE, uid=uid, user=user, ref=template_ref(LANE, None), max_active=6)
    result["callers"]["default"]["sessions"] = {"max_active": 2}


def linux_template(result, snapshot, options, source):
    accounts = result["accounts"]
    uid, user = options["identity"](LANE, len(accounts))
    result["callers"]["default"]["sessions"] = {"max_active": 2}
    policy = colab_policy()
    accounts[policy.lane] = colab_account_template(
        snapshot, policy.lane, uid=uid, user=user,
        ref=options["template_ref"](policy.lane, None), max_active=4)
    binding = snapshot.bindings[snapshot.seats[policy.cpu_seat].preset.binding]
    for index, authority in enumerate(binding.authorities, 40):
        result["lane_addresses"][authority] = [f"192.0.2.{index}", f"2001:db8::{index}"]
    result["colab_egress"] = {"user": "portico_egress", "uid": EGRESS_UID,
                              "resolvers": ["192.0.2.53", "2001:db8::53"]}


def validate(config, accounts, callers, bridge):
    from runtime.linux.egress_dns import resolver_addresses

    lane = colab_policy().lane
    if (type(config) is not dict or config.keys() != {"user", "uid", "resolvers"}
            or lane not in accounts or "sessions" not in accounts[lane]):
        raise ValueError("proxy settings require a Colab session lane")
    resolver_addresses(config["resolvers"])


def configure(config, runtime, scoped, lane_addresses):
    from runtime.linux.egress_dns import resolver_addresses

    colab = runtime[colab_policy().lane]
    colab_uid = colab["uid"]
    fixed = set()
    colab["fixed_addresses"] = {}
    for authority in scoped[colab_uid]:
        values = lane_addresses[authority]
        if type(values) is not list or not values or any(type(ip) is not str or "%" in ip for ip in values):
            raise ValueError("invalid Colab fixed addresses")
        for value in values:
            ip = ip_address(value)
            if getattr(ip, "ipv4_mapped", None) is not None:
                raise ValueError("invalid mapped Colab fixed address")
            fixed.add(ip)
        colab["fixed_addresses"][authority.removesuffix(":443")] = values
    payload = {**config, "lane_uid": colab_uid,
               "resolvers": list(map(str, resolver_addresses(config["resolvers"]))),
               "fixed_addresses": sorted(map(str, fixed))}
    return {CONFIG: (0o444, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("ascii"))}


def network(config, runtime):
    from setup.linux.nftables import RelayIntent

    return (RelayIntent(config["uid"], config["resolvers"], runtime[LANE]["uid"], LISTEN,
                        exclusive=True, public_https=True),)


def egress_unit_names(label):
    base = label + "-colab-egress"
    return base + ".socket", base + "-control.socket", base + ".service"


def units(account, root, label, accounts, interpreter):
    from setup.linux.systemd import _socket, connect_socket, relay_service

    lane_uid = accounts[LANE]["uid"]
    tcp, control, service = egress_unit_names(label)
    units = {
        tcp: connect_socket(LISTEN, CONNECT_FD, service),
        control: _socket(control_path(root), lane_uid, service, CONTROL_FD,
                         options=(("Accept", "no"), ("Backlog", 8))),
    }
    units[service] = relay_service(root, account["user"], interpreter, tuple(units), "session-origin")
    return units, {LANE: (tcp, control)}


def activation(config, label):
    tcp, control, service = egress_unit_names(label)
    return (((control, tcp), service),)


def listeners(config):
    return (LISTEN,)


def verify(config, root, label, accounts, query):
    from setup.linux.admin import verify_service_identity

    verify_egress_listeners(root, label, accounts[LANE]["uid"], query)
    verify_service_identity(egress_unit_names(label)[2], config, query)


def verify_egress_listeners(root, label, lane_uid, query):
    from setup.linux.admin import socket_metadata

    tcp, control, _ = egress_unit_names(label)
    path = control_path(root)
    socket_metadata(path, lane_uid)
    if (query(tcp, "Listen") != f"{LISTEN[0]}:{LISTEN[1]} (Stream)"
            or query(control, "Listen") != f"{path} (Stream)"):
        raise ValueError("proxy listener mismatch")


def check_egress(root, runtime, report, **checks):
    from setup.linux.sections import check_relay

    return check_relay(root, runtime, report, config_name=CONFIG, units=egress_unit_names(root.name), lane=LANE,
                       expected="fixed_addresses" in runtime.get(LANE, {}), verify=verify, **checks)


HOOKS = DeployHooks(
    arguments=(TemplateArgument("--with-colab", 5, "include the Colab deployment template", (LANE,)),),
    linux_section_uids=(("colab_egress", EGRESS_UID),),
    linux_template=linux_template, mac_template=mac_template)
SECTION = SectionHooks(
    validate=validate, accounts=lambda config: (config,), configure=configure, reviewed_lanes=(LANE,),
    units=units, activation=activation, listeners=listeners, verify=verify,
    network=network, postinstall=check_egress,
)
