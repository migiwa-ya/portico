"""Signing envelopes shared by credential readers and JWT issuers."""

import re

from portico.credential_shapes import compile_shape
from portico.credentials import OAUTH_FORMAT


GOOGLE_FORMAT = "google-service-account"
ASC_FORMAT = "asc-jwt"
SIGNED_MAXIMUMS = {GOOGLE_FORMAT: 4096, ASC_FORMAT: 2048}
TOKEN_AUTH_FORMATS = (OAUTH_FORMAT, GOOGLE_FORMAT, ASC_FORMAT)
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
PRIVATE_KEY_PEM = re.compile(
    r"-----BEGIN PRIVATE KEY-----\r?\n([A-Za-z0-9+/=]+(?:\r?\n[A-Za-z0-9+/=]+)*)"
    r"\r?\n-----END PRIVATE KEY-----(?:\r?\n)?"
)


SIGNED_SHAPES = {
    GOOGLE_FORMAT: {
        "type": "json", "max": SIGNED_MAXIMUMS[GOOGLE_FORMAT],
        "fields": {
            "type": {"equals": "service_account"},
            "token_uri": {"equals": GOOGLE_TOKEN_ENDPOINT},
            "client_email": {"pattern": r"[a-z0-9][a-z0-9-]*@[a-z0-9][a-z0-9-]*\.iam\.gserviceaccount\.com"},
            "private_key_id": {"pattern": r"[0-9a-fA-F]{40}"},
            "private_key": {"pattern": PRIVATE_KEY_PEM.pattern},
        },
        "optional": {
            "universe_domain": {"equals": "googleapis.com"},
            **{name: {"text": {"min": 0, "max": SIGNED_MAXIMUMS[GOOGLE_FORMAT], "forbid": []}}
               for name in ("project_id", "client_id", "auth_uri", "auth_provider_x509_cert_url",
                            "client_x509_cert_url")},
        },
    },
    ASC_FORMAT: {
        "type": "json", "max": SIGNED_MAXIMUMS[ASC_FORMAT],
        "fields": {
            "v": {"integer": 1},
            "issuer_id": {"pattern": r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"},
            "key_id": {"pattern": r"[A-Z0-9]{10}"},
            "private_key": {"pattern": PRIVATE_KEY_PEM.pattern},
        },
    },
}
_SIGNED = {kind: compile_shape(shape) for kind, shape in SIGNED_SHAPES.items()}


def parse_signing_envelope(raw, kind, bootstrap=None):
    try:
        value = raw if isinstance(raw, str) else raw.decode("utf-8")
        return _SIGNED[kind].parse(value, bootstrap=bootstrap)[1]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("invalid signing credential") from None
