# Portico naming conventions

Use `<service>-<purpose>[-<scope>][-<environment>]` for key reference names, seat IDs, and lane names.

- **Service** identifies the key issuer. Examples include `openai`, `anthropic`, `github`, `gemini`, `colab`, `jev`, and `opencode-go`.
- **Purpose** describes the intended use, such as `api`, `repo-ops`, `gpu`, or `image`.
- Include **scope** only if the key’s permissions are limited to a specific app or project. Use `example` for a key restricted to the example app. Omit scope for team-wide or account-wide permissions even if only one app uses the key.
- Omit **environment** in production. Elsewhere, append a suffix such as `-dev` or `-staging`.
- Use only lowercase letters, digits, and hyphens. Record team IDs, account IDs, and dates in notes or settings. Keep the name when rotating a key if its purpose stays the same.
- Limit seat IDs used to derive dedicated usernames to 24 characters. This leaves room for the 8-character `portico_` prefix within Linux’s 32-character username limit. The same limit applies to lane IDs shared by multiple seats.
- If the name is too long, use a short, familiar name for the service.

## Scope of the conventions and lane aliases

Only for lanes that support renaming, map default names to new names in `presets.<preset name>.lanes` in the deployment settings.

Use the secret’s name for a seat that reads one secret. Use aliases only when multiple seats share it.
Use the same seat ID in the CLI’s `model`, the catalog, `help.json`, the registry index, and the deployment settings.
For lanes that handle multiple models or hardware types, apply this convention to the lane name. For example, set `model` for `colab-gpu` to a hardware-specific ID such as `colab-t4`. The convention excludes upstream model names, operation names, driver type names, and implementation details such as Python module names.

To name the dedicated user and primary group, replace hyphens in the seat ID with underscores. Use the lane ID if multiple seats share the account. Prefix the result with `_portico_` on macOS or `portico_` on Linux. For example, GitHub uses `_portico_github_repo_ops` and `portico_github_repo_ops`, respectively.
The 24-character seat ID limit does not apply to dedicated tasks without seats.
Standard lane templates assign UIDs in registered lane ID order. When adding or removing presets, check existing and available UIDs. You can specify individual UIDs in `lane_uids` in the JSON passed to `settings template --site`. When updating a deployment, carry over its approved settings.

Use `<label>.<lane name>` for each lane’s launchd label. Keep the UID and primary GID equal.

## Preset names

- For a single provider, use the provider name, such as `github`.
- For a subset of a single provider’s services, use `<provider>_<purpose>`, such as `openai_image`.
- For operations across providers, use the purpose as the name.
- For upstreams that share a communication format, use the format name, such as `openai_compatible`.

Portico imports presets as Python packages, so separate words with underscores, which are valid in Python identifiers.
Lanes and seats have public IDs that you specify in the CLI and deployment settings. Separate words with hyphens as in key reference names.
