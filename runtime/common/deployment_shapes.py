"""Credential descriptions for deployment presets outside the lane registry."""

from lanes.presets import Table

AWS_KEYS = {"type": "json", "max": 4096, "fields": {
    "access_key_id": {"pattern": r"[A-Za-z0-9/+=]{1,128}"},
    "secret_access_key": {"pattern": r"[A-Za-z0-9/+=]{1,128}"},
}}

FORMATS = {
    "aws-keys": AWS_KEYS,
    "git-credentials": {"type": "json", "max": 4096, "fields": {
        "username": {"pattern": r"[!-9;-~]{1,512}"},
        "password": {"pattern": r"[!-~]{1,512}"},
    }},
}

DEPLOYMENT_SHAPES = Table(lambda selected: {
    lane: FORMATS[kind] for preset in selected.active for lane, kind in preset.deployment_shapes.items()
})
