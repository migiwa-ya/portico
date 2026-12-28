"""Registration hooks supplied by lane presets."""

from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from types import MappingProxyType
from typing import TYPE_CHECKING, Callable, Iterable, Mapping, Optional

if TYPE_CHECKING:
    from .managed import Preset, Snapshot
    from .operation import Operation
    from .passthrough import Route


@dataclass(frozen=True)
class RuntimeConfig:
    seat_fields: Mapping[str, dict] = field(default_factory=dict)
    generation_fields: Mapping[str, object] = field(default_factory=dict)
    extension: object = None


@dataclass(frozen=True)
class LanePlugin:
    name: str
    drivers: Mapping[str, Callable[[dict, dict], tuple]]
    worker_codec: Optional[Callable[["Preset"], Callable]] = None
    credential_kinds: Mapping[str, Callable[[dict, dict], tuple]] = field(default_factory=dict)
    credential_shapes: Mapping[str, dict] = field(default_factory=dict)
    configure_runtime: Optional[Callable[["Snapshot", dict], Optional[RuntimeConfig]]] = None
    describe_allowed: Optional[Callable[["Preset", str, Optional["Operation"]], Optional[dict]]] = None
    extension_setting_prefixes: tuple = ()
    passthrough_routes: tuple["Route", ...] = ()


@dataclass(frozen=True)
class DiscoveryExtension:
    """Validate grants before listing seats or resolving help for a caller."""
    grants: Callable[[dict, int], dict]
    list_seats: Callable[[dict], list]
    handles: Callable[[str, dict], bool]
    describe: Callable[[str, dict, dict], dict]


# Scope the table to one registration, including nested calls to shared drivers.
credential_kinds = ContextVar("credential_kinds", default=MappingProxyType({}))


def _with_credentials(register, kinds):
    @wraps(register)
    def configured(row, definition):
        token = credential_kinds.set(kinds)
        try:
            return register(row, definition)
        finally:
            credential_kinds.reset(token)
    return configured


def build_drivers(plugins: Iterable[LanePlugin]):
    from .credential_shapes import compile_shape
    from .managed import CORE_CREDENTIAL_KINDS

    drivers = {}
    kinds = {}
    names = set()
    for plugin in plugins:
        if plugin.name in names:
            raise ValueError(f"duplicate plugin: {plugin.name}")
        names.add(plugin.name)
        if (not isinstance(plugin.credential_shapes, Mapping)
                or plugin.credential_shapes.keys() != plugin.credential_kinds.keys()):
            raise ValueError("credential kinds and shapes must match")
        for kind, validate in plugin.credential_kinds.items():
            if kind in CORE_CREDENTIAL_KINDS or kind in kinds:
                raise ValueError(f"duplicate credential kind: {kind}")
            compile_shape(plugin.credential_shapes[kind])
            kinds[kind] = validate
        for name, register in plugin.drivers.items():
            if name in drivers:
                raise ValueError(f"duplicate driver: {name}")
            drivers[name] = register
    table = MappingProxyType(kinds)
    return {name: _with_credentials(register, table) for name, register in drivers.items()}
