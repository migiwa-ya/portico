# Find Portico seats and operations with the CLI

First call `portico.list` to find candidates. Then use `portico.help` to check an operation’s inputs and published constraints. On Mac and Linux, run the deployed `"$PORTICO_ROOT/portico"` without arguments and pass one JSON object at a time on standard input as shown below. Use `portico` as the query seat ID.

```json
{"operation":"portico.list","model":"portico","input":{}}
{"operation":"portico.help","model":"portico","input":{"operation":"github.repo.get","model":"github-repo-ops"}}
```

On success, the CLI exits with code 0 and returns one line of JSON containing `operation`, `model`, `result`, and `usage`. The `usage` field is an empty object.

| Query | `result` |
| --- | --- |
| `portico.list` | Lists seats in ID order in `seats`. Each entry has `id`, `state`, `lane`, `shape`, and `operations`. The `operations` field maps operation names to one-line descriptions. |
| `portico.help` | Returns `operation` and a `lanes` map from lane IDs to operation descriptions. Omit the inner `input.model` to get candidate seat IDs in `models`. Specify it to get the selected `model` and that seat’s `parameters` and `settings`. |

The list covers lanes deployed in `lane-runtime.json` that match the caller’s effective UID. Seat states are `enabled` and `pending-verification`. You can check what pending seats do. Each operation’s activation conditions apply at execution time. In the public release, `shape` is `chat`, `op`, or `session`. The operation `chat.generate` refers to HTTP `POST /v1/chat/completions`.

Each operation description includes `summary`, `input`, `result`, `examples`, `transport`, `allowed`, and `errors`. Typed operations also return `input_limit_bytes`. The `transport` field identifies the CLI or HTTP target. The `allowed` field exposes tables from the validation code, such as GitHub input keys. Replace the test values in input and output examples with values for your seat and resources.

The keys in `errors` are error codes. Object values describe `error_details` fields, required keys, or fixed examples for IPC failures. Each entry in `fields` has a type and any applicable constraints, such as enumerated values, integer ranges, or regular expressions. A value of `null` means the code has no defined details.

| `error_code` for exit code 1 | Condition |
| --- | --- |
| `invalid_request` | The input structure is invalid, the operation name is unregistered or internal only, or the specified visible seat does not offer the requested operation. |
| `unknown_model` | The outer seat ID differs from `portico` or the inner seat ID is absent from the current list. |
| `credential_unavailable` | The CLI cannot read the deployment settings or the target lane’s help files. |
| `response_too_large` | The successful JSON response exceeds 64 KiB in UTF-8, including the trailing newline. |

If no seat matches a known operation and you omit `input.model`, both `models` and `lanes` are empty. See the [HTTP contract](contract.md#entrance) for the public contract of `GET /v1/models`.

## Registering a lane

Put `help.json` in the same directory as the registry index’s `definition`. For OpenCode Go and the OpenAI API, place a file beside each respective definition. List all and only the registered public operations. For Colab, omit worker-only operations and include public `session.*` and `colab.*` operations.

| Key | Format |
| --- | --- |
| `schema_version` | The integer `1`. |
| `operations` | An object keyed by public operation name. Each value follows the next table. |
| `public_parameters` | Optional array of top-level seat parameter keys safe to return. Defaults to empty. |
| `public_settings` | Optional array of dot-separated relative paths to leaf values in the deployment settings that are safe to return. The `$model` segment represents the selected seat ID. Defaults to empty. |

| Operation description key | Format |
| --- | --- |
| `summary` | One-line operation description. |
| `input` | One object per key, each with `description`, `type`, and `required`. Specify applicable limits with fields such as `max_bytes`, `max_length`, `max_items`, `minimum`, and `maximum`. The GitHub validation table supplies `required` for keys it manages. |
| `result` | A map of the main result keys to their meanings. |
| `examples` | An array of at least one input object. For HTTP, use request bodies. |
| `errors` | Optional array of possible error codes beyond common errors and the detailed contracts in the code. |

Only allowlist values safe to publish. Each `public_settings` leaf must point to a single string, number, or boolean. Pre-install review checks the relevant files against the deployment manifest, including hashes and modes. When adding or changing public operations, test the input examples, required keys, consistency with validation tables, and the 64 KiB response limit.
