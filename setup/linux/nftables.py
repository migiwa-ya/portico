"""Independent inet table with fixed UID, resolver and bridge IP allowlists."""

from dataclasses import dataclass
from ipaddress import collapse_addresses, ip_address, ip_network
import re

from lanes.api.http_transport import IPV6_UNICAST, SPECIAL_NETWORKS, _public_address
from lanes.hooks import for_lane, reserved_ports

from runtime.linux.egress_dns import resolver_addresses

# Match the public-address policy in addition to excluding locally routed
# destinations. These IPv4 ranges include non-global classes that ipaddress
# treats separately from the special-purpose exceptions in http_transport.
_NONPUBLIC_V4 = tuple(map(ip_network, (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.2.0/24", "192.168.0.0/16", "198.18.0.0/15",
    "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/3",
)))
_NONPUBLIC_V6 = (ip_network("2001:db8::/32"),)


def scoped_authorities(lane, egress):
    if isinstance(egress, list):
        return egress
    if for_lane(lane).scoped_egress:
        return [egress]
    return []


def _addresses(values):
    if not isinstance(values, list) or not values:
        raise ValueError("empty address allowlist")
    result = sorted({ip_address(value) for value in values}, key=lambda item: (item.version, int(item)))
    if any(getattr(address, "scope_id", None) or getattr(address, "ipv4_mapped", None)
           or address.is_unspecified or address.is_multicast or address.is_loopback for address in result):
        raise ValueError("invalid egress destination")
    return result


def _set(addresses):
    return "{ " + ", ".join(map(str, addresses)) + " }"


def _dns_rules(uid, addresses):
    for family, version in (("ip", 4), ("ip6", 6)):
        ips = [address for address in addresses if address.version == version]
        if ips:
            for protocol in ("udp", "tcp"):
                yield f"    meta skuid {uid} {family} daddr {_set(ips)} {protocol} dport 53 accept"


@dataclass(frozen=True)
class RelayIntent:
    """Exclusive listeners keep client DNS and reject all other local UIDs."""

    uid: int
    resolvers: list
    client: int
    listen: tuple
    exclusive: bool = False
    public_https: bool = False
    allow: tuple = ()
    block: tuple = ()


@dataclass(frozen=True)
class FixedIntent:
    """No authority means no IP traffic. A loopback port belongs to one worker."""

    uid: int
    authority: str | None = None
    port: int | None = None
    chain: str | None = None
    pins: tuple = ()
    invalid: str = "invalid fixed destinations"
    mismatch: str = "fixed addresses differ from lane addresses"


def _validate_intents(intents, uids, scoped, ports):
    clients, listeners, dedicated = set(), set(), set(uids)
    for intent in intents:
        if (not isinstance(intent, RelayIntent) or type(intent.uid) is not int
                or not 0 < intent.uid < 2**32 - 1 or intent.uid in dedicated
                or type(intent.public_https) is not bool or type(intent.exclusive) is not bool):
            raise ValueError("invalid relay identity or policy")
        dedicated.add(intent.uid)
        uid, endpoint = intent.client, intent.listen
        if type(uid) is not int or uid not in scoped or uid in clients:
            raise ValueError("invalid relay client")
        clients.add(uid)
        if (type(endpoint) is not tuple or len(endpoint) != 2 or type(endpoint[0]) is not str
                or endpoint[0] != "127.0.0.1"
                or type(endpoint[1]) is not int or not 0 < endpoint[1] <= 65535
                or endpoint[1] in ports or endpoint in listeners):
            raise ValueError("invalid relay listener")
        listeners.add(endpoint)
        for addresses in (intent.allow, intent.block):
            if type(addresses) is not tuple or any(type(ip) is not str or "%" in ip for ip in addresses):
                raise ValueError("invalid relay addresses")
            if addresses and len(_addresses(list(addresses))) != len(addresses):
                raise ValueError("duplicate relay addresses")
        if intent.public_https and intent.allow:
            raise ValueError("ambiguous relay allowlist")
        if any(not _public_address(ip) for ip in intent.allow):
            raise ValueError("nonpublic relay destination")


def _proxy_rules(intent, scoped):
    uid = intent.uid
    scope = f"    meta skuid {uid}"
    destinations = scoped.values() if intent.exclusive else (scoped[intent.client],)
    fixed = {ip for hosts in destinations for values in hosts.values() for ip in _addresses(values)}
    fixed.update(map(ip_address, intent.block))
    resolvers = sorted(resolver_addresses(intent.resolvers), key=lambda ip: (ip.version, int(ip)))
    yield from _dns_rules(uid, resolvers)
    # Replies on accepted sockets can be attributed to the service UID.
    host, port = intent.listen
    yield (f'{scope} oifname "lo" ip saddr {host} ip daddr {host} tcp sport {port} '
           "ct direction reply ct state established accept")
    yield f"{scope} fib daddr type local drop"
    yield f"{scope} ip6 daddr != {IPV6_UNICAST} drop"
    for family, version, extra in (("ip", 4, _NONPUBLIC_V4), ("ip6", 6, _NONPUBLIC_V6)):
        networks = [network for network in SPECIAL_NETWORKS if network.version == version]
        networks.extend(ip_network(address) for address in fixed if address.version == version)
        blocked = (network.network_address if network.num_addresses == 1 else network
                   for network in collapse_addresses([*extra, *networks]))
        yield f"{scope} {family} daddr {_set(blocked)} drop"
    if intent.public_https:
        yield f"{scope} tcp dport 443 accept"
    else:
        for address in map(ip_address, intent.allow):
            family = "ip" if address.version == 4 else "ip6"
            yield f"{scope} {family} daddr {address} tcp dport 443 accept"
    yield f"{scope} drop"


def render_rules(lane_uids, bridge_uid, resolvers, destinations, *, table="portico",
                 lane_destinations=None, intents=(),
                 lane_addresses=None, empty_registry=False):
    uids = list(lane_uids)
    clients = set(uids)
    fixed, offline, ports, relays = set(), set(), {}, []
    lane_destinations = dict(lane_destinations or {})
    for intent in intents:
        if type(intent) is not FixedIntent:
            relays.append(intent)
            continue
        uid, authority, port = intent.uid, intent.authority, intent.port
        if type(uid) is int and uid in lane_destinations:
            raise ValueError(intent.invalid)
        if type(uid) is not int or uid in uids:
            raise ValueError("invalid nftables identities")
        uids.append(uid)
        if authority is None and port is None and intent.chain is None and intent.pins == ():
            offline.add(uid)
            continue
        if (type(authority) is not str or not re.fullmatch(r"[A-Za-z0-9.-]+:443", authority)
                or type(lane_addresses) is not dict or authority not in lane_addresses):
            raise ValueError("invalid lane authority")
        values = lane_addresses[authority]
        if (type(values) is not list or not values
                or any(type(v) is not str or "%" in v or not _public_address(v) for v in values)
                or len(set(map(ip_address, values))) != len(values)):
            raise ValueError(intent.invalid)
        if type(intent.pins) is not tuple or tuple(values) != intent.pins:
            raise ValueError(intent.mismatch)
        lane_destinations[uid] = {authority: values}
        fixed.add(uid)
        if port is not None or intent.chain is not None:
            if (type(port) is not int or not 1024 <= port <= 65535 or port in reserved_ports() or port in ports
                    or type(intent.chain) is not str or not re.fullmatch(r"[a-z][a-z0-9_]*_input", intent.chain)
                    or any(chain == intent.chain for _, chain in ports.values())):
                raise ValueError("invalid loopback listener")
            ports[port] = uid, intent.chain
    intents = relays
    if ((not uids and not empty_registry) or len(set(uids)) != len(uids) or bridge_uid in uids
            or any(type(uid) is not int or not 0 < uid < 2**32 - 1 for uid in [*uids, bridge_uid])
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", table)):
        raise ValueError("invalid nftables identities")
    if (lane_destinations.keys() - set(uids) or any(type(uid) is not int for uid in lane_destinations)
            or any(type(row) is not dict or not row for row in lane_destinations.values())):
        raise ValueError("invalid scoped lane identities")
    _validate_intents(intents, [bridge_uid, *uids], clients & lane_destinations.keys(), ports)
    primary = {intent.client: intent.listen for intent in intents if not intent.exclusive}
    resolver_ips = sorted(resolver_addresses(resolvers), key=lambda ip: (ip.version, int(ip)))
    bridge_ips = [address for values in destinations for address in _addresses(values)]
    lines = [f"table inet {table} {{", "  chain output {",
             "    type filter hook output priority 0; policy accept;"]
    for port, (relay, _) in ports.items():
        scope = f'    meta skuid {relay} oifname "lo" ip saddr 127.0.0.1 ip daddr 127.0.0.1'
        lines += [f"{scope} tcp dport {port} accept",
                  f"{scope} tcp sport {port} ct direction reply ct state established accept",
                  f'    oifname "lo" tcp dport {port} drop']
    for intent in intents:
        if intent.exclusive:
            uid, (host, port) = intent.client, intent.listen
            match = f'oifname "lo" ip daddr {host} tcp dport {port}'
            lines.extend([f"    meta skuid {uid} {match} accept", f"    {match} drop"])
    for uid in [*sorted(uids), bridge_uid]:
        if uid in offline or (uid == bridge_uid and not bridge_ips):
            lines.append(f"    meta skuid {uid} drop")
            continue
        if uid in primary:
            host, port = primary[uid]
            lines.append(f'    meta skuid {uid} oifname "lo" ip daddr {host} tcp dport {port} accept')
        else:
            lines.extend(_dns_rules(uid, resolver_ips))
        if uid in fixed or (uid != bridge_uid and uid not in lane_destinations):
            lines.append(f"    meta skuid {uid} fib daddr type local drop")
        if uid in lane_destinations:
            for authority, values in lane_destinations[uid].items():
                if not re.fullmatch(r"[A-Za-z0-9.-]+:443", authority):
                    raise ValueError("invalid lane authority")
                if not isinstance(values, list) or any(type(value) is not str or "%" in value for value in values):
                    raise ValueError("invalid lane addresses")
                ips = _addresses(values)
                for family, version in (("ip", 4), ("ip6", 6)):
                    addresses = [str(address) for address in ips if address.version == version]
                    if addresses:
                        dest = "{ " + ", ".join(addresses) + " }"
                        lines.append(f'    meta skuid {uid} {family} daddr {dest} tcp dport 443 accept comment "{authority}"')
        elif uid != bridge_uid:
            lines.append(f"    meta skuid {uid} tcp dport 443 accept")
        else:
            for family, version in (("ip", 4), ("ip6", 6)):
                addresses = sorted({str(address) for address in bridge_ips if address.version == version})
                if addresses:
                    dest = "{ " + ", ".join(addresses) + " }"
                    lines.append(f"    meta skuid {uid} {family} daddr {dest} tcp dport 443 accept")
        lines.append(f"    meta skuid {uid} drop")
    for intent in intents:
        lines.extend(_proxy_rules(intent, lane_destinations))
    lines.append("  }")
    if intents:
        lines += ["  chain input {", "    type filter hook input priority 0; policy accept;"]
        for intent in intents:
            host, port = intent.listen
            lines.append(f'    iifname != "lo" ip daddr {host} tcp dport {port} drop')
        lines.append("  }")
    for port, (_, chain) in ports.items():
        lines += [f"  chain {chain} {{", "    type filter hook input priority 0; policy accept;",
                  f'    iifname != "lo" tcp dport {port} drop', "  }"]
    return "\n".join([*lines, "}", ""])
