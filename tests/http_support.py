"""Synthetic signing and service composition for public HTTP and CLI tests."""

from dataclasses import dataclass, replace
from typing import Optional

from lanes.api.http_transport import UrllibTransport, _urllib_request
from lanes.api.worker_http import AuthorizedHttpRequest, ExactHttpRequest, exchange
from lanes.registration import source_snapshot, worker_codec
from portico import broker
from portico.contracts import ErrorCode, ProviderFailure
from portico.managed import build_routes
from portico.public import PublicService


@dataclass(frozen=True)
class Proxy:
    authority: str
    authorization: Optional[str] = None
    password: Optional[str] = None

    @property
    def response_credentials(self):
        return (self.authorization,) if self.authorization else ()

    def reflected_in(self, text):
        return bool(self.password and self.password in text)


class WireTransport(UrllibTransport):
    """Expose the sealed request to the same observers as the fake upstream."""

    def __init__(self, **options):
        super().__init__(ambient_proxy=True, **options)

    def send(self, request):
        return super().send(ExactHttpRequest(request, inspect_raw=False))


class SyntheticAuth:
    def __init__(self, transport, resolver, snapshot=None, *, proxy=None):
        self.transport = transport
        self.resolver = resolver
        self.snapshot = snapshot
        self.proxy = proxy

    def authorize(self, request):
        if self.snapshot is None:
            # Codec-only tests construct unbound Go requests.
            header = "authorization"
            connector, hosts = None, []
        else:
            binding = self.snapshot.validate(request)
            header = binding.auth_header
            connector, hosts = binding.connector, [binding.host]
        signed = _urllib_request(request)
        try:
            self.resolver(signed, connector, allowed_hosts=hosts, deadline=request.deadline)
        except Exception:
            request.timeout()
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE) from None
        request.timeout()
        value = signed.get_header(header.capitalize())
        if not value:
            raise ProviderFailure(ErrorCode.CREDENTIAL_UNAVAILABLE)
        authorized = replace(request, headers=tuple(signed.header_items()))
        return AuthorizedHttpRequest(request, authorized, header, (value, value.removeprefix("Bearer ")))

    def send(self, authorized):
        if self.snapshot is not None:
            self.snapshot.validate(authorized.request, authorized=True)
        return self.transport.send(authorized.request)

    def exchange(self, request, decoder):
        return exchange(request, decoder, self, self, proxy=self.proxy)


def config_from_env(env):
    return broker.Config.from_env(env, session=env.get("PORTICO_SESSION"))


def build_service(config, *, snapshot=None, resolver=None, transport=None, proxy=None):
    snapshot = snapshot or source_snapshot()
    if resolver is None:
        if snapshot.seats:
            from presets.openai_compatible.adapter import StubAuth
            auth = StubAuth()
        else:
            auth = None
    else:
        if transport is None:
            transport = WireTransport(direct_proxy=proxy, connect_timeout=config.connect_timeout)
        auth = SyntheticAuth(transport, resolver, snapshot, proxy=proxy)

    def make_chat(_codec, preset):
        return worker_codec(preset)(
            auth, timeout=config.total_timeout, response_limit=config.upstream_limit,
            output_limit=config.output_limit, snapshot=snapshot, planner=None, egress=None, preset=preset,
        )

    routes, presets = build_routes(snapshot, make_chat)
    return PublicService(snapshot.catalog, routes, session=config.session, image_limit=config.image_limit,
                         output_limit=config.output_limit, local_token=config.token, presets=presets)
