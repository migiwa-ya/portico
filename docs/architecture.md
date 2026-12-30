# Current Portico design

Portico mediates approved external service operations without giving upstream credentials to the caller. See [Running components](operations.md#running-components) for the route through each entrance and the [public contract](contract.md) for inputs and error categories shared by HTTP and the CLI.

## Code layout

[`runtime/`](../runtime/) contains the entrance, daemons, workers, bridge, and shared communication code that run after deployment.
[`setup/`](../setup/) handles settings generation, assembly, review, installation, replacement, removal, and checks.
Both keep shared code in `common/` and OS-specific code in `linux/` and `mac/`.
`runtime` never imports `setup`. Put runtime code used by both in `runtime` and reference it from `setup`.

## Design rationale

As the [architecture diagram](diagram/README.md) shows, the same worker retrieves the key and sends the request upstream. This keeps upstream keys out of the entrance. Explicit preset selection lets you approve the code to run and the destinations together. Fixed transformations or dedicated adapters handle upstream differences. For chat, Portico buffers SSE and checks termination and credential reflection before returning the entire response.

## Chat port and catalog

- HTTP and the CLI validate the seat, size, structure, and capabilities of public requests. They keep normalized chat input separate from the response format. Registered presets handle provider-specific inputs, guards, effective models, wire formats, and response validation.
- The common result contains validated content, finish reason, tool calls, and usage, or a fixed failure category. Portico uses it to build HTTP JSON or aggregated SSE, CLI envelopes, and typed usage events. Deadlines and byte limits apply from the entrance until output is complete.
- Portico builds the public seat index from the [OpenAI-compatible definition](../presets/openai_compatible/lanes/opencode-go-api/definition.json) and [Gemini definition](../presets/gemini/definition.json) selected by [explicit registration](../presets/). The core validates shared fields and seat ID uniqueness. The injected driver validates wire and transmission contracts and seat capabilities. A single invalid registration or unresolved reference invalidates the generation.
- The Mac and Linux entrances check deployed seat registrations against runtime settings and pass the assembled services to the core. The core resolves `model` to a public seat and lane and lists enabled standard chat seats at `/v1/models`.

## Isolation by lane

The shared HTTPS transport can use an already connected socket for one exchange. In that case, the transport skips DNS resolution and TCP connection setup. It derives the TLS verification name, CONNECT target, and Host from the seal’s URL.

### What deployment and runtime load

In the [preset declaration](../presets/openai_image/preset.json), specify a lane ID or driver name and an implementation module name in `hooks`. Use the shared [registration entry type](../lanes/hook_index.py). Portico checks the registry index against the definitions and applies driver hooks to every lane using that driver. It rejects overlapping lane and driver registrations. Deployment assembly and pre-install review load registered `DeployHooks` in order and regenerate settings. Pre-install review covers the implementation and required supporting files. After installation, the deployed files can therefore use the same rules to check state directories and lane-specific responses.

For deployment settings sections, register the OS and module in `sections` as in the [Colab declaration](../presets/colab/preset.json). Pre-install review and subsequent checks also use the section implementation. On Mac, one section can group accounts, key entries, settings, plists, and retained ledgers across multiple services. Shared processing checks for conflicts with other sections and standard lanes. Dedicated daemons call fixed Seatbelt functions directly without loading section assembly code.

The entrance loads no hook implementations. Daemons and workers load `RuntimeHooks` only for their own lane. For image budgets, the daemon reserves and settles amounts in `state/sessions/openai-image/ledger.sqlite3`. The worker checks the estimate before sending. See the [lane API](lane-api.md#deployment-and-runtime-hooks) for each field’s contract.

When multiple lanes provide the same operation, select one by seat ID. For example, [OpenCode Go and the OpenAI API](../presets/openai_compatible/preset.json) use the same driver for `chat.generate`. Assign each lane a dedicated OS account and key entry. Portico reads UIDs and usernames from settings, checks for conflicts, and compares them with the files submitted for approval. On Linux, use a separate handoff directory per lane when needed. The configured caller owns it and the group is dedicated to the lane. Each worker gets read-only access only to its lane’s handoff directory.

On Linux, [Colab deployment code](../presets/colab/deploy.py) validates `colab_egress`, copies fixed destinations, and handles dedicated accounts, units, and checks. The [GitHub log relay](../presets/github/deploy.py) uses an independent `github_log_egress` section, user, service, socket, and resolver list. The [shared nftables code](../setup/linux/nftables.py) validates UIDs, loopback destinations, and allowed and denied destinations for dedicated UIDs before generating rules. Keep the relay UID out of the key bridge connection group.

The [relay entry point](../runtime/linux/egress_proxy_entry.py) uses the hook named in each service unit. The `session-origin` hook supplies the [Colab session policy](../presets/colab/relay.py) and the `job-logs` hook supplies the [GitHub CONNECT policy](../presets/github/github_logs.py). It loads definitions with a [shared function that rejects symbolic links](../lanes/source.py) without loading the driver list or deployment or daemon implementations. The relay core checks all DNS response candidates, SNI, connection counts, duration, and transfer volume. Depending on the operation, the Colab worker receives a token over a dedicated FD, validates it, and closes the FD before isolation. It connects to the key socket before isolation and requests the key after validating the request.

### Per-lane LaunchDaemon on Mac

The entrance sends the assignment and normalized input to the lane’s Unix socket. The daemon verifies the caller’s effective UID, registers the assignment with the bridge, and starts one child worker under the same dedicated UID. On timeout or disconnect, it closes worker IPC. It releases the UID slot after the child has exited, the lease has been revoked, and the FDs and scratch space have been reclaimed.

Both key bridges poll the control and key sockets together. Each UID can have up to 16 incomplete requests across both sockets. The frame and EOF must arrive within one second of acceptance. The bridge serializes lease decisions and reads each credential once for matching claims in the current batch. Claims completed during retrieval need a fresh read. Retrieval is limited to five seconds and the earliest live claim expiry. Each reply is limited to one second and its own claim expiry.

When changing lease registration, claims, revocation, expiry, or capacity on either OS, update the [shared lease specification](../tests/test_lease_contract.py). Its tests compare both bridges with the specification after every step of each five-operation sequence.

[`runtime/common/`](../runtime/common/) manages UID slots, cleans up processes, process groups, scratch space, and leases, and monitors incoming connections, deadlines, and disconnects. The shared daemon and connection code take an injected function to obtain the peer UID.
On Mac the [lane daemon](../runtime/mac/peer.py) requires the caller’s effective UID in the audit token to match the connection-time UID from `getpeereid`.
Mac’s `lane_owners` also supplies the allowed peer UIDs for HTTP and CLI connections.
Lane sockets in root-owned directories allow only `{0, lane UID}` so the check works whether `LOCAL_PEERTOKEN` identifies launchd before accept or the daemon afterward.
The shared runtime also handles HTTP and CLI assignments and typed exchanges, worker authentication frames, and worker I/O.
`runtime/mac/` contains Seatbelt and the Swift bridge. `setup/mac/` handles launchd configuration generation, signing, and account operations.
The shared code passes diagnostics for communication stages and worker exit and cleanup through callbacks. [`runtime/mac/diagnostics.py`](../runtime/mac/diagnostics.py) logs them to syslog without values.
Both Mac entrances (API and CLI) use a thin relay that injects diagnostics.

```mermaid
flowchart LR
  L["system launchd"] --> D["Lane daemon, dedicated UID"]
  L --> B["Key bridge, UID K"]
  E["Single Python gateway, caller UID"] <-->|"Assignment, input, and typed result over the Unix socket selected by the seat"| D
  D -->|"Registration and revocation socket"| B
  D <-->|"Request and result FD"| W["Worker under Seatbelt, same lane UID"]
  B -->|"Single-use key socket"| W
  C["Portico CLI, same caller UID"] <-->|"Typed operation and validated result"| D
  W -->|"Shared HTTPS transport and response checks"| U["Upstream"]
```

The bridge reads the lane’s dedicated effective UID from the connection’s audit token. It uses live SecCode in the Security framework to validate the signature and approved Team ID and compares the executable path with the approved value. Releasing a key requires a matching assignment and a valid, unused lease. The Python interpreter’s signature cannot identify a script, so only the daemon and its child worker may run under the dedicated lane UID. Give that UID no home directory or login shell. Start both processes with the pinned `bin/python3.X -I -B`. Administrators verify the running Python interpreter’s path, version, signature, Team ID, and SHA-256 and place approved code, settings, and plists under root control. Running another process under the dedicated UID, letting that UID modify protected code or import sources, or changing approved values or the Python generation without independent pre-install review breaks the assumptions behind identity checks.

The API Seatbelt profile denies fork and exec for the worker. It allows writes to job scratch space and any explicitly granted worker state directory. Outbound connections can reach **any host on TCP 443**, the key Unix socket and `/private/var/run/mDNSResponder` for name resolution. The shared HTTPS transport checks the destination host, TLS name, and Host and checks for key reflection before releasing the response.

The CLI running under the same entrance UID passes typed operations to the registered lane daemon. The worker runs under the API Seatbelt profile, sends to a fixed HTTPS binding, and checks for credential reflection. The daemon and CLI use the same registration to revalidate the result structure against the input.

The Mac key bridge runs as one signed executable. The [build process](../adapters/mac.py) selects only secret sources referenced in deployment settings and generates a table mapping `kind` to each Swift type’s `decode`. It compiles the selected implementations together with the table. [SecretReference.decode](../runtime/mac/SecretSource.swift) rejects kinds absent from the table.
[file](../adapters/file/) reads protected `secrets/<name>` files.
At startup, the bridge derives per-caller references from default references. After consuming assignments, it batches requests already received for the same UID and reference into one retrieval.

Both operating systems generate `credential_shape` in the private `lane-bindings.json` from the [shared registry](../setup/common/shapes.py). Mac compiles every row at startup. The Swift [interpreter](../runtime/mac/CredentialShape.swift) validates retrieved values. It checks for prohibited secrets in raw text, JSON keys and strings, and Base64-decoded data. If format validation fails, the bridge sends a zero-length frame when `on_invalid` is `empty` and closes the connection when it is `eof`. Retrieval failure produces EOF on every lane.

The Mac [deployment code](../setup/mac/lane_deployment.py) checks the mapping between lane names, dedicated UIDs, items, and formats. It records `exclusive`, `concurrency`, `lease_seconds`, `assignment`, `job`, and `on_invalid` in each row submitted for approval. Pre-install review regenerates the data from settings and compares it byte for byte with the staged data. Formats that require matching accounts include an equality condition in `credential_shape`. Swift checks exclusivity and field syntax across all rows. From the authenticated UID’s row, it enforces the job, required assignment values and key set, concurrency, and lease duration. The absolute limit is 1,800 seconds.
When a job is specified, the audit token PID must match the launchd PID. The launcher and arguments in fixed order must match the approved values. Before retrieval, the bridge checks the assignment bytes and unused lease. It disallows reuse even if retrieval fails.

See [Mac setup](../setup/mac/README.md) for installation, acceptance testing on the target machine, and removal.

### Per-lane systemd service on Linux

[`setup/linux/`](../setup/linux/) provides system units for the bridge and lane daemons, which launch workers. Each caller runs the persistent entrance as a systemd user service.
Run each daemon and its child worker under the lane’s dedicated UID. Use a separate dedicated UID for the bridge.
The lane, bridge, relay and sweep units hide `/run/WSL` when present. Landlock and seccomp enforce isolation inside the worker. All x86_64 seccomp profiles deny extended attribute changes and `file_setattr`. Native syscall numbers above 469 return `ENOSYS` so libraries can use older interfaces. Landlock permits TCP connections to ports 443 and 53. Per-UID nftables rules allow DNS over UDP or TCP only to approved resolver IPs, including loopback stubs, before local destination drops. The Colab relay client has no direct DNS access.
Portico provides commands for installation, pre-install review, and removal, along with [instructions for root](../setup/linux/README.md).
For installation and pre-install review, use trusted sources that ordinary users cannot modify, including all parent directories.
Run the gateway and post-install check as the entrance user. See [Linux deployment](operations.md#linux-lane-deployment) for privilege and WSL2 requirements.

`build` includes protected code, registrations, units, runtime settings, key references, network rules, and approval values in pre-install review.
`install` checks the chain of root-owned parent directories, pinned Python and dependencies, and availability of dedicated accounts. It compares the actual files at their final locations with the review. Set `file` inputs to root:root 0600. Only the bridge receives them through `LoadCredential`.
Assign the supplementary connection group only to dedicated users. Exclude the entrance.
A separate nft oneshot starts before the sockets, lanes, and bridge. On shutdown it deletes only its own table.
Failed installation rolls back newly created items. Removal defaults to a dry run.

Linux’s `lane_owners` injects `frozenset({0})` into the shared code as the set of allowed peer UIDs for HTTP and CLI connections to lanes. Linux `SO_PEERCRED` returns the credentials of the process that called `listen()` on the listening socket. They stay the same even when another process accepts and uses the connection. For socket activation, systemd (PID 1, root) creates the lane’s listening socket and listens on it. Linux therefore allows only root and excludes the lane UID that Mac also allows. Keep the socket and parent directory under root control.
Each runtime row must be a dictionary with a positive integer `uid` (booleans are invalid). Portico rejects invalid deployment data.
This UID does not contribute to the allowed set. For invalid data, the CLI returns `credential_unavailable` and the gateway exits with code 2.

The bridge checks the `SO_PEERCRED` UID and verifies that the connection’s `SO_PEERPIDFD` and `pidfd_open` refer to the same process. It authenticates the process only if `/proc/<pid>/cgroup` contains exactly one cgroup v2 line, `0::<path>`, and the path exactly matches the approved service cgroup for the lane.
When generating installation settings, Portico derives the expected path `/system.slice/<unit name>.service` from the generated unit name and saves it in `cgroup` in each `lane-bindings.json` row. The bridge never infers it from the unit name at runtime.
It rejects other units, child cgroups, multiple lines, v1, unreadable data, and process exit.
It checks pidfd liveness again after reading to detect the original process exiting if the PID is reused during the read.
Key release also requires a matching assignment and a valid, unused lease. The bridge consumes the lease before querying the secret source.

Add Linux secret sources through the [shared registration procedure](lane-api.md#add-a-secret-source). Each `kind` implementation validates references with `validate_ref` and `caller_ref`. Its `deployment` returns input limits and checks, deployment files, network destinations, and any necessary native component build and pre-install review procedures. Deployment includes only the selected implementations.
`file` uses a protected copy from systemd.
At startup, the bridge compiles each row’s `credential_shape` and calls `open` once per kind.
It uses the value and prohibited secrets returned by `resolve(row, expires)` to check the row’s prefix and account.
When a string fails validation for a registered custom format, the bridge returns a zero-length frame. Deployment regenerates the mapping between formats and descriptions from the registry and checks it for consistency.
The description stays out of generations and public responses.

Security depends on only the daemon and worker started by the approved unit running under the lane UID.
Give the dedicated UID no login shell or home directory. Keep units, code, import sources, and approval settings under root control.
This assumption breaks if root puts another process in the cgroup, changes the unit’s `ExecStart`, or lets the lane UID modify protected code. Set `Slice=system.slice` and `Delegate=no` on the unit. Never delegate cgroup management to the lane UID. Matching the cgroup alone cannot identify the contents of the running script.

Retain the pinned Python `version/executable/sha256/device/inode` as approval values for `ExecStart` and for review during and after installation.
The bridge also reviews the approval file at startup. Per-request peer checks do not use `/proc/<pid>/exe` or its hash.
The bridge has an empty capability set. No generation option enables `CAP_SYS_PTRACE`.
Do not use bridge unit settings such as `ProtectProc=invisible` that hide other UIDs’ `/proc/<pid>/cgroup`.
If host `/proc` restrictions or other conditions prevent reading it, the bridge also rejects the request and withholds the key.

## Authentication bindings and egress

The table shows two example chat lanes from the [bundled presets](../README.md#presets).

| Managed lane ID | Operation and fixed origin | Authentication binding |
| --- | --- | --- |
| `opencode-go-api` | POST `https://opencode.ai/inference/go/v1/chat/completions` | `custom.opencode`, `Authorization` |
| `gemini-api` | POST `https://generativelanguage.googleapis.com/v1beta/models/{upstream_model}:generateContent`. Use a single segment from the resolved seat for the model. | `custom.google-gemini`, `x-goog-api-key` |

- Portico binds the request ID, single-use lease, generation, seat, registration and operation, authentication binding, effective model, method, full URL, original headers, body and digest, deadline, and egress. It checks them before adding authentication. Afterward, it verifies that the original body, headers, method, and URL remain identical and that only approved authentication fields were added. It rejects expired or mismatched requests before sending.
- Match the CONNECT target, TLS verification name, and upstream POST Host to the bound origin. Limit proxy authentication to the CONNECT hop. Verify TLS and reject redirects and attempts to bypass managed egress.

## Checks before release

- Check for added authentication values and proxy credentials before releasing output. Limit HTTP JSON and SSE, CLI envelopes, usage events, guard diagnostics, and operational diagnostics to approved types. For tool arguments, check the concatenated raw text and JSON-decoded keys and string values. Check complete chat and operation results before release. For passthrough, check forwarded headers, error bodies and JSON before sending them. Scan SSE across reads, forwarding complete lines immediately and retaining a bounded overlap on long lines. A match stops the stream.
