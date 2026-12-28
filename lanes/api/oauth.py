"""Worker-local OAuth grants and signed bearer token caching."""

from dataclasses import replace
import re
from time import monotonic, time
from urllib.parse import urlencode

from lanes.api.jwt_signing import compact_jwt
from lanes.api.worker_http import ExactHttpRequest, contains_encoded_credential
from portico.contracts import ErrorCode, ProviderFailure
from lanes.api.jwt_credentials import GOOGLE_FORMAT
from portico.credentials import RESPONSE_SECRET_MAX, contains_any_credential, contains_binary_credential
from portico.operation import object_bytes
from portico.public import read_json

TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+={0,2}")
TOKEN_RESPONSE_LIMIT = 16_384


def parse_tokens(body, scope, secrets, *, previous=()):
    try:
        data = read_json(body)
        if type(data) is not dict or "refresh_token" in data:
            raise ValueError()
        token = data.pop("access_token")
        kind, expires = data["token_type"], data["expires_in"]
        if (type(token) is not str or not 16 <= len(token) <= RESPONSE_SECRET_MAX or not TOKEN.fullmatch(token)
                or type(kind) is not str or kind.lower() != "bearer"
                or type(expires) is not int or expires <= 0
                or "scope" in data and (type(data["scope"]) is not str or scope not in data["scope"].split(" "))):
            raise ValueError()
        other = object_bytes(data).decode("utf-8")
        reflected = (*secrets, *previous, token)
        other_tokens = (old for old in previous if old != token)
        if (contains_any_credential(token, (*secrets, *other_tokens))
                or contains_any_credential(other, reflected, normalize_unicode=True)
                or any(contains_encoded_credential(other, secret) for secret in reflected)):
            raise ValueError()
        return token, expires
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None


class _TokenCache:
    def __init__(self):
        self._token = None
        self._expires = 0

    def token(self, binding, parent, transport):
        start = monotonic()
        if self._token is not None and start < self._expires - 60:
            return self._token
        token, lifetime = self._issue(binding, parent, transport)
        parent.timeout()
        if monotonic() >= start + lifetime:
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        self._token, self._expires = token, start + lifetime
        return token


class OAuthAccess(_TokenCache):
    def __init__(self, credential=None, *, assertion=None, secrets=None):
        super().__init__()
        self._assertion = assertion
        if assertion is None:
            self._form = {
                "grant_type": "refresh_token",
                "client_id": credential["client_id"],
                "client_secret": credential["client_secret"],
                "refresh_token": credential["refresh_token"],
            }
            self.secrets = {credential["client_secret"], credential["refresh_token"]}
        else:
            self.secrets = secrets
            self._issued_tokens = set()

    def _issue(self, binding, parent, transport):
        if self._assertion is None:
            form = self._form
        else:
            assertion = self._assertion(binding)
            self.secrets.add(assertion)
            form = {"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}
        seal = replace(parent, method="POST", url=binding.token_endpoint,
                       headers=(("content-type", "application/x-www-form-urlencoded"),),
                       body=urlencode(form).encode("ascii"), binding=None, binary_response=False,
                       response_limit_bytes=min(parent.response_limit_bytes, TOKEN_RESPONSE_LIMIT))
        seal.timeout()
        try:
            body = transport.send(ExactHttpRequest(seal))
        except ProviderFailure as failure:
            if failure.status in (400, 401, 403) or failure.code == ErrorCode.UNAUTHORIZED:
                raise ProviderFailure(ErrorCode.UNAUTHORIZED) from None
            raise ProviderFailure(failure.code) from None
        except (TimeoutError, OSError, ValueError) as error:
            code = ErrorCode.REQUEST_TIMEOUT if isinstance(error, TimeoutError) else ErrorCode.UPSTREAM_FAILURE
            raise ProviderFailure(code) from None
        seal.timeout()
        if type(body) is not bytes:
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        if len(body) > seal.response_limit_bytes:
            raise ProviderFailure(ErrorCode.RESPONSE_TOO_LARGE)
        if self._assertion is None:
            return parse_tokens(body, binding.scope, self.secrets)
        if any(contains_binary_credential(body, secret) for secret in self.secrets):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        token, lifetime = parse_tokens(body, binding.scope, self.secrets, previous=self._issued_tokens)
        self._issued_tokens.add(token)
        return token, lifetime


class _ASCJWT(_TokenCache):
    def __init__(self, key, metadata):
        super().__init__()
        self._key = key
        self._metadata = metadata

    def _issue(self, binding, parent, transport):
        now = int(time())
        return _sign(self._key, {"alg": "ES256", "kid": self._metadata["key_id"], "typ": "JWT"},
                     {"iss": self._metadata["issuer_id"], "iat": now, "exp": now + 1140,
                      "aud": "appstoreconnect-v1"}), 1140


def _sign(key, header, claims):
    try:
        return compact_jwt(key, header, claims)
    except ValueError:
        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None


def signed_access(kind, key, metadata, secrets):
    if kind != GOOGLE_FORMAT:
        return _ASCJWT(key, metadata)

    def assertion(binding):
        if binding.token_endpoint != metadata["token_uri"]:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        now = int(time())
        return _sign(key, {"alg": "RS256", "typ": "JWT", "kid": metadata["private_key_id"]},
                     {"iss": metadata["client_email"], "scope": binding.scope,
                      "aud": binding.token_endpoint, "iat": now, "exp": now + 3600})

    return OAuthAccess(assertion=assertion, secrets=secrets)
