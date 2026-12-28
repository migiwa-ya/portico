"""Lane presets enabled for this deployment."""

from importlib import import_module

from portico.credentials import OAUTH_FORMAT
from portico.managed import oauth_refresh
from portico.plugins import DiscoveryExtension, LanePlugin
from lanes.api.google_oauth import OAUTH_SHAPE
from lanes.presets import cached


# Shared Google refresh credentials.
OAUTH = LanePlugin("google-oauth", {}, credential_kinds={OAUTH_FORMAT: oauth_refresh},
                   credential_shapes={OAUTH_FORMAT: OAUTH_SHAPE})

PLUGIN = OAUTH


def _load(names, attr, kind):
    result = tuple(getattr(import_module(name), attr, None) for name in names)
    if not all(type(entry) is kind for entry in result):
        raise ValueError("invalid preset module")
    return result


@cached
def enabled(selected):
    plugins = _load(selected.plugins, "PLUGIN", LanePlugin)
    for name, plugin in zip(selected.plugins, plugins):
        if bool(plugin.passthrough_routes) != (name in selected.route_plugins):
            raise ValueError("undeclared passthrough plugin")
    return plugins


@cached
def extensions(selected):
    return _load(selected.discovery, "EXTENSION", DiscoveryExtension)
