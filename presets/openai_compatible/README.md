# OpenAI-compatible lane contract

Both Linux and Mac support `file`. Add `"openai_compatible":{}` to `presets`.

## Settings and keys

In `accounts.opencode-go-api`, set `binding` to `{"kind":"file","name":"opencode-go-api"}` and `prefix` to a prefix safe to disclose. Put only the API key itself in the protected input `opencode-go-api`, without a newline.

In `accounts.openai-api`, set `binding` to `{"kind":"file","name":"openai-api"}` and `prefix` to a prefix safe to disclose. Put only the API key itself in the protected input `openai-api`, without a newline.

Go sends requests to `opencode.ai:443` and OpenAI API to `api.openai.com:443`. Remove unused rows. If you also deploy the image lane, check the [key sharing conditions](../openai_image/README.md).

See the [public contract](../../docs/contract.md) for the shared chat input and output formats.

## Choose a `wire`

- Use `chat-completions` for upstream services that accept `messages`. Set `request.output_tokens_field` to `max_tokens` or `max_completion_tokens`. Go uses this wire.
- Use `responses` for upstream services that accept an `input` sequence of items. Set `request.output_tokens_field` to `max_output_tokens`. See the [definition](lanes/openai-api/definition.json) for the OpenAI registration example.

## Responses

Portico maps leading system/developer messages to developer messages in `input` to preserve instruction order and individual boundaries in the history. Instructions after the conversation begins yield `invalid_request`. User bodies map to `input_text` and assistant bodies to `output_text`. Portico sends the complete history every time with `store: false`. It rejects public session settings, `previous_response_id`, `conversation`, and item references.

Portico separates function calls and results into `function_call` and `function_call_output`, paired by `call_id`. Arguments stay JSON strings. Portico flattens function definitions and sends `tool_choice` as `auto`, `none`, or a named function. Effort maps to `reasoning.effort`. Seats using this wire cannot specify images, upstream SSE, or effort conversion rules. Go session headers and usage cost mapping do not apply.

For a single JSON response with `completed`, Portico extracts text and function calls and discards reasoning items. An output limit causing `incomplete` maps to `length` and returns partial text and usage. Only `completed` results expose function calls. Other terminal states, refusals, and unknown output items produce fixed errors. Public SSE presents the aggregated result. Usage maps input, output, total, cached input, and reasoning token counts to shared fields. The public `model` is the seat ID. If the upstream model name differs from the settings, Portico returns it in `upstream_model`.

## OpenCode Go

### Output limits, reasoning, and session

- `max_tokens` is a positive JSON integer. Both SSE and non-SSE requests accept it and preserve the supplied value up to the limit. Omission selects the model's public default (8,000 for current Go seats). Each seat's definition lists the minimum, default, and maximum in `limits`. The minimum is 2 for `qwen4-max` and 1 for other seats.
- The OpenAI-compatible driver validates `reasoning_effort` against the seat definition's vocabulary. Omission uses the model's public default and effort definition. Even with an explicit value, Portico applies budget synthesis for `qwen4-max` and effort substitution for `kimi-k3.1-pro` according to the definition. Exceeding limits, invalid types, or unsupported effort values produce `invalid_request` before transmission (HTTP 400 / CLI exit 1).
- `step-5` forwards `low`, `medium`, `high`, `xhigh`, and `max` unchanged. If omitted, the upstream body also omits the field. `step-5` rejects `none`. Both `qwen3.8-max` and `qwen3.8-flash` also allow `medium`. The contract defines what Portico can send without guaranteeing any effect on reasoning volume.
- On Mac and Linux, set the top-level `session` in a Go request to override `portico-default` for that call. Values are case-sensitive and must match `[A-Za-z0-9_.-]{1,128}`. Invalid values yield `invalid_request`. The gateway passes session and stream options to the worker. Upstream streaming depends on the protocol and seat capabilities.

For each Go seat's limits and allowed effort values, see `limits.output_max` and `effort.values` in the [Go definition](lanes/opencode-go-api/definition.json).

The Go lane converts string user bodies into typed text blocks before sending them upstream. The session maps only to `x-opencode-session`. Portico rejects the request before transmission if the effective value contains the local token.

### Go image input

The Go definition sets JPEG/PNG permissions per seat in `capabilities.images`. It covers 13 seats — `deepseek-v4.1-flash`, `hy4`, `kimi-k3.1-pro`, `qwen4-max`, `glm-5.3-flash`, `kimi-k3`, `qwen3.8-max`, `qwen3.8-flash`, `qwen3.7-plus`, `longcat-2.5`, `hy4-flash`, `glm-5.4`, and `deepseek-v4.1-flash-fast`. Verify upstream model image processing for each seat. Images that pass [entrance image validation](../../docs/contract.md#entrance) retain their data and order upstream.

`glm-5.3`, `deepseek-v4-pro`, and `step-5` lack image support and reject images before transmission. Portico exposes `step-5` for text benchmarks. Even JPEG/PNG inputs yield `invalid_request` before authentication or transmission.

### Upstream failures and usage

The Go adapter treats an exact `{"error":{"code":"empty_body_length"}}` as an explicit failure. For non-2xx upstream HTTP responses, it classifies by status and closes without decoding the body. When the shared `request_timeout` applies, the deadline check takes priority. The caller handles resubmission and per-attempt accounting.

Go `cost` is the finite nonnegative number from upstream `usage.opencode.list_cost`.

### tools

When adding Go seats, check single responses, SSE, and continuation with tool results against the live upstream before enabling each seat. For seats awaiting verification, `capabilities.tools` reflects the official listing.

All 16 enabled seats support tools.

In single Go JSON responses, each upstream `tool_calls` element can omit `index`. If present, it must be an integer matching the zero-based array position. Booleans and strings produce fixed errors. Portico removes `index` after validation, so public results omit it.

## Go preflight checks

These checks call upstream services and may incur charges. Use a trusted terminal and source and only approved acceptance test keys and inputs.

Check the conditions for models, images, and tools in the [Go definition](lanes/opencode-go-api/definition.json).

### Measure tool round trips, effort, and images

With an approved OpenCode Go API key, check each seat's tool calls and continuation with results as sent by Portico. As on the normal Portico route, continuation sends the assistant tool call and result `"ok"` and omits `reasoning_content`. The probe enables seats awaiting verification only in its in-memory definition. Enter the key at the hidden-input prompt.

Run from the checkout root with `PYTHON_BIN` set to the approved launcher for your deployment.

```sh
"$PYTHON_BIN" -B presets/openai_compatible/tools/probe_go_tools.py
```

The default covers all `enabled` seats. Narrow the selection with options such as `--seat glm-5.3-flash --seat deepseek-v4-pro`. You can also select `pending-verification` seats with `--seat`.

`--check` defaults to `tools`. For example, `--seat kimi-k3 --check tools --check effort --check image` runs all 3 checks in order. Output contains one JSON object per line and lists passing seats in `candidates` for each `check`.

- `effort` tests each defined value once. For seats without a definition, it sends one request without specifying effort and reports null in `effort`.
- `image` sends PNG and JPEG separately to supported seats and distinguishes them by `mime`.
- Both checks use `stage` value `reply` for single JSON responses. Any non-whitespace text passes. The check does not judge answer accuracy. For HTTP errors, `classification` records the status, for example `upstream_http_400`. `upstream_error` records available upstream error codes and messages, redacting values that reflect the key or contain expressions indicating sensitive information.

In `tools` output, `seat` is the seat ID, `mode` is `json` or `sse`, and `stage` is `call` for invocation, `continuation` for continuation, or `control` for the control request. A `classification` of `pass` means the step passed. `continuation_rejected` means upstream rejected continuation with HTTP 4xx.

For `decode_error`, `detail` contains one fixed term. For example, `body_sse_for_json` indicates SSE in response to a single JSON request. `arguments_type_object` indicates function arguments arrived as an object instead of a JSON string. `finish_reason_*` identifies an allowed fixed stop reason, `other`, or `missing`. For tool calls in single JSON responses, `tool_call_not_object` flags an invalid element type and `tool_call_index` flags an `index` with the wrong type or position. After those checks, `tool_call_extra_keys` flags extra fields and `tool_call_type_value` flags missing or invalid `type`. A missing or mistyped function yields `function_not_object`, and extra fields yield `function_extra_keys`. Invalid IDs, names, and arguments yield `tool_call_id_*`, `function_name_type`, and `arguments_*`, respectively.

When extra fields cause failure, `extra_keys` records their names. For example, `["index"]` for `function_extra_keys` indicates an `index` inside `function`. Allowlisted names appear in lexicographic order, followed by one `"other"` for each field outside the allowlist. Output excludes field values.

`message_function_call` indicates a message containing `function_call`. If a failed response message includes fields beyond `role`, `content`, `reasoning_content`, and `tool_calls`, `message_extra_keys` records them under the same rules. `detail` shows the first failure Portico detected. Unclassifiable shapes yield `unknown`. If the decoder raises a known Portico exception, `error_type` shows its type name. Output excludes upstream bodies, arguments, IDs, and error text.

The probe attempts continuation only in modes that passed the call. If a single JSON `call` fails, it sends one `control` request to record whether Portico can decode a single JSON response without tools. The control result affects neither `candidates` nor exit status. The final `candidates` list includes seats that passed both call and continuation in every tested mode.

Each seat that fails the single JSON call adds 1 control request. It uses the same slot as continuation after a successful call, so the total limit remains 4 requests per seat with upstream SSE and 2 per seat without it. The default 16 seats require at most 64 requests, and a single seat at most 4. Each request has a 60-second deadline. Exit status is 0 if all targets pass, 1 for measurement failures, and 2 for input or definition errors.

## OpenAI API preflight checks

These checks call upstream services and may incur charges. Use a trusted terminal and source and only approved acceptance test keys and inputs.

Before deployment approval, run this from the checkout root and enter the approved acceptance API key at the prompt. Change `seat_id` below for each seat under test. Test forced function calls and continuation with their results at each effort level. Also check minimum, default, and maximum output limits. Results show only fixed classifications and upstream model names.

```sh
"$PYTHON_BIN" -B - <<'PYTHON'
from dataclasses import replace
from getpass import getpass
import json
from time import monotonic

from lanes.api.http_transport import UrllibTransport
from presets.openai_compatible.responses import decode_responses
from lanes.api.worker_http import AuthorizedHttpRequest, checked_result
from lanes.registration import read_source, source_snapshot
from portico.contracts import Deadline, ProviderFailure, SealedRequest

definition = json.loads(read_source("presets/openai_compatible/lanes/openai-api/definition.json"))
seat_id = "gpt-6.3-astra"
seat = next(row for row in definition["seats"] if row["id"] == seat_id)
lane, model = definition["id"], seat["upstream_model"]
binding = source_snapshot().bindings[definition["credential"]["binding"]]
key = getpass("OpenAI API key: ")
if not key or not all(33 <= ord(char) <= 126 for char in key):
    raise SystemExit("Invalid API key format")

def probe(items, limit, *, effort=None, tools=None):
    body = dict(model=model, input=items, max_output_tokens=limit, store=False)
    if effort is not None:
        body["reasoning"] = {"effort": effort}
    if tools is not None:
        body.update(tools=tools, tool_choice={"type": "function", "name": "lookup"})
    headers = binding.headers_for(seat["id"])
    seal = SealedRequest(lane, binding.method, binding.url, headers,
                         json.dumps(body).encode(), 60, 131072, Deadline(monotonic() + 60))
    signed = replace(seal, headers=(*headers, (binding.auth_header, "Bearer " + key)))
    wire = UrllibTransport().send(AuthorizedHttpRequest(seal, signed, binding.auth_header, (key,)))
    seal.timeout()
    result = decode_responses(wire, expected_model=model, deadline=seal.deadline, allow_tools=tools is not None)
    return checked_result(result, (key,))

user = {"type": "message", "role": "user",
        "content": [{"type": "input_text", "text": "Call lookup once, then reply with its result."}]}
tool = {"type": "function", "name": "lookup", "description": "Return a test value",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}
limits = seat["limits"]
try:
    for name, limit in limits.items():
        result = probe("Reply with OK.", limit)
        if result.finish_reason not in (("stop", "length") if name == "output_min" else ("stop",)):
            raise SystemExit("FAIL " + name)
        print(name, "PASS", result.upstream_model or model)
    for effort in seat["effort"]["values"]:
        result = probe([user], limits["output_default"], effort=effort, tools=[tool])
        if len(result.tool_calls) != 1 or result.tool_calls[0].name != "lookup":
            raise SystemExit("FAIL tool_choice " + effort)
        call = result.tool_calls[0]
        history = [user, {"type": "function_call", "call_id": call.id,
                          "name": call.name, "arguments": call.arguments},
                   {"type": "function_call_output", "call_id": call.id, "output": "OK"}]
        reply = probe(history, limits["output_default"], effort=effort)
        if reply.finish_reason != "stop" or "OK" not in reply.reply:
            raise SystemExit("FAIL tool_result " + effort)
        print(effort, "PASS", result.upstream_model or model, reply.upstream_model or model)
except ProviderFailure as error:
    raise SystemExit("FAIL " + str(error.status or error.code.value)) from None
PYTHON
```

If the returned model name differs from the settings, check whether the snapshot is the one under review for approval. In deployment settings, `accounts.openai-api.seats` initially enables all 4 seats. Keep only tested seats (such as `gpt-6.3-astra`) `enabled` and change the rest to `pending-verification`. To defer deployment, remove `accounts.openai-api` from the settings.

## OpenAI API post-install check

After starting the gateway, run this from the entrance UID's shell. Verify HTTP 200 and text in `choices[0].message.content`.

```sh
PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token"
{
  printf 'Authorization: Bearer '
  tr -d '\r\n' < "$PORTICO_LOCAL_TOKEN_FILE"
  printf '\n'
} | curl --disable --noproxy '*' --fail-with-body --silent --show-error --header @- \
  --header 'Content-Type: application/json' \
  --data '{"model":"gpt-6.3-astra","messages":[{"role":"user","content":"Reply with OK."}]}' \
  "http://127.0.0.1:$PORTICO_PORT/v1/chat/completions"
```
