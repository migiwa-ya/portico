# Use Portico from opencode

On Mac, follow [Run the entrance continuously (LaunchAgent)](../../setup/mac/README.md#keep-the-entrance-running-with-a-launchagent) to start the gateway as the entrance user.
Pass the same user token when starting opencode.

```sh
PORTICO_LOCAL_TOKEN="$(cat "$HOME/.config/portico/local-token")" opencode
```

On Linux, [run the entrance continuously](../../setup/linux/README.md#keep-the-entrance-running-as-a-systemd-user-service) and complete the [acceptance checks](../../setup/linux/README.md#post-install-acceptance).
Use the same configuration generator and set the destination to `http://127.0.0.1:<PORTICO_PORT>/v1`.
Supply the local token at runtime from the protected file above. Never give opencode an upstream API key.

Generate the configuration JSON at the root of the checkout.

```sh
PORTICO_PORT=18765
python3 -B -m clients.opencode.configure_models --port "$PORTICO_PORT"
```

`--port` defaults to 18765. Use a checkout with the same registration definitions as the deployed gateway.
The generator lists enabled regular chat seats. Deployed `GET /v1/models` can also list enabled explicit-only chat seats with non-null `parameters`. The generator reads source definitions, so keep only seats allowed in your deployment.
The generator includes context limits only where known.

For an existing `opencode.json`, add only `provider.portico` from the generated JSON.
Replace any existing definition of that name with the generated one. For a new configuration, you can use the entire output.
Leave `apiKey` set to `{env:PORTICO_LOCAL_TOKEN}`. Keep the token value and API keys for providers other than Portico
out of opencode’s configuration and authentication store.

Under the public chat contract, Portico validates the upstream response before returning aggregated SSE. For tools and images,
choose seats with the corresponding support enabled in the generated configuration. Send images as data URIs with allowed MIME types.
The shared deployment template limits each decoded image to 4 MiB. By default, the deployed gateway limits the entire chat request body to 32 MiB, including conversation history and Base64 data for earlier images. Administrators can set the body limit with `limits.body_limit`. For example, resizing a JPEG to 512 px on its longest side can bring it down to around 20 KB, depending on content and quality settings.
[Portico public contract](../../docs/contract.md)

## Limits and checks

- The generator emits `limit` only for seats with known context and output limits because opencode requires both. If the context limit is unknown, opencode uses its defaults.

With opencode 2.4.5, check `max_completion_tokens`, `stream_options`, `strict` for tools and the empty `reasoning_content` sent when continuing a DeepSeek tool call. The entrance discards `reasoning_content`.
