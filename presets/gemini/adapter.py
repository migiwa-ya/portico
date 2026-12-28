"""Gemini request planning and response projection for the managed Chat Port."""

from base64 import b64encode
import json
from functools import partial

from portico.plugins import LanePlugin
from portico.contracts import ErrorCode, Image, Media, PROMPT_MODALITIES, ProviderFailure, ProviderResult, SealedRequest, Usage
from portico.public import read_json
from .planning import plan_gemini


def _modality_tokens(details):
    if not isinstance(details, list):
        raise ValueError()
    counts = {}
    for detail in details:
        modality, count = detail["modality"], detail["tokenCount"]
        if modality in PROMPT_MODALITIES:
            if type(count) is not int or not 0 <= count < 2**63 or modality in counts:
                raise ValueError()
            counts[modality] = count
    return counts or None


USAGE_FIELDS = {
    "prompt_tokens": "promptTokenCount",
    "completion_tokens": "candidatesTokenCount",
    "total_tokens": "totalTokenCount",
    "reasoning_tokens": "thoughtsTokenCount",
    "cached_tokens": "cachedContentTokenCount",
}


def decode_gemini(body, *, deadline):
    try:
        data = read_json(body)
        feedback = data.get("promptFeedback", {})
        if not isinstance(feedback, dict) or "blockReason" in feedback or "error" in data:
            raise ValueError()
        candidate, = data["candidates"]
        finish = {"STOP": "stop", "MAX_TOKENS": "length"}[candidate["finishReason"]]
        content = candidate["content"]
        if content.get("role", "model") != "model" or not isinstance(content["parts"], list):
            raise ValueError()
        texts = []
        for part in content["parts"]:
            deadline.remaining()
            if (not isinstance(part, dict) or part.keys() - {"text", "thought", "thoughtSignature"}
                    or not isinstance(part.get("text"), str)
                    or type(part.get("thought", False)) is not bool
                    or ("thoughtSignature" in part and not isinstance(part["thoughtSignature"], str))):
                raise ValueError()
            if not part.get("thought"):
                texts.append(part["text"])
        reply = "".join(texts)
        if not reply.strip() and not (finish == "length" and texts and reply == ""):
            raise ValueError()
        metadata = data.get("usageMetadata", {})
        if not isinstance(metadata, dict):
            raise ValueError()
        counts = {}
        for field, key in USAGE_FIELDS.items():
            if key in metadata:
                value = metadata[key]
                if type(value) is not int or value < 0:
                    raise ValueError()
                counts[field] = value
        modalities = _modality_tokens(metadata.get("promptTokensDetails", []))
        return ProviderResult(reply, finish, 0, Usage(**counts, modality_tokens=modalities))
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE) from None


def _planning_input(call):
    messages = []
    for message in call.messages:
        if message.tool_calls or message.tool_call_id is not None or message.content is None:
            raise ValueError()
        content = message.content
        if not isinstance(content, str):
            content = [
                {"inline_data": {"mime_type": part.mime, "data": b64encode(part.data).decode("ascii")}}
                if isinstance(part, (Image, Media)) else {"text": part.text}
                for part in content
            ]
        messages.append({"role": message.role, "content": content})
    return {"messages": messages, "max_tokens": call.max_tokens}


class GeminiAdapter:
    def __init__(self, auth, *, timeout, response_limit, output_limit, snapshot, planner, egress,
                 preset, diagnose=False, local_worker=False):
        self.auth = auth
        self.timeout = timeout
        self.response_limit = response_limit
        self.snapshot = snapshot
        self.planner = planner
        self.egress = egress
        self.preset = preset
        self.local_worker = local_worker

    def call(self, call):
        if call.tools is not None or call.tool_choice is not None:
            raise ProviderFailure(ErrorCode.INVALID_REQUEST)
        if not self.local_worker and (self.planner is None or self.egress is None):
            raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        try:
            payload = _planning_input(call)
            expected = json.dumps(plan_gemini(payload), allow_nan=False).encode("utf-8")
        except (AttributeError, TypeError, ValueError):
            raise ProviderFailure(ErrorCode.INVALID_REQUEST) from None
        proposed, lease = expected, None
        if not self.local_worker:
            proposed, lease = self.planner.plan_bound(
                self.snapshot.generation, payload, call.deadline, driver=self.preset.driver,
                lane_id=self.preset.id, operation=self.preset.operation,
            )
            if proposed != expected:
                raise ProviderFailure(ErrorCode.UPSTREAM_FAILURE)
        binding = self.snapshot.bindings[self.preset.binding]
        request = SealedRequest(call.lane_id, binding.method, binding.url_for(call.upstream_model),
                                (("content-type", "application/json"),), proposed, self.timeout,
                                self.response_limit, call.deadline)
        request = self.snapshot.bind(call, request, lease=lease, egress=self.egress)
        return self.auth.exchange(request, partial(decode_gemini, deadline=call.deadline))


def register(row, definition):
    from portico.catalog import CatalogError
    from portico.chat import NEUTRAL_CHAT
    from portico.managed import fields, make_binding, project_seat

    fields(definition, ("schema_version", "id", "shape", "operation", "driver", "endpoint", "credential", "seats"))
    if definition["endpoint"] != (
            "https://generativelanguage.googleapis.com/v1beta/models/{upstream_model}:generateContent"):
        raise CatalogError("invalid GenerateContent endpoint")
    binding = make_binding(row, definition, {}, model_in_body=False, template=True)
    if binding.auth_header != "x-goog-api-key":
        raise CatalogError("invalid GenerateContent authentication")
    seats = definition["seats"]
    if not isinstance(seats, list) or not seats:
        raise CatalogError("missing seats")
    models = []
    for raw in seats:
        fields(raw, ("id", "state", "selection", "upstream_model", "limits", "capabilities"), ("evidence",))
        model = project_seat(raw, row["id"], supports_media=True)
        if model.public_tools or model.upstream_stream or set(model.public_mime) - {"image/jpeg", "image/png"}:
            raise CatalogError("unsupported GenerateContent seat capability")
        models.append(model)
    return binding, NEUTRAL_CHAT, GeminiAdapter, models


def worker_codec(preset):
    return partial(preset.codec, local_worker=True)


PLUGIN = LanePlugin("gemini", {"gemini": register}, worker_codec=worker_codec)
