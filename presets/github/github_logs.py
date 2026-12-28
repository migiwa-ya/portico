"""Host checks shared with the CONNECT relay."""

import re

from lanes.presets import cached
from portico.managed import definition_json, dns_labels, fields


def host_policy(definition):
    policy = fields(definition["job_log_hosts"], ("azure_suffix", "azure_label", "github_suffix"))
    azure, github = map(dns_labels, (policy["azure_suffix"], policy["github_suffix"]))
    return azure, re.compile(policy["azure_label"]), github


@cached
def policy(selection):
    row = next(row for row in selection.rows if row["driver"] == "github")
    return host_policy(definition_json(selection.resources[row["definition"]]))


def approved_host(host):
    labels = dns_labels(host)
    azure, label, github = policy()
    return ((labels[1:] == azure and label.fullmatch(labels[0]) is not None)
            or labels[1:] == github)


def github_connect_request(frame):
    match = re.fullmatch(rb"CONNECT ([a-z0-9.-]+):443 HTTP/1\.1", frame)
    if not match or not approved_host(match[1].decode("ascii")):
        raise ValueError("invalid GitHub log CONNECT")
    return match[1].decode("ascii")


CONFIG = "github-log-egress.json"
CONNECT_FD = "GitHubLogConnect"


def listeners(root, config, socket_metadata):
    from lanes.api.http_transport import GITHUB_LOG_PROXY

    return {CONNECT_FD: GITHUB_LOG_PROXY}


def build_proxy(factory, config, resolvers):
    return factory(config["lane_uid"], resolvers, config["fixed_addresses"], authorize_connect=github_connect_request,
                   event_prefix="github_log_egress_")


async def serve(proxy, channels):
    await proxy.serve(channels[CONNECT_FD])
