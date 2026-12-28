# Jev · `jev.ask`

Linux and Mac support `file`. Add `"jev":{}` to `presets`.

## Configuration and keys

In `accounts.jev-api`, set `binding` to `{"kind":"file","name":"jev-api"}` and `prefix` to a prefix safe to publish. Put only the API key in the protected input `jev-api`, without a newline.

Generate the template without `--enabled-only`. Keys use alphanumeric characters and `_-`. Confirm TypeSafe API access to `jev-1.14.0` at `api.typesafe.ai:443`.

## Operations and limits

Use the Portico CLI on Mac or Linux to send a batch of questions for the fixed model `jev-1.14.0` to evaluate from text. The upstream endpoint is `POST https://api.typesafe.ai/v1/systemone`. The worker uses the key from the key bridge in the Bearer header. The seat starts as `pending-verification` with `explicit-only` selection.

Both standard and long-context requests include the fixed upstream header `User-Agent: portico-jev/1`.

```json
{
  "operation": "jev.ask",
  "model": "jev-1.14.0",
  "input": {
    "state": "The warehouse door is closed. The temperature is 15 degrees Celsius.",
    "questions": {
      "closed": {"type":"noul","instructions":"Is the door closed?"},
      "temp": {"type":"choice","criteria":{"cold":"Below 10 degrees Celsius","warm":"At least 10 degrees Celsius"}},
      "detail": {"type":"score","instructions":"Rate how specific the description is.","criteria":["Vague","Specific"]}
    }
  }
}
```

The `input` object can take up to 262,144 bytes (256 KiB) as compact UTF-8 JSON. Supply 1–32 questions. Whitespace-only strings are invalid for `state`, question IDs, instructions and criteria. If judge’s `state` is an object or array, the caller must convert it to a compact JSON string first. A choice question takes 2–255 options and optional shared instructions. A score question requires instructions and an ordered array of criteria describing 2–10 levels. The lane rejects images, Box, `assets` and extra headers. [Lane definition](definition.json)

The worker adds `TypeSafe-Danger-Zone-Long-Context: true` upstream if the UTF-8 byte count of `state` plus the JSON size of the largest single question (`{question ID: question}`) exceeds 32,768 bytes, or if that byte count plus the JSON size of all questions (`questions`) exceeds 65,536 bytes. Measure questions as UTF-8 JSON with `ensure_ascii=False`, `separators=(',', ':')` and `sort_keys=True`. Equality at either threshold does not trigger long-context mode for that condition. Verify upstream acceptance and billing during deployment acceptance testing.

`result.answers` uses the original question IDs. Every question requires an answer.

| Question type | Answer |
| --- | --- |
| `noul` | `noul` is the probability of yes (0–1) |
| `choice` | `choice`, `probabilities` keyed by every option, `confidence` |
| `score` | `score` (0 through the number of levels minus 1, including fractions), `confidence`, plus `probabilities` if the upstream supplies them |

Probabilities and `confidence` range from 0 to 1. For choice and score distributions with `n` keys, the absolute difference between the sum and 1 must be at most `max(0.001, 0.005 * n)`. A choice distribution is an object keyed by all options. For score, the upstream must supply both `legend` and `probabilities` or omit both. If present, the worker verifies that the keys cover exactly `"0"` through the number of levels minus 1 and that `legend` matches `criteria` in order. It retains `probabilities` in the result.

`usage` contains nonnegative integers `input_tokens` and `output_tokens`. The `input_tokens` limit is 65,536 in standard mode and 262,144 in long-context mode. The `output_tokens` limit is always 65,536. Excess usage, a different model, a malformed body or credential reflection produces `upstream_failure`.

`jev.ask` accepts up to 262,144 bytes of `input`, 1–32 questions, 2–255 options for choice and 2–10 levels for score. The worker automatically adds the long-context header when the conditions apply. To accept the entire CLI envelope, set `PORTICO_BODY_LIMIT`, if specified, to at least the actual byte count of standard input. With compact JSON, a 262,144-byte `input` plus the envelope and trailing newline takes 262,198 bytes. The deployment’s `limits.body_limit` applies to HTTP chat.

Keep the upstream response within `limits.response_limit` (131,072 bytes in the shared template) and the validated result within `limits.output_limit` (65,536 bytes there). If representative responses with long option names or many probabilities exceed these limits, raise the top-level `limits` in the configuration for approval based on measurements and review it again. For example, you can set both to 1,048,576 bytes. These settings are shared. The CLI limits set by `PORTICO_UPSTREAM_LIMIT` and `PORTICO_OUTPUT_LIMIT` also apply to Jev’s effective limits.

## Jev preflight checks

These checks make live upstream calls and may incur charges. Use a trusted terminal and trusted source code. Use only keys and inputs approved for acceptance testing.

With an approved acceptance test API key, test all three question types on the fixed model once in each mode (standard and long context). Run the following at the checkout root and enter the key at the prompt with input echo disabled. The script displays only fixed pass/fail results. For score, also check the `probabilities` used by judge (specify times before and after execution because `--last` can miss entries).

```sh
"$PYTHON_BIN" -B - <<'PYTHON'
from dataclasses import replace
from getpass import getpass
from time import monotonic

from presets.jev import codec
from lanes.api.http_transport import UrllibTransport
from lanes.api.worker_http import AuthorizedHttpRequest, checked_operation_result
from lanes.registration import source_snapshot
from portico.contracts import Deadline, ProviderFailure, SealedRequest
from portico.operation import object_bytes

snapshot = source_snapshot()
seat = snapshot.seats["jev-1.14.0"]
model = snapshot.settings[seat.id].upstream_model
binding = snapshot.bindings[seat.preset.binding]
inputs = {
    "state": "The door is closed. The temperature is 15 degrees Celsius.",
    "questions": {
        "door": {"type": "noul", "instructions": "Is the door closed?"},
        "temp": {"type": "choice", "criteria": {"cold": "Below 10 C", "warm": "At least 10 C"}},
        "detail": {"type": "score", "instructions": "Rate the detail",
                   "criteria": ["None", "Vague", "Partial", "Mostly specific", "Fully specific"]},
    },
}
key = getpass("TypeSafe API key: ")
if not key or not key.isascii() or any(not (ch.isalnum() or ch in "_-") for ch in key):
    raise SystemExit("Jev FAIL credential_format")
try:
    for variant in (inputs, dict(inputs, state=inputs["state"] + " Context." * 3700)):
        seat.preset.operations["jev.ask"].validate_input(variant)
        headers = (*binding.headers_for(seat.id), *codec.request_headers(variant))
        seal = SealedRequest(seat.preset.id, binding.method, binding.url_for(model), headers,
                             object_bytes(codec.encode(model, variant)), 30, 131072, Deadline(monotonic() + 30))
        signed = replace(seal, headers=(*headers, (binding.auth_header, "Bearer " + key)))
        wire = UrllibTransport().send(AuthorizedHttpRequest(seal, signed, binding.auth_header, (key,)))
        result = checked_operation_result(codec.decode_response(wire, model, variant), wire, (key,))
        if "probabilities" not in result.result["answers"]["detail"]:
            raise ValueError("missing score probabilities")
        seal.timeout()
except ProviderFailure as error:
    raise SystemExit(f"Jev FAIL {error.status or error.code.value}") from None
except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
    raise SystemExit("Jev FAIL invalid_response") from None
print("Jev PASS")
PYTHON
```

If you see `Jev FAIL 403`, check the acceptance test API key and verify that your checkout sends the fixed `User-Agent: portico-jev/1`. The upstream Cloudflare service may reject urllib’s default User-Agent (error 1010).

For deployments that pass acceptance testing, set `accounts.jev-api.seats["jev-1.14.0"]` in the configuration file to `{"state": "enabled", "parameters": {}}`. The [seat definition](definition.json) uses `pending-verification`. If you omit Jev from the deployment, remove `accounts.jev-api` from the configuration.

## Post-deployment checks

After the existing post-install check, verify connectivity to the explicitly named seat as the entrance UID on both Mac and Linux.

```sh
printf '%s\n' '{"operation":"jev.ask","model":"jev-1.14.0","input":{"state":"The door is closed.","questions":{"door":{"type":"noul","instructions":"Is the door closed?"}}}}' |
  "$PORTICO_ROOT/portico"
```

On Linux, if you saved the same request in `jev-request.json`, pass it as follows.

```sh
"$PORTICO_ROOT/portico" < jev-request.json
```
