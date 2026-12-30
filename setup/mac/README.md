# Deploy an API lane on Mac

Use `file` to deploy only the [Gemini](../../presets/gemini/README.md) lane `gemini-api` and grant one entrance user access to `gemini-3.8-flash`. For other lanes, see [Choosing a preset](../../docs/operations.md#choosing-presets) and [each README](../../presets/) for settings, key formats, and checks.

## Prerequisites

Run `sh` examples in sh or zsh and `bash` blocks in Bash. In a nested sandbox, verify launchd, peer tokens and Seatbelt on the target before allowing traffic.

Set `PYTHON_BIN` to the pinned Python and `SETTINGS` and `STAGE` to the absolute paths of the settings file and a stage that does not yet exist. Keep both in protected locations outside the source tree. Stop if any command fails.

- Use the signed **python.org Framework build of Python 3.13 or later**. Portico pins the framework layout, signing Team ID and executable SHA-256. Homebrew, pyenv and other layouts are unsupported. Run the package and launcher checks below, including `"$PYTHON_BIN" --version`.
- Build on the target Mac for both Apple silicon and Intel. Check `uname -m` and `xcrun swiftc -print-target-info` against the native architecture. Use Swift **5.7 or later** in Swift 5 language mode for `any` and shorthand optional binding. Check `xcrun swiftc --version`, `xcrun --show-sdk-path`, `command -v codesign`, `launchctl print system >/dev/null` and `test -x /usr/bin/sandbox-exec` for the toolchain, launchd and Seatbelt.
- Workers need DNS and direct HTTPS on TCP 443. They use the CAs in `/etc/ssl/cert.pem`. Networks requiring a proxy or corporate CA injection are unsupported. Set `HOST` to each approved upstream hostname and check DNS and TLS without credentials. An HTTP error can still indicate a successful TLS handshake.
- The gateway needs IPv4 loopback. Check `ifconfig lo0 | grep 'inet 127[.]0[.]0[.]1 '`. Choose a LaunchAgent for a GUI login and check `launchctl print "gui/$(id -u)"` as that user. For SSH-only or logged-out operation, configure a LaunchDaemon with the caller's `gateway` settings and check `launchctl print system` and `dscl . -read "/Users/$CALLER" NFSHomeDirectory` for the intended account.

```sh
: "${HOST:?approved upstream hostname}"
dscacheutil -q host -a name "$HOST"
test -r /etc/ssl/cert.pem &&
  /usr/bin/curl -q --noproxy '*' --cacert /etc/ssl/cert.pem -sSI "https://$HOST/"
```

### Python pkg pre-install review and installation

In a root shell, set environment variables for the absolute path of the official python.org pkg you obtained earlier, its approved SHA-256, the full pinned version, and the executable's SHA-256 and Team ID. Get the approved values from the same build reviewed separately from the deployment target. Check the pkg signer with `pkgutil` and the executable's Team ID against `TeamIdentifier` in the `codesign` output.

```sh
: "${PYTHON_PKG:?absolute path to official pkg}" "${PYTHON_PKG_SHA256:?approved pkg SHA-256}"
: "${PYTHON_VERSION:?full approved version, 3.13 or later}"
: "${PYTHON_EXEC_SHA256:?approved executable SHA-256}" "${PYTHON_TEAM:?approved executable Team ID}"
/usr/sbin/pkgutil --check-signature "$PYTHON_PKG"
/usr/bin/shasum -a 256 "$PYTHON_PKG"
```

Verify that the signature is valid and the certificate chain and distributor match the approved official python.org build. Run the following only if the signature and pkg hash checks pass.

```sh
(
  set -eu
  actual=$(/usr/bin/shasum -a 256 < "$PYTHON_PKG")
  test "${actual%% *}" = "$PYTHON_PKG_SHA256"
  /usr/sbin/installer -pkg "$PYTHON_PKG" -target /
)
PYTHON_SERIES=${PYTHON_VERSION%.*}
PYTHON_HOME="/Library/Frameworks/Python.framework/Versions/$PYTHON_SERIES"
PYTHON_EXEC="$PYTHON_HOME/Resources/Python.app/Contents/MacOS/Python"
PYTHON_BIN="$PYTHON_HOME/bin/python$PYTHON_SERIES"
export PYTHON_VERSION PYTHON_EXEC PYTHON_EXEC_SHA256 PYTHON_TEAM PYTHON_BIN
/bin/ls -lde / /Library /Library/Frameworks /Library/Frameworks/Python.framework \
  /Library/Frameworks/Python.framework/Versions "$PYTHON_HOME" "$PYTHON_BIN" "$PYTHON_EXEC"
```

Stop on unexpected links or ACLs. Confirm the selected release and review the impact on shared ancestors. Leave other versions and the `Current` link alone. Correct only insecure ancestors, individually. For example, if both framework directories need correction, run the first two commands below. Protect the selected version recursively, including its standard library.

```sh
/usr/sbin/chown root:wheel /Library/Frameworks/Python.framework /Library/Frameworks/Python.framework/Versions
/bin/chmod go-w /Library/Frameworks/Python.framework /Library/Frameworks/Python.framework/Versions
/usr/sbin/chown -RhP root:wheel "$PYTHON_HOME"
/bin/chmod -RP go-w "$PYTHON_HOME"
/usr/bin/codesign -dv --verbose=4 "$PYTHON_EXEC"
/usr/bin/shasum -a 256 "$PYTHON_EXEC"
```

Inspect any remaining permissions with `ls -lde`. The launcher, executable and every ancestor must be root-owned, without group or other write permission, special mode bits, symbolic links or ACLs. The automatic path check covers those paths. Review the library tree separately.

The check passes if the Team ID and executable SHA-256 match the approved values. Do not infer the executable's Team ID solely from the pkg output.

### Save the source for future removal

As root, [prepare the trusted copy](../../docs/operations.md#prepare-a-trusted-source-copy) from a clone or downloaded archive. Run setup commands from `$TRUSTED`.

### Preflight checks on the target machine

Run this from the trusted source root.

```sh
"$PYTHON_BIN" -B -m setup.mac.python_release \
  "$PYTHON_EXEC" "$PYTHON_VERSION" "$PYTHON_TEAM" "$PYTHON_EXEC_SHA256"
```

The check passes if it prints `$PYTHON_BIN` and exits with code 0. It verifies the executable's SHA-256, signature, Team ID, root ownership, and write protection, plus the executable path and full version of a new process started by the launcher derived from settings.

In any new shell, set `PYTHON_BIN`, `PYTHON_EXEC`, and `PYTHON_TEAM` to the values verified above. To test a live bridge connection, run the following as a non-root acceptance test user with the target Python installed. Use a short absolute path for the working directory.

```sh
REPO="$PWD"
CHECK_DIR=$(/usr/bin/mktemp -d /tmp/portico-peer.XXXXXXXX)
"$PYTHON_BIN" -B -c 'from pathlib import Path
import sys
from runtime.mac.tests.swift import compile_test
compile_test(Path(sys.argv[1]), "WorkerGrantChecks")' "$CHECK_DIR/check"
(cd "$CHECK_DIR" && ./check "$PYTHON_BIN" "$PYTHON_EXEC" "$PYTHON_TEAM")
```

Expect `worker_grant_checks_ok`. This command also checks that the bridge rejects the same binary with a different UID, executable path, or Team ID.

## Prepare users and groups

For the entrance user, choose a non-administrator who can log in. Check their UID and primary GID with `id -u` and `id -g`. All template names and IDs are examples, including caller 501:20, lane IDs starting at 470, bridge 490 and group 491. Installation creates dedicated users and groups. Lane and bridge names must match `_[a-z][a-z0-9_]{0,62}` and the shared caller group must match `[a-z][a-z0-9_-]{0,31}`. Each dedicated user needs the same free number for its UID and primary GID. Check that local Directory Services records and Python pwd/grp lookups agree for each name and number. Resolve network account or cache conflicts first. Reject collisions, including existing primary GIDs and IDs reserved by retained state.

```sh
dscl . -list /Users UniqueID
dscl . -list /Users PrimaryGroupID
dscl . -list /Groups PrimaryGroupID
: "${NAME:?proposed name}" "${NUMBER:?proposed numeric ID}"
dscacheutil -q user -a name "$NAME"
dscacheutil -q user -a uid "$NUMBER"
dscacheutil -q group -a name "$NAME"
dscacheutil -q group -a gid "$NUMBER"
```

Use UID and GID values from 1 through 4294967294. Each dedicated UID also needs a free primary GID of the same number, including when no group record exists.

For each name (`[a-z][a-z0-9_-]{0,31}`) in `callers`, specify the entrance user's `uid` and primary `gid`. Omit `seats` to allow all deployed seats or specify it to allow only the listed seats. For example, `"seats": ["qwen4-max", "colab-*"]` allows the named seat and seats starting with `colab-`. Deployment rejects empty lists, entries that match no seats, and duplicates after expansion. Portico treats the legacy `caller_uid` and `caller_gid` as one `default` entry allowing all seats. You cannot combine them with `callers`. A lane with multiple entrance users requires `caller_group` and `caller_group_gid` for the request socket. With one user, omitting both selects the primary GID. Use a dedicated connection group if others share that GID. Group membership allows socket connections while the lane checks the peer UID. `privileged: true` marks existing permissions as privileged without adding seats. Set `"gateway": {"port": 18767, "home": "/Users/guest"}` to generate a LaunchDaemon plist for the user with that name.

When adding a caller, have root create the caller account (such as guest) with `sysadminctl` or a similar tool and verify the UID and primary GID before installation. The `gateway` port range is 1024–65535. If you specify `gateway`, match the OS short name to the caller name and supply that user’s actual home under `/Users`, owned by that user. Do not create the shared group in advance. Deployment creates it and adds the lane's callers. Running processes may miss the new membership. After installation, each caller must log in again or re-register their existing LaunchAgent.

Before adding a caller, root must also check the following items outside the scope of deployment.

- Check the permissions and ACL of the new home directory. Make sure users cannot read each other's home directories, including existing ones. Avoid staff as the primary group for guest. Set deny ACEs as needed.
- Use `com.apple.access_ssh` to grant SSH access only to users who need it.
- Inspect listeners with `lsof -nP -iTCP -sTCP:LISTEN`. Check whether another UID can use any service without authentication, including over loopback.

## Create the settings

### Deployment with file

`--source` defaults to `file`. Write the template to a new file. Do not overwrite existing settings.

```sh
umask 077
: "${SETTINGS:?absolute path to settings JSON}" "${STAGE:?absolute path to a stage that does not yet exist}"
(set -C
 "$PYTHON_BIN" -B -m setup.mac.settings template --source file --enabled-only > "$SETTINGS") || exit 1
```

1. Set `presets` to `{"gemini":{}}` and keep only the `gemini-api` entry in `accounts`.
2. Verify that `accounts.gemini-api.binding` is `{"kind":"file","name":"gemini-api"}`.
3. Set `accounts.gemini-api.prefix` to a key prefix safe to disclose (3–32 characters from `[A-Za-z0-9._-]`). Do not include the key itself. Gemini keys require 16–256 bytes after the prefix from the same character set. Choose available names and IDs for the dedicated `user` and `uid` and for `bridge_user` and `bridge_uid`. Each primary GID equals its UID.
4. In `callers.default`, set the actual `uid` and `gid` and specify `"seats":["gemini-3.8-flash"]`. If the primary group is private, omit `caller_group` and `caller_group_gid`. Otherwise configure both with a fresh group name and GID.
5. Set `root` to the deployment path and `label` to the deployment label. Use the same values for `PORTICO_ROOT` and `DEPLOYMENT_LABEL` in each shell.

Deploy directly under `/Library` with a name matching `Portico[A-Za-z0-9_-]*`. Start the label with `local.portico.` and keep each `<root>/run/<lane>.sock` below 104 UTF-8 bytes. The template uses a new `/Library/Portico` for `root` and `local.portico.example` for `label`. Under `python`, check `version`, `executable`, `sha256`, and `team_id` against `PYTHON_VERSION`, `PYTHON_EXEC`, `PYTHON_EXEC_SHA256`, and `PYTHON_TEAM`, respectively. The template fills them in automatically if you export them before generation. Set `executable` to the actual binary whose signature you verified. Start Python with the `PYTHON_BIN` launcher. Verify the interpreter running administrative commands separately.

Reference names must match `[a-z][a-z0-9-]{0,62}`. Portico reserves `bootstrap` and `delete-witness`. To use separate simple keys for each entrance, allow the seat and specify a nondefault filename in `callers.<name>.credentials.<lane>`, for example `{"item":"second-key"}`.

When adding other lanes, follow the [naming rules](../../docs/naming.md) and remove unused presets, accounts, dedicated sections, and destinations. Enabling a lane or changing limits requires fresh approval.

## Build and pre-install review

Build from the clean approved source copy. Have an independent reviewer verify the build inputs and artifacts and approve the SHA-256 values of the source archive and `review.json`. For automated replacement, include the full commit ID too. Bundle verification checks the manifest, payload and regenerated configuration without rebuilding every artifact from Git.

If `file` is the only secret source, use `-` for both final arguments.

```sh
PYTHON_BIN="$PYTHON_BIN" sh setup/mac/build.sh "$SETTINGS" "$STAGE" - -
/usr/bin/plutil -lint "$STAGE"/jobs/*.plist
/usr/bin/shasum -a 256 "$STAGE/review.json"
```

`release/lane-bindings.json` must fit in 65,536 bytes. The build generates each row's `credential_shape` from a registry shared by both operating systems and verifies it. Before listening, the bridge compiles all rows and stops if a type is missing from the bundle or a definition is invalid. Rebuild the stage with the new definitions and update the approval value. For rollback, keep the previous code, stage, approval value, and protected inputs together.

On Mac, the build and regeneration by `verify_review.bundle` check that lane names, UIDs, items, and formats correspond. Review `lane`, `uid`, `binding`, `credential_shape`, and, where applicable, `prefix` and `caller_items`, along with the required fields below. The generated rows omit the settings fields `shape`, `team_id`, `credential_format`, and `account_id`.

| Field | What to check |
| --- | --- |
| `exclusive` | If true, no other row can use this item as its default or as a caller-specific item. |
| `concurrency` | Concurrent leases. The usual limit is 1. Colab allows 2. Used leases count until expiry or revocation. |
| `lease_seconds` | Usually 600 seconds. The bridge rejects rows over 1,800 seconds. |
| `assignment` | `values` lists strings required in the request. When `keys` is non-null, require exactly those keys. |
| `job` | Usually null. If present, check `label` against the end of the system job label and `script` and `config` against the plist arguments. |
| `on_invalid` | On format failure, `empty` sends a zero-length frame and `eof` disconnects. All retrieval failures disconnect. |

For extension jobs only, check `lane_id`, the exact assignment keys and the `.json` config. Each script path component under `runtime/` or `presets/` must match `[a-z][a-z0-9_]*` before the final `.py` suffix. The bridge checks the PID and program from `launchctl print`. It grants access only if the arguments match in this order — Python launcher, `-I`, `-B`, `<root>/python/<script>` (under `runtime/` or `presets/`), `<root>`, `<root>/<config>`. It also denies access if it cannot verify the job.

In the deployment review, `limits.response_limit` caps the response bytes received from upstream. Exceeding it returns `response_too_large`. When upstream chat SSE sends one event per token, each token takes about 150–200 bytes including event metadata. The shared template defaults to 128 KiB. For long responses, set a value such as `16777216` (16 MiB) and repeat the pre-install review.

Review the generated plists, protected code, settings, and bridge. Check the dedicated accounts and pinned launch path against the settings. Verify the entrance GID and mode 0660 on the listening socket, 0644 on plists, 0444 on code and public JSON, 0440 on key references and shapes, and 0555 on the bridge. Send root the approved SHA-256 of `review.json` through a separate channel.

## Portico installation

### Install the reviewed stage

As root, set `BOOTSTRAP_DIR=/var/root/portico-bootstrap` and [write the Gemini key](../../docs/operations.md#write-the-gemini-key) in a new directory (0700). Installation uses `/private/var/root/portico-bootstrap` for this default. For any other directory, use an absolute path without symlinks or `..`. The directory and all ancestors must be root-owned, free of ACLs and writable only by root. This example uses the filename `gemini-api`. Avoid links and extra newlines. Keep values out of arguments, environment variables, logs, and the stage.

Prepare file inputs, including caller-specific ones, at `$BOOTSTRAP_DIR/<name>`. Write the key itself or the lane's JSON as 1–65,536 bytes of UTF-8 in a root-owned regular file with mode 0600, one link and no ACL. Keep values out of the settings and review. Installation copies each file under the same name directly into the bridge-only `secrets/` directory (0700). On every read, the bridge checks owner, group, mode 0600, link count 1, absence of ACLs, and size. It rejects symbolic links.

`verify_review bundle` and `verify_review installed` print `approved deployment verified` on success. For known failures, they print only the first reason on one line to stderr and exit with code 1. They omit paths, account names, and diagnostics from check commands.

```sh
: "${APPROVED_SHA256:?separately approved SHA-256 of review.json}"
: "${BOOTSTRAP_DIR:?root-only key input directory}"
"$PYTHON_BIN" -B -m setup.mac.verify_review bundle "$STAGE" "$APPROVED_SHA256"
```

Install as root only if the check passes.

```sh
"$PYTHON_BIN" -B -m setup.mac.install "$STAGE" "$APPROVED_SHA256" "$BOOTSTRAP_DIR"
```

Verify registration of the dedicated users and bridge. The bridge UID and primary GID own `secrets` and its key files.

As root, set `PORTICO_ROOT` to the value in the settings file.

```sh
: "${PORTICO_ROOT:?deployment root recorded in settings}"
"$PYTHON_BIN" -B -m setup.mac.verify_review installed "$PORTICO_ROOT" "$APPROVED_SHA256"
```

The check verifies reviewed files including on-disk plists, dedicated account identities, pinned Python and the bridge signature. For launchd it checks that each system label can be queried and that the declared sockets have the expected metadata. It does not compare the loaded program or arguments with the plist.

For each installed key input, the check inspects directory and file permissions, ownership, ACLs, file link count and size, then reads and decodes the input using its adapter. It does not test the bridge's read deadline, credential validity with the provider or lane-specific issuance. The review excludes key values and hashes.

## Keep the entrance running

Normally, use a LaunchAgent during GUI login. For entrances with `gateway` in `callers`, follow only the LaunchDaemon instructions below. Use a distinct port per entrance. Deployments for one UID share the token and LaunchAgent log. Token rotation or removal affects all of them. Restart all affected gateways and refresh clients after rotation.

### Keep the entrance running with a LaunchAgent

After approval and installation of the new deployment, the entrance user runs the following in their own GUI session. Set `PORTICO_ROOT` and `PYTHON_BIN` to the deployment root and the pinned Python specified in the deployment. Stop any manually started gateway first.

```sh
: "${PORTICO_ROOT:?deployment root}" "${PYTHON_BIN:?pinned launcher}"
AGENT="$PORTICO_ROOT/python/runtime/mac/gateway_agent.py"
PORTICO_PORT=18765
"$PYTHON_BIN" -I -B "$AGENT" install --port "$PORTICO_PORT"
"$PYTHON_BIN" -I -B "$AGENT" status
```

The LaunchAgent and the deployment-managed LaunchDaemon start `"$PORTICO_ROOT/portico-gateway"` without arguments. If an existing file differs from what the current deployment settings generate, it stays untouched. Check the differences, deployment path, and pinned Python. Deployment updates the LaunchDaemon, so users must not register it.

`install` defaults to port 18765. Reinstallation validates the existing plist and restarts the job in place when the port is unchanged. It creates `~/.config/portico/local-token` if missing and preserves any existing value. Store the token in a regular file owned by the entrance UID with mode 0600 or 0400. The home filesystem must support hard links for creation and atomic replacement for rotation, with a 0700 token directory. Use Bearer token format with at least 32 characters. The reader strips only leading and trailing newlines. Startup fails if a process specifies a file and also sets `PORTICO_LOCAL_TOKEN`.

launchd holds the LaunchAgent’s loopback listener through process restarts and passes it to the gateway. Before GUI login and while the job is unloaded, the port is free. If another process used the port during that time, restore the job and rotate the token before reconnecting clients.

Check `status` for `LaunchAgent loaded`, `Gateway process running` and `Loopback port listening`. Test connectivity including HTTP authentication in [Post-install acceptance](#post-install-acceptance). At startup and after abnormal exits, launchd starts the gateway. Logs go to `~/Library/Logs/portico-gateway.log`. The gateway stops when the GUI session ends and starts again at the next login.

The deployment template sets a 60-second chat timeout. `limits.image_limit` is 4194304 bytes (4 MiB) per decoded image. The deployed gateway uses the smallest of the broker image limit and each chat seat's limit. To find the effective timeout, use `portico.list` in `"$PORTICO_ROOT/portico"` to identify each `lane` with `shape: chat` and `state: enabled`. Take the smallest `maximum_seconds` for those lanes in `$PORTICO_ROOT/lane-runtime.json`. The generated LaunchAgent sets environment variables for the port and token file path. To check overrides in the entrance user's GUI session, inspect the service environment with `launchctl print "gui/$(id -u)/<label>.gateway"` and the inherited setting with `launchctl getenv PORTICO_TOTAL_TIMEOUT`. If the entrance received a value at startup, the smaller of that and the deployed value applies.

`limits.body_limit` caps the entire HTTP chat body in bytes, including Base64 and history. It defaults to 33554432 bytes (32 MiB) and accepts 1–67108864 bytes (64 MiB). For example, `"body_limit": 50331648` sets 48 MiB. The smallest limit across enabled chat seats available to this UID applies. Include `PORTICO_BODY_LIMIT` in this minimum if present in the gateway environment.

Run this only when rotating the token.

```sh
"$PYTHON_BIN" -I -B "$AGENT" rotate-token
```

The user token authenticates only to the local HTTP entrance. The bridge manages upstream API keys. Keep values out of plists and logs. `rotate-token` atomically replaces the file and restarts the gateway. After restart, the old value no longer authenticates. Reload the new value and restart clients too. If you specify `--remove-token` during removal, the next installation creates a new value.

The running entrance checks for deployment file replacement every 5 seconds. On detection, it stops accepting connections, waits up to 30 seconds for requests in progress, and exits with code 75. Then launchd restarts it. For an immediate manual restart or when first installing this feature, run the following in the entrance user's GUI session. For a different deployment label, replace `local.portico.example` with the `label` from the deployment settings.

```sh
launchctl kickstart -k "gui/$(id -u)/${DEPLOYMENT_LABEL}.gateway"
"$PYTHON_BIN" -I -B "$AGENT" status
```

If you change the deployment label or pinned Python path, run `uninstall` before replacing the old deployment and `install` with the new deployment.

### Run an additional entrance with a LaunchDaemon

Only for callers configured with `gateway`, deployment starts `<label>.gateway.<caller>` as that user. Log in as that user over SSH, specify the deployment root and pinned Python, and run `token` once on first use.

```sh
: "${PORTICO_ROOT:?deployment root}" "${PYTHON_BIN:?pinned launcher}"
AGENT="$PORTICO_ROOT/python/runtime/mac/gateway_agent.py"
"$PYTHON_BIN" -I -B "$AGENT" token
sleep 10
"$PYTHON_BIN" -I -B "$AGENT" status
```

`token` creates the file under the user's home specified in the deployment settings and preserves any existing value. The gateway reads the token once at startup and exits with code 2 if the file is missing. Since launchd retries, check for `LaunchDaemon loaded`, `Gateway process running` and `Loopback port listening` about 10 seconds after creation. `ThrottleInterval=10` limits launch frequency without guaranteeing startup time.

Deployment manages registration, so `install` and `uninstall` are unavailable. `rotate-token` sends SIGTERM to the user's process so launchd restarts it. Without a PID, it only replaces the file. After rotation, check `status` and complete [Post-install acceptance](#post-install-acceptance).

## Post-install acceptance

Run as each entrance UID with `PORTICO_PORT` set to that user's port. Replace 18765 with your port.

```sh
unset PORTICO_LOCAL_TOKEN
PORTICO_PORT=18765
PORTICO_PORT="$PORTICO_PORT" PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token" \
  "$PYTHON_BIN" -I -B "$PORTICO_ROOT/python/setup/mac/postinstall_check.py" "$PORTICO_ROOT"
```

The check passes if the exit code is 0, there is no `FAIL`, and the following output matches the deployment settings.

- `caller-privileged ACK` means every lane where the user has a seat explicitly marks them as privileged. `admin-group ACK (privileged)` indicates approved membership in wheel (GID 0) or admin (GID 80). Unapproved membership produces `FAIL`.
- `request-socket/<lane> PASS` confirms the request socket type, owner, shared GID, mode 0660, and user membership. For lanes without a seat for this user, check for rejection after connection with `request-denied/<lane> PASS`. The rejection test reports `SKIP` if the lane has no session support and all its seats await verification. Check again after enabling them.
- `gateway-process PASS` confirms the configured port and a gateway PID before the HTTP checks. For a LaunchDaemon entrance, also check for `gateway-daemon PASS`.

The check tests whether the entrance UID can list or traverse `secrets/`, read any input in `gateway-settings.json` under `bootstrap_paths` (including caller-specific and section inputs), read key settings, access per-lane scratch space, or write to the deployment area. `bindings-and-review` checks that the entrance cannot read `lane-bindings.json` or `review.json`. Only the bridge group can read key settings. The installed `review.json` is root-only. `lane-runtime.json` contains the key prefix and the relative path to `bootstrap`.

The installer sets an ACL on the key socket's parent directory allowing only dedicated lane accounts to traverse it. The connection test passes if the entrance UID gets a permission error. If it connects, a separate check determines whether the bridge closes without replying. The check sends no claims or leases. Even one response byte fails the key channel check. It also checks process arguments and startup environments visible to the entrance UID and HTTP/CLI responses to synthetic invalid input. The entrance rejects invalid input without sending it upstream. Results omit retrieved values.

From another shell on the same Mac, authenticate to `/v1/models` as shown below. Check for `gemini-3.8-flash` in the basic deployment. Test each permitted chat lane at `/v1/chat/completions` with approved input and verify that an unknown seat returns HTTP 400 with `unknown_model`. For Pi, follow the [installation and connectivity checks](../../docs/operations.md#pi-v0851-installation-and-connectivity-checks).

Verify that lanes reject requests from UIDs without seats, the entrance itself makes zero key retrievals and zero upstream requests, and no synthetic key appears in responses, events, or logs. On an isolated Mac, verify that after applying Seatbelt for the API, the system denies fork, exec, writes outside scratch and any explicitly granted worker state directory, and connections except to TCP 443, the key socket and `/private/var/run/mDNSResponder`. After timeout or interruption, verify that the system reclaims the worker, FDs, scratch space, and lease and can run the next job.

Check that the gateway PID from launchd holds the listener (launchd may also appear) and confirm that only enabled chat seats you can use appear. The list is empty for operations-only access.

```sh
PORTICO_PORT=18765  # Use your assigned port in this shell.
lsof -nP -iTCP:"$PORTICO_PORT" -sTCP:LISTEN
PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token"
{
  printf 'Authorization: Bearer '
  tr -d '\r\n' < "$PORTICO_LOCAL_TOKEN_FILE"
  printf '\n'
} | curl --disable --noproxy '*' --fail --silent --show-error --header @- \
  "http://127.0.0.1:$PORTICO_PORT/v1/models"
```

### Test connectivity from the entrance

Listing and help make no upstream calls. Check for exit code 0 and the permitted seats in `result.seats`. The CLI list also includes pending seats. [Query contract](../../docs/discovery.md)

```sh
printf '%s\n' '{"operation":"portico.list","model":"portico","input":{}}' \
  | "$PORTICO_ROOT/portico"
printf '%s\n' '{"operation":"portico.help","model":"portico","input":{"operation":"chat.generate"}}' \
  | "$PORTICO_ROOT/portico"
```

The following sends data upstream and incurs charges. Send only approved input. Check for exit code 0, `reply`, and `usage`.

```sh
printf '%s\n' '{"model":"gemini-3.8-flash","messages":[{"role":"user","content":"Reply with OK."}]}' |
  PORTICO_PORT="$PORTICO_PORT" PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token" \
  "$PORTICO_ROOT/portico"
```

## Replace a deployment

1. Keep the old trusted source, settings, stage, approval value, pinned Python, and key inputs together. For automated recovery, also save the commit ID, unprefixed tar and its approved SHA-256. Even for key rotation alone, update the inputs and redeploy. If you have a ledger, first complete each preset's shutdown and handover steps. Preserve UIDs and primary GIDs.
2. Build the new version elsewhere. After approval, complete `verify_review bundle`. Verify inputs separately because the review excludes key values and hashes.
3. Stop new requests. Follow the removal steps below using **the old source, deployment path, and approval value**. Keep the tokens. Switch to the new values and repeat installation, entrance service setup, and checks for everyone. If a step fails after removal, service stays down. Check compatibility with remaining state and ledgers before reinstalling.

### Recover from a failed replacement

The automated procedure saves the old source in the printed workspace under `old/` until the post-install review finishes. If installation fails at 5/6 and no `review.json` remains, it restores the old source to its original location. Restore service manually. Check for leftovers from removal or rollback and verify ledger compatibility. Restore the old key inputs and repeat the automated procedure with the saved commit ID, both approved SHA-256 values, the original unprefixed tar and the matching stage. If the new `review.json` remains, use the trusted new source for removal. If review or removal fails, fix the cause before overwriting anything. Finish with post-install acceptance. The entrance registration points to `portico-gateway`, so do not re-register it when replacing versions.

### Automated replacement

For an existing manual installation, use automation only if the retained copy matches an independently approved Git commit. In that copy, record its full 40-character commit ID in `COMMIT` and the current absolute deployment path in `ROOT` as root (one line each, no links or non-root write access). Check existing records before proceeding. For an archive without a verified commit, use manual replacement.

As the source owner, set `COMMIT` to the full 40-character lowercase hexadecimal commit ID. Keep `setup/` at the archive root. The [manual procedure](../../docs/operations.md#prepare-a-trusted-source-copy) uses a `source/` prefix and produces a different digest.

```sh
git --no-replace-objects archive --format=tar -o source.tar "$COMMIT"
```

Root never runs Git against the owner's repository. Local configuration and objects can affect the exported bytes even for a pinned commit. Obtain `COMMIT`, `SOURCE_SHA256` for the exact tar and `APPROVED_SHA256` for the stage's `review.json` from an independent reviewer over an authenticated channel separate from the source owner. Use 64 lowercase hex digits for each digest.

Root reviews the approved `setup/mac/redeploy.sh` and saves it at the root-controlled path `/private/var/root/portico-redeploy.sh`.

```sh
sudo /bin/sh /private/var/root/portico-redeploy.sh --python "$PYTHON_BIN" \
  "$COMMIT" "$SOURCE_SHA256" "$APPROVED_SHA256" "$ARCHIVE" "$STAGE"
```

Pass the approved framework launcher with `--python` and supply all five positional arguments. Before the commit, optionally add `--trusted /usr/local/src/portico` and `--bootstrap /var/root/portico-bootstrap` with your own directory paths. The paths shown are the defaults. Use absolute paths. Only root may own or write the interpreter, trusted copy, bootstrap directory and their ancestors. Avoid symlinks and parent traversal in these paths. Prepare the trusted parent first and reuse the same trusted location on every update.

Set `ARCHIVE` to the absolute path of a regular tar file up to 128 MiB and `STAGE` to the absolute path of the reviewed bundle directory. A regular user may own both. Their ancestors may be symlinks. The stage accepts directories and single-link regular files up to 512 MiB in total. Keep both outside the trusted copy and deployment. The stage must not contain either directory. Keep the trusted copy separate from Python and bootstrap inputs too.

Read the reason after `!! stopped at:`. The old deployment keeps running through step 3. Failures in steps 1 and 2 remove the temporary workspace.

| Step | Action | What to check if it stops |
| --- | --- | --- |
| Before 1/6 | Check paths and permissions. | Inspect the reported path, its ancestors and the trusted parent. |
| 1/6 | Copy the tar into a private workspace and check the copy against `SOURCE_SHA256`. | Check file type, size, free space and the independently approved digest. Reject a mismatch. |
| 2/6 | Check the global pax `comment` against `COMMIT`, inspect all entries, extract and record `COMMIT`. Copy the stage into the private workspace. | Use an unprefixed tar from the approved commit. Allow only regular files and directories with relative paths, no `..` components and no special permission bits. |
| 3/6 | Verify the private bundle and compare packaged sources with the commit. Check the worker bridge signature. Check the trusted copy, Python, key inputs and retained state. | Match the stage and approval to the commit. Check the Python path and hash and the reported input condition. Restore the installed version’s trusted copy if needed. If only `ROOT` is missing, write the current deployment’s absolute path into `ROOT` beside `COMMIT` as root. For `retained session identity conflict`, the reported ledger belongs to a lane name that is no longer configured but its UID is still in use, for example after renaming a lane. Confirm that nothing needs the old ledger, then move that directory out of the deployment as root and retry. |
| 4/6 | Skip removal on first install. Otherwise compare the displayed commit with the installation record and check the dry run. Enter exactly `y` only if both match. | Declining leaves the deployment unchanged. If removal started, follow [Resume removal](../../docs/operations.md#resume-removal). |
| 5/6 | Switch trusted copies and install from the private stage. | Check rollback, `review.json` and `old/` in the printed workspace. Follow [recovery](#recover-from-a-failed-replacement). |
| 6/6 | Verify the installation before deleting the old copy, private stage and workspace. | Check the installed files, launchd jobs, plists and sockets and any remaining workspace. Preserve the old copy while investigating. |

Success prints `redeployed <commit> (approval <approval value>)`.

### After replacement

The running gateway normally detects deployment file replacement within 5 seconds and waits up to 30 seconds for requests in progress before exiting. After launchd restarts it, the entrance user checks the TCP listener with `status` in [Keep the entrance running](#keep-the-entrance-running) and completes [Post-install acceptance](#post-install-acceptance). For an immediate restart or when first installing this feature, run `launchctl kickstart -k "gui/$(id -u)/${DEPLOYMENT_LABEL}.gateway"` in the entrance user's GUI session. If a call fails, record the time and have root read the logs in [Identify the failed step](#identify-the-failed-step).

## Removal

For a LaunchAgent, run one of these commands in the user's GUI session. Removal of the deployment also removes the LaunchDaemon.

```sh
"$PYTHON_BIN" -I -B "$AGENT" uninstall
# To delete the token file during removal
"$PYTHON_BIN" -I -B "$AGENT" uninstall --remove-token
```

Stop the entrance process and run as root. Run the second line only after verifying that the services, deployment root, and dedicated accounts shown by the first match the approved deployment target.

```sh
"$PYTHON_BIN" -B -m setup.mac.uninstall "$PORTICO_ROOT" "$APPROVED_SHA256"
"$PYTHON_BIN" -B -m setup.mac.uninstall "$PORTICO_ROOT" "$APPROVED_SHA256" --apply
test ! -e "$PORTICO_ROOT/review.json"
```

The default dry run lists targets. After applying removal, verify that the targeted system jobs, plists, deployment files, users, and groups are gone. If a session ledger exists, the output shows the retained path. Installation checks all retained directories under `state/sessions/`, including removed lanes. Keep the same UID/GID for each returning lane and do not reassign its numbers to another dedicated account.

External key inputs and pinned Python remain. Decide separately whether to revoke, retain, or delete keys.

## Identify the failed step

Record the failure time and have root read the logs for that interval. Since `--last` counts back from the time you run it, the relevant records can fall outside the window. Specify start and end times. In zsh, `log` is a built-in command, so use `/usr/bin/log`.

```sh
sudo /usr/bin/log show --start '2026-12-06 22:15:05' --end '2026-12-06 22:15:15' --style compact \
  --predicate 'subsystem == "portico-worker-bridge" OR eventMessage BEGINSWITH "portico-lane-gateway " OR eventMessage BEGINSWITH "portico-lane-daemon " OR eventMessage BEGINSWITH "portico-inference-worker " OR (process == "kernel" AND eventMessage CONTAINS "Sandbox")' \
  | grep -v '^Timestamp'
```

Events can include lane, host, error code, exception class, source filename and line, HTTP status, errno, exit code, signal and elapsed time. They exclude keys, bootstrap data, response bodies, and prompts. Seatbelt denials appear in kernel `Sandbox:` lines. Look for `Python` and `gemini-api` among entries for other system processes.

| Event | Meaning |
| --- | --- |
| `gateway_local_auth_rejected` | The HTTP entrance rejected local authentication and returned 401. |
| `gateway_peer_uid_mismatch` | The gateway could not verify the daemon UID and returned `unauthorized` at the entrance. |
| `gateway_response_received` | The gateway received a valid response from the lane daemon. Failure responses include `code`. |
| `daemon_peer_uid_mismatch`, `daemon_admitted` | The daemon rejected the peer UID or the request passed admission checks. |
| `supervisor_worker_launched`, `worker_exited`, `worker_reclaimed` | The worker started, the supervisor obtained its exit code or signal, and it reclaimed the lease and scratch space. |
| `worker_group_zombies_only` | Only for workers supervised as a process group. After termination the group probe still returned `EPERM` at the deadline, interpreted as only zombies remaining. |
| `supervisor_slot_failed`, `supervisor_slot_unavailable` | The supervisor could not confirm worker or workspace reclamation and closed that UID's slot. The next request cannot start in that slot either. |
| `supervisor_slot_cooling`, `supervisor_slot_recovered` | Retrying lease return failed. The slot stays on hold until the time in `until` (monotonic clock seconds). The supervisor logs recovery when it accepts the next request after that deadline. |
| `worker_seatbelt_applied`, `worker_key_claim_sent`, `worker_key_received` | The worker applied Seatbelt, sent the key claim, and received the key frame successfully. |
| `worker_key_eof`, `worker_key_length_invalid`, `worker_key_charset_invalid` | The key frame ended early, its length was out of range, or it contained invalid characters. |
| `upstream_http_status` | Upstream host and HTTP status. A 401 or 403 followed by `worker_provider_failure code=unauthorized` means the authorization failure came from upstream. |
| `upstream_dns_failed`, `upstream_connect_failed`, `upstream_tls_failed` | The upstream failure occurred during name resolution, connection, or TLS, respectively. |
| `worker_exception`, `worker_exception_frame` | Unexpected worker exception class and the filename and line number for each frame. |
| `bridge_peer_uid_failed`, `bridge_peer_executable_failed`, `bridge_peer_team_failed`, `bridge_peer_signature_failed` | The bridge rejected the peer UID, executable, Team ID, or signature. |
| `bridge_assignment_failed`, `bridge_lease_failed` | Claim frame or assignment mismatch, or rejection due to registration, expiry, or the single-use claim rule. |
| `bridge_credential_trimmed` | The shape specified `trim`, so the bridge stripped leading and trailing whitespace and newlines. |
| `bridge_credential_*`, `bridge_key_sent`, `bridge_send_failed` | The key failed validation, the bridge sent the key frame, or sending failed. |

### If the entrance is down

The generated LaunchAgent starts on load with `RunAtLoad=true`. Under `KeepAlive`, `SuccessfulExit=false` restarts it after abnormal exits. If it exits repeatedly in a short period, `ThrottleInterval=10` (seconds) limits launch frequency. A connection to the registered socket can also start the job after a normal exit. GUI logout stops it. If the plist remains, it starts at the next GUI login.

In a terminal in the entrance user's GUI session, use the same `PYTHON_BIN`, `AGENT`, and `DEPLOYMENT_LABEL` as above. Set `PORTICO_PORT` to the port specified with `install --port` (default 18765).

1. Run `"$PYTHON_BIN" -I -B "$AGENT" status` to check LaunchAgent registration, the gateway process and loopback TCP connectivity.
2. Run `lsof -nP -iTCP:"$PORTICO_PORT" -sTCP:LISTEN` to check the listener on `127.0.0.1` and its process.
3. Check recent launches with `tail -n 50 "$HOME/Library/Logs/portico-gateway.log"`. This file captures stdout and stderr.

   | Log | Meaning |
   | --- | --- |
   | `listen_failed` | An OS error when the broker started listening or while it ran caused exit code 1. A port conflict is one possible cause. |
   | `invalid_request` | The broker failed to load settings or assemble the service at startup. This includes token validation errors. |
   | `portico broker ready address=...` | The broker began listening on the displayed address at that time. |

   If the entrance script exits with `OSError` or `ValueError` before reaching the broker, it returns exit code 2 without a fixed log line.

4. Once the gateway process is running and listening, test `/v1/models` as described in [Post-install acceptance](#post-install-acceptance). Run the `curl` example from the [Linux entrance service section](../linux/README.md#keep-the-entrance-running-as-a-systemd-user-service) on the same port to pass headers through stdin. Verify that it returns enabled chat seats.

The HTTP/1.1 entrance supports `Expect: 100-continue`. You can use the header that curl automatically adds to large requests without changing it. The entrance checks authentication and body length before prompting the client to send the body if accepted. See the [HTTP contract](../../docs/contract.md).

You can restart a registered LaunchAgent manually.

```sh
launchctl kickstart -k "gui/$(id -u)/${DEPLOYMENT_LABEL}.gateway"
```

For a damaged or changed LaunchAgent, unload it if registered with `launchctl bootout "gui/$(id -u)/${DEPLOYMENT_LABEL}.gateway"` and confirm it stopped. Inspect `~/Library/LaunchAgents/<label>.gateway.plist` against the approved paths and arguments. Move any unexpected file without following links into a fresh private directory (0700) outside LaunchAgents. Once the plist is absent, run `"$PYTHON_BIN" -I -B "$AGENT" install --port "$PORTICO_PORT"` with the current deployment and repeat the authenticated HTTP check. The same `install` recreates a missing token file and preserves any valid existing value. If the existing file is damaged, fix permissions or restore its contents from a valid backup before retrying. If recovery is impossible, move the damaged file somewhere only the entrance user can access, retry, and have clients load the new file too.

If it goes down again immediately after restart, use `lsof` to check whether another process uses the same port. Run `stat -f '%Sp %Su' "$HOME/.config/portico/local-token"` to check token file type, mode, and owner. Use a regular file owned by the entrance user with mode 0600 or 0400. The contents must be a Bearer token of at least 32 ASCII characters excluding leading and trailing newlines. Startup fails if you specify a file and set `PORTICO_LOCAL_TOKEN`, so remove `PORTICO_LOCAL_TOKEN` from the entrance process environment.

If `/v1/models` succeeds but chat fails, check that the bridge and lanes are running. Have root check `verify_review installed` and the system logs. The entrance user checks reachability from the entrance with `postinstall_check.py`. See [Post-install acceptance](#post-install-acceptance) and [Identify the failed step](#identify-the-failed-step).

## Trust assumptions and when they fail

Trust root, deployment code, and the secret source for keys. Portico cannot protect keys from an entrance with administrative privileges or its processes. Peer verification breaks if users share dedicated UIDs or regular users can replace Python, code, or sockets.

On Mac, HTTP and CLI use `lane_owners(runtime_entry)` to build `{0, lane UID}` and pass it to the shared code. `LOCAL_PEERTOKEN` returns launchd (root) before accept and the lane UID afterward, so allow only those two. Keep the lane socket's parent directory root-owned and allow only root to create listening sockets. For diagnostics on communication, key frames, and worker exit and reclamation, pass logging functions from [`diagnostics.py`](../../runtime/mac/diagnostics.py) to the shared `observe`/`on_exception` hooks. Keep syslog and formatting that excludes values on the Mac side. [`lane_entry.py`](../../runtime/mac/lane_entry.py) uses a thin Mac relay for both API and CLI to preserve diagnostic injection.
