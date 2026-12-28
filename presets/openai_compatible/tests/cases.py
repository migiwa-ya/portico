"""Synthetic upstream payloads with explicit decoding expectations."""

from dataclasses import dataclass
import json
from typing import Optional, Tuple


ELAPSED = 0.125
TEST_AUTHORIZATION = "Bearer test-fixture"
FILES = {
    "prompt.txt": "File contents\n".encode(),
    "jpeg.png": b"\xff\xd8\xffsample",
    "png.gif": b"\x89PNGsample",
    "gif.png": b"GIF89asample",
    "image.WEBP": b"extension fallback",
    "unknown": b"PNG default",
    "riff.png": b"RIFF\x00\x00\x00\x00WEBPsample",
    "gif.GIF": b"GIF extension",
}


def response(reply="Reply", finish="stop", reasoning="Private", usage=None):
    return json.dumps({
        "choices": [{
            "message": {"content": reply, "reasoning_content": reasoning},
            "finish_reason": finish,
        }],
        "usage": usage,
    }, ensure_ascii=False).encode()


DETAILED_USAGE = {
    "prompt_tokens": 10,
    "completion_tokens": 6,
    "total_tokens": 16,
    "completion_tokens_details": {"reasoning_tokens": 0},
    "prompt_tokens_details": {"cached_tokens": 0},
    "prompt_cache_hit_tokens": 3,
    "opencode": {"tokens": {"reasoning": 8, "cache_read": 9}, "list_cost": 0.0042},
}
GO_USAGE = {"opencode": {"tokens": {"reasoning": 2, "cache_read": 0}, "list_cost": 0}}
CACHE_HIT_USAGE = dict(GO_USAGE, prompt_cache_hit_tokens=4)
EMPTY_LENGTH = response(None, "length", "Internal", GO_USAGE)


def sse(*events):
    return b"\n\n".join(
        b"data: " + json.dumps(event, ensure_ascii=False).encode()
        for event in events
    ) + b"\n\n"


STREAM = (
    b": keepalive\r\nevent: message\r\n\r\n"
    + sse(
        {"choices": [{"delta": {"content": "Before", "reasoning_content": "Internal"}}]},
        {"choices": [{"delta": {"content": None, "reasoning_content": "Thought"}}]},
        {"choices": [{"delta": {"content": "After"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"total_tokens": 100}},
        {"choices": [], "usage": None},
        {"choices": [], "usage": DETAILED_USAGE},
    ) + b"data: [DONE]\n\n"
)
STREAM_EMPTY_LENGTH = sse(
    {"choices": [{"delta": {"reasoning_content": "Hidden"}, "finish_reason": "length"}]},
    {"usage": GO_USAGE},
) + b"data: [DONE]\n\n"


@dataclass(frozen=True)
class Case:
    name: str
    model: str
    flags: Tuple[str, ...] = ()
    payload: bytes = response()
    http_status: Optional[int] = None
    transport_error: Optional[str] = None

    @property
    def argv(self):
        return ("--model", self.model, "--prompt", "Input", *self.flags)


CASES = (
    Case("json_file_system_images_out", "glm-5.3-flash",
         ("--prompt-file", "prompt.txt", "--system", "Instructions", "--image", "jpeg.png",
          "--image", "png.gif", "--session", "fixture-session", "--max-tokens", "32768",
          "--reasoning-effort", "low", "--out", "result.json"),
         response(usage=DETAILED_USAGE)),
    Case("stream_join_last_usage_out", "glm-5.3-flash", ("--stream", "--out", "result.json"), STREAM),
    Case("stream_no_usage", "hy4", ("--stream",), sse(
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
    )),
    Case("stream_utf8_replacement", "hy4", ("--stream",),
         b'data: {"choices":[{"delta":{"content":"\xff"},"finish_reason":"stop"}]}\n'),
    Case("stream_empty_length", "fixture-unknown", ("--stream",), STREAM_EMPTY_LENGTH),
    Case("json_missing_choice", "hy4", payload=b'{"choices":[]}'),
    Case("json_non_sized_reasoning", "hy4", payload=response(reasoning=7)),
    Case("usage_flat_cache", "hy4", payload=response(usage=CACHE_HIT_USAGE)),
    Case("usage_go_fallback", "hy4", payload=response(usage=GO_USAGE)),
    Case("empty_stop", "hy4", payload=response("", "stop")),
    Case("whitespace_length", "glm-5.3", payload=response(" \n", "length")),
    Case("unknown_omitted", "fixture-unknown"),
    Case("unknown_explicit", "fixture-unknown",
         ("--reasoning-effort", "none", "--max-tokens", "65536", "--image", "gif.png",
          "--image", "image.WEBP", "--image", "unknown", "--image", "riff.png",
          "--image", "gif.GIF")),
    Case("unknown_bad_vocabulary", "fixture-unknown", ("--reasoning-effort", "medium")),
    Case("unknown_bad_budget", "fixture-unknown", ("--thinking-budget", "100")),
    Case("qwen_budget_cap", "qwen4-max", ("--reasoning-effort", "xhigh")),
    Case("qwen_budget_divisor", "qwen4-max", ("--reasoning-effort", "low", "--max-tokens", "2001")),
    Case("qwen_budget_minimum", "qwen4-max", ("--reasoning-effort", "max", "--max-tokens", "2")),
    Case("qwen_bad_max_tokens", "qwen4-max", ("--max-tokens", "1")),
    Case("qwen_uncapped", "qwen4-max", ("--reasoning-effort", "high", "--allow-uncapped-qwen-thinking")),
    Case("qwen_uncapped_bad_max_tokens", "qwen4-max", ("--max-tokens", "1", "--allow-uncapped-qwen-thinking")),
    Case("qwen_guard_disabled", "qwen4-max", ("--reasoning-effort", "high", "--max-tokens", "1", "--no-reasoning-guard")),
    Case("qwen_explicit_budget", "qwen4-max", ("--thinking-budget", "1"), response(usage=GO_USAGE)),
    Case("qwen_explicit_budget_uncapped", "qwen4-max",
         ("--thinking-budget", "300", "--allow-uncapped-qwen-thinking")),
    Case("qwen_both_omitted", "qwen4-max"),
    Case("qwen_budget_and_effort", "qwen4-max", ("--thinking-budget", "1", "--reasoning-effort", "low")),
    Case("qwen_invalid_budget_disabled", "qwen4-max", ("--thinking-budget", "0", "--no-reasoning-guard")),
    Case("qwen_budget_equals_max", "qwen4-max", ("--thinking-budget", "5", "--max-tokens", "5")),
    Case("kimi_omitted", "kimi-k3.1-pro"),
    Case("kimi_high", "kimi-k3.1-pro", ("--reasoning-effort", "high")),
    Case("kimi_max", "kimi-k3.1-pro", ("--reasoning-effort", "max")),
    Case("kimi_low", "kimi-k3.1-pro", ("--reasoning-effort", "low")),
    Case("kimi_none", "kimi-k3.1-pro", ("--reasoning-effort", "none")),
    Case("kimi_disabled", "kimi-k3.1-pro", ("--no-reasoning-guard",)),
    Case("glm_success", "glm-5.3"),
    Case("glm_empty_length", "glm-5.3", ("--reasoning-effort", "max"), EMPTY_LENGTH),
    Case("glm_disabled_advisory", "glm-5.3", ("--no-reasoning-guard",), EMPTY_LENGTH),
    Case("glm_flash_empty_length", "glm-5.3-flash", payload=EMPTY_LENGTH),
    Case("glm_flash_disabled_advisory", "glm-5.3-flash", ("--stream", "--no-reasoning-guard"), STREAM_EMPTY_LENGTH),
    Case("excluded_deepseek_flash", "deepseek-v4.1-flash",
         ("--reasoning-effort", "high", "--max-tokens", "65536"), EMPTY_LENGTH),
    Case("excluded_deepseek_pro", "deepseek-v4-pro", payload=EMPTY_LENGTH),
    Case("excluded_hy4", "hy4", ("--reasoning-effort", "none"), EMPTY_LENGTH),
    Case("excluded_missing", "synthetic-missing", ("--reasoning-effort", "xhigh"), EMPTY_LENGTH),
    Case("http_error_guard_out", "kimi-k3.1-pro", ("--out", "result.json"),
         b"\xff" + ("制" * 803).encode(), http_status=429),
    Case("transport_error_guard", "qwen4-max", ("--stream", "--reasoning-effort", "high"),
         transport_error="fixture connection interrupted"),
    Case("bad_json", "hy4", payload=b"{"),
    Case("bad_sse", "hy4", ("--stream",), b"data: {\n"),
    Case("glm_text_only", "glm-5.3", ("--image", "png.gif")),
    Case("deepseek_text_only", "deepseek-v4-pro", ("--image", "png.gif")),
    Case("glm_flash_mime_mismatch", "glm-5.3-flash", ("--image", "gif.png")),
)
