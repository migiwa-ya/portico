# Portico operations

## External calls

External CI systems, wrappers, and application checks may call only the following entrances at the deployment root. Paths inside the deployed `python/` directory can change without notice. Set `PORTICO_ROOT` to the actual deployment directory, for example `/Library/Portico` on Mac or `/usr/local/lib/portico-main` on Linux.

- Run `"$PORTICO_ROOT/portico"` without arguments to process one JSON request from standard input and return the result on standard output. It starts no persistent service.
- Run `"$PORTICO_ROOT/portico-gateway"` without arguments to start the persistent gateway. Register only this path on both Mac and Linux.
- Check each preset’s deployment instructions for other dedicated entrances.

For administration and acceptance, follow the platform guide for that release. Run setup modules from the trusted source. On Linux each caller runs the deployed `gateway_agent.py` and `postinstall_check.py` in the [entrance procedure](../setup/linux/README.md#keep-the-entrance-running-as-a-systemd-user-service).

## Choosing presets

The public release includes [seven presets](../README.md#presets) and the `file` secret source. On both Mac and Linux, `settings template` defaults to `--source file`. Register presets separately from selecting lanes for deployment. To include the image lane, add `--with-openai-image`.

A seat marked `enabled` may still require provider access. Before deployment, check your plan, pinned API versions and beta headers, model availability and current rates. Displayed costs are estimates.

Always include `presets` at the top level of deployment settings. Each key names a directory directly under [presets/](../presets/) that contains `preset.json`. These names differ from seat IDs and lane names. Keep underscores intact. Normally, set the value to `{}`. For example, select Go and Jev as follows.

```json
{"presets": {"openai_compatible": {}, "jev": {}}}
```

This enables the specified presets. The bundle also includes declaration files for unselected presets. Keep at least one lane in `accounts`. Each lane must belong to a selected preset. To deploy only OpenAI chat, keep `openai_compatible` in `presets` and only `openai-api` in `accounts`. Remove unused dedicated sections, destinations, and caller grants. Build reports enabled lanes in selected presets that lack accounts on standard error. Their seats are unavailable in requests, model lists, and help. Explicit grants for absent seats fail review. Portico does not fill in the [default selection](../presets/enabled.json) from the source tree.

- Omitting `presets` stops processing with `presets must be an object`. A misspelled name or missing declaration stops it with `unknown preset or missing preset.json`.
- Keeping the `jev-api` account but omitting `jev` stops processing with `no enabled preset or alias for accounts: jev-api`. Keeping a dedicated section for an unselected preset stops it with `section requires an enabled preset`.

## Prepare a trusted source copy

For manual installation, use a reviewed source tar archive. From a clone, the source owner can create one with `git --no-replace-objects archive --format=tar --prefix=source/ -o source.tar "$COMMIT"` using the approved full commit ID. A downloaded tar archive needs no Git metadata for manual installation. [Automated replacement](#automated-replacement) requires a separate tar without the prefix.

As root, copy the archive to a new root-owned file in a private root-owned directory. Set `ARCHIVE` to its absolute path and `SOURCE_SHA256` to the digest of these exact bytes received independently from the reviewer. Use a root-owned parent chain without symlinks, ACLs or non-root write access. Stop on any failure.

```sh
TRUSTED=/usr/local/src/portico
: "${ARCHIVE:?}" "${SOURCE_SHA256:?}"
case "$(uname -s)" in
  Linux) sha256sum < "$ARCHIVE" ;;
  Darwin) /usr/bin/shasum -a 256 < "$ARCHIVE" ;;
esac
```

Compare the first field with `SOURCE_SHA256`. Only on an exact match, inspect `tar -tvf "$ARCHIVE"`. Require only regular files and directories, relative paths without `..`, and no special permission bits. Use `STRIP=1` for one enclosing directory or `STRIP=0` if `setup/` is at the archive root.

```sh
(
  set -eu
  umask 022
  mkdir -p /usr/local/src
  mkdir "$TRUSTED"
  tar --no-same-owner --no-same-permissions --strip-components="${STRIP:?}" -xf "$ARCHIVE" -C "$TRUSTED"
  chmod -R go-w "$TRUSTED"
  test -f "$TRUSTED/setup/linux/uninstall.py"
  test -f "$TRUSTED/setup/mac/uninstall.py"
) &&
cd "$TRUSTED"
```

Review the extracted code before running it as root. Keep this copy unchanged for removal.

## Write the Gemini key

As root in a private interactive terminal without session recording, set `BOOTSTRAP_DIR` as directed in the platform guide. Start with a new directory. At the hidden prompt enter the complete single-line key including its prefix. This writes no trailing newline and refuses to overwrite a file.

```sh
(
  set -eu
  umask 077
  mkdir -m 0700 "${BOOTSTRAP_DIR:?}"
  "$PYTHON_BIN" -I -B -W error -c '
import getpass, sys
key = getpass.getpass("Gemini key: ").encode("utf-8")
if not 1 <= len(key) <= 65536:
    sys.exit("Invalid key size")
with open(sys.argv[1], "xb") as f:
    f.write(key)
' "$BOOTSTRAP_DIR/gemini-api"
  ls -ld "$BOOTSTRAP_DIR" "$BOOTSTRAP_DIR/gemini-api"
)
```

Check root ownership, directory mode 0700 and regular file mode 0600 with one link. On Linux require group root for both. On Mac use `ls -lde` on both paths to rule out ACLs.

## Automated replacement

On Mac and Linux, rebuild the stage for the approved full commit ID. As the source owner, create the tar without `--prefix` so that `setup/` is at the archive root.

```sh
git --no-replace-objects archive --format=tar -o source.tar "$COMMIT"
```

An independent reviewer checks the exact tar and the stage, then sends root the full commit ID and both SHA-256 values over an authenticated channel separate from the source owner. Use `SOURCE_SHA256` for the tar and `APPROVED_SHA256` for `review.json`. Adding a prefix changes the tar digest.

Root runs the reviewed standalone `redeploy.sh` with `--python "$PYTHON_BIN"` and the five arguments `"$COMMIT" "$SOURCE_SHA256" "$APPROVED_SHA256" "$ARCHIVE" "$STAGE"`. Root avoids Git because repository configuration and objects can change the exported bytes. The script hashes a private copy before checking the embedded commit ID and extracting it. Follow the [Mac](../setup/mac/README.md#automated-replacement) or [Linux](../setup/linux/README.md#automated-replacement) instructions for paths, failure checks and recovery.

Before step 3, the script copies the stage into `stage/` in the root-only workspace. Use directories and single-link regular files only. The limit is 512 MiB across all files, 20,000 entries and 64 directory levels. Verification compares packaged source files byte for byte with the trusted source. Installation reads the verified copy even if the original stage changes.

Before removing the current deployment, Mac checks the staged worker bridge signature. Linux checks the host prerequisites, units, native dependencies and firewall rules with `nft --check`. The installer repeats the checks and requires the dedicated UIDs to have no running processes before creating accounts. A successful post-install review removes the private stage and the old trusted copy, then removes the workspace.

### Resume removal

After stopping jobs, removal closes each dedicated UID’s launchd user domain on Mac. On both platforms, it then sends TERM and then KILL as needed to processes running under the deployment’s dedicated UIDs. If any remain after five seconds, removal stops before deleting accounts and files. Investigate the reported UID and retry. On Mac, installation closes leftover launchd user domains for the unassigned dedicated UIDs. It never signals processes.

On Mac, removal clears user immutable and append-only flags on release files and directories without following symbolic links. Retained state stays in place. During removal, the protected `review.json` becomes `.removing.json` and then `.cleanup.json`. Leave these files in place. After correcting an error, rerun the same uninstall command with the original approval or repeat automated replacement. Use the trusted copy for the version being removed.

## Linux lane deployment

Check x86_64, systemd as PID 1, unified cgroup v2 only, nftables, seccomp, pidfd/`SO_PEERPIDFD`, Python 3.13.x and direct HTTPS. Enabled Landlock ABI 7 or later is essential, usually requiring Linux 6.15 or newer. See the [Ubuntu 26.04 LTS procedure and feature probes](../setup/linux/README.md#prerequisites), including for WSL2.

Follow the [Linux instructions](../setup/linux/README.md) in this order.

1. Root verifies and installs Python 3.13.x using GPG and SHA-256, secures the approved source and checks the entrance account, groups and sudo policy. Give users subject to isolation no sudo access or privileged groups.
2. The entrance user logs in and runs the Python and host feature probes. Root checks nftables and records the caller’s UID and primary GID in `callers`.
3. As root, generate a template with `settings template`, fill in the required settings, and run `build`. Obtain independent approval of the review, then run `verify_review bundle`, `install`, and `verify_review installed` in order. Run administrative commands with `"$PYTHON_BIN" -B -m setup.linux.<command>` with the approved executable.
4. Run `postinstall_check` as the entrance user. Also test reachability from the isolated environment where the client will run. Synthetic tests and pre-install review of generated files alone cannot verify authentication across UIDs or CLI behavior under isolation.

Run `"$PORTICO_ROOT/portico-gateway"` under the entrance UID for the gateway. For the CLI, run `"$PORTICO_ROOT/portico"`.
The systemd user socket holds the IPv4 loopback listener. The service supplies `PORTICO_LOCAL_TOKEN_FILE` and `PORTICO_PORT` to the entrance.

Two layers protect the key socket. The first uses file permissions (`run/keys` owned by root and the connection group with mode 0710, the socket owned by root and the same group with mode 0660, and the entrance excluded from that group). The second is the bridge’s peer check using UID, pidfd, and cgroup.
`bridge-key-connect` tests the first layer, so only rejection of the connection itself (`denied`) counts as PASS.
Even if the second layer rejects the peer immediately after connection (`closed`), the first layer failed, so the result is FAIL with exit code 1.
`bridge-key-channel` still checks that no key comes back. Either `denied` or `closed` counts as PASS.

Installation manages a separate nft table. For direct DNS lanes, include an approved system nameserver in `resolvers`. List boot services that clear the ruleset in `nftables_flush_units` (default `[]`) to install ordering drop-ins. Check [ordering for both known services](../setup/linux/README.md#deployment-with-file) even with customized rules.

On both platforms, `process-arguments-environment` scans visible process data for known token patterns and configured prefixes. It excludes the agent’s own `CLAUDE_CODE_SESSION_ACCESS_TOKEN=sk-ant-si-…` pattern because no lane uses it. Unrelated credentials can match, and other formats or inaccessible processes can escape detection.

On both platforms, `bindings-and-review` checks that the entrance cannot read `lane-bindings.json` or `review.json`.
The Linux installer rejects conflicts with existing accounts, deployment directories, units, or tables. For removal, check the targets with a dry run of `setup.linux.uninstall` before using `--apply`.
Specify the Linux [secret source](../setup/linux/README.md#choose-the-linux-secret-source-for-keys) per lane.
The template’s `file` source uses root-owned files. Supply key values separately during installation. Rebuild the stage and obtain fresh approval if the secret source, references, Python, name resolution settings, or network destinations change.

WSL2 assumes you trust Windows. Portico cannot restrict access through `wsl -u root` or `\\wsl.localhost`. The entrance stops when the distribution stops.
Restricting AI connections to the host requires separate isolation. Protection excludes users with root-equivalent privileges.
Users with Docker socket access can perform root-equivalent operations. The docker item in `postinstall_check` reports FAIL if access is available. For an explicitly privileged entrance, it displays `ACK (privileged)`.
See [opencode](../clients/opencode/README.md) and [Codex CLI Responses provider](../clients/codex/README.md) for client examples.

If you change the public TCP port, pass the same `PORTICO_PORT` to the gateway and CLI and generate Pi settings with `"$PYTHON_BIN" -B -m clients.pi.configure_models --port <port>`. The default is 18765. Keep the address restricted to IPv4 loopback.

## Running components

| Entrance | Scope |
| --- | --- |
| Mac gateway | Python running under the designated entrance UID accepts API lane requests on one IPv4 loopback port and sends assignments and input to the LaunchDaemon for the seat selected by `model`. |
| Isolated Mac worker | Under Seatbelt, the worker running under a dedicated UID receives the key from the bridge and uses the shared transport to send requests and check results. [Mac installation, acceptance testing, and removal](../setup/mac/README.md) |
| Linux gateway | Access lanes through loopback HTTP and the CLI. [Linux lane deployment](#linux-lane-deployment) |

## Startup settings

HTTP defaults to `127.0.0.1:18765`. The Mac LaunchAgent and Linux user service inherit a listening TCP socket from the service manager. The gateway checks the address and port before serving. During replacement the manager keeps the listener open while the old process drains requests. Direct starts bind their own socket.

Managed gateways read `PORTICO_LOCAL_TOKEN_FILE` at startup. Supplying `PORTICO_LOCAL_TOKEN` as well fails startup. Clients such as Pi receive the file contents in their own `PORTICO_LOCAL_TOKEN` environment variable. The ASCII Bearer token body must contain 16–256 characters and may have up to two trailing `=` characters. When supplying a file, use at least 32 characters in total excluding the newline. The entire file must fit in 4096 bytes.

| Setting | Default and purpose |
| --- | --- |
| `PORTICO_BODY_LIMIT` | For deployed Mac and Linux HTTP and CLI chat, the minimum `limits.body_limit` across enabled chat seats (32 MiB if omitted, maximum configurable value 64 MiB). For deployed CLI typed operations, 16 MiB. The environment variable can lower either limit. Outside a deployment, CLI chat defaults to 8 MiB. |
| `PORTICO_IMAGE_LIMIT` | 4 MiB per decoded image. The shared deployment template also uses 4 MiB. |
| `PORTICO_UPSTREAM_LIMIT` | 32 MiB for the aggregated upstream response. |
| `PORTICO_OUTPUT_LIMIT` | 1 MiB for the public success body and the standard CLI receive limit. |
| `PORTICO_TOTAL_TIMEOUT` | For deployed Mac and Linux HTTP and CLI chat, the minimum `limits.maximum_seconds` across enabled chat seats. For deployed CLI typed operations, the target lane’s `limits.maximum_seconds`. Set the environment variable to shorten the deadline. Valid range is 0.001–600 seconds. |
| `PORTICO_CONCURRENT` | 24 concurrent authenticated requests. |

Compute all deployed chat limits using only enabled chat seats available to the caller UID. Byte counts and concurrency must be positive integers. The entrance allows 32 connections to present headers and a valid token within 2 seconds. The fixed HTTP header limit is 16 KiB. `PORTICO_CONNECT_TIMEOUT` sets the connection timeout (default 5 seconds). For deployed chat images, upstream responses, and output, use the lowest limit across the environment settings above and the deployment values for enabled chat seats.

### Deadlines and lingering work

Keep the connection budget within the total budget. The connection budget also covers the broker receiving headers and bodies.

Use `total_timeout` for the lane’s transmission seal and the shared request deadline. The shared lane HTTPS transport applies `connect_timeout` only during connection setup. It uses the remaining overall time to write the POST and wait for and read the response. Public routes classify both raw socket timeouts and socket timeouts wrapped by urllib as `request_timeout` (HTTP 504 or CLI exit 1).

The broker counts chat evaluations that continue past the deadline and lingering background work such as DNS by request deadline. It counts each request once and stops tracking it when both evaluation and background work finish. At 8 lingering requests, it stops accepting new chat requests and returns HTTP 503 with `busy`. It resumes below 4. `GET /v1/models` remains available while public connection slots are free. The original request receives HTTP 504 with `request_timeout`. DNS results returned after expiry never trigger a TCP connection or POST.

Outside a deployment, the chat CLI defaults to a total timeout of 60 seconds. Explicit `PORTICO_TOTAL_TIMEOUT` values up to 600 seconds are valid.

[Gemini acceptance testing](../presets/gemini/README.md#checks) · [Pi configuration](../clients/pi/README.md)

## Pi v0.85.1 installation and connectivity checks

Start one entrance and complete [Linux](../setup/linux/README.md#post-install-acceptance) or [Mac](../setup/mac/README.md#post-install-acceptance) acceptance. Set `PORTICO_PROJECT` to the approved checkout matching the deployment, `PYTHON_BIN` to the approved Python launcher and `PORTICO_PORT` to your gateway port. Export `PORTICO_PI_ROOT` and `PORTICO_PI_WORK` as absolute paths. Use private directories and approved test input.

Both installation examples extract a fresh release. Independently verify the archive digest below against the official release. If `pi-v0.85.1` already exists, stop Pi and move that directory aside for inspection before continuing. Keep only seats granted to you by `portico.list` in the generated `agent/models.json`.

Run in Bash on Linux. Select the official Linux distribution on GitHub for your architecture and verify its SHA-256 against the hash published with that release. You need `curl`, `sha256sum`, `tar`, GNU coreutils, and Bash. Set `PORTICO_PI_ROOT` to the installation root and `PORTICO_PI_WORK` to the working directory for acceptance testing. [Pi v0.85.1 release](https://github.com/earendil-works/pi/releases/tag/v0.85.1) · [Distributions and SHA-256 hashes](https://github.com/earendil-works/pi/releases/expanded_assets/v0.85.1)

```bash
(
  set -euo pipefail
  umask 077
  portico_project="${PORTICO_PROJECT:?approved checkout}"
  portico_pi_root="${PORTICO_PI_ROOT:?set Pi installation root}"
  portico_pi_release="$portico_pi_root/pi-v0.85.1"
  install -d -m 0700 "$portico_pi_root" "$portico_pi_root/agent"

  test ! -e "$portico_pi_release" && test ! -L "$portico_pi_release" || exit 1
  case "$(uname -m)" in
    x86_64)
      portico_pi_asset=pi-linux-x64.tar.gz
      portico_pi_sha=494e498f47d74d21f40b3386f6a5e921a3d49531a169cab55bbdaca0ea1fe25a
      ;;
    *) printf 'Unsupported Linux architecture\n' >&2; exit 1 ;;
  esac
  portico_pi_stage=$(mktemp -d "$portico_pi_root/pi-install.XXXXXX")
  trap 'rm -rf -- "$portico_pi_stage"' EXIT
  portico_pi_archive="$portico_pi_stage/$portico_pi_asset"
  curl --fail --silent --show-error --location --output "$portico_pi_archive" \
    "https://github.com/earendil-works/pi/releases/download/v0.85.1/$portico_pi_asset"
  printf '%s  %s\n' "$portico_pi_sha" "$portico_pi_archive" | sha256sum --check --status
  mkdir "$portico_pi_stage/release"
  tar --no-same-owner -xzf "$portico_pi_archive" -C "$portico_pi_stage/release"
  test -x "$portico_pi_stage/release/pi/pi"
  test "$(env -i HOME="$HOME" PATH=/usr/bin:/bin "$portico_pi_stage/release/pi/pi" --version)" = 0.85.1
  test ! -e "$portico_pi_release"
  mv -T -- "$portico_pi_stage/release/pi" "$portico_pi_release"

  test "$(env -i HOME="$HOME" PATH=/usr/bin:/bin "$portico_pi_release/pi" --version)" = 0.85.1
  (cd "$portico_project" && "$PYTHON_BIN" -B -m clients.pi.configure_models --port "${PORTICO_PORT:?gateway port}") > "$portico_pi_root/agent/models.json"
)
```

The `portico` provider uses `openai-completions` and the fixed loopback URL above with `/v1` appended. Its `apiKey` references `$PORTICO_LOCAL_TOKEN`. The generator copies input capabilities from seat definitions into the settings. It sets `maxTokens` to each seat’s public output limit or, if absent, its public default output. This value takes precedence over `maxTokens` in the bundled `models.json`. Pi uses `max_tokens` and aggregated SSE from the public contract. The bundled file lists 18 seats (16 Go and 2 Gemini). With all public chat presets enabled, the generator adds 4 Claude and 4 OpenAI seats for a total of 26, including explicit-only seats. For seats with pricing, `cost` gives US dollars per million tokens. Omitted cache prices default to 0. Per-seat `cost` in the bundled models.json takes precedence when present. Keep upstream authentication files out of Pi’s dedicated configuration directory. [Bundled models.json](../clients/pi/models.json) · [Model settings for the pinned Pi version](https://github.com/earendil-works/pi/blob/d981de1229ef899957bbe968bc8dcda02a21f477/packages/coding-agent/docs/models.md)

For seats that accept `effort`, the generator enables `reasoning` and sets Pi v0.85.1’s `thinkingLevelMap` to the levels the seat accepts. For `deepseek-v4.1-flash`, you can specify `--thinking low`, `high`, or `max`. Pi removes unsupported levels from the choices. Normally `--thinking off` omits `reasoning_effort` and uses the seat default. For `hy4` and `hy4-flash`, it sends `none`, which those seats accept.

On either platform, define this Bash function after installation. It reads the token without putting it in command arguments and passes only the listed variables to Pi. Run the check in an approved work directory. It makes a billable call. Verify a one-word final reply. For an additional deployed and granted Go seat, repeat with its ID in place of `gemini-3.8-flash`. [Pinned Pi CLI](https://github.com/earendil-works/pi/blob/d981de1229ef899957bbe968bc8dcda02a21f477/packages/coding-agent/README.md#cli-reference)

```bash
run_portico_pi() {
  "$PYTHON_BIN" -I -B -c '
import os
import sys
from pathlib import Path

home = Path.home()
root = Path(os.environ["PORTICO_PI_ROOT"])
pi = str(root / "pi-v0.85.1/pi")
token = (home / ".config/portico/local-token").read_text(encoding="ascii").strip("\r\n")
if not token:
    sys.exit("Empty local token")
os.chdir(os.environ["PORTICO_PI_WORK"])
os.execve(pi, [pi, "--offline", *sys.argv[1:]], {
    "HOME": str(home), "PATH": "/usr/bin:/bin",
    "PI_CODING_AGENT_DIR": str(root / "agent"), "PORTICO_LOCAL_TOKEN": token,
})
' "$@"
}
run_portico_pi --no-approve --no-extensions --no-skills --no-prompt-templates \
  --no-context-files --no-session --no-tools --provider portico --model gemini-3.8-flash \
  --mode json -p 'Reply with one word.' </dev/null
```

### Install Pi v0.85.1 and check connectivity on Mac

Run in Bash as the entrance user. This example sets `PORTICO_PI_ROOT` to `~/.local/share/portico-pi`. The core executable is `pi-v0.85.1/pi` and the dedicated configuration directory is `agent/`. Keep upstream authentication files out of it.

For a LaunchAgent, check the listener for `$DEPLOYMENT_LABEL.gateway` in your GUI session. For a LaunchDaemon, use its configured caller and port.

Use the [official distributions and SHA-256 hashes](https://github.com/earendil-works/pi/releases/expanded_assets/v0.85.1). The following procedure updates `agent/models.json`.

```bash
export PORTICO_PI_ROOT="$HOME/.local/share/portico-pi"
(
  set -eu
  umask 077
  root="$PORTICO_PI_ROOT"
  release="$root/pi-v0.85.1"
  mkdir -p "$root/agent"
  chmod 700 "$root" "$root/agent"
  stage=$(mktemp -d "$root/pi-install.XXXXXX")
  trap 'rm -rf "$stage"' EXIT
  test ! -e "$release" && test ! -L "$release" || exit 1
  case "$(uname -m)" in
    arm64)
      asset=pi-darwin-arm64.tar.gz
      sha=d5f70e3c0cf7398eac239fd0261ee074d98b7ba7f6b43fe3617f052ed5b79d06
      ;;
    x86_64)
      asset=pi-darwin-x64.tar.gz
      sha=adb918b845625f184d8bea408d55eacaf21aa87238793c0f5b4f3b9737bce62b
      ;;
    *) printf 'Unsupported Mac architecture\n' >&2; exit 1 ;;
  esac
  curl --fail --silent --show-error --location --output "$stage/$asset" \
    "https://github.com/earendil-works/pi/releases/download/v0.85.1/$asset"
  (cd "$stage" && printf '%s  %s\n' "$sha" "$asset" | shasum -a 256 -c -)
  tar -xzf "$stage/$asset" -C "$stage"
  test -x "$stage/pi/pi"
  test "$(env -i HOME="$HOME" PATH=/usr/bin:/bin "$stage/pi/pi" --version)" = 0.85.1
  test ! -e "$release"
  test ! -L "$release"
  mv "$stage/pi" "$release"
  test "$(env -i HOME="$HOME" PATH=/usr/bin:/bin "$release/pi" --version)" = 0.85.1
  (cd "${PORTICO_PROJECT:?approved checkout}" && "$PYTHON_BIN" -B -m clients.pi.configure_models --port "${PORTICO_PORT:?gateway port}") > "$stage/models.json"
  mv "$stage/models.json" "$root/agent/models.json"
)
```

If the selected seat does not respond, Pi cannot read the instructions. Including retry steps in those instructions has no effect. Put the following settings in `$PORTICO_PI_ROOT/agent/settings.json` in advance. If settings already exist, update only `retry`.

```json
{"retry":{"enabled":true,"maxRetries":6,"baseDelayMs":15000,"provider":{"maxRetries":0,"maxRetryDelayMs":60000}}}
```

This example waits 15, 30, 60, 120, 240, and 480 seconds, totaling 945 seconds (about 16 minutes). The table gives the meanings and defaults from the [pinned Pi settings documentation (Retry)](https://github.com/earendil-works/pi/blob/d981de1229ef899957bbe968bc8dcda02a21f477/packages/coding-agent/docs/settings.md).

| Setting | Default | Behavior |
| --- | --- | --- |
| `retry.enabled` | `true` | The agent retries automatically on transient errors. |
| `retry.maxRetries` | `3` | Maximum number of agent retries. The example above allows 6. |
| `retry.baseDelayMs` | `2000` | Base delay for the agent’s exponential backoff. By default, delays double from 2 to 4 to 8 seconds. The example above starts at 15 seconds. |
| `retry.provider.maxRetries` | `0` | Number of provider or SDK retries. If the SDK handles a usage limit error first, the agent can stall until the limit resets. Leave this at 0 unless you explicitly need provider retries. |
| `retry.provider.maxRetryDelayMs` | `60000` | Maximum server-requested delay in milliseconds. If the delay exceeds this limit, the request fails without waiting. Set to 0 for no limit. |

After installation run the [shared Gemini check](#pi-v0851-installation-and-connectivity-checks) above in the same terminal.

- If every seat returns `502 upstream_failure` (`credential_unavailable` with `"$PORTICO_ROOT/portico"`), an old entrance process may still be running. `redeploy.sh` does not restart the entrance directly. The entrance detects replacement of `review.json` and exits, then launchd restarts it. To restart a LaunchAgent manually, run `launchctl kickstart -k "gui/$(id -u)/${DEPLOYMENT_LABEL}.gateway"` in the entrance user’s GUI session. [After replacement](../setup/mac/README.md#after-replacement)
- If `504 request_timeout` persists, use the retry settings above to handle transient failures.

### Load skills in Pi on Linux

When using Pi v0.85.1 through Portico, put each skill in `.agents/skills/<name>/SKILL.md` under the working directory where you start Pi. The skill directory can be a symlink.

To load project skills in noninteractive mode (`-p`), specify `--approve` or trust the project through `trust.json` or `defaultProjectTrust`. Without approval, Pi ignores the project’s `.agents/skills/`. You also need the `read` tool, so specify `--tools read` or start with a tool configuration that includes `read`. With `--no-tools`, the system prompt omits the skill list. Remove `--no-skills` from the previous section when using skills. It is only for connectivity checks.

Set `PORTICO_PI_WORK` to a clean test project containing `.agents/skills/example-skill/SKILL.md`. Use the function above.

```bash
run_portico_pi --approve --no-extensions --no-session \
  --tools read --provider portico --model gemini-3.8-flash \
  -p 'Do not call any tool. Is there an available skill named "example-skill"? If yes, reply FOUND and its location path. If not, reply exactly NOT_FOUND.' </dev/null
```

Expect `FOUND` and the skill path. Repeat with `--no-approve` in an untrusted project and expect `NOT_FOUND`.
