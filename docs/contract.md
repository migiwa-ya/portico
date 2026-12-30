# Portico public contract

## Entrance

- HTTP on the fixed loopback address provides `GET /v1/models`, `POST /v1/chat/completions`, and `POST /v1/responses`. Every entrance validates the fixed authority and local Bearer token. It rejects Origin, CONNECT, absolute-form request targets, any query, duplicate authentication headers, duplicate JSON keys, and invalid HTTP framing. [Startup settings](operations.md#startup-settings)
- For chat, pass the same JSON by HTTP POST or on CLI standard input. The chat CLI takes no arguments and connects to the fixed broker. For each request, it writes one JSON line to stdout with `status`, `reply`, `usage`, `finish_reason`, and `error_code`. It exits with 0 on success and 1 on failure. See [tools](#tools) for additional fields.
- `model` is required. An exact public ID match selects an enabled seat. For enabled chat seats available to the caller, deployed `GET /v1/models` lists regular seats and explicit-only seats with non-null `parameters`. Portico accepts explicit-only seats when named explicitly. Unregistered, disabled, or pending seats return `unknown_model` (HTTP 400 or CLI exit 1) with zero authentication lookups and zero upstream requests. The [registered definitions](../presets/) are authoritative for seat state, selection mode, capabilities, public defaults, and limits.
- `messages` accepts system, user, and assistant text or approved typed blocks. Images must use data URIs on seats that allow them. Portico checks the allowed MIME type, strict Base64 encoding, per-image decoded byte limit `image_limit` (4 MiB in the shared deployment template), and file signature matching the MIME type. The `body_limit` applies to the entire HTTP request body, including history and Base64. The entrance does not check data integrity beyond the signature. It rejects fetching local paths and external URLs, unknown input keys, and caller-specified headers, authentication, proxies, destinations, or `baseURL`. The tool role is subject to the [tools](#tools) conditions.
- Assistant history accepts an optional `reasoning_content` string or `null` with or without `tool_calls`. The same request-wide byte limit applies as for the body. Portico discards the value without forwarding it upstream. Specifying it for system, user, or tool returns `invalid_request`.
- You can specify `stream_options.include_usage` as a boolean only with `stream: true`. HTTP returns single-choice JSON or aggregated SSE. Normal SSE sends content deltas, finish reason, requested usage, and `[DONE]` in order. Portico validates the upstream response before release and withholds raw upstream errors and reasoning text.

| Public HTTP failure | Fixed classification |
| --- | --- |
| 400 | `invalid_request`, `unknown_model` |
| 401 | `unauthorized` |
| 413 | `invalid_request` (request body exceeds the limit) |
| 502 | `upstream_failure`, `empty_body_length`, `response_too_large` |
| 503 | `credential_unavailable`, `busy` |
| 504 | `request_timeout` |

## Inputs and limits by seat

For chat, `max_tokens` and `max_completion_tokens` specify the same output token limit. Both accept positive integers. If you specify both, the values must match or Portico returns `invalid_request`. Omit both to use the selected seat’s default. Each seat’s minimum, default, and maximum follow the registered `limits`. Out-of-range values and inputs incompatible with seat capabilities return `invalid_request`.

The selected lane and seat definitions determine support for reasoning settings, sessions, and images. See the [lane contract](../presets/openai_compatible/README.md) for OpenCode Go details.

Deployed HTTP chat gateways on Mac and Linux use the lowest `maximum_seconds` among enabled chat seats available to the caller as the overall request deadline. If the gateway environment sets `PORTICO_TOTAL_TIMEOUT`, the lower of the deployment and environment values applies. Headers and authentication have a separate 2-second limit. Keep `connect_timeout` for receiving headers and the request body within the overall deadline. Single JSON responses and aggregated SSE use the same deadline from the entrance through upstream response validation.

On deployed Mac and Linux gateways, you can set `limits.body_limit` in bytes for the entire HTTP request body. It defaults to 32 MiB (33554432 bytes) and accepts 1–67108864 bytes (64 MiB maximum). The lowest value among enabled chat seats available to the caller applies. The gateway uses `PORTICO_BODY_LIMIT` if set to a lower value. See [Startup settings](operations.md#startup-settings) for broker and standard CLI defaults outside a deployment.

## Success and usage

| Upstream result | HTTP | CLI |
| --- | --- | --- |
| Normal completion | 200, choice includes content and finish reason | exit 0, `status=ok`, `error_code=null` |
| Completed response with empty or missing content and `finish_reason=length` | 200, content `""` and `length`, usage preserved | exit 0, `status=ok`, `reply=""`, `finish_reason="length"`, usage preserved |
| Explicit `empty_body_length` failure on upstream HTTP success, including JSON, SSE with `data:` alone, and SSE with `event: error` | 502, `{"error":{"code":"empty_body_length"}}` | exit 1, `status=error`, `error_code="empty_body_length"`. reply, usage, and finish_reason are null |
| Upstream response exceeds the deployed `response_limit` | 502, `{"error":{"code":"response_too_large"}}` | exit 1, `error_code="response_too_large"` |
| Upstream HTTP 401 or 403. Status takes precedence over explicit codes in the body | 401, `{"error":{"code":"unauthorized"}}` | exit 1, `error_code="unauthorized"` |
| Other upstream non-2xx HTTP status. Status takes precedence over explicit codes in the body | 502, `{"error":{"code":"upstream_failure"}}` | exit 1, `error_code="upstream_failure"` |

Chat Completions and Responses apply the same byte limit while receiving single JSON responses and SSE. If the response exceeds the limit, HTTP returns only a 502 JSON error. It sends no partial SSE chunks or termination events. It withholds the configured limit, actual length, and upstream body.

Portico classifies upstream non-2xx HTTP responses by status. When the shared `request_timeout` applies, the deadline takes precedence. The caller handles resubmission and aggregation per attempt.

Usage counts are nonnegative integers. Input, output, and total counts go in `prompt_tokens`, `completion_tokens`, and `total_tokens`, respectively. Reasoning goes in `completion_tokens_details.reasoning_tokens`. Cache reads and writes go in `prompt_tokens_details.cached_tokens` and `prompt_tokens_details.cache_write_tokens`. Go’s `cost` is the finite nonnegative number from upstream `usage.opencode.list_cost`. Portico omits missing fields, preserves zeros, and never fills in missing totals. Invalid usage produces `upstream_failure`.

With `stream_options.include_usage: true`, HTTP SSE includes usage in a dedicated chunk at the end. The CLI aggregates JSON or SSE into one line. If you did not request usage for SSE, CLI `usage` is null.

Example chat request

```json
{"model":"glm-5.3-flash","messages":[{"role":"user","content":"Hello"}],"max_tokens":512}
```

Example CLI success

```json
{"status":"ok","reply":"Hello","usage":{"completion_tokens":3},"finish_reason":"stop","error_code":null}
```

HTTP failure bodies use the form `{"error":{"code":"unknown_model"}}`. CLI failures use `{"status":"error","reply":null,"usage":null,"finish_reason":null,"error_code":"unknown_model"}`. Deadline expiry takes precedence over result classification. Lack of available slots produces `busy`. An unavailable authentication source produces `credential_unavailable`.

For Chat Completions and Responses, clients must keep both directions of the connection open after sending the body until they receive the response. The broker treats EOF while waiting for a response as a disconnect, even when the client calls `shutdown(SHUT_WR)` only on the sending side. On detecting a disconnect, it cancels the request and discards late results, including for streams. The gateway receipt records `provider_result: "client_disconnected"` and `http: null`.

For Chat Completions and Responses, if an authenticated request’s `Content-Length` exceeds the limit, Portico returns HTTP 413 before reading the body. After sending the response, it closes the sending side, drains the body so the client can finish writing, then closes the connection. It drains at most the declared body length and stops after 10 seconds or at the request deadline, whichever comes first. It drains at most 8 connections concurrently. If all slots are full, it closes the connection immediately after responding. An example body is `{"error":{"code":"invalid_request","message":"Request body is 33554433 bytes and exceeds the 33554432-byte limit"}}`. The gateway’s `portico_gateway_request` receipt records `body_limit_exceeded` as the `reason`. Malformed `Content-Length` returns HTTP 400.

HTTP/1.1 Chat Completions, Responses, and Models accept a single `Expect: 100-continue`. The value is case-insensitive. The entrance returns `100 Continue` after validating authentication and headers and before reading the body. The header curl adds automatically works as is. HTTP/1.0 ignores `Expect`.

If the entrance rejects a request based on authentication, body length, or other headers, it returns the final response without sending `100 Continue`. For an early response on an HTTP/1.1 connection with `Expect`, if no body bytes have reached the socket, it closes without waiting to drain. If the body has started arriving, it drains with a deadline for 401, 413, and 417.

If an HTTP/1.1 request passes other header checks but has an unsupported `Expect` value or multiple `Expect` headers, Portico returns HTTP 417 Expectation Failed with the body
`{"error":{"code":"expectation_failed","message":"Expect value is not supported; only 100-continue is accepted"}}`.
The receipt records `expect_unsupported` as the `reason`.

If an image exceeds the limit, Portico returns HTTP 400 with `error.code: "invalid_request"`. The `error.message` gives the decoded byte count for that image and the limit. An example is `{"error":{"code":"invalid_request","message":"Decoded image is 4194305 bytes and exceeds the 4194304-byte limit for 'image_url'"}}`. Unsupported MIME types, invalid Base64, and mismatched MIME types and signatures also produce fixed messages. The gateway’s `portico_gateway_request` receipt records `image_limit_exceeded`, `image_mime_unsupported`, `image_base64_invalid`, or `image_signature_mismatch` as the `reason`, respectively. These categories are for logging and include no image data or authentication information.

## Typed operations

On Mac and Linux, the Portico CLI accepts a single JSON object containing `operation`, `model`, and `input`. Operation names and enabled seat IDs are case-sensitive. Each lane defines the `input` JSON object. Per-operation byte limits and input constraints apply.

```json
{"operation":"jev.ask","model":"jev-1.14.0","input":{"state":"The door is closed.","questions":{"closed":{"type":"noul","instructions":"Is the door closed?"},"detail":{"type":"score","instructions":"Rate how specific the description is.","criteria":["Vague","Specific"]}}}}
```

Success returns exit 0 and one JSON line. The `operation` and `model` fields contain the public names resolved for the request. The lane validates the `result` and `usage` JSON objects.

```json
{"operation":"jev.ask","model":"jev-1.14.0","result":{"answers":{"closed":{"noul":0.98},"detail":{"score":0.75,"confidence":0.8,"probabilities":{"0":0.25,"1":0.75}}}},"usage":{"input_tokens":278,"output_tokens":24}}
```

`jev.ask` accepts up to 262,144 bytes of compact UTF-8 JSON in `input`, 1–32 questions, 2–255 options per choice question, and 2–10 levels per score question. The worker adds a long-context header if the UTF-8 size of `state` plus the JSON size of the largest question exceeds 32,768 bytes or if that state size plus the JSON size of all questions exceeds 65,536 bytes. The `usage.input_tokens` limit is 65,536 for standard context and 262,144 for long context. Both cap `usage.output_tokens` at 65,536. Portico validates and publishes score `probabilities` when the upstream returns them with `legend`. [Jev details](../presets/jev/README.md)

Failure returns exit 1 and the common CLI error envelope. Unknown operations, invalid structures, and oversized inputs produce `invalid_request`. Seats that do not support the operation and disabled, unregistered, or pending seats produce `unknown_model`. Authentication rejection produces `unauthorized`, unavailable deployment data or keys produce `credential_unavailable`, and expired deadlines produce `request_timeout`. Invalid upstream results and reflection produce `upstream_failure`. If the upstream response exceeds the deployed `response_limit`, reads return `response_too_large` and writes return `outcome_unknown`. For Jev, upstream 400 and 422 produce `invalid_request`, while 429 and 529 produce `upstream_failure`. Portico withholds the upstream body. Specifying a typed operation seat in HTTP chat returns `unknown_model`. `/v1/models` returns only chat seats.

Use CLI `portico.list` to find deployed seats and public operations and `portico.help` to check each operation’s inputs and outputs. Send both to the reserved seat `portico`. The registry index’s `definition` points to the seat and operation definitions. [CLI query contract](discovery.md) [Index](../presets/)

In addition to the common codes above, the GitHub lane returns the following fixed CLI codes. For writes, communication failure, timeout, or response parsing failure after sending produces `outcome_unknown`. The same code applies if an IPC response is lost after operation assignment and Portico cannot determine whether the write ran. If a length check during or after receipt detects that the response exceeds the byte limit, writes return `outcome_unknown` and reads return `response_too_large`.

| Code | Condition |
| --- | --- |
| `not_found_or_forbidden` | Upstream 403 or 404. Both map to the same code |
| `invalid_state` | Upstream 409 or 422, or a pre-update check found the target outside the scope of the operation or seat |
| `rate_limited` | Upstream 403 or 429 with `x-ratelimit-remaining: 0` or `retry-after` |
| `outcome_unknown` | Portico cannot confirm the write outcome. Read the current state again before retrying |

Upstream 401 produces `unauthorized`. Redirects and 5xx produce `upstream_failure`. Timeouts on read operations produce `request_timeout`.

## Tools

| Field | Wire format |
| --- | --- |
| `tools` | OpenAI Chat Completions `type: "function"`. Unique function name and optional description, parameters, and strict. Maximum 32 per request. JSON Schema is data in the request body. |
| `tool_choice` | With tools, use `auto`, `none`, `required`, or `{"type":"function","function":{"name":"declared_function_name"}}`. Omit to use the upstream default. |
| History | Send assistant `tool_calls` immediately followed by `{"role":"tool","tool_call_id":"…","content":"…"}` for each ID. Include all results for parallel calls. Portico also forwards `tools: []` that Pi adds to history after disabling tools. |
| HTTP JSON | `choices[0].message.tool_calls` contains IDs, function names, and argument strings representing JSON objects. The finish reason is `choices[0].finish_reason: "tool_calls"`. Empty content yields `content: null`. |
| HTTP SSE | Seats supporting upstream streaming send `stream: true`. Other seats, including Gemini, use a single upstream response on both platforms. Portico buffers through termination within existing deadlines and size limits and joins arguments by `index`. It checks finish and `[DONE]`, IDs, function names, and JSON arguments. It returns complete `delta.tool_calls`, finish, optional usage, and `[DONE]`. |
| CLI | The one-line success envelope adds `tool_calls`. Empty content yields `reply: ""`. |

SSE tool fragments require `index`. Continuation chunks may omit previously supplied IDs, types, function names, and similar fields. Portico rejects explicit `null` in any tool fragment field. It verifies that function names and arguments are strings when supplied. As each fragment arrives, it enforces the public output budget on the cumulative UTF-8 bytes of IDs, function names, and arguments across all calls. Repeated IDs add no bytes. Portico rejects an invalid `finish_reason` at the event where it detects it.

Clients such as Pi execute functions and send results. Portico’s fixed routes still determine upstream URLs, authentication, headers, and proxies. Caller-supplied tools and schemas do not affect routing. Credential reflection checks cover raw arguments after joining fragments and every JSON-decoded key and string value. Portico withholds reasoning text.

- See `capabilities.tools: true` in the [registered definitions](../presets/) for enabled seats that accept tools. Even an enabled seat with `capabilities.tools` set to false returns `invalid_request` (HTTP 400) with zero authentication lookups and zero upstream requests.

## Claude API

- All 4 seats start in state `enabled` with `regular` selection. [Seat definitions](../presets/anthropic/definition.json)
- Put system messages at the start of the conversation. Later system messages, empty messages, unsupported effort, and `tool_choice` values other than `auto` or `none` produce `invalid_request`. Assistant messages with tool calls may omit content. Portico fetches a single JSON response upstream.
- In successful responses, `model` is the public seat ID. Portico returns `upstream_model` only when the actual response model differs from the seat’s configured upstream model. It appears at the top level of Chat Completions JSON and every SSE chunk, inside the response object for Responses events, and in the success JSON line for CLI chat.
- `end_turn` and `stop_sequence` map to `stop`, `tool_use` to `tool_calls`, and `max_tokens` to `length`. Chat usage maps cache reads and creation to the existing `cached_tokens` and `cache_write_tokens`. Responses usage is `null` because the required breakdown is incomplete. Portico discards thinking blocks.
- `refusal`, `pause_turn`, unknown or missing stop reasons, unknown response blocks, and malformed JSON produce `upstream_failure`. Portico withholds refusal explanations and upstream error bodies. In single JSON responses, error types `authentication_error` and `permission_error` produce `unauthorized`. Other types produce `upstream_failure`. HTTP 429 and 529 also use the common `upstream_failure`.

## Gemini

- Flash `gemini-3.8-flash` and Pro `gemini-pro-latest` are regular seats in the model list and Pi choices. Only regular seats qualify for ordinary defaults, batches, and fallback. Portico never automatically upgrades to Pro if Flash is disabled or fails. Both seats have upstream limits of 1,048,576 input tokens and 65,536 output tokens. For Portico’s public output default and limit, see `limits.output_default` and `limits.output_max` in the [Gemini definition](../presets/gemini/definition.json). The [startup byte limits](operations.md#startup-settings) apply to input.
- Portico groups leading system parts in `systemInstruction.parts` and maps the remaining conversation turns in order to `user` and `model`. It maps PNG, JPEG, MP4, WAV, and MP3 to `mime_type` and `data` in `inline_data`. Before authentication or transmission, it rejects unsupported MIME types, tools and subsequent tool history, effort, and session. It sets `generationConfig.maxOutputTokens` and omits the candidate count and thinking settings. Public SSE aggregates a single response without using the upstream streaming operation.
- Portico concatenates public text from a single candidate. With content, STOP and MAX_TOKENS map to `stop` and `length`, respectively. MAX_TOKENS with explicitly empty text succeeds with `length`. Portico omits thoughts and signatures. A safety refusal with a missing candidate, a candidate ending for safety reasons, reaching the limit with missing text, thinking alone, empty or multiple candidates, malformed structures, and invalid usage produce `upstream_failure`. HTTP 400 and 404 produce fixed failures. Timeouts produce `request_timeout`.
- Usage includes prompt, candidate, and total counts and thought and cache breakdowns. Portico omits missing values, preserves zeros, and uses the upstream total unchanged. It maps `usageMetadata.promptTokenCount` to `usage.prompt_tokens`. If `promptTokensDetails` includes a breakdown, `usage.prompt_tokens_details.modality_tokens` contains the applicable counts for `TEXT`, `IMAGE`, `VIDEO`, `AUDIO`, and `DOCUMENT`.

### Video and audio input

Put the following parts in the `content` array of a user message for `/v1/chat/completions`. If an MP4 has an audio track, pass the entire file including video and audio. Replace the example Base64 placeholders with the actual file contents. [Gemini help.json](../presets/gemini/help.json)

```json
{"type":"file","file":{"filename":"clip.mp4","file_data":"data:video/mp4;base64,BASE64_MP4"}}
```

```json
{"type":"input_audio","input_audio":{"data":"BASE64_AUDIO","format":"wav"}}
```

`filename` is optional. Set `input_audio.format` to `wav` (`audio/wav`) or `mp3` (`audio/mpeg`). Use standard Base64 with required padding and no line breaks. After decoding, Portico checks MP4 for `ftyp`, WAV for `RIFF…WAVE`, and MP3 for `ID3` or frame sync bits.

Each video or audio part has a decoded limit of **16 MiB (16,777,216 bytes)**. The HTTP body also has a separate `body_limit` covering Base64, text, and history together. A 16 MiB file takes about 21.33 MiB in Base64. The default Mac body limit is 32 MiB. Media and image limits are independent. The upstream also limits inline data across the entire request, so combined media or history can trigger upstream rejection even within Portico’s limits.

Media rejection returns HTTP 400 with `error.code: "invalid_request"`. HTTP and CLI `error_details` include zero-based `message_index` and `part_index`, plus `part_type` and `reason`. Possible reasons are `media_limit_exceeded`, `media_signature_mismatch`, `media_base64_invalid`, `media_format_unsupported`, `media_part_invalid`, `part_type_unsupported`, and `media_in_image_url`. Exceeding the limit adds `decoded_bytes` and `limit_bytes`. On seats without video or audio support, `file` and `input_audio` produce `part_type_unsupported`. A video or audio data URL in `image_url` produces `media_in_image_url`.

### Fixed failure for safety refusals and missing candidates

A verified safety refusal always produces `upstream_failure`, even with no candidates. Missing candidates without explicit refusal produce the same failure. Neither case maps to success with empty content and `length`.

- For HTTP requests for either JSON or aggregated SSE, Portico returns only HTTP 502 and JSON `{"error":{"code":"upstream_failure"}}`. It sends no partial SSE chunks or `[DONE]`.
- The CLI returns exit 1, `status: "error"`, and `error_code: "upstream_failure"`. The `reply`, `usage`, and `finish_reason` fields are null.

See [Running components](operations.md#running-components) for entrances that support this contract.

## Sessions on typed-operation seats

Use the CLI JSON envelope with a defined session seat as `model`. Creating
or using a session requires an enabled seat that permits creation. Status,
list and delete also accept disabled and pending-verification seats. A session
belongs to the verified caller UID and the deployment's stable subject ID,
within one seat. Supply the public `session_id` returned at creation. An
unknown ID, an ID on another seat or a session owned by another subject all
return `not_found_or_forbidden`.

| Operation | Input | Result |
| --- | --- | --- |
| `session.create` | `client_request_id` (UUID), optional `max_age_s` and `idle_timeout_s` | `session_id`, `state`, `created_at`, `expires_at`, `idle_expires_at` |
| `session.status` | `session_id` | Creation summary plus `last_active_at`, `reason`, `runtime_seconds` and `estimated_compute_units` |
| `session.list` | Optional `cursor` and `limit` (default 20, maximum 50) | `items` (creation summaries in creation order) and `next_cursor` (opaque string or null) |
| `session.delete` | `session_id` | `session_id` and the current deletion `state` |

For example:

```json
{"operation":"session.create","model":"session-seat","input":{"client_request_id":"eeeeeeee-0000-4000-8000-000000000006"}}
```

Common operations return `usage: {}`. Timestamps are UTC ISO 8601 strings.
The idle and last-active timestamps are null until the session becomes ready.
The runtime estimate starts at creation admission and stops when the final
outcome is confirmed. Estimated compute units use the configured hourly rate
or are null if that seat has no rate.

Timeouts are positive integer seconds and default to the seat's limits.
An omitted idle timeout is capped at the effective maximum age. An explicit
idle timeout must also be at most that age. Maximum age starts at creation
admission. The idle clock starts when the resource is ready and advances to
the admission time of each successful session-use operation. Status, listing
and maintenance leave the idle clock unchanged. The deployment shares its
`accounts.<lane>.sessions.max_active` limit across all seats. This setting
accepts integers from 1 to 8 and defaults to 1. For named callers,
`callers.<name>.sessions.max_active` also limits each UID across seats
(1 to 8, default 2). A new create returns `busy` at either limit. Sessions in `creating`, `ready`, `reconciling` and `deleting`
all count toward it. Lane admission contention can also return `busy`.
Running multiple Colab sessions can increase compute-unit (CU) consumption.

Retry creation with the same UUID, seat and effective timeout values to get the
existing record even when the session limit is reached. Changing the effective values for an existing key returns
`invalid_state`. A temporary `outcome_unknown` means the outcome can be tracked
with that same key. Session states are `creating`, `ready`, `reconciling`,
`deleting`, `deleted` and `failed`.

While a session is `reconciling`, status reports one of these reasons.

| Reason | Meaning |
| --- | --- |
| `waiting_for_capacity` | Colab GPU creation was rejected for lack of capacity and maintenance will retry. |
| `outcome_unknown` | The create reply was inconclusive and maintenance has yet to check upstream. |
| `upstream_pending` | A replay was inconclusive or maintenance has confirmed absence only once. |
| `reconcile_failed` | Maintenance could not determine upstream state, for example after a transport error, rate limit or invalid response. |

The seat policy `accounts.<lane>.sessions.seats.<seat>.reconcile_timeout_s`
accepts an integer from 60 to 3600 and defaults to 300 seconds from creation
admission, or from the start of a fresh capacity retry whose outcome is uncertain. The ledger records the policy at admission. At the deadline,
maintenance stops replaying creation, moves the session to `deleting` with
reason `reconcile_timeout`, and removes the upstream resource if it finds one.
After two consecutive observations of absence, the record becomes `failed`
with the same reason and releases its active slot. Status includes
`reconcile_expires_at` and `next_check_at` during uncertain creation reconciliation
and its timeout cleanup. Both use UTC ISO 8601. `next_check_at` is null until maintenance schedules
a check and indicates when the next check is due on a sweep. Status reads the
ledger in those states.

Wait and check status with the original session ID. A resource found before
the deadline can become `ready`. A replay rejected for lack of GPU capacity
can enter the capacity wait. For `failed` with `create_rejected`, check that the seat
is eligible before trying again. Two consecutive upstream absences during
ordinary reconciliation lead to `failed` with `create_unconfirmed`.
After `create_unconfirmed` or completed timeout cleanup, use a new UUID if
you still need a session.

Deletion becomes final after the session resource's absence is confirmed. An explicit
attempt whose cleanup could not be confirmed returns `cleanup_unconfirmed`.
If the deletion reply is lost and absence remains unconfirmed, the error is
`outcome_unknown`. Subsequent delete calls return `deleting` or `deleted` while maintenance
continues reconciliation. Deleted and failed records stay available for 30 days
after their outcome is confirmed. List cursors are scoped to the authenticated subject, UID and seat
and may expire when their record is pruned. An unavailable or damaged session
ledger produces `session_ledger_unavailable`.

## Colab

Colab is a CLI typed-operation lane. Use `colab-cpu`, `colab-t4`,
`colab-l4` or `colab-a100` as the seat and the corresponding `session.create`,
`session.status`, `session.list` and `session.delete` operations.
Each seat selects a fixed runtime spec and starts in `pending-verification`.
An ineligible spec returns `invalid_state`. When Colab rejects GPU creation for
lack of capacity, `session.create` can return a successful summary with
`state: reconciling`. Use its `session_id` with `session.status` and wait for
`ready`. While the reason is `waiting_for_capacity`, status includes
`capacity_wait_expires_at`, `next_check_at` (both UTC ISO 8601), and
`create_attempts` (the number of distinct create attempts started).
The session occupies an active slot. Call `session.delete` to cancel the wait
and have maintenance confirm upstream absence.
Maintenance uses a separate Colab worker while checking or retrying a session,
so other sessions can still serve requests. For a row currently being maintained,
`session.status` returns the current ledger state without checking upstream.
Other operations on that row, such as use or delete, can return `busy`.
Retry those operations after a short wait. For
`colab.exec`, `busy` also means the available request time became too short
for `timeout_s` before the user's code was sent. The value is still subject to
the operation and request time limits, which return `invalid_request` when exceeded.

The seat policy `capacity_wait_s` accepts integers from 0 to 3600 and defaults
to 1800 seconds (30 minutes) from the first capacity rejection, subject to the
session's maximum age. Maintenance retries on the 60-second sweep as its
request budget permits. A fresh attempt keeps the same session ID and uses a
new upstream request ID. If its outcome is uncertain, reconciliation reuses
that attempt's request ID. After the wait expires and upstream absence is
confirmed, status reports `failed` with reason `capacity_unavailable`, meaning
capacity could not be obtained within the wait. With `capacity_wait_s: 0`, the
first capacity rejection returns the `capacity_unavailable` error immediately.
If creation returns `outcome_unknown`, use the original UUID to look up the
same session.

Colab can reclaim a runtime after about 20 minutes without kernel execution.
On the 60-second sweep, the lane sends a lightweight kernel keep-alive to a
due `ready` session that is within both `max_age_s` and `idle_timeout_s`.
The seat policy `keepalive_interval_s` defaults to 300 seconds and accepts
integer values from 60 to 900, or 0 to disable these sweep probes. When a
session first becomes `ready`, its kernel still needs to run a lightweight
probe. With keep-alive enabled, the next sweep treats that probe as due.
Subsequent keep-alives are due after the configured interval from the latest
confirmed kernel execution. Rate-limited probes are deferred to a later sweep.
Probes leave the Portico idle clock unchanged.

Before the first mutating operation on an unconfirmed kernel, Portico runs a
side-effect-free probe and records its success. The first `colab.exec`,
`colab.job.start`, or `colab.upload` may therefore take longer. The probe and
operation share the request deadline. If warm-up fails, Portico returns
`upstream_failure` with `error_details.stage: kernel_warmup` and
`error_details.retryable: true`. The caller can resend the operation because
Portico has yet to send the user code.
During long jobs, keep polling with `colab.job.status` within `idle_timeout_s`.
`session.status` leaves that idle clock unchanged.

When Portico confirms upstream absence for a `ready` Colab session,
`session.status` shows `deleting` during cleanup and then `deleted` with
reason `upstream_reclaimed`. A completed caller deletion has reason `deleted`.

All five operations below require the public `session_id` and return empty
`usage`. Successful use of a live session advances its idle clock.

| Operation | Additional input | Result |
| --- | --- | --- |
| `colab.exec` | `code` (UTF-8, up to 16 KiB), optional `timeout_s` (default 30, range 1–120 seconds within the assignment and session lifetime) | `state` (`ok` or `failed`), `stdout`, `stderr`, `truncated`. Each stream is limited to 8 KiB. A Python exception is returned as `failed`. |
| `colab.job.start` | `client_request_id` (UUID), `script_path` (existing `.py`), optional `args` (up to 32 strings, 4 KiB UTF-8 total) | `job_id`, `state: "running"`. Repeating the UUID resolves to the same job. Starting a different job while one is running returns `busy`. |
| `colab.job.status` | `job_id`, optional `log_offset` (byte offset, default 0) | `state` (`running`, `exited` or `lost`), `exit_code` (null until exit), `log_base64` (up to 16 KiB), `next_offset`, `eof`, `log_truncated`, `lost_reason`. The retained log holds at most 64 MiB. |
| `colab.upload` | `path`, `transfer_id` (UUID), `index` (starts at 1), `final` (boolean), `data_base64` (canonical Base64, up to 8 MiB decoded) | `next_index`, `bytes_received`, `complete`. The destination appears after final verification. Files can be up to 256 MiB. |
| `colab.download` | `path`, `offset` (byte offset), `length` (1 byte to 8 MiB) | `data_base64`, `next_offset`, `total_bytes`, `eof`. Files can be up to 1 GiB. An offset at EOF can return empty data. |

The public file paths are relative to Jupyter's root and limited to `content/`.
A path is at most 256 UTF-8 bytes. Empty elements, `.`, `..`, backslashes,
control characters, `%`, `?`, `#` and the reserved subtree `content/.portico`
are rejected. Each download path segment is encoded once. Download responses
must honor the requested range.

The destination's parent directory must already exist when the final upload
chunk is sent. If it is missing, `colab.upload` returns `invalid_state`.
Use `colab.exec` to create the directory before sending the final chunk.
Out-of-order or missing upload parts and integrity mismatches return
`invalid_state`. When a chunk returns `outcome_unknown`, start again at index
1 with a new transfer UUID. An execution whose result is unknown may have
run on the kernel. Check the session or job before submitting more work.
The Colab MCP server limits the rate of `execute_code` calls. Space out
`colab.exec` calls and wait a few seconds before retrying `rate_limited`.
The worker can retry a rejected call up to three times within the request
deadline. The worker uses an upstream retry delay when provided and otherwise
waits 2, 4 and 8 seconds. For a rate-limited upload, retry the same chunk with
the same transfer ID, index and data. The first chunk prepares the transfer
and the final chunk verifies and publishes it. Intermediate chunks use the
Jupyter proxy.

`colab.job.status` reads state and log bytes through the Jupyter proxy.
Leave at least three seconds between polling calls. A launched job publishes
state atomically, refreshes it every five seconds and records its exit code
when it finishes. If the heartbeat is at least 30 seconds old when the
worker requests state, it checks a cached diagnosis or makes at most one
diagnostic `execute_code` call. A runner verified alive on the same boot is
reported as `running`. The status is `lost` if the runner is confirmed gone,
the runtime is unavailable, or the diagnostic cannot establish liveness.
`lost_reason` is null for `running` and `exited`.

| `lost_reason` | Meaning and action |
| --- | --- |
| `runtime_restarted` | The boot ID changed. Restore the inputs and start a new job. |
| `oom_killed` | The runner is gone and its cgroup recorded an additional OOM kill. Reduce memory use, then start a new job. The counter is shared by processes in the cgroup. |
| `runner_terminated` | The runner is gone and the available evidence does not identify an OOM kill. Inspect the log before starting a new job. |
| `runtime_unavailable` | The diagnostic could not reach the runtime or its kernel. Check `session.status` and create a new session if the old one is gone. |
| `unknown` | The diagnostic could not determine whether the runner is alive, for example due to missing evidence, a timeout or rate limiting. Poll again after a short wait, especially if Colab is rate limiting. |

If the worker cannot connect and confirms upstream absence, `colab.job.status`
returns `lost` with `lost_reason: runtime_unavailable`, empty `log_base64`,
the requested `next_offset`, and `eof: true`. This also applies after the ledger
records the reclamation. If absence cannot be confirmed, the operation returns
the connection or read error with its available `error_details`. Confirmed
absence is represented as `runtime: absent` in Colab error details. Boot IDs,
PIDs and OOM counters are kept in the runtime. Confirmed restart and runner termination diagnoses are saved
alongside the job.

### Colab error details

Colab operations and upstream session calls can attach `error_details` to
`upstream_failure`, `outcome_unknown`, `request_timeout` and `rate_limited`.
The operation contract allows only its declared scalar fields and values.
The JSON details object is limited to 512 bytes. It never includes upstream
messages, paths or credentials. An existing `invalid_request` contract
continues to use its declared `field` and `reason` values.

| Field | Allowed values and action |
| --- | --- |
| `stage` | `mcp_initialize`, `connection`, `runtime_management`, `kernel_session_list`, `kernel_session_create`, `execute_code`, `kernel_helper`, `proxy_get`, `proxy_put`, `result_validation`, `worker_exchange`. Use it to locate the failed step. |
| `kind` | `http_error`, `tool_failure`, `unexpected_result`, `timeout`, `rate_limited`, `runtime_unavailable`, `transport_error`, `reflection`, `limit`. For `rate_limited` and transient failures, wait before retrying if `retryable` is true. If a result is rejected repeatedly, report the fixed details. |
| `http_status` | HTTP status from 100 through 599, omitted when unavailable. An MCP tool rejection can have HTTP status 200. |
| `retryable` | Boolean. `true` means the lane considers it safe to repeat the same request, with the same IDs, after waiting. `false` means first check the session, job or destination before retrying. |
| `runtime` | `present`, `absent`, or `unknown`. Check `session.status` if the runtime is unavailable. Recreate the session if the runtime is absent. |

If the first `colab.exec` after the session becomes `ready` fails with
`kernel_session_list` or `kernel_session_create` and `retryable: true`, wait a
few seconds and send the same request again. The worker reached only kernel
session discovery or creation. It can retry those tool failures after 2, 4,
and 8 seconds when the request deadline permits.

Upload JSON input and download JSON output each allow 11,188,908 bytes.
Other Colab operation inputs and outputs allow 96 KiB. The installed CLI
accepts typed JSON up to 16 MiB by default. The worker reads up to 128 KiB per
MCP response. Stricter per-operation deployment limits apply to worker
responses and results.
