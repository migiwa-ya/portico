# Use Portico from Pi

Check the entrance on [Linux](../../setup/linux/README.md#post-install-acceptance) or [Mac](../../setup/mac/README.md#post-install-acceptance). Set `PYTHON_BIN` to the approved launcher and run the following from the root of a checkout that matches your deployment.

```sh
PORTICO_PORT=18765
"$PYTHON_BIN" -B -m clients.pi.configure_models --port "$PORTICO_PORT"
```

Match the port to the entrance. Merge `providers.portico` from the output into `models.json` in your dedicated Pi directory. The generator reads source definitions. Use `portico.list` to check which enabled seats you can access and keep only those you plan to use. Leave `apiKey` set to `$PORTICO_LOCAL_TOKEN`. Keep upstream credentials out of this directory.

This example uses Pi v0.85.1. Set `PI_CODING_AGENT_DIR` to the dedicated directory above and export it. Put the reviewed `pi` executable on PATH. Run it only with approved test input. It may send requests upstream and incur charges.

```sh
PORTICO_LOCAL_TOKEN="$(cat "$HOME/.config/portico/local-token")" \
  pi --offline --no-approve --no-extensions --no-skills --no-prompt-templates \
  --no-context-files --no-session --no-tools --provider portico --model gemini-3.8-flash \
  --mode json -p 'Reply with OK.' </dev/null
```

Check the final response. Substitute a seat you have permission to use. See also [package review, dedicated directory setup and retries](../../docs/operations.md#pi-v0851-installation-and-connectivity-checks).
