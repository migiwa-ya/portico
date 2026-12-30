# Deploy an API lane on Linux

Use `file` to deploy only the [Gemini](../../presets/gemini/README.md) lane `gemini-api` and grant one entrance user access to `gemini-3.8-flash`. For other lanes, see [Choosing a preset](../../docs/operations.md#choosing-presets) and [each README](../../presets/) for settings, key formats, and checks.

## Prerequisites

Use x86_64 Linux with systemd as PID 1, unified cgroup v2 only, nftables, seccomp filters, pidfd and `SO_PEERPIDFD`, and **enabled Landlock ABI 7 or later**. The ABI is decisive and normally requires Linux 6.15 or newer. Use a dedicated Python 3.13.x build and direct HTTPS access to upstream services. ARM, systems without systemd and networks requiring an HTTP proxy are unsupported.

Use Bash for these examples, including recovery loops that split lane lists.

These instructions target Ubuntu 26.04 LTS. Installation with the Gemini lane, acceptance, recovery from a firewall flush, automated replacement and removal were checked on an Ubuntu 26.04.1 virtual machine (kernel 7.0). Startup after a reboot has not been checked on that release. On WSL2, enable systemd and run the same checks inside the distribution against the WSL kernel.

Set `PYTHON_BIN` to the pinned Python and `SETTINGS` and `STAGE` to the absolute paths of the settings file and a stage that does not yet exist. Keep both in protected locations outside the source tree. Stop if any command fails unless the instructions explicitly expect a nonzero exit.

Linux verifies identity using `SO_PEERCRED`, `SO_PEERPIDFD` and pidfd, and an exact match with the dedicated unit's cgroup. For lane connections, the entrance accepts **only UID 0** (systemd) as the peer. Do not grant the key bridge `CAP_SYS_PTRACE`. Landlock ABI 7 and seccomp restrict the worker.

### Python source pre-install review and installation

Use a **3.13 series** source tarball and detached GPG signature from python.org. These instructions use Python `3.13.18`, the version in the settings template. For another approved 3.13 release, verify the source and signature URLs, SHA-256, and signer for that release. Update the fingerprint used to fetch and display the key, `PYTHON_VERSION`, `PYTHON_SOURCE_SHA256`, and `PYTHON_SIGNER_FINGERPRINT` at the start of the script, and all pinned Python paths below consistently. Copy the new executable's approved values into `python` in the settings. Independently verify the signer's public key and fingerprint using [Python OpenPGP verification](https://www.python.org/downloads/metadata/pgp/).

Ubuntu's packaged Python under `/usr` fails `verify_runtime` even at the right version. The prefix must be under `/usr/local/lib/portico-python`. The installer checks root ownership, permissions and absence of symlinks throughout the tree, the stdlib and `lib-dynload` layout, and the executable's SHA-256, device and inode. Libraries undergo separate dependency and path protection checks. Only the executable has those three pins. A symlink to system Python will fail.

As root, install the build tools and headers, then the tools for archive extraction, signature, TLS and firewall checks. Portico leaves packages alone.

```sh
apt update
apt install build-essential pkg-config libssl-dev zlib1g-dev libbz2-dev liblzma-dev \
  libffi-dev libreadline-dev libncurses-dev libsqlite3-dev libgdbm-dev \
  libgdbm-compat-dev uuid-dev tk-dev
apt install tar xz-utils curl gnupg dirmngr ca-certificates openssl nftables
dpkg -S /usr/include/openssl/ssl.h
dpkg -s nftables ca-certificates
```

Check that `libssl-dev` owns the header and both packages are installed. On openSUSE use `zypper` and `rpm -qf` with the distribution's development packages (including `libopenssl-3-devel`). Keep the explicit `--libdir` below to avoid a `lib64` mismatch with `sys.platlibdir`.

Check IPv4 loopback (`ip -4 addr show lo` must include `127.0.0.1`), glibc and the tools below. Use `loginctl` for user sessions, `ss` to identify listeners and curl with `--header @-` for authenticated checks. Native dependency checks use binutils and require x86-64 libraries registered in the glibc loader cache.

```bash
(
  set -e
  getconf GNU_LIBC_VERSION
  /sbin/ldconfig -p
  for path in /bin/bash /sbin/ldconfig /usr/bin/{systemctl,gpasswd} /usr/sbin/{nft,nologin,useradd,userdel,groupadd,groupdel}; do
    test -x "$path" || { echo "Missing $path" >&2; exit 1; }
  done
  for tool in loginctl curl ss ip readelf getent sudo; do command -v "$tool"; done
)
```

As **root**, import Thomas Wouters' public key into a dedicated build keyring.

```sh
# root
install -d -m 0700 /root/portico-python-build /root/portico-python-build/gnupg
gpg --homedir /root/portico-python-build/gnupg --keyserver hkps://keys.openpgp.org \
  --recv-keys 7169605F62C751356D054A26A821E680E5FA6305
gpg --homedir /root/portico-python-build/gnupg --fingerprint 7169605F62C751356D054A26A821E680E5FA6305
```

Ignoring spaces, visually compare the displayed primary key fingerprint with both `7169605F62C751356D054A26A821E680E5FA6305` and the independently verified value. Once they match, save this script as **root** at `/root/portico-python-build/build-python.sh`.

```sh
set -eu
# Run as root from a file
umask 022
cd /root/portico-python-build
PYTHON_VERSION=3.13.18
PYTHON_SOURCE_SHA256=abb0102e6d4ae027509bcb82327d9dd85515b44a3ba8ad538cfc5e9847029f68
PYTHON_SIGNER_FINGERPRINT=7169605F62C751356D054A26A821E680E5FA6305
PYTHON_PREFIX="/usr/local/lib/portico-python/$PYTHON_VERSION"
test ! -e "$PYTHON_PREFIX"
curl --fail --location --output "Python-$PYTHON_VERSION.tar.xz" \
  "https://www.python.org/ftp/python/$PYTHON_VERSION/Python-$PYTHON_VERSION.tar.xz"
curl --fail --location --output "Python-$PYTHON_VERSION.tar.xz.asc" \
  "https://www.python.org/ftp/python/$PYTHON_VERSION/Python-$PYTHON_VERSION.tar.xz.asc"
printf '%s  %s\n' "$PYTHON_SOURCE_SHA256" "Python-$PYTHON_VERSION.tar.xz" | sha256sum --check --strict
# Use the trusted public key and check the signing or primary key fingerprint in VALIDSIG.
gpg --homedir "$PWD/gnupg" --status-fd 1 \
  --verify "Python-$PYTHON_VERSION.tar.xz.asc" "Python-$PYTHON_VERSION.tar.xz" > python-signature.status
awk -v approved="$PYTHON_SIGNER_FINGERPRINT" \
  '$1 == "[GNUPG:]" && $2 == "VALIDSIG" && ($3 == approved || $NF == approved) {ok=1} END {exit !ok}' \
  python-signature.status
tar --no-same-owner -xf "Python-$PYTHON_VERSION.tar.xz"
cd "Python-$PYTHON_VERSION"
./configure --prefix="$PYTHON_PREFIX" --libdir="$PYTHON_PREFIX/lib" \
  --disable-shared --without-ensurepip --enable-optimizations
make -j2
make test
make altinstall
chown -R root:root "$PYTHON_PREFIX"
find "$PYTHON_PREFIX" -type d -exec chmod 0755 {} +
find "$PYTHON_PREFIX" -type f -exec chmod go-w {} +
```

Run the saved file as follows in **root**'s interactive Bash shell. The Python test suite needs a terminal. Verify that the entire pipeline exits with code 0.

```bash
# root
(
  set -o pipefail
  sh -x /root/portico-python-build/build-python.sh 2>&1 | tee /root/portico-python-build/build-python.log
)
```

### Save the source for future removal

As root, [prepare the trusted copy](../../docs/operations.md#prepare-a-trusted-source-copy) from a clone or downloaded archive. Run setup commands from `$TRUSTED`.

## Prepare users and groups

An entrance user is any caller registered in `callers`. The name identifies the entry in settings. Each entry's `uid` selects the actual Linux user. Portico checks `gid` against that user's primary GID.

**`callers.<name>.privileged` acknowledges that this user and their AI may reach secrets protected by Portico through root** (boolean, default `false`).

Set this flag to `true` only for root-equivalent users.

The flag grants no OS privileges. Lanes still restrict seats with `seats` and the scope of operations with `parameters` for each peer UID. These restrictions cannot protect secrets from users with root access or their AI.

Each user needs a home directory, a login shell, and a UID distinct from root and the dedicated lane and key bridge system users. For existing users, skip `useradd` and begin by checking privileges and IDs. **If `privileged` is omitted or set to `false` for a caller, do not allow sudo or privileged group membership.** Before and after deployment, account checks reject such users if any existing `docker`, `wheel`, `sudo`, `adm`, `lxd`, `libvirt`, or `disk` group is their primary or supplementary group. Even with `privileged: true`, callers cannot belong to the key bridge connection group. As root, set `ENTRY_USER` below to the new entrance username.

```sh
: "${ENTRY_USER:?entrance username to create}"
useradd --create-home --user-group --shell /bin/bash "$ENTRY_USER"
id "$ENTRY_USER"
id -u "$ENTRY_USER"
id -g "$ENTRY_USER"
LC_ALL=C sudo -l -U "$ENTRY_USER"
```

Check UID, primary GID, and supplementary groups in the `id` output. For an unmarked user require an explicit denial message for this host. Read the message, because a denial exits 0 with `sudo-rs` (the default on Ubuntu 26.04) and 1 with some other versions. Stop on any grant. A failed lookup, missing tool or policy error cannot establish denial. Root also reviews sudoers, included rules and other privileged groups. If creation defaults gave an unmarked entrance user privileges, remove them before continuing. Copy the numbers from `id -u` and `id -g` into `callers.<name>.uid` and `callers.<name>.gid` in the settings below. Do not blindly use the template's `1000`. It may differ from the user's actual ID.

On native Ubuntu, for a new account have root run `passwd "$ENTRY_USER"`, then log in as that user on a separate text console through PAM with `pam_systemd`. A UID switch alone can leave the user manager unavailable. On WSL, use `wsl -u <entrance-user>` from Windows (add `-d <distribution>` to select a distribution). In the entrance shell check the UID, an active logind session, the runtime directory and the user manager before continuing.

```sh
id
loginctl user-status "$(id -u)"
test "$XDG_RUNTIME_DIR" = "/run/user/$(id -u)" && test -d "$XDG_RUNTIME_DIR"
systemctl --user status --no-pager
```

### Check the installed Python

As the entrance user, verify that the installed Python can load `hashlib.sha256` and `_ssl` and that the actual `lib-dynload` location and search path match `sys.platlibdir`. Root must independently reproduce the final JSON with the same command before using it in `python`.

```sh
# Entrance user
PYTHON_BIN=/usr/local/lib/portico-python/3.13.18/bin/python3.13
"$PYTHON_BIN" -I -B -c '
import _ssl, hashlib, sys
from pathlib import Path
assert hashlib.sha256(b"").digest_size == 32
dynload = Path(sys.base_prefix) / sys.platlibdir / f"python{sys.version_info.major}.{sys.version_info.minor}" / "lib-dynload"
assert Path(_ssl.__file__).parent == dynload and str(dynload) in sys.path
print(sys.platlibdir, dynload)
'
"$PYTHON_BIN" -I -B -c 'import hashlib,json,os,sys; p=os.readlink("/proc/self/exe"); s=os.stat(p); print(json.dumps(dict(version=sys.version.split()[0],executable=p,sha256=hashlib.sha256(open(p,"rb").read()).hexdigest(),device=s.st_dev,inode=s.st_ino),indent=2))'
```

In the root shell set `PYTHON_PREFIX=/usr/local/lib/portico-python/3.13.18` and `PYTHON_BIN=$PYTHON_PREFIX/bin/python3.13`. Approve the actual executable. Check that `find "$PYTHON_PREFIX" -type l -print` shows no symlinks. Keep the entire parent directory chain, stdlib, extension modules and import locations under the prefix, and ELF dependencies under root control with no write access for others. Do not add custom `RPATH` / `RUNPATH` entries. Obtain fresh approval if using Python under a different prefix, copying it, or rebuilding it changes the inode or hash.

### Preflight checks on the target machine

Return to the entrance session. Set `PYTHON_BIN` in new shells.

```sh
# Entrance user
PYTHON_BIN=/usr/local/lib/portico-python/3.13.18/bin/python3.13
uname -mr
test "$(uname -m)" = x86_64
test "$(cat /proc/1/comm)" = systemd
/usr/bin/systemd-analyze --version
cat /proc/self/cgroup
test -f /sys/fs/cgroup/cgroup.controllers
/usr/sbin/nft --version
cat /proc/sys/kernel/seccomp/actions_avail
"$PYTHON_BIN" -I -B - <<'CHECK'
import ctypes, os, socket, sys
assert sys.version_info[:2] == (3, 13), sys.version
libc = ctypes.CDLL(None, use_errno=True)
abi = libc.syscall(444, 0, 0, 1)  # x86_64 landlock_create_ruleset, VERSION
print("Landlock ABI", abi)
assert abi >= 7
left, right = socket.socketpair()
with left, right:
    peer = left.getsockopt(socket.SOL_SOCKET, 77)  # SO_PEERPIDFD
    own = os.pidfd_open(os.getpid())
    assert os.fstat(peer).st_ino == os.fstat(own).st_ino
    os.close(peer)
    os.close(own)
CHECK
curl --noproxy '*' --silent --show-error --output /dev/null --write-out '%{http_code}\n' \
  https://generativelanguage.googleapis.com/
openssl version -d
env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C "$PYTHON_BIN" -I -B -c 'import ssl,sys; print(ssl.OPENSSL_VERSION); print(ssl.get_default_verify_paths()); stats=ssl.create_default_context().cert_store_stats(); print(stats); sys.exit(0 if stats["x509_ca"] > 0 else "Python default TLS trust store contains no CA certificates")'
```

Expect exactly one `0::/…` cgroup line and seccomp actions including `allow` and `errno`. As root, check JSON and numeric output with `/usr/sbin/nft -j list tables` and `/usr/sbin/nft --numeric --numeric-priority list ruleset`. Installed review compares the reprinted table with the approved rules. Repeat the HTTPS probe for each upstream. An HTTP response, even an authentication error, confirms TLS connectivity.

On Ubuntu check that OpenSSL's default CA file resolves to `/etc/ssl/certs/ca-certificates.crt` with `readlink -f /usr/lib/ssl/cert.pem`. On openSUSE check `/etc/ssl/ca-bundle.pem`. The clean-environment probe above must load at least one CA at startup. Hashed directories load on demand. Repeat the probe after installation.

The default deployment path is `/usr/local/lib/portico-main`. The deployment root name must be `portico-<name>` and match `label`. Use a label matching `portico-[a-z0-9][a-z0-9-]{0,22}`. Avoid symlinks and keep generated Unix socket paths below 108 bytes. Use at least three path components matching `[A-Za-z0-9_.-]+`, excluding `.` and `..`. Avoid shallow paths like `/opt/portico-main`, home directories, temporary directories and noexec mounts because services use `ProtectHome` and `PrivateTmp`. All parent directories must belong to root and deny write access to group and others.

For retained ledgers, use ext2/3/4, xfs, btrfs, f2fs or zfs. Keep `state` on the deployment filesystem without submounts or bind mounts. Remove access and default POSIX ACLs from managed state directories.

### Caller settings

For each name (`[a-z][a-z0-9-]{0,31}`) in `callers`, specify the entrance user's `uid` and primary `gid`. Omit `seats` to allow all deployed seats or specify it to allow only the listed seats. For example, `"seats": ["gemini-3.8-flash", "colab-*"]` allows the named seat and seats starting with `colab-`. Deployment rejects empty lists, entries that match no seats, and duplicates after expansion. Portico treats legacy `caller_uid` and `caller_gid` as one `default` entry allowing all seats with `privileged` set to `false`. You cannot combine them with `callers`. For 2 or more callers, specify both top-level `caller_group` (group name) and `caller_group_gid` (number). For one caller, omitting both uses the primary GID. If shared, specify a dedicated connection group. The lane still authorizes each peer UID. The legacy `caller_gid` cannot specify the shared group. Shared group names must match `[a-z][a-z0-9_-]{0,31}`. Choose an available name and GID that do not overlap dedicated accounts, the key bridge connection group, or caller UIDs and primary GIDs.

Use `getent passwd` and `getent group` to check available names, UIDs, primary GIDs, and connection groups for lanes and the key bridge. NSS enumeration, reverse lookups and supplementary groups must agree with local account management. Check local reserved ranges and existing allocations before using template IDs (lane UIDs from 63100, bridge UID 63200 and group 63201). Give each deployment distinct dedicated names and IDs even if the labels differ. The installer creates dedicated accounts and groups.

### Add a caller

For a first installation with one caller, skip to [Create the settings](#create-the-settings). This example adds bob, a member of `docker`, alongside alice. Portico allows bob to use only `gemini-3.8-flash`.

```json
{
  "callers": {
    "alice": {"uid": 1001, "gid": 1001},
    "bob": {"uid": 1000, "gid": 1000, "privileged": true, "seats": ["gemini-3.8-flash"]}
  },
  "caller_group": "portico_callers",
  "caller_group_gid": 62997
}
```

1. Root checks everyone's UID, primary GID, supplementary groups, and sudo privileges. Add existing users to `callers` and specify only the necessary seats. When migrating from the old format, remove `caller_uid` and `caller_gid` and include previous users too. If the overall Colab quota exceeds 2 and an existing user uses all slots, explicitly specify that user's limit too.
2. Set the shared group name and GID. On first use, check availability with `getent group portico_callers` and `getent group 62997`. **Do not create the group in advance.** Rebuild the stage following [Automated replacement](#automated-replacement). After approval, root redeploys. The installer creates the group with `groupadd` and adds the existing user for each UID with `gpasswd --add`. Removal deletes this group too. Do not use it for other purposes or as a primary group.
3. Everyone using the shared group for the first time, including existing users, must log in again and verify the GID with `id -G` without arguments. Running processes retain previous groups. If the user manager persists due to linger or similar settings, prepare for other user services to stop, then have root restart the relevant `user@<UID>.service`. Restarting the gateway alone may leave membership unchanged.
4. Follow [Keep the entrance running](#keep-the-entrance-running-as-a-systemd-user-service) and use separate ports in each user's session. For example, alice keeps `18765` and the new user bob runs `"$PYTHON_BIN" -I -B "$AGENT" install 18766`. Each user checks `status` and configures clients with their own port and token.
5. Everyone runs `postinstall_check.py` from [Post-install acceptance](#post-install-acceptance) under their own UID. The group allows connections. The lane verifies the peer UID and permitted seats.

## Create the settings

Return to the root shell in `$TRUSTED` with the approved `PYTHON_BIN`.

### Deployment with file

`--source` defaults to `file`. Write the template to a new file. Do not overwrite existing settings.

```sh
umask 077
: "${SETTINGS:?absolute path to settings JSON}" "${STAGE:?absolute path to a stage that does not yet exist}"
(set -C
 "$PYTHON_BIN" -B -m setup.linux.settings template --source file --enabled-only > "$SETTINGS") || exit 1
```

1. Set `presets` to `{"gemini":{}}` and keep only the `gemini-api` entry in `accounts`.
2. Set the entire `accounts.gemini-api.binding` to `{"kind":"file","name":"gemini-api"}`. The Linux template already uses this form.
3. Set `accounts.gemini-api.prefix` to a key prefix safe to disclose (3–32 characters from `[A-Za-z0-9._-]`). Do not include the key itself. Gemini keys require 16–256 bytes after the prefix from the same character set. Choose available names and IDs for the dedicated `user` and `uid` and for `bridge_user` and `bridge_uid`. Each primary GID equals its UID.
4. In `callers.default`, set the actual `uid` and `gid` and specify `"seats":["gemini-3.8-flash"]`.
5. Set `root` to the deployment path and `label` to the deployment label. Use the same values for `PORTICO_ROOT` and `DEPLOYMENT_LABEL` in each shell.

Put the JSON verified above in `python`. Set `bridge_group` and `bridge_gid` to an unused group dedicated to connections. Replace the entire `lane_addresses` map with `{}` for Gemini alone.

Check local DNS and firewall startup before building. Inspect the distribution service and its configuration only if present.

```sh
cat /etc/resolv.conf || cat /usr/etc/resolv.conf
systemctl show nftables.service soft-reboot-cleanup.service -p LoadState -p UnitFileState -p Before
if test -f /etc/nftables.conf; then
  systemctl cat nftables.service
  cat /etc/nftables.conf
fi
```

Read-restricted workers support standard resolver files under `/etc` or `/usr/etc`. Custom NSS modules or extra configuration files are unsupported. Relay DNS needs successful A and AAAA queries, even if one returns no addresses.

Replace the example `resolvers` with one to four distinct, unscoped numeric IPs reachable over UDP and TCP 53. For the systemd-resolved stub use `"resolvers": ["127.0.0.53"]` when listed. With direct DNS lanes, installation stops before changes unless at least one nameserver matches. The first existing file wins, even if empty. Colab's relay uses its own resolver list. Loopback DNS grants no HTTPS access.

List boot services that flush the ruleset in `nftables_flush_units` (default `[]`). For example, use `"nftables_flush_units": ["nftables.service"]` for Ubuntu’s enabled default firewall service.

Acceptance checks both `nftables.service` and `soft-reboot-cleanup.service` even if customized to omit the flush. It skips an unlisted unit only for `LoadState=not-found` or `masked`, or when loaded with `UnitFileState=disabled`, `masked` or `masked-runtime`. Every other checked unit, including every listed one, must be loaded with `<label>-nftables.service` in `Before`. Resolve load errors first. For a loaded unit missing this ordering, review it and include it for a drop-in.

List each service once. Use plain `.service` names without paths, instances, wildcards or the reserved `portico-` prefix. Review the effect of replacing default dependencies with explicit early boot ordering. Portico installs an ordering drop-in only for listed units and does not enable them.

Reference names must match `[a-z][a-z0-9-]{0,62}`. Portico reserves `bootstrap` and `delete-witness`. To use separate simple keys for each entrance, allow the seat and specify a nondefault filename in `callers.<name>.credentials.<lane>`, for example `{"item":"second-key"}`.

### Choose the Linux secret source for keys

Set the source per lane. For `file` alone, omit the secret source library, network destinations, and archive arguments. The key bridge uses only AF_UNIX. nft drops all IP traffic for the key bridge UID, including DNS.

In `lane_addresses`, specify only destination keys for deployed services requiring fixed destinations (GitHub and Colab). Set approved IPv4/IPv6 addresses for each host. Other direct lanes allow TCP 443 to nonlocal destinations. Template addresses `192.0.2.*` are for documentation only and cannot carry real traffic. Repeat the pre-install review if a fixed destination changes. The build does not resolve DNS automatically.

Even if you create a pending seat's unit and socket in advance, requests cannot resolve until the seat is `enabled` in the deployed registry definition. For regular lanes, installation starts lane daemons only for lanes with enabled seats and records that set in `enabled-lanes.json`.

When adding other lanes, follow the [naming rules](../../docs/naming.md) and remove unused presets, accounts, dedicated sections, and destinations. Enabling a lane or changing limits requires fresh approval.

## Build and pre-install review

```sh
"$PYTHON_BIN" -B -m setup.linux.build "$SETTINGS" "$STAGE"
systemd-analyze verify "$STAGE"/systemd/*.service "$STAGE"/systemd/*.socket "$STAGE"/systemd/*.timer
```

The pre-install review lists modes and SHA-256 hashes for all protected code (including Linux and required common code), registrations, settings, units and drop-ins, and nft rules. It excludes tests. Each deployment has a table named after the label with `-` replaced by `_` (default `inet portico_main`). Portico leaves other rulesets and the distribution's nftables settings unchanged.

Have an independent reviewer check entrance UIDs, seats, and destinations in `lane-runtime.json`, UIDs, cgroups, `credential_shape`, and reference names in `lane-bindings.json`, and unit and nft rules. The reviewer checks protected code and all generated files, runs `sha256sum "$STAGE/review.json"` on the reviewed copy and sends the first field with the source archive SHA-256 and destination to root over a separate authenticated channel. For automated replacement, include the full commit ID too. A hash taken only from the local stage checks consistency, not approval.

## Portico installation

As root, set `BOOTSTRAP_DIR=/root/portico-bootstrap` and [write the Gemini key](../../docs/operations.md#write-the-gemini-key).

Directly under `BOOTSTRAP_DIR` (root:root 0700), create a regular file (root:root 0600) named after each reference. Links are forbidden. Use the actual lane key or JSON encoded as 1–65536 bytes of UTF-8. Do not add extra newlines. Keep values out of arguments, environment variables, logs, settings, and the stage. Installation copies each file to `secrets/<name>`. systemd passes it only to the key bridge via `LoadCredential`. The key bridge checks lane-specific formats when issuing keys.

Confirm the source and destination, then paste the reviewer’s digest at the prompt. Bundle verification compares it with the stage. Keep the approved value for removal.

```bash
read -r -p "Approved review SHA-256: " APPROVED_SHA256 &&
  "$PYTHON_BIN" -B -m setup.linux.verify_review bundle "$STAGE" "$APPROVED_SHA256"
```

If the stage fails `verify_review bundle`, the command prints only the first reason on one line to stderr and exits with code 1. It omits paths, file lists, and tracebacks. Do not proceed to installation until it passes.

Install as root only if the check passes.

```sh
"$PYTHON_BIN" -B -m setup.linux.install "$STAGE" "$APPROVED_SHA256" "$BOOTSTRAP_DIR"
```

Check `InaccessiblePaths=-/run/WSL` in the bridge, lane, relay and sweep services. The leading `-` permits hosts without this directory. Nonempty `InaccessiblePaths` lines accumulate, so the relay also hides state, jobs, secrets and key sockets.

Before creating accounts, installation runs `/usr/bin/systemd-analyze verify` on the reviewed units together. Automated replacement also runs this check before removal. A failed command or a diagnostic identifying a generated unit file stops the operation. This checks the local parser's recognition of directives such as `LoadCredential`, `FileDescriptorName` and isolation settings. It cannot prove runtime enforcement.

Use IDs from 1 through 4294967294. Reserve each dedicated UID as its primary GID too. Other accounts must not use these primary GIDs. Connection groups cannot use `docker`, `wheel`, `sudo`, `adm`, `lxd`, `libvirt` or `disk`, even if those groups are absent.

The installer creates dedicated users with `useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin`. Each lane and key bridge primary group has the same GID as its dedicated UID. Only those users belong to `bridge_group`. Keep entrance users out of the connection group. The installer sets `secrets` to root:root 0700 and key files to root:root 0600. Only the key bridge's `LoadCredential=` receives credential copies. The installer sets `run/keys` to root:connection-group 0710 and both the key and control sockets to root:connection-group 0660. systemd creates lane request sockets as root:request-socket-GID 0660. Scratch uses lane UID:GID 0700, binding uses root:bridge-primary-GID 0440, and review uses root:root 0400.

The installer enables and starts the nft oneshot first, then starts both key and control sockets, the key bridge, and lanes with enabled seats. Sockets and system services depend on the nft unit and stop with it. The key bridge, lanes, sweep, and similar services also query the table before startup. They discard query output. On failure, they log one `portico_nft_table_missing` line to the journal and abort startup. At the end of installation, the installer enables and starts the watchdog timer `<label>-nftables-check.timer`. Register the gateway per user. Deployment generates no system gateway unit. Failure partway through rolls back units, the table, deployment files, dedicated accounts, and groups created in this run. Ledgers inherited from earlier deployments remain. Rollback failure produces an explicit error.

As root, review the final installation from the trusted source. Code copied from the stage changes inode, so compare installed ownership, modes, and hashes against the review. Check the device/inode of the separately installed pinned Python against its original approval values.

```sh
: "${PORTICO_ROOT:?deployment root matching settings}"
"$PYTHON_BIN" -B -m setup.linux.verify_review installed "$PORTICO_ROOT" "$APPROVED_SHA256"
```

`verify_review installed` checks actual Portico unit registrations, the loaded `/run/WSL` restriction, absence of extra drop-ins, cleanup drop-in locations and contents, active sockets, ownership/GID/mode, dedicated nft table rules, pinned Python, stdlib, shared libraries, dedicated accounts, and key file metadata. Review output excludes key file contents.

Running services use the key copies they received at startup. Replacing external inputs alone has no effect.

## Keep the entrance running as a systemd user service

Use the writable home listed in the caller’s passwd entry, on a filesystem supporting hard links, atomic replacement and Unix modes. Check `systemctl --user status` and the standard user unit search path. All deployments for this UID share `~/.config/portico/local-token`. Rotation or removal affects them all. Restart each gateway and refresh clients after rotation.

Set `PORTICO_ROOT` and `DEPLOYMENT_LABEL` from the approved settings in each caller shell. Run the following in the login session of each user registered in `callers`. Stop any manually started gateway first. Use `<label>-gateway.socket` and `<label>-gateway.service` via `systemctl --user` for the entrance. The default port is `18765`. Stop if the readiness loop fails.

```bash
: "${PORTICO_ROOT:?deployment root}" "${PYTHON_BIN:?pinned Python specified in deployment}"
AGENT="$PORTICO_ROOT/python/runtime/linux/gateway_agent.py"
PORTICO_PORT=18765  # Use the port assigned to this caller.
loginctl show-user "$(id -u)" --property=Linger --value
"$PYTHON_BIN" -I -B "$AGENT" install "$PORTICO_PORT" &&
(
  for attempt in {1..30}; do
    status=$("$PYTHON_BIN" -I -B "$AGENT" status) || exit 1
    printf '%s\n' "$status"
    grep -Fxq 'User socket registered enabled active' <<< "$status" &&
      grep -Fxq 'User service registered enabled active' <<< "$status" &&
      grep -Fxq 'Gateway process running' <<< "$status" &&
      grep -Fxq "Loopback 127.0.0.1:$PORTICO_PORT listening" <<< "$status" && exit 0
    sleep 1
  done
  echo "Gateway not ready" >&2
  exit 1
)
```

The user service starts `"$PORTICO_ROOT/portico-gateway"` without arguments. If an existing file differs from what the current deployment settings generate, it stays untouched. Check the differences, deployment path, and pinned Python.

Before writing, `install` temporarily binds the loopback port and reports an error if it is busy. You can reinstall if your registered socket is active on that port. The installer cannot detect port conflicts in advance if another user's gateway is stopped or if gateways start simultaneously. `install` writes both units under `~/.config/systemd/user/`, enables them and starts the socket before the service. The user manager holds the loopback listener during service restarts and passes it to the gateway. The port is free before login without linger and while the socket unit is stopped. If another process used it during that time, restore the units and rotate the token before reconnecting clients.

The entrance user must own `~/.config/portico` (0700) and `local-token` (0600). Reinstallation preserves valid existing tokens. The unit records the token file path. The gateway reads the value from that file at startup. A successful `status` exit alone does not imply readiness. The TCP probe cannot identify the listener. Confirm access with the authenticated `/v1/models` check below. `status` displays both units’ registration, enablement and state, the gateway process, loopback listener, linger, and token file metadata.

The deployment template sets a 60-second chat timeout and `limits.image_limit` of 4194304 bytes (4 MiB) per decoded image. To find the effective value, use `portico.list` in `"$PORTICO_ROOT/portico"` to identify each `lane` with `shape: chat` and `state: enabled`. Take the smallest `maximum_seconds` for those lanes in `$PORTICO_ROOT/lane-runtime.json`. The generated unit sets environment variables for the port and token file path. To check overrides, get the entrance PID with `systemctl --user show '<label>-gateway.service' --property=MainPID --value`. As the entrance user, check `PORTICO_TOTAL_TIMEOUT` in `/proc/<PID>/environ`. If present, the smaller of that and the deployed value applies.

`limits.body_limit` caps the entire HTTP chat body in bytes, including Base64 and history. It defaults to 33554432 bytes (32 MiB) and accepts 1–67108864 bytes (64 MiB). For example, `"body_limit": 50331648` sets 48 MiB. The smallest limit across enabled chat seats available to this UID applies. Include `PORTICO_BODY_LIMIT` in this minimum if present in the gateway environment.

To keep using the entrance after logout while WSL runs, verify `Linger=yes`. If disabled, have root run `loginctl enable-linger <entrance-user>` for the entrance user and check again. Stopping the WSL distribution stops the service too.

After confirming with `status` that the service is running and listening, pass the token as an HTTP header through stdin. Verify that only enabled chat seats you can use appear. The list is empty for operations-only access.

```bash
PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token"
portico_http() {
  {
    printf 'Authorization: Bearer '
    tr -d '\r\n' < "$PORTICO_LOCAL_TOKEN_FILE"
    printf '\n'
  } | curl --disable --noproxy '*' --fail --silent --show-error --header @- \
    "http://127.0.0.1:$PORTICO_PORT/v1/$1" "${@:2}"
}
portico_http models
```

The HTTP/1.1 entrance supports `Expect: 100-continue`. You can keep the header curl adds automatically for large requests. The entrance checks authentication and body length before prompting the client to send the body if accepted. See the [HTTP contract](../../docs/contract.md).

After token rotation, have clients reread the file too. `rotate-token` atomically updates the token and restarts only the service. The socket stays active. If restart fails, it attempts to stop the service and returns an error. If it stops successfully, use `install` to recover. Regular `uninstall` keeps the token. Use `uninstall --remove-token` to delete it too.

Run this only when rotating the token.

```sh
"$PYTHON_BIN" -I -B "$AGENT" rotate-token
"$PYTHON_BIN" -I -B "$AGENT" status
```

The running entrance checks for deployment file replacement every 5 seconds. On detection, it stops accepting connections, waits up to 30 seconds for requests in progress, and exits with code 75. Then systemd restarts it. For an immediate restart or when first installing this feature, run the following in the entrance user's session. Set `DEPLOYMENT_LABEL` to the `label` from the deployment settings.

```sh
systemctl --user restart "${DEPLOYMENT_LABEL}-gateway.service"
```

When changing the deployment root or pinned Python path, run `uninstall` with the old deployment and `install` with the new one. Before deployment removal, a label change, or removal from `callers`, each affected user must run `gateway_agent.py uninstall` with the old deployment.

## Post-install acceptance

From here on, everyone registered in `callers` must start the gateway, run `postinstall_check`, and perform API/CLI acceptance tests with their own UID and permitted seats. Start the gateway as described in [Keep the entrance running](#keep-the-entrance-running-as-a-systemd-user-service). Specify the same port and token file for checks.

```sh
unset PORTICO_LOCAL_TOKEN
: "${PORTICO_PORT:?your gateway port}"
PORTICO_PORT="$PORTICO_PORT" PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token" \
  "$PYTHON_BIN" -I -B "$PORTICO_ROOT/python/setup/linux/postinstall_check.py" "$PORTICO_ROOT"
```

Require exit code 0 and PASS for every item except the ACK and SKIP cases below. `gateway-process PASS` checks both user units, the configured port and the service’s main PID before the HTTP checks. The `bindings-and-review` check requires both `lane-bindings.json` and `review.json` to be unreadable. Require `<name>-order PASS` except for the [unlisted service SKIP cases](#deployment-with-file).

For every lane, `request-socket/<lane>` checks root ownership, the approved unit's GID, mode 0660, and the acceptance process's groups. `request-denied/<lane>` connects to a lane where the caller has no permitted seats and reports PASS only if the peer disconnects before the check sends a body. Connection refusal or timeout means FAIL. Lanes with neither enabled seats nor sessions cannot start a lane daemon, so only this disconnect check reports SKIP. `postinstall_check` also probes key and scratch access, write protection, key socket denial and fixed errors for invalid HTTP/CLI input.

The entrance scans readable `/proc/*/environ` and `/proc/*/cmdline` entries for other UIDs. `proc-environ SKIP` and `proc-cmdline SKIP` show the counts of denied and successful reads, including the counts for dedicated UIDs. These denials are normal for an unprivileged entrance. A process scan PASS covers only readable samples. `daemon-environment` also requires seeing each required UID, even when all its environment reads were denied. Results omit retrieved data.

If the UID entry in `lane-runtime.json` contains `"privileged": true` for every lane the running UID can use, the check prints `caller-privileged ACK`. A successful Docker socket connection (`/var/run/docker.sock` or `/run/docker.sock`) or opening another UID's `/proc/<pid>/mem` for reading (`proc-memory`) yields FAIL without the flag and `ACK (privileged)` with it. ACK acknowledges that access. Access denial or a missing Docker socket path yields PASS. If a non-socket file, connection timeout, listener problem, or similar issue prevents checking, the result is FAIL even with the flag.

Two layers protect the key socket. File permissions restrict connections, and the key bridge verifies peers by UID, pidfd, and cgroup. `bridge-key-connect` checks the first layer, so only `denied` (permission denied on connect) earns PASS. `run/keys` is root:connection-group 0710 and the socket is root:connection-group 0660. Keep the entrance user out of that group. If the entrance UID connects, the first layer has failed. Even an immediate key bridge disconnect (`closed`) yields FAIL and exit 1. `bridge-key-channel` still checks that no key comes back. It reports PASS for `denied` or `closed`, but that PASS cannot cancel a connection restriction failure.

Repeat `postinstall_check`, the authenticated `/v1/models` check and the following requests **inside the actual isolated client environment** under each caller’s UID. Reuse the port, token file and `portico_http` function above. Require the same access restrictions. Investigate any unavailable probes before accepting isolation.

### Test connectivity from the entrance

**Offline discovery.** Both [queries](../../docs/discovery.md) must exit 0 without contacting the provider. For this grant, expect only `gemini-3.8-flash` in `result.seats[].id` for list and in `result.models` for help. The only key in `result.lanes` for help is `gemini-api`. Lists can include pending seats.

```sh
printf '%s\n' '{"operation":"portico.list","model":"portico","input":{}}' \
  | "$PORTICO_ROOT/portico"
printf '%s\n' '{"operation":"portico.help","model":"portico","input":{"operation":"chat.generate"}}' \
  | "$PORTICO_ROOT/portico"
```

**Rejection.** Expect exit 1 and `error_code=unknown_model` for an unregistered seat.

```sh
printf '%s\n' '{"model":"unregistered","messages":[{"role":"user","content":"OK"}]}' |
  PORTICO_PORT="$PORTICO_PORT" PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token" \
  "$PORTICO_ROOT/portico"
```

**Live provider checks incur charges.** Use approved input for each permitted seat. Expect CLI exit 0 with `reply` and `usage`, then successful HTTP replies with `choices` and `output`, respectively.

```bash
chat='{"model":"gemini-3.8-flash","messages":[{"role":"user","content":"Reply with OK."}]}'
printf '%s\n' "$chat" |
  PORTICO_PORT="$PORTICO_PORT" PORTICO_LOCAL_TOKEN_FILE="$HOME/.config/portico/local-token" \
  "$PORTICO_ROOT/portico"
portico_http chat/completions -H 'Content-Type: application/json' --data "$chat"
portico_http responses -H 'Content-Type: application/json' \
  --data '{"model":"gemini-3.8-flash","input":"Reply with OK."}'
```

See the [opencode](../../clients/opencode/README.md) and [Codex CLI provider](../../clients/codex/README.md) examples.

**Optional diagnostics.** Root can correlate a single request with `worker_sandbox_applied` and `worker_reclaimed` in the [journal](#identify-the-failed-step), then repeat the request. Neither these events nor the installation and caller checks prove sandbox enforcement, rejection of mismatched UIDs or cgroups and expired or repeated claims, absence of direct upstream or key access by the gateway, or complete resource cleanup after disconnect. Those properties require separate controlled tests.

### Checks after reboot

For each configured service, inspect `/etc/systemd/system/<unit>.d/<label>-nftables-order.conf`. The service must run after local filesystems are ready and before Portico loads its table.

As root, run `nft list tables` and verify that the default deployment has `table inet portico_main`. For another label, check the table name with `-` replaced by `_`. Review from the retained source and repeat the [flush ordering checks](#deployment-with-file).

```sh
nft list tables
systemctl show nftables.service soft-reboot-cleanup.service -p Before
"$PYTHON_BIN" -B -m setup.linux.verify_review installed "$PORTICO_ROOT" "$APPROVED_SHA256"
```

The watchdog and service startup probes only check whether the table can be queried. They cannot detect changed rules in a table that still exists. Run `verify_review installed` to compare the rules with the approved configuration.

The watchdog first checks the table 20 seconds after boot, then every 30 seconds. If the query fails, it logs `portico_nft_table_missing` to the journal and stops the nftables unit. Dependent system services, sockets, sweep timers, and the watchdog timer also stop. Root restores the table.

If the table is missing or the watchdog triggered a stop, first inspect the journal for that boot as root. Set `PORTICO_ROOT` to the reviewed deployment root.

```sh
LABEL=${PORTICO_ROOT##*/}
NFT_TABLE=$(printf '%s' "$LABEL" | tr '-' '_')
journalctl -b -u "$LABEL-nftables-check.service" -u "$LABEL-nftables.service"
```

Once root determines that the table can be restored, restart the nftables unit and verify that the table query succeeds.

```sh
systemctl restart "$LABEL-nftables.service" && nft -t list table inet "$NFT_TABLE" >/dev/null
```

Only after a successful query, restart all sockets, the key bridge, the Colab proxy (if deployed), lanes with enabled seats, and timers.

```sh
(
  set -e
  for path in "$PORTICO_ROOT"/systemd/*.socket; do
    systemctl start "${path##*/}"
  done
  systemctl start "$LABEL-bridge.service"
  if [ -f "$PORTICO_ROOT/systemd/$LABEL-colab-egress.service" ]; then
    systemctl start "$LABEL-colab-egress.service"
  fi
  lanes=$("$PYTHON_BIN" -I -B -c 'import json, sys; print(*json.load(sys.stdin))' < "$PORTICO_ROOT/enabled-lanes.json")
  for lane in $lanes; do
    systemctl start "$LABEL-lane-$lane.service"
  done
  for path in "$PORTICO_ROOT"/systemd/*.timer; do
    systemctl start "${path##*/}"
  done
)
```

Each caller runs `systemctl --user restart "$LABEL-gateway.service"` in their own session. Root reruns `nft list tables` and `verify_review installed` to check the table and startup state.

Immediately after a normal reboot, the socket-activated key bridge, lanes with enabled seats (such as `gemini-api` and `opencode-go-api`), and the Colab proxy (if deployed) may remain `inactive` until the first request. Even with active sockets, `verify_review installed` fails if these services have yet to start. It reports failed checks to stderr in unit name order and exits with code 1. A missing path restriction reports `InaccessiblePaths`. Startup checks show only failed fields, in the order `active=<is-active result>`, `enabled=<is-enabled result>`. For the Gemini example, expect lines such as these.

```text
unit mismatch: portico-main-bridge.service active=inactive
unit mismatch: portico-main-lane-gemini-api.service active=inactive
```

If the table is correct and only services that have yet to start appear, set `LABEL=${PORTICO_ROOT##*/}` as root. Start the listed units with the procedure beginning with `set -e` above and rerun `verify_review installed`. For `active=failed`, inspect that unit's journal. Starting alone cannot fix `enabled=disabled`. Check the deployment's automatic startup settings.

For failures outside startup checks, the command prints only the first reason on one line to stderr and exits with code 1. A unit registration path or drop-in mismatch stops verification before the startup list appears. Once all startup checks pass, verification continues with the nft table, sockets, and other checks. A failed table query produces `nft table query failed`. If table contents differ from approved rules, it prints `installed nft table mismatch`.

In `postinstall_check`, `process-arguments-environment` and `daemon-environment` report `FAIL` while lanes are down, and `colab-egress` reports `FAIL` while the proxy is down. After root verifies the table, each caller sends an approved API or CLI acceptance request to every enabled lane they may use. If Colab is deployed, run `presets.colab.tools.colab_acceptance` from [Colab acceptance](../../presets/colab/README.md#acceptance). Once the proxy starts, run `postinstall_check` from [Post-install acceptance](#post-install-acceptance).

## Replace a deployment

1. Keep the old trusted source, settings, stage, approval value, pinned Python, and key inputs together. For automated recovery, also save the commit ID, unprefixed tar and its approved SHA-256. Even for key rotation alone, update the inputs and redeploy. If you have a ledger, first complete each preset's shutdown and handover steps. Preserve UIDs and primary GIDs.
2. Build the new version elsewhere. After approval, complete `verify_review bundle`. Verify inputs separately because the review excludes key values and hashes.
3. Stop new requests. Follow the removal steps below using **the old source, deployment path, and approval value**. Keep the tokens. Switch to the new values and repeat installation, entrance service setup, and checks for everyone. If a step fails after removal, service stays down. Check compatibility with remaining state and ledgers before reinstalling.

### Recover from a failed replacement

The automated procedure saves the old source in the printed workspace under `old/` until the post-install review finishes. If installation fails at 5/6 and no `review.json` remains, it restores the old source to its original location. Restore service manually. Check for leftovers from removal or rollback and verify ledger compatibility. Restore the old key inputs and repeat the automated procedure with the saved commit ID, both approved SHA-256 values, the original unprefixed tar and the matching stage. If the new `review.json` remains, use the trusted new source for removal. If review or removal fails, fix the cause before overwriting anything. Finish with post-install acceptance. The entrance registration points to `portico-gateway`, so do not re-register it when replacing versions.

### Automated replacement

For an existing manual installation, use automation only if the retained copy matches an independently approved Git commit. In that copy, record its full 40-character commit ID in `COMMIT` and the current absolute deployment path in `ROOT` as root (one line each, no links or non-root write access). Check existing records before proceeding. For an archive without a verified commit, use manual replacement.

`APPROVED_SHA256` covers the new bundle. For removal at step 4, the script computes the old digest from the installed `review.json`. It does not compare that digest with an independently saved old approval. To authenticate the old manifest, compare its SHA-256 with the saved approval before proceeding.

As the source owner, set `COMMIT` to the full 40-character lowercase hexadecimal commit ID. Keep `setup/` at the archive root. The [manual procedure](../../docs/operations.md#prepare-a-trusted-source-copy) uses a `source/` prefix and produces a different digest.

```sh
git --no-replace-objects archive --format=tar -o source.tar "$COMMIT"
```

Root never runs Git against the owner's repository. Local configuration and objects can affect the exported bytes even for a pinned commit. Obtain `COMMIT`, `SOURCE_SHA256` for the exact tar and `APPROVED_SHA256` for the stage's `review.json` from an independent reviewer over an authenticated channel separate from the source owner. Use 64 lowercase hex digits for each digest.

Root reviews the approved `setup/linux/redeploy.sh` and places it at the root-controlled path `/root/portico-redeploy.sh`. Wait for each caller to stop any manual gateway.

```sh
sudo /bin/sh /root/portico-redeploy.sh --python "$PYTHON_BIN" \
  "$COMMIT" "$SOURCE_SHA256" "$APPROVED_SHA256" "$ARCHIVE" "$STAGE"
```

Pass the approved Python executable with `--python` and supply all five positional arguments. Before the commit, optionally add `--trusted /usr/local/src/portico` and `--bootstrap /root/portico-bootstrap` with your own directory paths. The paths shown are the defaults. Use absolute paths. Only root may own or write the interpreter, trusted copy, bootstrap directory and their ancestors. Avoid symlinks and parent traversal in these paths. Prepare the trusted parent first and reuse the same trusted location on every update.

Set `ARCHIVE` to the absolute path of a regular tar file up to 128 MiB and `STAGE` to the absolute path of the reviewed bundle directory. A regular user may own both. Their ancestors may be symlinks. The stage accepts directories and single-link regular files up to 512 MiB in total. Keep both outside the trusted copy and deployment. The stage must not contain either directory. Keep the trusted copy separate from Python and bootstrap inputs too.

Read the reason after `!! stopped at:`. The old deployment keeps running through step 3. Failures in steps 1 and 2 remove the temporary workspace.

| Step | Action | What to check if it stops |
| --- | --- | --- |
| Before 1/6 | Check paths and permissions. | Inspect the reported path, its ancestors and the trusted parent. |
| 1/6 | Copy the tar into a private workspace and check the copy against `SOURCE_SHA256`. | Check file type, size, free space and the independently approved digest. Reject a mismatch. |
| 2/6 | Check the global pax `comment` against `COMMIT`, inspect all entries, extract and record `COMMIT`. Copy the stage into the private workspace. | Use an unprefixed tar from the approved commit. Allow only regular files and directories with relative paths, no `..` components and no special permission bits. |
| 3/6 | Verify the private bundle and compare packaged sources with the commit. Check the units and firewall rules with `systemd-analyze` and `nft --check`. Check the trusted copy, Python and key inputs. | Match the stage and approval to the commit. Check the Python path and hash and the reported input condition. Restore the installed version’s trusted copy if needed. If only `ROOT` is missing, write the current deployment’s absolute path into `ROOT` beside `COMMIT` as root. |
| 4/6 | Skip removal on first install. Otherwise compare the displayed commit with the installation record and check the dry run. Enter exactly `y` only if both match. | Declining leaves the deployment unchanged. If removal started, follow [Resume removal](../../docs/operations.md#resume-removal). |
| 5/6 | Switch trusted copies and install from the private stage. | Check rollback, `review.json` and `old/` in the printed workspace. Follow [recovery](#recover-from-a-failed-replacement). |
| 6/6 | Verify the installation before deleting the old copy, private stage and workspace. | Check the installed files, systemd units, nftables rules and sockets and any remaining workspace. Preserve the old copy while investigating. |

Success prints `redeployed <commit> (approval <approval value>)`.

### After replacement

The running gateway normally detects deployment file replacement within 5 seconds and waits up to 30 seconds for requests in progress before exiting. After systemd restarts it, each caller checks the TCP listener with `status` in [Keep the entrance running](#keep-the-entrance-running-as-a-systemd-user-service) and completes [Post-install acceptance](#post-install-acceptance). For an immediate restart or when first installing this feature, each caller runs `systemctl --user restart "${DEPLOYMENT_LABEL}-gateway.service"`. If a call fails, record the time and have root investigate using [Identify the failed step](#identify-the-failed-step).

## Removal

Complete removal or replacement before OS upgrades or account deletion. Removal verifies the old Python, dependencies and accounts.

In each entrance session, choose one `uninstall` command. Removing the shared token affects all deployments for that UID.

```sh
"$PYTHON_BIN" -I -B "$AGENT" uninstall
# To delete the token during removal
"$PYTHON_BIN" -I -B "$AGENT" uninstall --remove-token
```

Each caller stops any manual gateway and checks for `not-found` and no matching user unit or enablement link.

```sh
for unit in "$DEPLOYMENT_LABEL-gateway.socket" "$DEPLOYMENT_LABEL-gateway.service"; do
  systemctl --user show "$unit" -p LoadState --value
  find "$HOME/.config/systemd/user" -name "$unit" -print
done
```

Root runs the dry run from the retained source. For Gemini alone expect the staged units and drop-ins under `/etc/systemd/system`, the deployment root, the lane and bridge users and matching primary groups, `bridge_group`, any explicit `caller_group`, and the deployment’s inet table. Compare with the approved settings and stage. Stop on any discrepancy.

```sh
cd "$TRUSTED"
find "$STAGE/systemd" -type f -printf '/etc/systemd/system/%P\n'
"$PYTHON_BIN" -B -m setup.linux.uninstall "$PORTICO_ROOT" "$APPROVED_SHA256"
```

Only after confirming the plan, apply it.

```sh
"$PYTHON_BIN" -B -m setup.linux.uninstall "$PORTICO_ROOT" "$APPROVED_SHA256" --apply
```

For Gemini alone, require no matching files or links (including `<label>-nftables-order.conf`), `not-found` for every unit and no `table inet portico_main` for the default label. Check that each listing succeeds. Empty drop-in directories are removed, shared ones remain.

```bash
test ! -e "$PORTICO_ROOT" && test ! -L "$PORTICO_ROOT"
find /etc/systemd/system /run/systemd/system -name "$DEPLOYMENT_LABEL-*" -print
for path in "$STAGE"/systemd/*.{service,socket,timer}; do
  systemctl show "${path##*/}" -p Id -p LoadState
done
/usr/sbin/nft list tables
id "$ENTRY_USER"
getent group "$(id -g "$ENTRY_USER")"
```

The entrance account `$ENTRY_USER` and primary group must remain unchanged. For each removed user and group, set `NAME` and `NUMBER` from the approved settings. Use `DB=passwd` for users and `DB=group` for groups. With working NSS, both lookups must return 2 (no entry).

```sh
getent "$DB" "$NAME" || echo "$?"
getent "$DB" "$NUMBER" || echo "$?"
```

For deployments with retained storage or ledgers (sessions, GPT Image, etc.), expect only `state` directly under the deployment root instead of an absent root. Reserve retained owners’ numeric UIDs and GIDs for the original lanes even after account removal.

Pinned Python, external key inputs, the nftables package, and other tables remain. Handle old key revocation, storage, and deletion separately.

## Identify the failed step

Each caller records the failure time and entrance diagnostics. For user service diagnostics, run `journalctl --user -u <label>-gateway.service`. For a manually started entrance, check stderr where you launched it. **Root** checks the journal for lane, worker, and key bridge stderr during the same interval. This example uses the Gemini lane in `portico-main`.

```sh
# root
journalctl -u portico-main-lane-gemini-api.service -u portico-main-bridge.service --since '10 minutes ago' -o cat
```

| Example stderr / journal line | Step confirmed |
| --- | --- |
| `gateway_response_received lane=gemini-api code=credential_unavailable elapsed_ms=334` | The entrance received a response indicating that the lane could not obtain credentials. |
| `daemon_grant_registered lane=gemini-api` → `supervisor_worker_launched lane=gemini-api` | The lane daemon registered a lease with the key bridge and the supervisor started the worker. |
| `worker_key_connected lane=gemini-api` → `worker_sandbox_applied lane=gemini-api` → `worker_key_claim_sent lane=gemini-api` | The worker connected to the key socket, verified the peer, applied Landlock/seccomp, and sent the key request. |
| `bridge_peer_failed code=peer_cgroup_mismatch` | The key bridge rejected the peer cgroup. A UID mismatch produces `code=peer_uid_mismatch`. |
| `bridge_key_sent lane=gemini-api` → `worker_key_received lane=gemini-api` | The key bridge sent the key to the worker and the worker received the key frame. |
| `worker_exited lane=gemini-api exit_code=0` → `worker_reclaimed lane=gemini-api` | The worker exited and the system reclaimed the lease and scratch space. |

Diagnostics include event name, fixed category, lane name, errno, elapsed time (ms), and exit code. Use metadata to check the unit group, credential filenames and permissions, nft table IPs and resolver, approved Python values, and whether the peer cgroup matches the binding.

### If the entrance is down

The generated user unit sets `Restart=on-failure` and `RestartSec=2s`. After an abnormal exit such as a nonzero exit code, it waits 2 seconds and restarts. An incoming connection can start the service again after a normal exit or a service stop. To stop the entrance, stop both units. If repeated launches in a short period hit the systemd limit, automatic restarts stop and the unit stays `failed`. The generated unit inherits user manager limits without overrides (defaults `StartLimitIntervalSec=10s` and `StartLimitBurst=5`). Stopping the WSL distribution stops the entrance. With `Linger=yes`, the user manager starts when the distribution next starts and enabled units start even before login.

In the entrance user's login session, use the same `PYTHON_BIN`, `AGENT`, and `PORTICO_PORT` as above. Set `DEPLOYMENT_LABEL` to the deployment's `label`.

1. Check registration and running state. If `status` shows `inactive`, also inspect `ActiveState` and `Result`.

   ```sh
   : "${DEPLOYMENT_LABEL:?label from deployment settings}"
   GATEWAY_UNIT="${DEPLOYMENT_LABEL}-gateway.service"
   GATEWAY_SOCKET="${DEPLOYMENT_LABEL}-gateway.socket"
   "$PYTHON_BIN" -I -B "$AGENT" status
   systemctl --user show "$GATEWAY_SOCKET" "$GATEWAY_UNIT" --property=ActiveState,Result,MainPID
   ```

2. Run `ss -ltn "( sport = :$PORTICO_PORT )"` to check the listener on `127.0.0.1`. Use `ss -ltnp` to identify the port owner.
3. Check recent launches with `journalctl --user -u "$GATEWAY_UNIT" -n 50 --no-pager`.

   | Log | Meaning |
   | --- | --- |
   | `listen_failed` | An OS error when the broker started listening or while it ran caused exit code 1. A port conflict is one possible cause. |
   | `invalid_request` | The broker failed to load settings or assemble the service at startup. This includes token validation errors. |
   | `gateway_stopped exit_code=1` | The Linux entrance script caught an exception propagated from `main()` and exited with code 1. |
   | `portico broker ready address=...` | The broker began listening on the displayed address at that time. |

4. Once the gateway process is running and listening, call `/v1/models` using the `curl` example above. Pass headers through stdin and verify that only enabled chat seats you can use appear. The list is empty for operations-only access.

For a manual restart in the `failed` state, clear the startup counter with `reset-failed` before running `restart`.

```sh
# Run only when failed
systemctl --user reset-failed "$GATEWAY_SOCKET" "$GATEWAY_UNIT"
systemctl --user restart "$GATEWAY_UNIT"
```

For a damaged or changed unit, run `systemctl --user disable --now "$GATEWAY_SOCKET" "$GATEWAY_UNIT"` and confirm both units have stopped. Inspect both unit files under `~/.config/systemd/user/` against the approved paths and settings. Move both files without following links into a fresh private directory (0700) outside the unit search path. Run `systemctl --user daemon-reload`. Once both files are absent, run `"$PYTHON_BIN" -I -B "$AGENT" install "$PORTICO_PORT"` with the current deployment and repeat the authenticated HTTP check. The same `install` recreates a missing token file and preserves any valid existing value. If the existing file is damaged, fix permissions or restore its contents from a valid backup before retrying. If recovery is impossible, move the damaged file somewhere only the entrance user can access, retry, and have clients load the new file too.

If it goes down again immediately after restart, check the listener for another process using the same port. Verify that the token file is a regular file owned by the entrance user. `status` shows mode and owner UID. The entrance can read token files with mode 0600 or 0400. `install` requires 0600. Use a Bearer token of at least 32 ASCII characters excluding leading and trailing newlines. You cannot set `PORTICO_LOCAL_TOKEN` when specifying a file. The generated unit excludes this variable. When launching Python manually, first run `unset PORTICO_LOCAL_TOKEN`.

If `/v1/models` succeeds but chat fails, check that the key bridge and lanes are running. Have root check `verify_review installed` and the service journal. The entrance user checks reachability from the entrance with `postinstall_check.py`. See [Post-install acceptance](#post-install-acceptance) and [Identify the failed step](#identify-the-failed-step).

## Trust assumptions and when they fail

- The logged-in Windows user can become root with `wsl -u root`. WSL2 assumes you trust Windows.
- Windows can reach WSL files through `\\wsl.localhost`. Do not assume this deployment restricts Windows permissions.
- The AI runs as the entrance user inside an isolated environment. Running outside it breaks the assumption that host files and sockets are unreachable.
- Callers with `privileged: true` and their AI fall outside these protection assumptions. If they can reach root through the Docker socket like bob, they may also reach Portico secrets.
- Keep unmarked entrance users out of privileged groups and deny them sudo. Perform [Post-install acceptance](#post-install-acceptance) under each user's UID inside the isolated environment too.
- Only the approved unit's lane daemon and worker run under the lane UID. Authentication assumptions break if root inserts another process into the cgroup, changes the unit or import source, or delegates the cgroup.

- Trust root, the secret source for keys, and suppliers. When CDN/IP addresses or Python change, repeat the pre-install review and approve a new stage.
