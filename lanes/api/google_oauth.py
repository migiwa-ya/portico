"""Google refresh credential field constraints shared by the bridge and worker."""

from portico.credential_shapes import compile_shape
from portico.credentials import oauth_shape


_OAUTH_PATTERNS = {
    "client_id": r"[0-9]{1,32}-[a-z0-9]{1,64}\.apps\.googleusercontent\.com",
    "client_secret": r"[A-Za-z0-9_-]{16,128}",
    "refresh_token": r"1//[A-Za-z0-9_-]{16,512}",
}


OAUTH_SHAPE = oauth_shape(_OAUTH_PATTERNS)
_OAUTH = compile_shape(OAUTH_SHAPE)


def parse_oauth_credential(value, bootstrap=None):
    return _OAUTH.parse(value, bootstrap=bootstrap)
