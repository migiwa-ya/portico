"""Deployment-only credential registry. The bridge consumes approved descriptions."""

from copy import deepcopy

from lanes.plugins import enabled
from lanes.presets import Table
from portico.credential_shapes import API_KEY_SHAPE, compile_shape
from runtime.common.deployment_shapes import DEPLOYMENT_SHAPES

SHAPES = Table(lambda _: {None: API_KEY_SHAPE, **DEPLOYMENT_SHAPES,
                          **{k: v for p in enabled() for k, v in p.credential_shapes.items()}})


def description(row, *, shapes=SHAPES):
    kind = row.get("credential_format")
    if kind not in shapes:
        raise ValueError("unknown credential format")
    return deepcopy(shapes[kind])


def validate_credential(value, row, bootstrap=None, *, shapes=SHAPES):
    return compile_shape(description(row, shapes=shapes)).validate(value, row, bootstrap)


def validate_resolved(value, row, bootstrap=None, *, shapes=SHAPES):
    normalized = validate_credential(value, row, bootstrap, shapes=shapes)
    # A prefixed key must already be trimmed when it leaves the resolver.
    if "prefix" in row and normalized != value:
        raise ValueError("invalid resolved credential")
    return normalized


def permits_credential(value, row, bootstrap=None, *, shapes=SHAPES):
    try:
        validate_resolved(value, row, bootstrap, shapes=shapes)
        return True
    except ValueError:
        return False
