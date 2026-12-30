"""Public gateway wiring for dedicated lanes that supplies typed results over IPC."""

from base64 import b64encode
from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import os
import sys
from types import MappingProxyType
from uuid import uuid4
from threading import BoundedSemaphore, Event, Thread

from portico.broker import Config
from portico.callers import caller_seats, is_caller
from portico.chat import Delivery, chat_request_frame_limit
from portico.contracts import ErrorCode, Media, ProviderFailure, Text
from portico.media import AUDIO_FORMATS
from portico.passthrough import STREAM_LIMIT, TOTAL_SECONDS
from lanes.passthrough import ROUTES
from portico.managed import build_routes
from portico.public import PublicService, read_json
from portico.worker_exchange import WorkerAssignment

from . import subscription_concurrency
from .limits import DEFAULT_SUBSCRIPTION_CONCURRENCY, chat_body_limit


def _part(part):
    if isinstance(part, Text):
        return {"type": "text", "text": part.text}
    data = b64encode(part.data).decode("ascii")
    source = f"data:{part.mime};base64,{data}"
    if isinstance(part, Media):
        if part.mime.startswith("video/"):
            return {"type": "file", "file": {"file_data": source}}
        format = next(name for name, mime in AUDIO_FORMATS.items() if mime == part.mime)
        return {"type": "input_audio", "input_audio": {"data": data, "format": format}}
    return {"type": "image_url", "image_url": {"url": source}}


def _message(message):
    content = message.content
    if isinstance(content, tuple):
        content = [_part(part) for part in content]
    payload = {"role": message.role, "content": content}
    if message.tool_calls:
        payload["tool_calls"] = [call.wire() for call in message.tool_calls]
    if message.tool_call_id is not None:
        payload["tool_call_id"] = message.tool_call_id
    return payload


@dataclass(frozen=True, repr=False)
class _LaneChatCall:
    prepared: object
    payload: dict

    @property
    def upstream(self):
        return self.prepared.upstream


class _LaneChat:
    def __init__(self, chat):
        self._chat = chat

    def prepare(self, catalog, model, request, default_session, deadline):
        prepared = self._chat.prepare(catalog, model, request, default_session, deadline)
        payload = {
            "model": model.id,
            "max_tokens": request.max_tokens,
            "stream": request.delivery is Delivery.BUFFERED_STREAM,
            "messages": [_message(message) for message in request.messages],
        }
        session = getattr(prepared.upstream.options, "session", request.session)
        if session is not None:
            payload["session"] = session
        if request.effort is not None:
            payload["reasoning_effort"] = request.effort
        if request.tools is not None:
            payload["tools"] = list(request.tools)
        if request.tool_choice is not None:
            payload["tool_choice"] = request.tool_choice
        return _LaneChatCall(prepared, payload)

    def complete(self, call, route):
        return route.call(call)

    def event(self, call, outcome, elapsed):
        return self._chat.event(call.prepared, outcome, elapsed)


class _LaneRoute:
    def __init__(self, config, generation, preset, path, uid, exchange):
        self._config = config
        self._generation = generation
        self._preset = preset
        self._path = path
        self._uid = uid
        self._exchange = exchange

    def call(self, call):
        upstream, preset = call.upstream, self._preset
        assignment = WorkerAssignment(
            self._generation, uuid4().hex, preset.id, preset.driver, preset.operation, upstream.model_id,
            upstream.deadline.expires_at, self._config.upstream_limit, self._config.output_limit, uuid4().hex,
        )
        return self._exchange(self._path, self._uid, assignment, call.payload, upstream.deadline,
                              request_limit=chat_request_frame_limit(self._config.body_limit))


class _PassthroughRoute:
    def __init__(self, generation, seat, path, owner, exchange, concurrency):
        self.generation = generation
        self.seat = seat
        self.path = path
        self.owner = owner
        self.exchange = exchange
        self.contract = ROUTES[seat.preset.id]
        self.slot = BoundedSemaphore(concurrency)

    @contextmanager
    def admit(self):
        if not self.slot.acquire(blocking=False):
            raise ProviderFailure(ErrorCode.BUSY)
        try:
            yield
        finally:
            self.slot.release()

    def call(self, request, deadline, sink):
        preset = self.seat.preset
        assignment = WorkerAssignment(
            self.generation, uuid4().hex, preset.id, preset.driver, preset.operation, self.seat.id,
            deadline.expires_at, STREAM_LIMIT, self.contract.body_limit, uuid4().hex,
        )
        self.exchange(self.path, self.owner, assignment, request.wire(), deadline, stream=sink)


def build_lane_service(config, snapshot, paths, owners, *, exchange, concurrency=None):
    def make_route(_codec, preset):
        return _LaneRoute(config, snapshot.generation, preset, paths[preset.id], owners[preset.id], exchange)

    routes, presets = build_routes(snapshot, make_route)
    seats = [seat for seat in snapshot.enabled.values() if seat.shape == "passthrough"]
    listed_explicit_models = {seat.id for seat in snapshot.enabled.values()
                              if seat.shape == "chat" and seat.parameters is not None}
    service = PublicService(snapshot.catalog, routes, session=config.session, image_limit=config.image_limit,
                            output_limit=config.output_limit, local_token=config.token,
                            presets={lane: _LaneChat(chat) for lane, chat in presets.items()},
                            listed_explicit_models=listed_explicit_models)
    concurrency = {} if concurrency is None else concurrency
    service.passthrough_routes = tuple(
        _PassthroughRoute(snapshot.generation, seat, paths[seat.preset.id], owners[seat.preset.id], exchange,
                          concurrency.get(seat.preset.id, DEFAULT_SUBSCRIPTION_CONCURRENCY))
        for seat in seats
    )
    return service


CHAT_LIMIT_NAMES = ("maximum_seconds", "response_limit", "output_limit", "image_limit")


def caller_snapshot(snapshot, runtime, uid):
    # Gateway filtering is for convenience. The lane enforces the kernel peer UID and seat.
    snapshot = snapshot.for_caller(uid)
    allowed = {lane: set(caller_seats(row, uid)) for lane, row in runtime.items()}
    seats = {name: seat for name, seat in snapshot.seats.items()
             if name in allowed.get(seat.preset.id, ())}
    models = tuple(model for model in snapshot.catalog.models if model.id in seats)
    return replace(snapshot, seats=MappingProxyType(seats), catalog=replace(snapshot.catalog, models=models))


def deployed_chat_limits(snapshot, runtime):
    chat_lanes = {seat.preset.id for seat in snapshot.enabled.values() if seat.shape == "chat"}
    limits = {name: min(runtime[lane][name] for lane in chat_lanes)
              for name in CHAT_LIMIT_NAMES} if chat_lanes else {}
    if limits:
        limits["body_limit"] = min(chat_body_limit(runtime[lane]) for lane in chat_lanes)
    return limits


def chat_config_from_env(environment, limits, *, allow_missing_token=False):
    requested = Config.from_env(environment, allow_missing_token=allow_missing_token,
                                maximum_seconds=limits.get("maximum_seconds"),
                                maximum_body_bytes=limits.get("body_limit"))
    if not limits:
        return requested
    return replace(requested,
                   upstream_limit=min(requested.upstream_limit, limits["response_limit"]),
                   output_limit=min(requested.output_limit, limits["output_limit"]),
                   image_limit=min(requested.image_limit, limits["image_limit"]))


def _deployment_identity(review):
    try:
        info = review.stat()
    except OSError:
        return None
    if info.st_size:
        return info.st_dev, info.st_ino, info.st_mtime_ns
    return None


def _watch_deployment(review, baseline, retiring, polls):
    for _ in polls:
        current = _deployment_identity(review)
        if current is not None and current != baseline:
            try:
                print("portico_gateway_retire reason=deployment_changed", file=sys.stderr, flush=True)
            finally:
                retiring.set()
            return


def gateway(base, *, socket_path, build_service, lane_owners, observe=None, snapshot=None,
            listener_factory=None):
    from lanes.registration import configured_snapshot, source_snapshot
    from portico.broker import main

    # Both installers create a fresh review after writing the deployed files.
    # Its metadata is visible to the caller even though the contents are root-only.
    review = base / "review.json"
    baseline = _deployment_identity(review)
    runtime = read_json((base / "lane-runtime.json").read_bytes())
    # Reject malformed rows before configured_snapshot consumes their settings.
    uid = os.geteuid()
    if not is_caller(runtime, uid) and runtime != {}:
        return 2
    snapshot = configured_snapshot(source_snapshot() if snapshot is None else snapshot, runtime)
    lanes = {seat.preset.id for seat in snapshot.enabled.values()}
    pending = {seat.preset.id for seat in snapshot.seats.values()
               if seat.state == "pending-verification"}
    retained = {seat.preset.id for seat in snapshot.seats.values()
                if seat.preset.sessions is not None}
    if (not lanes and snapshot.seats) or not lanes <= runtime.keys() <= lanes | pending | retained:
        return 2
    if any(name not in snapshot.seats or snapshot.seats[name].preset.id != lane
           for lane, row in runtime.items() for grant in row["callers"].values() for name in grant["seats"]):
        return 2
    snapshot = caller_snapshot(snapshot, runtime, uid)
    lanes = {seat.preset.id for seat in snapshot.enabled.values()}
    runtime = {lane: row for lane, row in runtime.items() if str(uid) in row["callers"]}

    paths = {lane: socket_path(base, lane) for lane in lanes}
    try:
        owners = {lane: lane_owners(runtime[lane]) for lane in lanes}
    except ValueError:
        return 2
    if any(type(entry.get(name)) is not int or entry[name] <= 0
           for entry in runtime.values() for name in CHAT_LIMIT_NAMES):
        return 2
    deployed_passthrough = {seat.preset.id for seat in snapshot.seats.values()
                            if seat.shape == "passthrough" and seat.preset.id in runtime}
    if any(runtime[lane]["maximum_seconds"] != TOTAL_SECONDS for lane in deployed_passthrough):
        return 2
    if any(entry["maximum_seconds"] > 600 for lane, entry in runtime.items() if lane not in deployed_passthrough):
        return 2
    try:
        concurrency = {lane: subscription_concurrency(runtime[lane].get("concurrency"))
                       for lane in deployed_passthrough}
        limits = deployed_chat_limits(snapshot, runtime)
    except ValueError:
        return 2

    def evidence(receipt):
        if receipt.pop("local_auth_rejected", False) and observe is not None:
            observe("gateway_local_auth_rejected", status=401)
        print("portico_gateway_request " + json.dumps(receipt, sort_keys=True), file=sys.stderr, flush=True)

    def config_factory(environment):
        return chat_config_from_env(environment, limits)

    retiring, stopped = Event(), Event()

    def on_ready():
        polls = iter(lambda: stopped.wait(5), True)
        Thread(target=_watch_deployment, args=(review, baseline, retiring, polls), daemon=True).start()

    options = {}
    if "PORTICO_GATEWAY_SOCKET" in os.environ:
        if os.environ["PORTICO_GATEWAY_SOCKET"] != "1" or listener_factory is None:
            return 2
        options["listener_factory"] = listener_factory
    try:
        return main(argv=[], on_ready=on_ready, retiring=retiring, **options,
                    service_factory=lambda broker: build_service(broker, snapshot, paths, owners, concurrency=concurrency),
                    config_factory=config_factory, evidence_sink=evidence)
    finally:
        stopped.set()
