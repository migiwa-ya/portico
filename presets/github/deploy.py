"""Dedicated Linux CONNECT relay for Actions job logs."""

from ipaddress import ip_address
import json

from lanes.api.http_transport import GITHUB_LOG_PROXY
from lanes.hooks import TemplateArgument
from runtime.linux.egress_dns import resolver_addresses
from setup.linux.sections import LinuxSection
from .github_logs import CONFIG, CONNECT_FD

LANE = "github-repo-ops"


def template(result, *, source, with_github_log_egress=False):
    if with_github_log_egress:
        if LANE not in result["accounts"]:
            raise ValueError("GitHub log relay requires a GitHub lane")
        result["github_log_egress"] = dict(user="portico_github_log", uid=63203,
                                           resolvers=["192.0.2.53", "2001:db8::53"])


def validate(config, accounts, callers, bridge):
    if type(config) is not dict or config.keys() != {"user", "uid", "resolvers"} or LANE not in accounts:
        raise ValueError("invalid GitHub log relay settings")
    resolver_addresses(config["resolvers"])


def configure(config, runtime, scoped, lane_addresses):
    github = runtime[LANE]
    if github["uid"] not in scoped:
        raise ValueError("GitHub log proxy requires fixed GitHub API destinations")
    github["github_log_proxy"] = True
    # Keep dynamic destinations separate from all reviewed fixed lane addresses.
    fixed = {str(ip_address(ip)) for hosts in scoped.values() for host in hosts for ip in lane_addresses[host]}
    payload = dict(config, lane_uid=github["uid"], fixed_addresses=sorted(fixed),
                   resolvers=list(map(str, resolver_addresses(config["resolvers"]))))
    return {CONFIG: (0o444, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("ascii"))}


def network(config, runtime):
    from setup.linux.nftables import RelayIntent

    return (RelayIntent(config["uid"], config["resolvers"], runtime[LANE]["uid"], GITHUB_LOG_PROXY,
                        exclusive=True, supplemental=True, public_https=True),)


def names(label):
    base = label + "-github-log-egress"
    return base + ".socket", base + ".service"


def units(account, root, label, accounts, interpreter):
    from setup.linux.systemd import connect_socket, relay_service

    tcp, service = names(label)
    return {tcp: connect_socket(GITHUB_LOG_PROXY, CONNECT_FD, service),
            service: relay_service(root, account["user"], interpreter, (tcp,), "job-logs")}, {LANE: (tcp,)}


def activation(config, label):
    tcp, service = names(label)
    return (((tcp,), service),)


def verify(config, root, label, accounts, query):
    from setup.linux.admin import verify_service_identity

    tcp, service = names(label)
    host, port = GITHUB_LOG_PROXY
    if query(tcp, "Listen") != f"{host}:{port} (Stream)":
        raise ValueError("GitHub log proxy listener mismatch")
    verify_service_identity(service, config, query)


def check_egress(root, runtime, report, **checks):
    from setup.linux.sections import check_relay

    return check_relay(root, runtime, report, config_name=CONFIG, units=names(root.name), lane=LANE,
                       expected=runtime.get(LANE, {}).get("github_log_proxy") is True, verify=verify, **checks)


SECTION = LinuxSection(
    arguments=(TemplateArgument("--with-github-log-egress", 9, "include a dedicated Actions job log relay"),),
    template=template, options=("with_github_log_egress",),
    validate=validate, accounts=lambda config: (config,), configure=configure, network=network,
    units=units, activation=activation, listeners=lambda config: (GITHUB_LOG_PROXY,), verify=verify,
    postinstall=check_egress, reasons=("GitHub log proxy listener mismatch",),
)
