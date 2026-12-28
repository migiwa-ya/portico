"""Selection-local HTTP contracts, also used by the credential bridge."""

from importlib import import_module
from types import MappingProxyType
from typing import Mapping, NamedTuple

from portico.passthrough import CredentialFormat, CredentialReader, Route
from portico.plugins import LanePlugin
from .presets import Table, cached


class RouteIndex(NamedTuple):
    routes: Mapping[str, Route]
    operations: Mapping[str, Route]
    formats: Mapping[str, CredentialFormat]


def build_index(plugins):
    routes, operations, formats = {}, {}, {}
    for plugin in plugins:
        if type(plugin) is not LanePlugin or not plugin.passthrough_routes:
            raise ValueError("invalid passthrough plugin")
        for route in plugin.passthrough_routes:
            if type(route) is not Route or route.lane in routes or route.operation in operations:
                raise ValueError("invalid or duplicate passthrough route")
            routes[route.lane] = operations[route.operation] = route
            if route.credential_format is not None:
                if (type(route.credential_format) is not CredentialFormat
                        or route.credential_kind in formats):
                    raise ValueError("invalid or duplicate passthrough credential format")
                formats[route.credential_kind] = route.credential_format
    return RouteIndex(MappingProxyType(routes), MappingProxyType(operations), MappingProxyType(formats))


@cached
def route_index(selected):
    index = build_index(import_module(name).PLUGIN for name in selected.route_plugins)
    expected = {row["id"]: row["operation"] for row in selected.rows if row["shape"] == "passthrough"}
    if expected != {lane: route.operation for lane, route in index.routes.items()}:
        raise ValueError("passthrough routes differ from registration")
    return index


@cached
def credential_readers(selected):
    readers = {kind: fmt.reader() for kind, fmt in route_index().formats.items()}
    if any(type(reader) is not CredentialReader for reader in readers.values()):
        raise ValueError("invalid passthrough credential reader")
    return MappingProxyType(readers)


ROUTES = Table(lambda _: route_index().routes)
OPERATIONS = Table(lambda _: route_index().operations)
FORMATS = Table(lambda _: route_index().formats)
