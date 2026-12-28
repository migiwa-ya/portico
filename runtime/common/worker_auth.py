"""Inference worker side of the dedicated credential channel."""

from base64 import b64encode
from dataclasses import replace
import re
import socket
from threading import Lock
from urllib.parse import urlunsplit

from lanes.api.http_transport import UrllibTransport
from lanes.api.jwt_signing import SignedCredential, parse_signed_credential
from lanes.api.oauth import OAuthAccess, signed_access
from lanes.api.worker_http import (
    AuthorizedHttpRequest, ExactHttpRequest, checked_operation_result, exchange, exchange_authorized,
)
from portico.credential_shapes import compile_shape
from portico.contracts import Deadline, ErrorCode, ProviderFailure
from lanes.api.google_oauth import parse_oauth_credential
from lanes.api.jwt_credentials import GOOGLE_FORMAT, SIGNED_MAXIMUMS, TOKEN_AUTH_FORMATS
from lanes.passthrough import credential_readers
from portico.credentials import OAUTH_FORMAT, OAUTH_MAXIMUM, RESPONSE_SECRET_MAX, contains_binary_credential
from portico.managed_worker import SIZE
from portico.operation import OperationResult, object_bytes
from portico.public import read_json

from . import CREDENTIAL_PATTERN

EMPTY_RESULT = OperationResult({}, {})


def read_credential(channel, remaining, maximum=512, *, lane=None, observe=None, credential_format=None, account_id=None):
    registered = credential_readers().get(credential_format)
    shape = None
    if credential_format and not registered and credential_format not in TOKEN_AUTH_FORMATS:
        from lanes.plugins import enabled
        for plugin in enabled():
            if credential_format in plugin.credential_shapes:
                shape = compile_shape(plugin.credential_shapes[credential_format])
                maximum = shape.maximum
                break
    if registered:
        maximum = registered.maximum
    if credential_format == OAUTH_FORMAT:
        maximum = OAUTH_MAXIMUM
    maximum = SIGNED_MAXIMUMS.get(credential_format, maximum)
    observe = observe if observe is not None else lambda *_args, **_details: None

    def read(count):
        data = bytearray()
        while len(data) < count:
            channel.settimeout(remaining())
            part = channel.recv(count - len(data))
            if not part:
                raise EOFError()
            data.extend(part)
        return data

    event = "worker_key_encoding_invalid"
    try:
        count, = SIZE.unpack(read(SIZE.size))
        if not 1 <= count <= maximum:
            event = "worker_key_length_invalid"
            raise ValueError()
        raw = read(count)
        channel.settimeout(remaining())
        if channel.recv(1):
            event = "worker_key_extra_data"
            raise ValueError()
        if registered:
            token = registered.parse(raw, account_id)
            observe("worker_key_received", lane=lane)
            return token
        if shape:
            credential = shape.validate(raw.decode("utf-8"))
            observe("worker_key_received", lane=lane)
            return credential
        if credential_format in SIGNED_MAXIMUMS:
            credential = parse_signed_credential(raw, credential_format)
            observe("worker_key_received", lane=lane)
            return credential
        if credential_format != OAUTH_FORMAT and not re.fullmatch(CREDENTIAL_PATTERN.encode("ascii"), raw):
            event = "worker_key_charset_invalid"
            raise ValueError()
        credential = raw.decode("utf-8" if credential_format == OAUTH_FORMAT else "ascii")
        if credential_format == OAUTH_FORMAT:
            event = "worker_key_charset_invalid"
            credential, _ = parse_oauth_credential(credential)
        observe("worker_key_received", lane=lane)
        return credential
    except ProviderFailure as error:
        observe("worker_key_failed", lane=lane, code=error.code)
        raise
    except (TimeoutError, socket.timeout) as error:
        observe("worker_key_timeout", lane=lane, error=error)
        raise ProviderFailure(ErrorCode.REQUEST_TIMEOUT) from None
    except EOFError as error:
        observe("worker_key_eof", lane=lane, error=error)
        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
    except OSError as error:
        observe("worker_key_io_failed", lane=lane, error=error)
        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
    except ValueError as error:
        observe(event, lane=lane, error=error)
        if registered:
            raise registered.invalid() from None
        raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
    finally:
        channel.close()


class WorkerAuth:
    """Consumes one length-prefixed credential frame and its terminating EOF."""

    def __init__(self, credential_channel, assignment, snapshot, *, transport=None, claim=None, observe=None,
                 transport_options=None, worker_state=None):
        self._worker_state = worker_state
        self._record = observe
        self._channel = credential_channel
        self._assignment = assignment
        self._snapshot = snapshot
        self._transport = (UrllibTransport(observe=self._observe if observe is not None else None,
                                          **(transport_options or {}))
                           if transport is None else transport)
        self._claimed = False
        self._secret = None
        self._oauth = None
        self._guard = Lock()
        self._response_secrets = set()
        self._upload_target = None
        self._origins = {}
        self._claim = claim
        self.on_mutation = None
        self._mutation_announced = False

    def _observe(self, event, *, host, status=None, error=None):
        self.observe(event, host=host, status=status, error=error)

    def observe(self, event, **fields):
        """Record literal events and diagnostics built from code-owned values."""
        if self._record is not None:
            self._record(event, lane=self._assignment.lane_id, **fields)

    def add_response_secret(self, value):
        """Register an upstream-issued secret for subsequent response checks."""
        if not isinstance(value, str) or not re.fullmatch(rf"[!-~]{{1,{RESPONSE_SECRET_MAX}}}", value):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        self._response_secrets.add(value)

    def register_upload(self, url, upload_id):
        # Check the entire destination against existing credentials before
        # permitting this one response secret on this exact PUT target.
        if self._upload_target is not None or not self._response_secrets:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        checked_operation_result(EMPTY_RESULT, url.encode(), tuple(self._response_secrets))
        self.add_response_secret(upload_id)
        self._upload_target = (url, upload_id)

    def authorize(self, request):
        with self._guard:
            return self._authorize(request)

    def _authorize(self, request, *, deadline=None):
        binding = self._snapshot.validate(request)
        record = request.binding
        seat = self._snapshot.seats[record.seat]
        assignment = self._assignment
        token_auth = binding.token_auth
        repeat = token_auth or binding.dynamic_requests or binding.dynamic_origin is not None
        if ((self._claimed and (self._secret is None or not repeat)) or request.deadline is None
                or (record.generation, record.seat, record.lane_id, record.operation, seat.preset.driver)
                != (assignment.generation, assignment.seat, assignment.lane_id,
                    assignment.operation, assignment.driver)
                or request.deadline.expires_at != assignment.expires_at
                or request.response_limit_bytes != assignment.response_limit_bytes):
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        if binding.auth_kind == OAUTH_FORMAT and binding.additional_header and binding.additional_header not in dict(request.headers):
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        contract = seat.preset.operations.get(assignment.operation)
        if contract is not None and request.binary_response != contract.binary_response:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        budget = replace(request, deadline=deadline) if deadline is not None else request
        if not self._claimed:
            self._claimed = True
            if self._claim is None:
                value = read_credential(self._channel, budget.timeout, lane=assignment.lane_id,
                                        observe=self._record, credential_format=binding.auth_kind)
            else:
                value = self._claim(budget.timeout)
            if binding.token_factory:
                self._oauth = binding.token_factory(value, self._worker_state)
                self._secret = self._oauth
            elif binding.auth_kind == OAUTH_FORMAT:
                try:
                    self._secret, parsed = parse_oauth_credential(value)
                except ValueError:
                    raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
                self._oauth = OAuthAccess(parsed)
                self._response_secrets.update(self._oauth.secrets)
            elif binding.auth_kind in SIGNED_MAXIMUMS:
                try:
                    parsed = value if isinstance(value, SignedCredential) else parse_signed_credential(
                        value, binding.auth_kind)
                    if parsed.kind != binding.auth_kind:
                        raise ValueError()
                except ValueError:
                    raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
                self._oauth = signed_access(binding.auth_kind, parsed.key, parsed.metadata, parsed.secrets)
                self._response_secrets.update(parsed.secrets)
                self._secret = parsed
            else:
                self._secret = value
        secret = self._secret
        budget.timeout()
        if token_auth:
            try:
                secret = self._oauth.token(binding, budget, self._transport)
            finally:
                if binding.auth_kind == GOOGLE_FORMAT or binding.token_factory:
                    self._response_secrets.update(self._oauth.secrets)
            self.add_response_secret(secret)
        if token_auth or binding.auth_kind == "bearer":
            header = "Bearer " + secret
        elif binding.auth_kind == "api-key-header":
            header = secret
        elif binding.auth_kind == "basic" and binding.basic_username:
            header = "Basic " + b64encode(f"{binding.basic_username}:{secret}".encode("ascii")).decode("ascii")
        else:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        if contract is not None and contract.staged_mutation:
            body = request.body
            secrets = (secret, *self._response_secrets)
            media = dict(request.headers).get("content-type", "")
            if media == "video/mp4" or media.startswith("multipart/form-data;"):
                if any(contains_binary_credential(body, item) for item in secrets):
                    raise ProviderFailure(ErrorCode.INVALID_REQUEST)
                body = b"" if media == "video/mp4" else body.decode("utf-8", errors="replace").encode("utf-8")
            if media == "video/mp4":
                if not self._upload_target or (request.method, request.url) != ("PUT", self._upload_target[0]):
                    raise ProviderFailure(ErrorCode.INVALID_REQUEST)
                secrets = tuple(item for item in secrets if item != self._upload_target[1])
            checked_operation_result(EMPTY_RESULT, body + b"\n" + request.url.encode(), secrets)
        signed = replace(request, headers=(*request.headers, (binding.auth_header, header)))
        self._snapshot.validate(signed, authorized=True)
        secrets = tuple(self._response_secrets) if token_auth else (secret, *self._response_secrets)
        if binding.auth_kind == "basic":
            secrets += (header[6:],)
        return AuthorizedHttpRequest(request, signed, binding.auth_header, secrets,
                                     inspect_raw=token_auth or bool(self._response_secrets))

    def followup_request(self, parent, method, url, headers, body):
        """Seal a dependent request under the same operation and target policy."""
        binding = self._snapshot.validate(parent)
        if not binding.dynamic_requests or binding.dynamic_target_validator is None:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        record = parent.binding
        return self._snapshot.bind_operation(
            self._snapshot.seats[record.seat],
            replace(parent, method=method, url=url, headers=headers, body=body), record.operation)

    def mcp_request(self, parent, body, headers):
        binding = self._snapshot.validate(parent)
        if not binding.mcp or not binding.dynamic_requests:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        record = parent.binding
        seat = self._snapshot.seats[record.seat]
        return self._snapshot.bind_operation(
            seat, replace(parent, body=body, headers=(*binding.headers_for(seat.id), *headers)),
            record.operation,
        )

    def _announce_mutation(self):
        if not self._mutation_announced and self.on_mutation is not None:
            self.on_mutation()
            self._mutation_announced = True

    def exchange_mcp(self, request, decoder, *, receipt, deadline, mutation=False):
        if not self._snapshot.validate(request).mcp or deadline.expires_at > request.deadline.expires_at:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        with self._guard:
            signed = self._authorize(request, deadline=deadline)
        signed.check(request)
        seal = replace(request, headers=signed.request.headers, deadline=deadline, binary_response=False,
                       response_limit_bytes=min(128 * 1024, request.response_limit_bytes))
        authorized = ExactHttpRequest(seal, signed.secrets, receipt=receipt,
                                      error_statuses=(400, 401, 403, 404, 409, 412, 429, 500, 502, 503, 504))
        return exchange_authorized(seal, authorized, decoder, self._transport,
                                   mutation=mutation, on_mutation=self._announce_mutation)

    def exchange_upload(self, request, decoder, receipt, project_error, *, previous=b""):
        binding = self._snapshot.validate(request)
        contract = self._snapshot.seats[request.binding.seat].preset.operations[request.binding.operation]
        if (not binding.dynamic_requests or binding.dynamic_target_validator is None
                or not contract.staged_mutation or request.method not in ("POST", "PUT")):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        signed = self.authorize(request)
        signed.check(request)
        if previous:
            boundary = previous + request.body[:len(previous)]
            if any(contains_binary_credential(boundary, item) for item in signed.secrets):
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        exact = ExactHttpRequest(signed.request, signed.secrets, receipt=receipt,
                                 error_statuses=(308,) if request.method == "PUT" else (),
                                 project_error=lambda status, body: project_error(status, body, secrets=signed.secrets))
        return exchange_authorized(signed.request, exact, decoder, self._transport,
                                   mutation=True, on_mutation=self._announce_mutation)

    def exchange(self, request, decoder, *, mutation=False, project_error=None):
        # Announce only the job's first send; a later write in the same job
        # (such as restoring private after an upload) is already covered.
        result = exchange(request, decoder, self, self._transport, mutation=mutation,
                          on_mutation=None if self._mutation_announced else self.on_mutation,
                          project_error=project_error)
        if mutation:
            self._mutation_announced = True
        return result

    def exchange_cleanup(self, request, decoder, *, mutation=False):
        """After a successful write, reserve time to return its result over IPC."""
        if not self._mutation_announced:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        deadline = Deadline(request.deadline.expires_at - 0.5)
        deadline.remaining()
        signed = self.authorize(request)
        signed.check(request)
        seal = replace(signed.request, deadline=deadline)
        # The supervisor already received the first write's mutation signal.
        return exchange_authorized(seal, ExactHttpRequest(seal, signed.secrets), decoder,
                                   self._transport, mutation=mutation)

    def read_redirect(self, parent, receipt):
        signed = self.authorize(parent)
        signed.check(parent)
        seal = replace(signed.request, response_limit_bytes=1)
        exact = ExactHttpRequest(seal, signed.secrets, receipt=receipt, error_statuses=(302,),
                                 headers_only=True)
        exchange_authorized(seal, exact, lambda _: EMPTY_RESULT, self._transport)
        return signed.secrets

    def read_signed_url(self, parent, url, headers, receipt, decoder, secrets, limit):
        self._snapshot.validate(parent)
        checked_operation_result(EMPTY_RESULT, url.encode("ascii"), secrets)
        seal = replace(parent, url=url, headers=headers, body=b"", binding=None,
                       response_limit_bytes=limit, binary_response=True)
        exact = ExactHttpRequest(seal, secrets, receipt=receipt, public_only=True,
                                 clip_body=True, signed_url=True)
        return exchange_authorized(seal, exact, decoder, self._transport, inspect_binary_text=True)

    def check_operation_result(self, result):
        return checked_operation_result(result, b"", tuple(self._response_secrets))

    def acquire_origin(self, request, *, object_path, url_key, header_fields, parse=read_json,
                       receipt=None, response_limit=None, error_statuses=(), deadline=None):
        """Read connection metadata using a code-owned JSON field mapping."""
        binding = self._snapshot.validate(request)
        policy = binding.dynamic_origin
        if policy is None or set(policy.headers) != header_fields.keys():
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        if deadline is not None and deadline.expires_at > request.deadline.expires_at:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        with self._guard:
            signed = self._authorize(request, deadline=deadline)
        signed.check(request)
        previous = {value for _, _, _, headers in self._origins.values() for _, value in headers}
        fixed_secrets = tuple(secret for secret in signed.secrets if secret not in previous)
        captured = []

        def decode(body):
            root = node = parse(body)
            for key in object_path:
                node = node[key]
            target = policy.check(node[url_key], base=True)
            headers = tuple((name, node.pop(field)) for name, field in header_fields.items())
            if any(not isinstance(value, str) or not re.fullmatch(rf"[!-~]{{1,{RESPONSE_SECRET_MAX}}}", value)
                   for _, value in headers):
                raise ValueError()
            for _, value in headers:
                checked_operation_result(EMPTY_RESULT, value.encode("ascii"), fixed_secrets)
            # A connection may return the same token again in its designated
            # field. All other fields are checked against old and new tokens.
            checked_operation_result(EMPTY_RESULT, object_bytes(root),
                                     (*signed.secrets, *(value for _, value in headers)))
            captured.append((target, headers))
            return EMPTY_RESULT

        # Connection metadata is JSON even when the operation returns a file.
        seal = replace(signed.request, binary_response=False, deadline=deadline or request.deadline,
                       response_limit_bytes=min(request.response_limit_bytes,
                                                response_limit or request.response_limit_bytes))
        authorized = ExactHttpRequest(seal, fixed_secrets, receipt=receipt, error_statuses=error_statuses)
        exchange_authorized(seal, authorized, decode, self._transport)
        target, headers = captured[0]
        for _, value in headers:
            self.add_response_secret(value)
        handle = object()
        self._origins[handle] = (replace(request, deadline=deadline or request.deadline), policy, target, headers)
        return handle

    def origin_hostname(self, handle):
        """Project validated connection metadata to its hostname for an origin lookup."""
        entry = self._origins.get(handle)
        if entry is None:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        name = entry[2].hostname
        self.check_operation_result(OperationResult({"name": name}, {}))
        return name

    def exchange_origin(self, handle, method, decoder, *, path_suffix="", body=b"", mutation=False,
                        headers=(), receipt=None, error_statuses=(), inspect_binary_text=False):
        """Send to the captured authority with only approved headers."""
        entry = self._origins.get(handle)
        if entry is None:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        parent, policy, base, tokens = entry
        if (method not in policy.methods or type(body) is not bytes or not isinstance(path_suffix, str)
                or path_suffix.startswith("/") or method in {"GET", "HEAD"} and body):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        path = base.path
        if path_suffix:
            path = path.rstrip("/") + "/" + path_suffix
        url = urlunsplit((base.scheme, base.netloc, path, "", ""))
        try:
            policy.check(url)
            headers = (*tokens, *policy.extra_headers(headers))
        except ValueError:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
        secrets = tuple(self._response_secrets)
        checked_operation_result(EMPTY_RESULT, url.encode("ascii"), secrets)
        if any(contains_binary_credential(body, secret) for secret in secrets):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        request = replace(parent, method=method, url=url, headers=headers, body=body, binding=None)
        authorized = ExactHttpRequest(request, secrets, public_only=True, receipt=receipt,
                                      error_statuses=error_statuses)
        return exchange_authorized(request, authorized, decoder, self._transport,
                                   mutation=mutation, on_mutation=self._announce_mutation,
                                   inspect_binary_text=inspect_binary_text)
