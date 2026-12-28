# Claude API lane

Linux and Mac support `file`. Add `"anthropic":{}` to `presets`.

## Configuration and keys

In `accounts.anthropic-api`, set `binding` to `{"kind":"file","name":"anthropic-api"}` and `prefix` to a prefix safe to publish. Put only the API key in the protected input `anthropic-api`, without a newline.

`anthropic-api` is a dedicated adapter for `chat.generate`. It gets the API key through the registered `claude.generate` binding and sends one JSON request to `POST https://api.anthropic.com/v1/messages`. Configure the destination, API version, authentication header and fallback beta header in the [definition](definition.json).

## Operations and limits

The worker uses the shared HTTPS transport. This keeps worker dependencies and approval hashes fixed and applies the common deadline, response byte limit, redirect rejection and credential reflection checks without bringing SDK dependencies, retries or network settings into the deployment. The upstream returns a single JSON response. Portico validates the result before projecting it into aggregated public SSE.

The adapter joins leading system messages with newlines into one text block and converts the conversation, images, function definitions and history to Messages format. It adds `cache_control: {"type": "ephemeral"}` at the top level of the body and on the system block if present. The default TTL is 5 minutes. Consecutive messages with the same role are allowed. The adapter rejects mid-conversation system messages and empty bodies. Assistant tool calls can omit the body. Consecutive tool results become one user message. `tool_choice` accepts `auto` and `none`. Use the seat’s allowed effort values and image MIME types. By default the adapter sends adaptive thinking and server-side fallback. Set the seat’s `thinking` to `false` to omit thinking. Omit `fallbacks` or set it to `null` to remove fallback settings from the body and beta header. The adapter sends no sampling parameters.

All four seats (Fable, Opus, Sonnet and Haiku) start as `enabled` and `regular`. Portico sets the default output to 8,000 tokens and the maximum to 64,000. Long generations in a single response can reach the common deadline or response byte limit. Adjust `max_tokens` per call to stay within the deadline. The same deadline applies to public SSE.

See the [public contract](../../docs/contract.md#claude-api) for how Portico reports model switches, usage and fixed errors.

## Claude API preflight checks

These checks make live upstream calls and may incur charges. Use a trusted terminal and trusted source code. Use only keys and inputs approved for acceptance testing.

Prepare an API key approved for acceptance testing. Run the following at the checkout root and enter the key at the prompt. The script sends one Messages request to the upstream model with each seat’s settings. A seat is eligible for activation only if the check succeeds and the actual model matches the configured model. The check reports only HTTP status or a fixed classification. It prints neither the key nor the response body.

```sh
"$PYTHON_BIN" -B - <<'PYTHON'
from dataclasses import replace
from getpass import getpass
import json
from time import monotonic

from presets.anthropic.adapter import decode_claude
from lanes.api.http_transport import UrllibTransport
from lanes.api.worker_http import AuthorizedHttpRequest, checked_result
from lanes.registration import read_source, source_snapshot
from portico.contracts import Deadline, ProviderFailure, SealedRequest

snapshot = source_snapshot()
definition = json.loads(read_source("presets/anthropic/definition.json"))
binding = snapshot.bindings["claude.generate"]
key = getpass("Anthropic API key: ")
if not key or not all(33 <= ord(char) <= 126 for char in key):
    raise SystemExit("Invalid API key format")
status = 0
for seat in definition["seats"]:
    name, model = seat["id"], seat["upstream_model"]
    body = {"model": model, "max_tokens": 256, "cache_control": {"type": "ephemeral"},
            "messages": [{"role": "user", "content": "Reply with OK."}]}
    if seat["thinking"]:
        body["thinking"] = {"type": "adaptive"}
    if seat.get("fallbacks") is not None:
        body["fallbacks"] = seat["fallbacks"]
    headers = binding.headers_for(name)
    seal = SealedRequest("anthropic-api", binding.method, binding.url, headers,
                         json.dumps(body).encode(), 30, 131072, Deadline(monotonic() + 30))
    signed = replace(seal, headers=(*headers, (binding.auth_header, key)))
    try:
        wire = UrllibTransport().send(AuthorizedHttpRequest(seal, signed, binding.auth_header, (key,)))
        result = checked_result(decode_claude(wire, model), (key,))
        if result.upstream_model is None and result.finish_reason == "stop":
            print(name, "PASS")
            continue
        print(name, "FAIL model_or_finish")
    except ProviderFailure as error:
        print(name, "FAIL", error.status or error.code.value)
    status = 1
raise SystemExit(status)
PYTHON
```

For seats that pass, also verify the planned effort, images, tool round trips and response limits with the configuration under review for approval. In `accounts.anthropic-api.seats` in the configuration template, set verified seats to `{"state": "enabled", "parameters": {}}`. All four start enabled, so change seats on hold to `{"state": "pending-verification", "parameters": {}}`. If all seats are on hold, remove `accounts.anthropic-api` from the configuration. If the response indicates a model switch, review the seat settings first.

## Checks on the target machine

- Portico records only `cyber`, `bio`, `frontier_llm`, `reasoning_extraction` and `general_harms` as refusal categories (`stop_details.category`). It records anything else as `unknown`. More categories may appear.
- Setting `thinking: false` on a seat only omits the `thinking` field. This does not disable thinking. Current models such as Opus 5.5 use adaptive thinking even when the field is absent and return 400 for an explicit request to disable thinking.
- Portico’s chat contract does not carry thinking blocks, so a tool round trip sends the assistant’s `tool_use` back without thinking blocks. Before enabling the seat, verify that the upstream accepts this and the round trip works.
