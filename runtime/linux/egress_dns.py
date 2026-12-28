"""Bounded DNS for the CONNECT proxy, using only configured numeric resolvers."""

import asyncio
from collections import defaultdict
from ipaddress import ip_address
import re
import secrets
import socket
import struct

A, AAAA, CNAME = 1, 28, 5
MAX_PACKET = 16_384
MAX_RECORDS = 128
MAX_CANDIDATES = 32
MAX_ALIASES = 8
MAX_RESOLVERS = 4
_HEADER = struct.Struct("!6H")
_QUESTION = struct.Struct("!2H")
_RECORD = struct.Struct("!HHIH")
_LABEL = re.compile(rb"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def resolver_addresses(values):
    """Allow local DNS stubs only as resolvers, never as HTTPS destinations."""
    if (type(values) is not list or not 1 <= len(values) <= MAX_RESOLVERS
            or any(type(value) is not str or "%" in value for value in values)):
        raise ValueError("invalid DNS resolvers")
    addresses = tuple(map(ip_address, values))
    if (len(set(addresses)) != len(addresses)
            or any(ip.is_unspecified or ip.is_multicast or getattr(ip, "ipv4_mapped", None)
                   or str(ip) == "255.255.255.255" for ip in addresses)):
        raise ValueError("invalid DNS resolvers")
    return addresses


def endpoint(address, port):
    return ((str(address), port) if address.version == 4 else (str(address), port, 0, 0))


def family(address):
    return socket.AF_INET if address.version == 4 else socket.AF_INET6


async def read_exact(channel, length):
    loop = asyncio.get_running_loop()
    data = bytearray()
    while len(data) < length:
        chunk = await loop.sock_recv(channel, length - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def _name(packet, start):
    labels = []
    end = None
    offset = start
    steps = 0
    length = 0
    while offset < len(packet) and steps < 128:
        steps += 1
        size = packet[offset]
        if size == 0:
            return b".".join(labels).decode("ascii"), end if end is not None else offset + 1
        if size >= 192 and offset + 1 < len(packet):
            target = ((size & 63) << 8) | packet[offset + 1]
            if not _HEADER.size <= target < offset:
                break
            if end is None:
                end = offset + 2
            offset = target
        else:
            label = packet[offset + 1:offset + 1 + size].lower()
            length += size + 1
            if size > 63 or len(label) != size or length > 253 or not _LABEL.fullmatch(label):
                break
            labels.append(label)
            offset += size + 1
    raise ValueError("invalid DNS name")


def _question(name, qtype, identifier):
    labels = name.encode("ascii").split(b".")
    wire = b"".join(bytes((len(label),)) + label for label in labels) + b"\0"
    return _HEADER.pack(identifier, 0x0100, 1, 0, 0, 0) + wire + _QUESTION.pack(qtype, 1)


def _header(packet, name, qtype, identifier):
    if not _HEADER.size <= len(packet) <= MAX_PACKET:
        raise ValueError("invalid DNS size")
    reply_id, flags, questions, answers, authority, additional = _HEADER.unpack_from(packet)
    if (reply_id != identifier or flags & 0xF800 != 0x8000 or flags & 0x004F
            or questions != 1 or answers + authority + additional > MAX_RECORDS):
        raise ValueError("invalid DNS response")
    qname, offset = _name(packet, _HEADER.size)
    if (offset + _QUESTION.size > len(packet) or qname != name
            or _QUESTION.unpack_from(packet, offset) != (qtype, 1)):
        raise ValueError("invalid DNS question")
    return flags, answers, authority + additional, offset + _QUESTION.size


def _records(packet, header, qtype):
    flags, answers, others, offset = header
    if flags & 0x0200:
        raise ValueError("truncated DNS response")
    aliases, addresses = {}, defaultdict(list)
    for index in range(answers + others):
        owner, offset = _name(packet, offset)
        if offset + _RECORD.size > len(packet):
            raise ValueError("short DNS record")
        kind, klass, _, size = _RECORD.unpack_from(packet, offset)
        offset += _RECORD.size
        end = offset + size
        if end > len(packet):
            raise ValueError("short DNS data")
        if index < answers and klass == 1:
            if kind == CNAME:
                target, name_end = _name(packet, offset)
                if not target or name_end != end or aliases.get(owner, target) != target:
                    raise ValueError("invalid DNS alias")
                aliases[owner] = target
            elif kind == qtype:
                if size != (4 if qtype == A else 16):
                    raise ValueError("invalid DNS address")
                addresses[owner].append(ip_address(packet[offset:end]))
        offset = end
    if offset != len(packet) or aliases.keys() & addresses.keys():
        raise ValueError("invalid DNS records")
    return aliases, addresses


class Resolver:
    def __init__(self, addresses, *, port=53, attempt_seconds=1.0):
        self.addresses = addresses
        self.port = port
        self.attempt_seconds = attempt_seconds

    async def _exchange(self, address, name, qtype):
        identifier = secrets.randbits(16)
        query = _question(name, qtype, identifier)
        loop = asyncio.get_running_loop()
        target = endpoint(address, self.port)
        with socket.socket(family(address), socket.SOCK_DGRAM) as channel:
            channel.setblocking(False)
            await loop.sock_connect(channel, target)
            await loop.sock_sendall(channel, query)
            packet = await loop.sock_recv(channel, MAX_PACKET + 1)
        header = _header(packet, name, qtype, identifier)
        if header[0] & 0x0200:
            with socket.socket(family(address), socket.SOCK_STREAM) as channel:
                channel.setblocking(False)
                await loop.sock_connect(channel, target)
                await loop.sock_sendall(channel, struct.pack("!H", len(query)) + query)
                size = int.from_bytes(await read_exact(channel, 2), "big")
                if not _HEADER.size <= size <= MAX_PACKET:
                    raise ValueError("invalid DNS TCP size")
                packet = await read_exact(channel, size)
            header = _header(packet, name, qtype, identifier)
        return _records(packet, header, qtype)

    async def _query(self, name, qtype):
        for address in self.addresses:
            try:
                async with asyncio.timeout(self.attempt_seconds):
                    return await self._exchange(address, name, qtype)
            except (OSError, ValueError, EOFError):
                continue
        raise OSError("DNS query failed")

    async def _lookup(self, name, qtype):
        visited = {name}
        while True:
            aliases, addresses = await self._query(name, qtype)
            start = name
            while name in aliases:
                name = aliases[name]
                if name in visited or len(visited) > MAX_ALIASES:
                    raise ValueError("DNS alias limit")
                visited.add(name)
            if name in addresses or name == start:
                return addresses.get(name, ())
            # A recursive resolver may return just the alias chain. Query its
            # terminal name explicitly, using the same numeric resolvers.

    async def resolve(self, name):
        async with asyncio.TaskGroup() as group:
            ipv4 = group.create_task(self._lookup(name, A))
            ipv6 = group.create_task(self._lookup(name, AAAA))
        addresses = tuple(dict.fromkeys((*ipv6.result(), *ipv4.result())))
        if not 1 <= len(addresses) <= MAX_CANDIDATES:
            raise ValueError("invalid DNS candidate count")
        return addresses
