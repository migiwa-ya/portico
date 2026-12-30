"""Request authorization and result release inside an API worker."""

from dataclasses import asdict, dataclass, replace
from functools import partial
import json
from threading import Lock
from typing import Callable, Optional, Protocol, Union
from base64 import b64decode
from binascii import Error as Base64Error
import re

from portico.contracts import ErrorCode, ProviderFailure, ProviderResult, SealedRequest
from portico.credentials import (contains_any_credential, contains_binary_credential,
                                 contains_credential)
from portico.operation import OperationResult, object_bytes
from portico.public import tool_call_texts


@dataclass(frozen=True, repr=False)
class AuthorizedHttpRequest:
    seal: SealedRequest
    request: SealedRequest
    auth_header: str
    secrets: tuple[Union[str, bytes], ...]
    on_send: Optional[Callable] = None
    inspect_raw: bool = False
    project_error: Optional[Callable] = None

    def check(self, expected):
        expected.timeout()
        original = dict(expected.headers)
        headers = {name.lower(): value for name, value in self.request.headers}
        if (self.seal is not expected
                or replace(self.request, headers=expected.headers) != expected
                or len(headers) != len(self.request.headers)
                or set(headers) != {*original, self.auth_header}
                or self.auth_header in original
                or any(headers[name] != value for name, value in original.items())):
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)


@dataclass(frozen=True, repr=False)
class ExactHttpRequest:
    """An internal exchange whose complete outbound request is the seal."""

    seal: SealedRequest
    secrets: tuple[Union[str, bytes], ...] = ()
    on_send: Optional[Callable] = None
    public_only: bool = False
    receipt: Optional[Callable] = None
    error_statuses: tuple = ()
    inspect_raw: bool = True
    headers_only: bool = False
    clip_body: bool = False
    signed_url: bool = False
    project_error: Optional[Callable] = None

    @property
    def request(self):
        return self.seal

    def check(self, expected):
        expected.timeout()
        if self.seal is not expected:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)


class CredentialLease:
    """One claim, with claim and revocation serialized against each other."""

    def __init__(self, deadline, value):
        self._deadline = deadline
        self._value = value
        self._lock = Lock()

    def claim(self):
        with self._lock:
            self._deadline.remaining()
            if self._value is None:
                raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
            value, self._value = self._value, None
            return value

    def revoke(self):
        with self._lock:
            self._value = None


class WorkerCredentials(Protocol):
    def authorize(self, request: SealedRequest) -> AuthorizedHttpRequest: ...

    def lease(self, binding: str, purpose: str) -> CredentialLease: ...


class HttpTransport(Protocol):
    def send(self, request: AuthorizedHttpRequest) -> bytes: ...


def checked_result(result, secrets, proxy=None):
    """Inspect complete public fields and decoded tool arguments."""
    if not isinstance(result, ProviderResult):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    calls = tuple(tool_call_texts(result.tool_calls))
    visible = json.dumps(asdict(result), ensure_ascii=False, allow_nan=False)
    texts = (result.reply, result.finish_reason or "", visible, *calls)
    if (any(contains_credential(text, secret) or contains_encoded_credential(text, secret)
            for secret in secrets for text in texts)
            or (proxy is not None and any(proxy.reflected_in(text) for text in texts))):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
    return result


def contains_encoded_credential(text, secret, *, clipped=False):
    # A credential embedded in a file's Base64 has arbitrary byte alignment.
    raw = secret if isinstance(secret, bytes) else secret.encode("utf-8")
    wide = raw if isinstance(secret, bytes) else secret.encode("utf-16-le")
    minimum = 2 if clipped else 16
    for match in re.finditer(rf"[A-Za-z0-9+/_-]{{{minimum},}}={{0,2}}", text):
        candidate = match.group().rstrip("=")
        # A Range GET may begin inside a Base64 run. Try each possible
        # alignment, dropping an incomplete final sextet when necessary.
        alignments = range(4) if clipped and match.start() == 0 else range(1)
        for start in alignments:
            length = len(candidate) - start
            if length % 4 == 1 and clipped and match.end() == len(text):
                length -= 1
            if length * 6 < len(raw) * 8:
                continue
            try:
                decoded = b64decode(candidate[start:start + length] + "=" * (-length % 4),
                                    altchars=b"-_", validate=True)
            except Base64Error:
                continue
            if raw in decoded or wide in decoded:
                return True
    return False


class ResponseFailure(ProviderFailure):
    """An upstream response was rejected at a known validation step."""

    def __init__(self, code, kind):
        super().__init__(code)
        self.kind = kind


def checked_operation_result(result, body, secrets):
    if not isinstance(result, OperationResult):
        raise ValueError("invalid operation result")
    # Check before projection as well as after decoding JSON escapes.
    texts = (body.decode("utf-8"), object_bytes(asdict(result)).decode("utf-8"))
    if any(contains_any_credential(text, secrets, normalize_unicode=True)
           or any(contains_encoded_credential(text, secret) for secret in secrets)
           for text in texts):
        raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "reflection")
    return result


def exchange(request, decoder, credentials, transport, *, proxy=None, mutation=False, on_mutation=None, project_error=None):
    request.timeout()
    authorized = credentials.authorize(request)
    if project_error is not None:
        authorized = replace(authorized, project_error=partial(project_error, secrets=authorized.secrets))
    return exchange_authorized(request, authorized, decoder, transport, proxy=proxy,
                               mutation=mutation, on_mutation=on_mutation)


def exchange_authorized(request, authorized, decoder, transport, *, proxy=None, mutation=False,
                        on_mutation=None, inspect_binary_text=False):
    authorized.check(request)
    if mutation and on_mutation is not None:
        authorized = replace(authorized, on_send=on_mutation)
    response_failure = ErrorCode.OUTCOME_UNKNOWN if mutation else ErrorCode.UPSTREAM_FAILURE
    try:
        body = transport.send(authorized)
        request.timeout()
    except ProviderFailure as failure:
        if (mutation and failure.status is None and failure.request_sent is not False
                and failure.code in (ErrorCode.REQUEST_TIMEOUT, ErrorCode.UPSTREAM_FAILURE,
                                     ErrorCode.RESPONSE_TOO_LARGE)):
            if failure.code == ErrorCode.RESPONSE_TOO_LARGE:
                raise ResponseFailure(ErrorCode.OUTCOME_UNKNOWN, "limit") from None
            raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from failure
        raise
    except (TimeoutError, OSError) as error:
        if mutation:
            raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from None
        code = ErrorCode.REQUEST_TIMEOUT if isinstance(error, TimeoutError) else ErrorCode.UPSTREAM_FAILURE
        raise ProviderFailure(code) from None
    if not isinstance(body, bytes):
        raise ResponseFailure(response_failure, "unexpected_result")
    if len(body) > request.response_limit_bytes:
        raise ResponseFailure(
            ErrorCode.OUTCOME_UNKNOWN if mutation else ErrorCode.RESPONSE_TOO_LARGE, "limit")
    try:
        proxy_secrets = proxy.response_credentials if proxy is not None else ()
        secrets = (*authorized.secrets, *proxy_secrets)
        if (request.binary_response or authorized.inspect_raw) and any(contains_binary_credential(body, secret) for secret in secrets):
            raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "reflection")
        if inspect_binary_text or (authorized.inspect_raw and not request.binary_response):
            # Preserve valid UTF-8 and keep invalid bytes in binary ranges as separators.
            text = body.decode("utf-8", errors="replace" if inspect_binary_text else "strict")
            if (contains_any_credential(text, secrets, normalize_unicode=True)
                    or any(contains_encoded_credential(text, secret, clipped=inspect_binary_text)
                           for secret in secrets)):
                raise ResponseFailure(ErrorCode.UPSTREAM_FAILURE, "reflection")
        decoded = decoder(body)
        if request.binary_response:
            # Existing binary decoders Base64-encode the checked bytes.
            result = checked_operation_result(decoded, b"", secrets) if authorized.inspect_raw else decoded
        elif isinstance(decoded, OperationResult):
            # A strict raw scan already covered this body, if requested.
            unchecked_body = b"" if authorized.inspect_raw and not inspect_binary_text else body
            result = checked_operation_result(decoded, unchecked_body, secrets)
        else:
            result = checked_result(decoded, secrets, proxy)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        raise ResponseFailure(response_failure, "unexpected_result") from None
    try:
        request.timeout()
    except ProviderFailure:
        if mutation:
            raise ProviderFailure(ErrorCode.OUTCOME_UNKNOWN) from None
        raise
    return result
