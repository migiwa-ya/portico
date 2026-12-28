# Use Portico from Codex CLI

Point Codex CLI at Portico’s loopback HTTP endpoint. Keep upstream API keys out of this entrance client.
Start the gateway as described in the [Linux acceptance checks](../../setup/linux/README.md#post-install-acceptance) or [Mac acceptance checks](../../setup/mac/README.md#post-install-acceptance).
Supply the same `PORTICO_LOCAL_TOKEN` at runtime from the entrance user’s protected file.
Keep the value out of configuration files. Check `portico.list` for seats available to your UID first. The generator checks only the model ID syntax.

```sh
PORTICO_PORT=18765
python3 -B -m clients.codex.configure_provider --port "$PORTICO_PORT" --model gpt-6.3-astra
```

Merge the top-level `model` and `model_provider` and the `[model_providers.portico]` section from the output into your existing Codex configuration.
The generator leaves existing files unchanged. `--port` defaults to 18765. Set `model` to a public Portico seat ID.
The default seat is `gpt-6.3-astra`.
Use `--model` to select another enabled chat seat.

```toml
model = "gpt-6.3-astra"
model_provider = "portico"

[model_providers.portico]
name = "Portico"
base_url = "http://127.0.0.1:18765/v1"
env_key = "PORTICO_LOCAL_TOKEN"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
```

End the base URL at `/v1`. Codex appends `/responses`.
`env_key` names the environment variable that supplies the local entrance token for HTTP Bearer authentication.
We checked the formats of `base_url`, `env_key` and `wire_api` against the [official Codex configuration reference](https://developers.openai.com/codex/config-reference/).
Portico’s Responses endpoint returns aggregated events after validation.
After deployment, verify request fields, tools and SSE with your actual CLI version. Unsupported extensions produce fixed errors. This example alone cannot guarantee compatibility.

Keep the entrance token out of logs and history. After configuration, test with approved input in a dedicated configuration directory free of upstream credentials. Live requests may incur charges.

```sh
PORTICO_LOCAL_TOKEN="$(cat "$HOME/.config/portico/local-token")" codex exec 'Reply with OK.'
```
