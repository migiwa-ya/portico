"""One Inference job over the supervisor-supplied private channels."""

from functools import partial

from lanes.hooks import runtime_hooks
from lanes.registration import worker_codec
from portico.chat import DEFAULT_CHAT_BODY_LIMIT, ChatInput, Delivery, chat_request_frame_limit, token_limit
from portico.contracts import Deadline, ErrorCode, ProviderFailure, SealedRequest
from portico.managed_worker import LIMIT
from portico.operation import object_bytes, resolve
from portico.public import _chat_request, _messages
from portico.operation import PUBLIC
from portico.worker_exchange import mutation_signal, serve_worker_exchange

from .worker_auth import WorkerAuth


def run_worker(request_channel, credential_channel, assignment, snapshot, *, image_limit,
               body_limit=DEFAULT_CHAT_BODY_LIMIT, transport=None, claim=None,
               auth_factory=WorkerAuth, on_exception=None):
    request_limit = chat_request_frame_limit(body_limit) if assignment.operation == "chat.generate" else LIMIT
    with request_channel, credential_channel:
        if assignment.caller_uid is not None:
            snapshot = snapshot.for_caller(assignment.caller_uid)
        auth = auth_factory(credential_channel, assignment, snapshot, transport=transport, claim=claim)
        preset = snapshot.operation_preset(assignment.operation, assignment.seat) if snapshot is not None else None
        if preset is not None and preset.operations[assignment.operation].staged_mutation:
            auth.on_mutation = partial(mutation_signal, request_channel, assignment)
        complete = partial(_complete, snapshot=snapshot, image_limit=image_limit, auth=auth)
        serve_worker_exchange(request_channel, assignment, complete, snapshot=snapshot,
                              on_exception=on_exception, request_limit=request_limit)


def _complete(assignment, payload, *, snapshot, image_limit, auth):
    seat = snapshot.operation_seat(assignment.operation, assignment.seat)
    if seat is None or assignment.generation != snapshot.generation:
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    preset = seat.preset
    if ((assignment.lane_id, assignment.driver) != (preset.id, preset.driver)
            or not preset.accepts(assignment.operation)):
        raise ProviderFailure(ErrorCode.INVALID_REQUEST)
    model = snapshot.settings[seat.id]
    deadline = Deadline(assignment.expires_at)
    if seat.shape == "op":
        if preset.sessions is not None and assignment.operation not in preset.sessions.internal:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        if assignment.operation in PUBLIC:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        resolved, inputs = resolve(snapshot, payload, internal=True)
        if resolved is not seat or payload["operation"] != assignment.operation:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        binding = snapshot.bindings[preset.binding]
        contract = preset.operations[assignment.operation]
        if binding.operation_targets:
            target = binding.operation_targets.get(assignment.operation)
            if target is None or assignment.response_limit_bytes > contract.response_limit_bytes:
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
            validate = runtime_hooks(preset.id).validate_target
            if validate is None:
                raise ProviderFailure(ErrorCode.INVALID_REQUEST)
            validate(snapshot, preset, inputs)
            method, url = target
            content_type, body = preset.codec.request_parts(assignment.operation, inputs)
            request = snapshot.bind_operation(seat, SealedRequest(
                preset.id, method, url, (("content-type", content_type),), body,
                deadline.remaining(), assignment.response_limit_bytes, deadline,
            ), assignment.operation)
            return preset.codec.complete(auth, request, assignment, inputs)
        extra_headers = ()
        if binding.dynamic_requests:
            plans = preset.codec.requests(assignment.operation, inputs)
        else:
            plans = [(binding.method, binding.url_for(model.upstream_model),
                      preset.codec.encode(model.upstream_model, inputs))]
            headers_for_input = getattr(preset.codec, "request_headers", None)
            if headers_for_input is not None:
                extra_headers = headers_for_input(inputs)
        requests = tuple(snapshot.bind_operation(seat, SealedRequest(
            preset.id, method, url, (*binding.for_target(url).headers_for(seat.id, method), *extra_headers),
            body if isinstance(body, bytes) else object_bytes(body) if body is not None else b"",
            deadline.remaining(), assignment.response_limit_bytes, deadline,
            binary_response=contract.binary_response,
        ), assignment.operation) for method, url, body in plans)
        if binding.dynamic_requests:
            result = preset.codec.complete(auth, requests, assignment.operation, inputs,
                                           assignment.output_limit_bytes, seat.parameters)
        else:
            result = preset.codec.complete(auth, requests[0], model.upstream_model, inputs)
        if binding.token_auth or binding.dynamic_origin is not None:
            return auth.check_operation_result(result)
        return result
    try:
        request = _chat_request(payload)
        if request.model != seat.id or (request.tools_enabled and not model.public_tools):
            raise ValueError()
        messages = _messages(request.messages, model, image_limit)
        delivery = Delivery.BUFFERED_STREAM if request.stream else Delivery.COMPLETE
        chat = ChatInput(messages, token_limit(model, request.max_tokens), request.session,
                         request.reasoning_effort, delivery, request.tools, request.tool_choice)
        call = preset.chat.prepare(snapshot.catalog, model, chat, None, deadline)
    except (TypeError, ValueError, RecursionError):
        raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
    codec = worker_codec(preset)(auth, timeout=deadline.remaining(), response_limit=assignment.response_limit_bytes,
                         output_limit=assignment.output_limit_bytes, snapshot=snapshot, planner=None,
                         egress=None, preset=preset)
    return preset.chat.complete(call, codec)
