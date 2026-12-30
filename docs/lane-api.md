# Portico lane API design

The [public contract](contract.md) defines user-facing inputs and outputs. This document explains registration, deployment and worker processing. See also [how to add a lane](#add-your-own-lane).

## Boundaries and responsibilities

| Component | Responsibilities and information held |
| --- | --- |
| Core `portico/` | Authenticates CLI/HTTP requests and parses input. Resolves public seat IDs to lanes and operations. Selects, loads and structurally validates presets. Enforces capabilities and shared limits. Requests worker startup and verifies isolation. Manages deadlines and admission slots. Revalidates typed results and projects them into the public format. Indexes only public seat IDs, states, selection modes, capabilities and shared limits from the catalog. |
| Lanes `presets/` | Define seat lists, upstream models and arguments, lane-specific policies, wire formats, upstream addresses and how to apply authentication. Validate and normalize upstream results and check for credentials before publication. |
| `setup/` | Handles deployment configuration, authentication bindings and secret source settings, approval verification, installation, post-install checks and removal. Loads components shared with the runtime from `runtime/`. |
| `runtime/` | Handles the entrance, lane UID slots, worker reaping, admission, deadline and disconnect monitoring, and file and network restrictions. Never imports `setup`. OS-specific code supplies the peer UID lookup. Both platforms retrieve keys through the `file` [secret source adapter](../adapters/) or a user-added implementation and validate them against the shape approved at deployment. Mac links the selected implementation into the Swift bridge and checks the code signature and peer UID. |

The core gets drivers from plugins selected for deployment without naming individual lanes directly. Public seat resolution and assignment use registrations from the same generation. The worker runs under the same dedicated UID as the lane daemon. See the [design](architecture.md#isolation-by-lane) for how the entrance, daemon and bridge interact.

## Runtime processing

- Each [explicit registration](../presets/) includes a lane ID, relative definition path, driver, shape, operations, binding, connector and revision. Mac and Linux read registrations from the protected deployment.
- The [registration code](../lanes/registration.py) injects the driver. Core IPC binds the lane ID as `lane_id`, the driver as `driver` and the operation as `operation`.
- HTTP and CLI accept the same chat JSON. For Go, Portico copies the top-level `session` to the configured header and reads allowed MIME types from the seat’s `capabilities.images`. Public SSE returns aggregated, validated results.
- Lane workers use the shared HTTPS transport to send and receive data and `worker_http` to check for credential reflection. The shared transport includes a path that consumes an already connected socket.
- The shared `portico.worker_exchange` binds the generation, request ID, lane, driver, operation, public seat, absolute deadline, limits and lease to the assignment. The caller sends the assignment and input in one frame. After verification, the worker returns a validated typed result or fixed error in one frame. Both sides verify EOF.
- On Mac, the entrance passes normalized input and the assignment to the selected lane’s LaunchDaemon. The daemon registers the assignment and starts one worker. The worker receives the key once through a dedicated key FD, exchanges data through the shared transport and returns a validated typed result. The bridge verifies the audit token’s effective UID, the pinned Python version’s path, valid signature and Team ID, the assignment and the lease.

- The Mac entrance never invokes key retrieval or upstream transport. The worker under Seatbelt with the same dedicated UID receives the upstream key.
- Before sending, verify that the method, full URL, original headers and body match and that added headers fall within the allowed scope. Derive the CONNECT destination, TLS verification name and Host from the same origin. Use proxy credentials only for CONNECT.

### Preset layout

Put `preset.json` in `presets/<preset name>/`. For one lane, put `definition.json` and `help.json` directly in that directory. For multiple lanes, put both files in each `lanes/<lane name>/` directory. Describe processes without seats in `<process name>/help.json`.

Keep dedicated tools in `tools/` and tests in `tests/`. Exclude both from deployment files. For example, either command below shows usage from the repository root.

```sh
python3 presets/colab/tools/probe_colab.py --help
python3 -m presets.colab.tools.probe_colab --help
```

### Register a preset

Implementation modules and bundled files can come from the `lanes`, `presets`, `setup` and `runtime` packages. Register deployment and runtime implementations separately.

A driver registration module exposes a [LanePlugin](../portico/plugins.py) instance as `PLUGIN`. Choose a unique plugin `name`. Map driver names to registration functions `register(row, definition)` in `drivers`. Pass `worker_codec(preset)` to customize codec creation for workers. By default, workers use `preset.codec` directly.

Every preset with lanes must list driver modules in `plugins`. The [loader](../lanes/presets.py) loads a shared module once, even if several presets list it. Separate modules must use unique plugin names, driver names and key kinds. A section-only preset can omit `lanes` and `plugins`.

[Setup](../setup/common/presets.py) includes plugin modules, lane definitions and adjacent help files automatically. List package initializers and other runtime imports in `files` as repository-relative paths. Include dependencies from other presets even when you select your preset alone. For a configured deployment section, `requires.mac` or `requires.linux` checks that the named presets are selected. It neither selects them nor copies their files.

`credential_kinds` maps key kind names to validators `validate(row, definition)`. Register the same names in `credential_shapes`. Each validator checks allowed fields and destination constraints and returns the authentication header name and extra arguments for `Binding`. Set `token_auth=True` for kinds that retrieve tokens. While registration functions run, `make_binding` accepts kinds from all enabled plugins alongside the core’s `bearer`, `api-key-header` and `oauth-refresh`.

`configure_runtime(snapshot, runtime)` returns `None` when nothing applies and `RuntimeConfig` otherwise. Generation calculation adds `seat_fields` to each seat’s settings and `generation_fields` to the outermost level after applying per-caller settings. Store `extension` under the plugin name in `snapshot.extensions` and retrieve it with `runtime_extension(snapshot, preset)`.

`describe_allowed(preset, name, contract)` supplies the operation’s allowed values to `allowed` in `portico.help`. Return `None` for unrelated operations. Without a description, including when the function is omitted, `allowed` is an empty dictionary. When `runtime_extension` is `None`, hide public settings whose names start with prefixes listed in `extension_setting_prefixes`.

For seats outside the driver table, register a module providing `DiscoveryExtension` under `discovery` in `preset.json`. First check permissions with `grants(runtime, uid)`. `portico.list` adds seats from `list_seats(grants)` and sorts the entire list by seat ID if it added any. `portico.help` calls `describe(name, value, grants)` on the first extension for which `handles(name, runtime)` is true. It looks up operations that no extension handles in the preset.

### Deployment and runtime hooks

For lane-specific deployment or daemon processing, add a [registration entry](../lanes/hook_index.py) to `hooks` in `preset.json`. Use a unique name and specify exactly one target selector, `lane` or `driver`. The loader cross-checks IDs and drivers between the [registration index](../presets/) and definitions and expands each driver selector to all matching lanes in index order. Registration fails if no lane matches or if expansion targets a lane twice, including through both lane and driver selectors. Specify module names under the lane in `deploy` and `runtime` and implement at least one. Each module exposes `HOOKS` of the corresponding type. Specify relay-only modules in the optional `relay` field. List required auxiliary file paths in `files`.

- In the [DeployHooks example](../presets/openai_image/deploy.py), `account_fields` adds required fields. `runtime_fields(account)` validates their values and returns a dictionary to add to the runtime settings. `validate_sources(platform, accounts)` checks relationships between accounts and `validate_runtime(account, runtime)` checks the assembled row. Include fixed rejection reasons that Mac pre-install review can show users in `mac_reasons` too.
- `linux_template` excludes the target from automatic addition of regular pending seats and fills in settings only when selected with Linux `template(extra_lanes=...)`. `scoped_egress` applies destination restrictions even to a single destination on Linux. `retain_ledger` retains the ledger without adding a session sweep. `postinstall` runs after directory checks. Use `run` to report results, `scratch` to check the workspace and `query` to check CLI responses.
- In the [RuntimeHooks example](../presets/openai_image/runtime.py), `completion(base, runtime, observe=...)` creates a service per daemon. `complete(snapshot, job, payload, deadline, exchange)` delegates processing to a worker through `exchange` only when needed. Workers with operation-specific destinations require `validate_target(snapshot, preset, inputs)`. `restrict_reads` restricts ledger reads on Linux. `notifications(platform)` creates a fresh callback dictionary for the daemon on each call.

#### Add a secret source

On both platforms, `--source` defaults to `file`. Choices are limited to [standard secret sources](../adapters/enabled.py) and local registrations. This example adds `local`. See [Customize Portico](customizing.md) for where to put your files.

1. Follow the [file implementation](../adapters/file/) and declare `kind = "local"` in `adapters/local_store/__init__.py`. Validate references with `validate_ref`. Implement `caller_ref(ref: dict, item: str) -> tuple[dict, str]`. Return a validated reference distinct from the default and the normalized item name. Raise `ValueError` for invalid items. Return the item identifier from `identity` and the relative input path from `relative`.
2. Implement `template_ref(lane, index, bootstrap)` in the same Python file. Return the reference for the `--source local` template, for example `{"kind": kind, "name": lane}`. `index` is a zero-based sequence number for regular lanes and `None` for individually added lanes such as Colab. `bootstrap` comes from the site setting of the same name. If omitted, it defaults to the `mac` or `linux` value in the `default_bootstrap` dictionary. Without a declared default, the function receives an empty string.
3. **Mac** — Put `LocalStore.swift` in the same directory and declare `mac_swift = "LocalStore.swift"` and `mac_type = "LocalStore"` in Python. Make the Swift type conform to [SecretSource](../runtime/mac/SecretSource.swift). Use `static func decode(_ record: [String: String]) throws -> Self` to check the kind, missing or extra keys and values. Match `kind`, `identity` and `input` to Python. Handle caller-specific references and key retrieval with `caller` and `resolve`. For conditional compilation, specify the definition name in `mac_flag`. For a native library, specify the bridging header name in `mac_header` and supply the archive and approved SHA-256 at build time.
4. **Linux** — In Python, declare extra configuration keys in `fields` and filenames for deployment in `modules` (including `__init__.py`). Return `Deployment(inputs)` from `deployment(settings, refs)`. Map each relative path to [`Input(maximum, decode)`](../adapters/__init__.py). Use an integer byte limit and a `bytes -> str` decoder that raises `ValueError` on invalid data.
   The object returned by `open(base)` implements `resolve(row: dict, expires: float) -> tuple[str, str | None]`. Return the key and an optional second secret to exclude from output. Check `monotonic() >= expires` before and after reading and raise `TimeoutError` on expiry. Follow the [file source](../adapters/file/__init__.py) and use [`read_copy(name, maximum, decode)`](../adapters/credentials.py) on the systemd copy. It returns the raw bytes and decoded string.
   If extra settings need a template, add them to the settings dictionary with `linux_template(settings)`. Implementations that bind each credential to a fixed, reviewed item (including a named systemd credential in `file`) can declare `fixed_item = True` to use the Linux image lane. Make shared items identifiable through `identity`.
5. Set `PYTHON_BIN` to the approved launcher. Register the kind and package name in `site/adapters.json` as `{"local":"local_store"}`. Generate a template with `"$PYTHON_BIN" -m setup.mac.settings template --source local` or `"$PYTHON_BIN" -m setup.linux.settings template --source local` and check each account’s `binding`. Mac compiles only referenced kinds. Linux deploys the selected mapping and implementation.

For file names, use `valid_name` in Python and `validSecretName` in Swift. Both accept `[a-z][a-z0-9-]{0,62}` except `bootstrap` and `delete-witness`. In Swift, throw `WireError.malformed` for invalid references. Return a `SecretReference` from `caller`.

Use [`protectedSecret(name, uid: uid, gid: gid, limit: byteLimit)`](../runtime/mac/Wire.swift) as in [FileSource.swift](../adapters/file/FileSource.swift). The supplied UID and GID must own both the `0700` secrets directory and the `0600` regular file. Neither may have an extended ACL or be a symlink. The file must have one link. Check `try budget.remaining()` before and after I/O. Limit the decoded key to `maximum` bytes. Return `Secret(value)` on success. On timeout, read failure or invalid data, return `nil` without logging secrets.

To typecheck a Swift source without native dependencies, register it first. Run this from the repository root on Mac. [compiler_inputs](../adapters/mac.py) generates the source table and lists the bridge and selected source files.

```sh
"$PYTHON_BIN" - <<'PYTHON'
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
from adapters.mac import compiler_inputs

ref = {"kind": "local", "name": "example"}
settings = {"presets": {}, "accounts": {"example": {"binding": ref}}}
with TemporaryDirectory() as tmp:
    args = compiler_inputs(settings, Path(tmp), "-", "-")
    run(["swiftc", "-swift-version", "5", "-typecheck",
         "-module-cache-path", Path(tmp) / "cache", *args], check=True)
PYTHON
```

#### Add template arguments

Portico builds the template CLI from `arguments` in `DeployHooks`, `MacSection` and `LinuxSection`.
Specify the argument name, display order, description and additional lanes (`lanes`) in `TemplateArgument`.
For the dependency `requires`, specify the target argument name, required value (or predicate accepting the value) and feature name for errors, in that order.
Declare each argument name once per OS. When several sections read the same argument, include the keyword name in each section’s `options`.
Declare additions to regular accounts in the template-only `extend_account` and UIDs for Linux auxiliary accounts in `linux_section_uids`.

#### Share a driver across lanes

[OpenCode Go and OpenAI API](../presets/openai_compatible/preset.json) use `openai-compatible` from separate lanes.

To add an account through a deployment hook, return it from `account_template(snapshot, lane, uid, user, ref)`. Put `ref`, the reference created by the secret source, in the account’s `binding`. Linux processes this before collecting fixed destinations and Mac after `mac_template`. `linux_only` limits this template to Linux. `distinct_item` isolates default and per-caller key items from other lanes. Matching items in the same storage method cause rejection even when auxiliary secret source settings differ. `credential_valid(row)` checks the runtime configuration format and prefix during the post-install check.

After copying seats, Portico calls `configure_account(lane, account, callers)` to return seats with deployment settings applied. `Registration.shared_owner_field` names the account field specifying the shared directory owner. Use a key from `callers` as its value. Linux sets the path to `/var/lib/portico/staging/<lane ID>` and uses the same path in the unit and worker read permissions.

To add another project with the same driver for a single-seat operation lane, follow these steps.

1. Start from the existing index row, `definition.json` and `help.json`. Choose a distinct ID, definition path and binding name. Match the ID, driver and operation list in the index and definition. Set `credential.binding` in the definition to the index binding name. Set the sole seat’s `id` and `upstream_model` to the new lane ID. Keep the operation namespace, connector, destination and authentication method.
2. Select the new ID, for example with `template(..., extra_lanes=("demo-api",))`. Existing CLI switches select only their original lanes. Use separate UIDs, usernames and key items and configure the project’s allowed scope. Keep the seat pending during assembly and pre-install review. Obtain approval again on activation.
3. Specify the new seat explicitly in the request’s `model`. Operation names are shared. The entrance and worker use the contract and binding for the seat. The [driver tests](../tests/test_driver_hooks.py) check registration for all lanes with the same driver and rejection of duplicate selectors.

#### Add a deployment configuration section

Add the section name, OS and module name to `sections` in `preset.json`. The section name is a top-level deployment configuration key and must be unique per OS. Specify `linux` or `mac`. Fix the module name in code and define `SECTION` in the module. Lane registration is optional. The same module can also contain lane `HOOKS`. During assembly, Portico processes only sections present in the target OS configuration, in registration order, and rejects unknown sections.

##### Linux sections

The [Colab example](../presets/colab/deploy.py) puts templates for both platforms in the lane’s `HOOKS` and uses [SectionHooks](../lanes/hooks.py) for `colab_egress` on Linux. In `reviewed_lanes`, specify IDs of session lanes whose destinations this section checks. Select the template with `template(..., extra_lanes=("colab-gpu",))`.

| Field | Arguments and purpose |
| --- | --- |
| `validate` | Takes the section value, accounts, normalized callers and the bridge user, uid, group and gid. Checks required lanes and settings. |
| `accounts` | Returns a sequence of dedicated accounts with user and uid from the section value. Shared code checks account and group conflicts and uses this list to create, verify and remove accounts on the OS. |
| `configure` | Takes the section value, runtime, fixed destination names per UID and lane_addresses. Extends the target rows and returns a dictionary mapping paths to (mode, bytes). |
| `units` | Takes the section value, root, label, accounts and interpreter. Returns a dictionary of extra units and the Wants and After targets per lane. |
| `activation` and `shutdown` | Take the section value and label. For startup, return a sequence of (socket sequence, service) pairs. For shutdown, return a sequence of unit groups to stop together first. Units without a specified stop order still stop together. |
| `listeners` and `verify` | The first lists IPv4 address and port pairs to bind in advance from the section. The second takes the section value, root, label, accounts and a systemd query function to verify active listeners and identities. Register fixed pre-install review reasons in `reasons`. |
| `network` | Returns a sequence of [RelayIntent or FixedIntent](../setup/linux/nftables.py) objects from the section value and runtime. Rejects rule strings. |
| `postinstall` | The post-install check cannot read root-only deployment settings, so every registered section receives root, runtime, a reporting function and check functions. If the section does not apply and no files remain, return 0 silently. Return 1 on error. |

Each `RelayIntent` has one dedicated UID and one loopback listener. The `client` UID requires fixed destinations. By default, it uses `listen` in place of DNS. With `exclusive=True`, only that client can connect to the listener. Set `supplemental=True` to keep client DNS access and block all scoped fixed destinations for the relay. The Colab relay uses only `exclusive`. The GitHub log relay uses both options. The dedicated UID defaults to no HTTPS access. You can specify an `allow` list of public IPs or `public_https=True`. Both options first deny local destinations, private ranges, the primary client’s fixed destinations and entries in `block`. Validate `resolvers` separately for DNS. A loopback resolver such as `127.0.0.53` is valid for UDP and TCP 53 only.

[LinuxSection](../setup/linux/sections.py) extends `SectionHooks` for sections with dedicated workers. It finalizes fixed destinations after validating settings and uses those values to calculate the generation.

| Field | Arguments and purpose |
| --- | --- |
| `template`, `options` | The template function receives the configuration, secret source and keywords declared in the section’s options. |
| `finalize`, `caller_group` | Finalize the section value from the configuration, callers and reserved accounts. `caller_group(config)` returns fixed members with names and UIDs. |
| `discovery`, `visibility_error`, `roles` | Return operations per member and UIDs per role from the section value. Shared code checks visible seats and adds operations only to rows with seats. You can also give a reason for missing seats. |
| `references`, `bindings` | List key references without arguments and return worker rows from the finalized section value. Register bridge rules as data only in `bridge` in `preset.json`. Items stay reserved even after section removal. |
| `payload`, `files`, `file_groups`, `check_file` | Specify paths to bundle unconditionally, files generated from the section value and interpreter, per-file GIDs and attribute checks after installation. |
| `scratch`, `directories` | Return accounts requiring workspace and ownership of retained directories. During the post-install check, `directories` receives the published UIDs by role. |
| `worker_units`, `boot_services`, `drain` | Specify units to add after regular lanes, services to enable at boot too and a context manager around the entire shutdown. Abort removal if processes under a dedicated UID remain while the lock is held. |
| `preflight`, `probe`, `verify_workers`, `check_access` | Check tools before and after installation, test listeners only before installation, verify running processes and check access from callers. |

Declare a `FixedIntent` for each dedicated UID. Omitting destinations denies all traffic. If specified, check the approved address list against `lane_addresses` and deny local destinations before allowing HTTPS to fixed destinations. Supply the loopback port and input chain name together.

##### Mac sections

[MacSection](../setup/mac/sections.py) extends `SectionHooks`. One section can handle multiple services that use intake and keys. Specify the following fields as needed.

| Field | Purpose |
| --- | --- |
| `options`, `template` | List template keywords. Multiple sections can accept the same keyword. The function takes the configuration and those keywords and adds callers and the section. |
| `runner`, `validate` | Specify a dedicated GID field, group name and rejection reason in `RunnerGroup`. The validator receives the section value and a dictionary of matching runners. |
| `accounts`, `reserved_names` | Return dedicated user and uid values and required lanes from the section value. You can also specify reserved names for sockets and similar resources. Shared code checks these against other accounts and groups. |
| `jobs`, `shapes`, `bindings` | The first two take no arguments and return a sequence of `BridgeJob` objects and credential descriptions by shape name, respectively. `bindings(config)` returns rows that use keys. Shared code checks UIDs, shapes, fixed items, assignments, concurrency, deadlines and plist launch arguments. Make `script` relative to `python/` and start it with `runtime` or `presets`. Each component must match `[a-z][a-z0-9_]*`. Append `.py` at the end. Job UIDs and fixed items stay reserved even if the section is absent. |
| `configure`, `intakes` | The configuration function takes root, label, interpreter, configuration, gateway, jobs by lane, a JSON encoder and an input reader for pre-install review (takes a relative path and limit, `None` during generation). It returns additional configuration and plists as (mode, bytes) per path. Listed intake services start after workers and stop before them. |
| `file_groups`, `scratch`, `states` | Return per-file GIDs and accounts requiring workspace from the section value. `states()` maps retained directories to UIDs, including during reinstallation without the section. |
| `payload`, `tools` | The first lists bundled paths relative to the repository. The second returns a `ToolArchive` from the section value. Assembly, pre-install review and extraction check the same contents. Set `unexpected_archive` to the rejection reason for an archive supplied without the section. |
| `reasons`, `installed_reasons`, `verify` | List fixed reasons that can appear during review. `verify(root, config, manifest)` verifies the installed contents. |
| `postinstall`, `uninstall` | The first passes root, public gateway settings, a reporting function and check functions to every section. Return 0 silently if inapplicable. The second takes root and the section value during removal and reports retained state. |

Keep the original settings separate from the validated values written to files. Specify the following fields only in sections that need them.

| Field | Calls and constraints |
| --- | --- |
| `runner.name` | `None` indicates external management. Verify the GID listed for callers and the set of runner UIDs against the OS. Skip group creation and deletion. |
| `project`, `finalize` | The first returns the validated section value from the entire configuration, all callers and regular lane callers. Even if the section is absent, check for orphaned runners. After projection and reservation for all sections and before duplicate checks for its own section, the second takes the entire configuration, all callers and reserved accounts and returns its section value. Do not combine it with `reservations`. |
| `caller_group`, `discovery` | The first takes no arguments and returns a `CallerGroup` with the group name, GID, fixed name/UID pairs and rejection reason. The second returns a dictionary of operations by member UID from the section value. Shared code adds `<section name>_operations` only to rows with seats. |
| `non_worker_uids`, `strict_json` | List UIDs barred from requesting keys even after section removal and specify strict checks such as rejecting duplicate keys in configurations containing this section. |
| `installed_check` | During review of an installed environment, receives the section value after secret file attribute checks and before `preflight`. |
| `reservations`, `identity_error` | For sections validated by `project`, list all accounts, including inactive ones, and `reserved_item`. Include every account to create. You can specify a reason for conflicts with fixed UIDs. |
| `rules` | Provide a `BridgeRule` for rows without job assignments. Rules specify shape, script, additional required fields, prefix, fixed lane and UID, exclusivity and failure response. `accepts` checks the lane, UID and additional fields. Shared code checks row fields, shape, deadline, concurrency, duplicates and plist. Fixed lanes are always exclusive. |
| `package`, `compile_files` | Specify paths relative to `python/` to bundle unconditionally and files to regenerate from the section value and source root. Pre-install review compares them with approved bytes. Installation uses locally regenerated files. |
| `preflight`, `check_file`, `private_groups` | Specify tool checks before installation and during operational review, extra checks per installed file and the set of GIDs with restricted membership. |
| `directories`, `retained`, `prepare`, `cleanup` | Specify configuration-dependent state directories and ownership, reinstallation checks and allowed names, ledger checks before creation, functions to call after creation and temporary artifact deletion during removal. Check retained state even after section removal. When using both `directories` and `states`, the former identifies what to create and the latter what to retain and reserve UIDs for. |
| `check_caller`, `listeners` | Supply a function to check rejection from the caller’s side and a sequence of socket names, GIDs and modes to add to the section checks. |

The daemon selects a fixed function for Seatbelt. No field accepts profile strings from configuration or sections. See the [section tests](../tests/test_section_hooks.py) for examples of additions and rejection tests.

#### Sessions and workers

Set `hooks[].request.worker_state` (default false) in `preset.json` when a Mac worker updates its own retained storage. After a blanket denial, Seatbelt permits only `state/sessions/<lane>` created with `DeployHooks.retain_ledger=True`. Registration rejects combinations with `sessions` or `completion`. Linux deployment also rejects this setting. A `credential_kinds` validator can specify `Binding.token_factory(value, worker_state)` together with `token_auth=True`. The worker validates the registered key shape and checks responses for reflection using the value obtained from the generated object’s `token(binding, request, transport)` and its `secrets`.

The entrance can reference only `RuntimeHooks.issued_at` from `Registration.request` without importing the implementation. Bridges on both platforms get the fixed concurrency limit from `bridge_capacity`. Ports in `reserved_ports` must be distinct from those of other relays.

The [session implementation](../presets/colab/runtime.py) uses `separate_sweep` to allocate a separate sweep slot and `started` to record wait time. On Linux, `session_process` returns startup logic, a session factory and revocation logic to run after processing. Before isolation, `prepare_worker` checks the operation and token FD and returns a lookup function and communication arguments. The [GitHub implementation](../presets/github/runtime.py) specifies the log relay through `transport_options`. Request the key after validating the request.

Checks and additional processing across multiple lanes run in registration order. Individual account rows are still assembled in lane ID order. See [test_deploy_hooks.py](../tests/test_deploy_hooks.py) and [test_section_hooks.py](../tests/test_section_hooks.py) for registration and loading tests.

## Shape 1 · API mediation

Use [chat input](../portico/chat.py) and [shared types](../portico/contracts.py). IPC uses length-prefixed JSON. Keep FDs and Python objects out of values. Tool definitions include a name, description, JSON Schema for parameters and strict. Select auto, none, required or a declared function name.

The worker checks input before authentication and rechecks the fixed request and deadline immediately before sending. Public input cannot specify upstream URLs, arbitrary headers, authentication, proxies or executables. Keep authentication material out of string representations, exceptions and public results.

- The core enforces seat input limits and capabilities. It restricts images to manifest MIME types such as JPEG/PNG, verifies data URIs, strict Base64, signatures and cumulative size and passes bytes to the lane. The lane encodes them in the upstream format.
- The core validates tool declarations, selection, history structure and ID correspondence. The lane maps them to the upstream format and combines SSE fragments by index within limits. It checks finish reasons, termination, IDs, names, JSON arguments and tool capabilities and returns complete calls. The caller executes them.
- `buffered_stream` requests upstream streaming on supported lanes. Otherwise the worker validates a single response. In both cases the worker buffers up to the limit through termination and writes no public body on failure. The core projects success into HTTP JSON, aggregated SSE (body or complete tool calls, finish, requested usage and `[DONE]`) or one line of CLI JSON.
- Usage includes optional nonnegative integers for input, output, total, reasoning and cache reads/writes and an optional finite nonnegative cost. Omit missing values and retain zeros. Use only the upstream cost value specified in the definition. Leave missing totals absent too. Discard reasoning text and raw upstream errors.
- The worker checks for effective upstream and proxy credentials in full text, concatenated blocks, raw tool arguments, JSON-decoded keys and strings and the final result just before handoff, including public serialization. The core separately performs equivalent checks for the local ingress token. Reject reflection in known plaintext, JSON/URL escapes and standard or URL-safe Base64 with or without padding. Generation approval establishes trust in the code that receives credentials. Detection of arbitrary transformations or deliberate forwarding by code with access to secrets is not guaranteed.
- The core sets one absolute deadline shared across queuing, authentication, communication, parsing and completion of publication. IPC synchronizes monotonic clock values on the same host. On expiry or client disconnect, close the dedicated channel, interrupt processing and reap descendants. Discard late results. Hold the admission slot until reaping is confirmed.
- After reading the entire HTTP body, continue monitoring the client connection while waiting for Chat Completions and Responses results. On read-side EOF (including a client closing only its sending side), cancel the shared `Deadline` and interrupt communication with the lane.

| Error | Condition and public response |
| --- | --- |
| `invalid_request` / `unknown_model` | Invalid input or an unregistered or stopped seat, respectively. HTTP 400. Skip credential retrieval. |
| `unauthorized` | Invalid ingress authentication or upstream HTTP 401/403. HTTP 401. |
| `credential_unavailable` / `busy` | Authentication source or lease unavailable, or insufficient admission slots. HTTP 503. |
| `response_too_large` | The upstream response exceeds the deployment’s `response_limit`. Applies to chat and read-only typed operations. HTTP 502, CLI exit 1. |
| `outcome_unknown` | A typed write operation has an unconfirmed outcome after sending due to communication, deadline, response interpretation or response size problems, among other causes. CLI exit 1. Reread current state before retrying. |
| `upstream_failure` / `empty_body_length` | Communication errors, upstream non-2xx except 401/403, malformed data, reflection or invalid IPC for the first code. An explicit empty-body error recognized by the definition for the second. HTTP 502. |
| `request_timeout` | Deadline expired. HTTP 504. Expiry takes precedence over result classification. |

The CLI returns an error envelope with a fixed code and exits with 1 on failure or 0 on success. Never append error bodies or command output to error messages. An empty body with a valid `length` counts as success and retains usage.

### OpenAI-compatible definition schema

Put `definition.json` in [your own preset](#openai-compatible-upstream). The shared loader reads `schema_version: 1`, `id`, `shape: "chat"`, `operation: "chat.generate"`, `driver: "openai-compatible"` and the public seat projection. The driver validates the rest against its closed schema.

The [driver](../presets/openai_compatible/driver.py) sets a parameter template only for `openai-api`. For other lanes using this driver, the [account template](../setup/common/settings.py) omits `seats`. Set seat states in the definition.

| Field | Type and constraints |
| --- | --- |
| `wire` | `chat-completions` or `responses`. Each has a fixed POST codec. |
| `endpoint` | Full HTTPS URL. Include host, port and path in deployment approval. Disallow user information, queries, fragments and templates. For both direct and proxy connections, match CONNECT destination, TLS name and Host to the origin and forbid redirects. |
| `credential` | `binding` is the logical setup ID. `kind` is `bearer` or `api-key-header`. Only the latter requires `header` (an approved fixed header name). Never include secret values. |
| `headers` | Optional fixed string map. Use valid lowercase names and length-limited visible ASCII. Reject conflicts with Host, connection, transfer, authentication and proxy headers. The driver determines Content-Type. |
| `request` | Set `output_tokens_field` to `max_tokens` or `max_completion_tokens` for Chat Completions and `max_output_tokens` for Responses. Only Chat Completions supports `user_text_blocks` and `session_header`. If `session_header` is present, copy the sole public extension `session` only to the specified header. If the caller omits `session`, use the default from `session_header`. Values must contain 1–128 ASCII letters, digits, periods, underscores or hyphens. |
| `response` | Optional, Chat Completions only. `list_cost_path` is a fixed array of keys starting at usage. `usage_fallbacks` lists key arrays in priority order for `reasoning_tokens` and `cached_tokens`. The boolean `empty_length_error` enables recognition of the exact explicit code `empty_body_length`. Read standard usage fields first. Fail if a specified value exists with the wrong type. |
| `seats` | Nonempty array. Each seat requires `id`, `state` (enabled/disabled/pending-verification), `selection` (regular/explicit-only), `upstream_model`, `limits` (`output_min`, `output_default` and `output_max` as ascending positive integers) and `capabilities` (`images` as a MIME array, `tools` and `upstream_stream` as booleans). Upstream model names are nonempty length-limited strings. Public IDs use 1–128 ASCII letters, digits, periods, underscores or hyphens and start with a letter or digit. Deployment limits all selected seat and lane IDs to 24 characters. |
| `seats[].effort` | Optional. Provide nonempty, unique `values` and an optional `default` from that set. Omitting the effort field means no effort support. Only Chat Completions supports `rule`. Omit it or specify `remap` (`from`, `when_omitted`, `to`) or `budget` (positive integers `cap`, `floor`, `divisor`). |

Use UTF-8 JSON. Reject duplicate keys, unknown keys and nonfinite values. Limit file, string and array sizes and nesting depth. Require exact types. For example, reject booleans as integers. For effort, use the specified value first, then the default. Validate values and rule references. `remap` substitutes `to` for matching values or for an omitted value when `when_omitted: true`. Only Chat Completions supports `budget`. With an effective effort value, it writes `min(cap, max(floor, output_tokens // divisor))` to `thinking_budget` and omits effort. Definition validation ensures that the budget is at least 1 and below the output limit across the entire allowed token range. Express upstream differences through a fixed set of rules. Arbitrary expressions, templates, header interpolation and code execution from configuration make outbound constraints hard to verify. Move differences outside the fixed set to a dedicated adapter.

#### Example definition for enabled Go seats

All 16 Go seats appear below. All are enabled. The actual file includes seat image capabilities, state, output limits, public pricing metadata and supporting observations. [Go definition](../presets/openai_compatible/lanes/opencode-go-api/definition.json)

```json
{
  "schema_version": 1,
  "id": "opencode-go-api",
  "shape": "chat",
  "operation": "chat.generate",
  "driver": "openai-compatible",
  "wire": "chat-completions",
  "endpoint": "https://opencode.ai/inference/go/v1/chat/completions",
  "credential": {
    "binding": "go.generate",
    "kind": "bearer"
  },
  "headers": {
    "user-agent": "Portico/1.0"
  },
  "request": {
    "output_tokens_field": "max_tokens",
    "user_text_blocks": true,
    "session_header": {
      "name": "x-opencode-session",
      "default": "portico-default"
    }
  },
  "response": {
    "list_cost_path": [
      "opencode",
      "list_cost"
    ],
    "usage_fallbacks": {
      "reasoning_tokens": [
        [
          "opencode",
          "tokens",
          "reasoning"
        ]
      ],
      "cached_tokens": [
        [
          "prompt_cache_hit_tokens"
        ],
        [
          "opencode",
          "tokens",
          "cache_read"
        ]
      ]
    },
    "empty_length_error": true
  },
  "seats": [
    {
      "id": "qwen4-max",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "qwen4-max",
      "limits": {"output_min": 2, "output_default": 8000, "output_max": 262144},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["low", "high", "xhigh", "max"], "default": "low", "rule": {"kind": "budget", "cap": 1200, "floor": 1, "divisor": 2}}
    },
    {
      "id": "kimi-k3.1-pro",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "kimi-k3.1-pro",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 1048576},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"], "rule": {"kind": "remap", "from": ["high", "max"], "when_omitted": true, "to": "low"}}
    },
    {
      "id": "glm-5.3",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "glm-5.3",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 131072},
      "capabilities": {"images": [], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"]}
    },
    {
      "id": "glm-5.3-flash",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "glm-5.3-flash",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 131072},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"]}
    },
    {
      "id": "deepseek-v4.1-flash",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "deepseek-v4.1-flash",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 384000},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"]}
    },
    {
      "id": "deepseek-v4-pro",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "deepseek-v4-pro",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 384000},
      "capabilities": {"images": [], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"]}
    },
    {
      "id": "hy4",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "hy4",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 65536},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "none"]}
    },
    {
      "id": "step-5",
      "state": "enabled",
      "selection": "explicit-only",
      "upstream_model": "step-5",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 65536},
      "capabilities": {"images": [], "tools": true, "upstream_stream": true},
      "effort": {"values": ["low", "medium", "high", "xhigh", "max"]}
    },
    {
      "id": "kimi-k3",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "kimi-k3",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 1048576},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["max"]}
    },
    {
      "id": "qwen3.8-max",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "qwen3.8-max",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 131072},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["low", "medium", "xhigh"]}
    },
    {
      "id": "qwen3.8-flash",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "qwen3.8-flash",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 131072},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["low", "medium", "xhigh"]}
    },
    {
      "id": "qwen3.7-plus",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "qwen3.7-plus",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 65536},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true}
    },
    {
      "id": "longcat-2.5",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "longcat-2.5",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 262144},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true}
    },
    {
      "id": "hy4-flash",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "hy4-flash",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 65536},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "none"]}
    },
    {
      "id": "glm-5.4",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "glm-5.4",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 131072},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"]}
    },
    {
      "id": "deepseek-v4.1-flash-fast",
      "state": "enabled",
      "selection": "regular",
      "upstream_model": "deepseek-v4.1-flash-fast",
      "limits": {"output_min": 1, "output_default": 8000, "output_max": 384000},
      "capabilities": {"images": ["image/jpeg", "image/png"], "tools": true, "upstream_stream": true},
      "effort": {"values": ["high", "low", "max"]}
    }
  ]
}
```

Go uses the shared codec for single responses and SSE. The definition adds only usage cost and relay errors. An explicit empty-body error means exactly `{"error":{"code":"empty_body_length"}}` in JSON or SSE within a successful HTTP response. Specify upstream streaming support in the seat’s `capabilities.upstream_stream`.

#### Example OpenAI API definition

The [registered OpenAI API lane](../presets/openai_compatible/lanes/openai-api/definition.json) uses the shared `chat` shape. All four seats use their upstream model names as public IDs. The excerpt below shows one seat. Portico sets these limits. Keep seats pending until you verify model names, capabilities and limits against the live service and complete deployment approval.

```json
{
  "schema_version": 1,
  "id": "openai-api",
  "shape": "chat",
  "operation": "chat.generate",
  "driver": "openai-compatible",
  "wire": "responses",
  "endpoint": "https://api.openai.com/v1/responses",
  "credential": {"binding": "openai.generate", "kind": "bearer"},
  "request": {"output_tokens_field": "max_output_tokens"},
  "seats": [{
    "id": "gpt-6.2-sol",
    "state": "enabled",
    "selection": "regular",
    "upstream_model": "gpt-6.2-sol",
    "limits": {"output_min": 16, "output_default": 8000, "output_max": 32000},
    "capabilities": {"images": [], "tools": true, "upstream_stream": false},
    "effort": {"values": ["low", "medium", "high", "xhigh"]}
  }]
}
```

The implemented Responses codec maps leading system/developer messages to developer items in `input` and rejects instructions mid-conversation. It maps user and assistant bodies, `function_call` and `function_call_output`, function definitions and selection, `reasoning.effort` and `max_output_tokens` to Responses format. It sends the full history and `store: false` and rejects upstream session references. It extracts text and function calls from a single `completed` JSON response. It maps `incomplete` at the output token limit to `length` and treats other invalid endings and refusals as fixed errors. It maps input, output, total, cached input and reasoning token counts from usage to the shared type. Public SSE comes from the aggregated result. `portico/responses.py` handles conversion at the public entrance. See the [lane contract](../presets/openai_compatible/README.md#responses) for details.

### Dedicated adapters

- `presets/gemini/` contains the planning and response handling for the Gemini [definition and help](../presets/gemini/). Gemini seat `capabilities` can specify MIME arrays for `video` and `audio`. The adapter maps leading system messages to `systemInstruction`, conversation to user/model, images, video and audio to `inline_data` and the limit to `generationConfig.maxOutputTokens`. It generates one safe path segment from the resolved model and adds `x-goog-api-key`. It takes text from regular parts of a single candidate, discards thoughts and signatures and maps safety refusals and missing candidates to fixed errors. It uses single responses and rejects tools and effort through the capability declaration.
- Claude API registers a [definition](../presets/anthropic/) and [dedicated adapter](../presets/anthropic/). The adapter normalizes shared input and uses a pure planning function to build a single Messages POST. When using the managed planner, it compares the output with the local plan and seals it with the seat binding and headers. Mac workers build the same plan from the installed definition. The adapter maps leading system messages, images, tool definitions and history, effort, adaptive thinking, output limits and per-seat fallbacks. It adds `ephemeral` cache settings to the body and leading system block. It extracts public text, tool calls, usage and the actual model after an upstream switch. It projects the aggregated result into public SSE.

## Shape 2 · Typed operations

Register `shape: "op"`. List `operations` in both the index and the lane definition. Use `<namespace>.<name>`, with optional dot-separated components within the name. The namespace comes from `operation_namespace` in the index and defaults to the lane ID. Only separate lanes sharing both driver and namespace can reuse an operation name. Duplicate names within a row are invalid. Seats use `explicit-only`. The Portico CLI on Mac and Linux accepts `operation`, `model` and `input`.

Return `(binding, operations, codec, seats)` from `register(row, definition)` as in [Jev](../presets/jev/codec.py). Map each operation name to `Operation(input_limit_bytes, validate_input, validate_result)`. Return a list of `OperationSeat` objects. Validators must have no side effects. Raise `ValueError` on violations.

For a fixed POST, the [worker](../runtime/common/inference_worker.py) calls `encode(upstream_model, inputs)`, then `complete(auth, request, upstream_model, inputs)`. If the body omits `model`, use [`make_binding(row, definition, {}, model_in_body=False)`](../portico/managed.py). Pass the sealed request and a response decoder to `auth.exchange(request, decoder)`. Return [`OperationResult(result, usage)`](../portico/operation.py) with two dictionaries. Use `{}` for absent usage. The receiver checks the output limit and calls `validate_result(inputs, reply)` on the whole object. Validate both fields.

Operation lanes that build dynamic HTTP requests can register multiple fixed HTTPS origins on one binding. The worker selects fixed headers and authentication per origin and uses the same lane’s credentials. The registered codec builds the URL, method and request body. At deployment, list every authority in `egress` in `lane-runtime.json` and approve them along with the generated artifacts. Linux lanes with multiple origins generate nftables rules from approved IP sets per authority.

Operations can define separate byte limits for upstream responses and public results. Matching settings in `limits.operations` lower the definition limits. A binary response codec can check the format inside the worker and return the body in Base64 after credential reflection checks. Operation-specific result limits apply to CLI and daemon assignments and to result IPC frames.


For seats with empty parameters, set `parameters_template = {}` and `validate_parameters = staticmethod(validate_empty_parameters)` as in Jev. Codecs that need installation-time seat settings expose `parameters_template` and `validate_parameters` and validate input with `validate_input(input, parameters)`. In the installation template, `accounts.<lane>.seats.<seat>` contains `state` and `parameters`. Setup validates settings with the lane’s function and includes them in the manifest for approval and the read-only `lane-runtime.json`. The entrance, daemon and worker incorporate the same settings into the generation.

API workers use the key bridge and the existing Mac Seatbelt or Linux sandbox, which blocks exec and allows TCP 443. Fixed POST codecs build bodies with `encode(upstream_model, input)`. Codecs requiring operation-specific HTTP requests use `requests(operation, input)` to plan requests to fixed origins. Retrieve the key only once per assignment and use it for that assignment’s requests. The shared transport follows no redirects. The worker checks raw responses and projected results for credential reflection. [Jev example](../presets/jev/README.md) [Public contract](contract.md#typed-operations)

## Registration, loading and generation approval

- Put public APIs in `presets/<name>/`. Use `[a-z][a-z0-9_]*` for preset names. For a single lane, put the definition and help directly there. For multiple lanes, use `lanes/<lane ID>/`. At deployment, the administrator explicitly lists the definitions and implementations to include. Generate the registration index from the selected `preset.json` files and bind the lane ID, relative definition path, driver/entrypoint, shape, operations and required binding. Do not use automatic source directory scans and user-writable search paths.
- For every registration, cross-check the shared schema, lane-specific schema, public seat projection, runtime contract version, files/executables and binding together. Require unique lane IDs and seat IDs across shapes and states. Resolve only enabled seats. Require explicit selection for explicit-only seats. Declare capabilities and limits explicitly. Never implicitly assign a common default seat. Any corruption, duplicate or broken reference invalidates the whole generation. Keep any verified generation already running in service.
- The administrator builds an immutable generation in a protected directory. Include the index and definitions, core, lane sources and launchers, settings and dependencies (shared codecs and Python/Swift executables) and the mapping of protected UIDs, egress, logical bindings and storage IDs in the generation manifest. Normalize and order relative paths, types, required owners and modes, sizes and file SHA-256 hashes. Compare the manifest’s SHA-256 with a separate protected approval value. Keep key values out of the manifest so you can rotate them in storage.
- Reject symlinks, path traversal and unexpected runtime dependencies. Launch from a verified FD or an immutable file. Pin dependency loading and the environment. Switch verified executables and settings as a unit. Bind admission and credential issuance to the generation. Stop new admissions for revoked generations, revoke active leases and interrupt and reap running jobs. Obtain fresh approval for file replacements and binding changes.

## Add your own lane

Follow the [naming rules](naming.md). Check the issuer, purpose and actual permission scope before choosing the key reference name, seat ID and lane name.
Keep seat definitions and help in the same directory. If the operation prefix differs from the lane name, specify `operation_namespace` in the registration index.

### OpenAI-compatible upstream

Create `presets/example/` with an empty `__init__.py`, your own `definition.json`, [`help.json`](#usage-instructions-helpjson) and this `preset.json`. Leave the bundled OpenAI-compatible preset unchanged.

```json
{
  "name": "example",
  "plugins": ["presets.openai_compatible.driver"],
  "lanes": [{
    "id": "example-api",
    "definition": "presets/example/definition.json",
    "driver": "openai-compatible",
    "shape": "chat",
    "operation": "chat.generate",
    "binding": "example.generate",
    "connector": "custom.example",
    "revision": 1
  }],
  "files": [
    "presets/example/__init__.py",
    "presets/openai_compatible/__init__.py",
    "presets/openai_compatible/adapter.py",
    "presets/openai_compatible/codec.py",
    "presets/openai_compatible/planning.py",
    "presets/openai_compatible/responses.py"
  ]
}
```

1. Follow the [definition schema](#openai-compatible-definition-schema). Match the lane ID, driver, shape and operation above. Set `credential.binding` to `example.generate`. Choose a unique public seat ID and the upstream wire format and model.
2. Add `{"example": {}}` to `site/presets.json`. Copy `test_new_definition_reaches_fake_credentials_transport` from the [chat tests](../presets/openai_compatible/tests/test_lane_registration.py). Check the destination, headers and request body with a fake resolver and transport.
3. Select `example` in the [deployment settings](operations.md#choosing-presets). The [file list](#register-a-preset) lets you select it alone. Give the lane a dedicated UID and a key reference. Keep key values out of settings.
4. A pending-only chat account [fails deployment review](../setup/common/lane_deployment.py). Leave the preset out of deployment until you have verified a seat. Set at least one seat to `enabled` in the definition. Use `explicit-only` to require its ID. Approve the generation and test the CLI and HTTP in a test environment.

### Dedicated adapters

1. Follow the [Jev declaration](../presets/jev/preset.json). Put `preset.json`, the definition, help, implementation and tests in `presets/<name>/`. Specify the shape, operations, binding, connector and revision in `lanes`. List files required at runtime in `files`.
2. Follow the [registration instructions](#register-a-preset) to expose `PLUGIN` and add the module name to `plugins`. Provide a driver registration function and conversion logic as in the [Jev implementation](../presets/jev/codec.py). Check input, deadlines, response size, fixed errors and key leakage.
3. For tests from source, add an entry like `{"example":{}}` to `site/presets.json`. Use the same format as the [default list](../presets/enabled.json). See [Customize Portico](customizing.md) for where to put your files. As with secret sources, duplicates are invalid. Explicitly list the presets to use in the deployment’s `presets`. Copy `JevTests.run_job` from the [worker tests](../presets/jev/tests/test_jev.py). Pass mock `claim` and `transport` arguments to `run_worker`. Have `claim` return a fake key and `transport.send` return response bytes. Check that invalid input never claims a key. For reflection, include the fake key in an otherwise valid response. The [HTTP layer](../lanes/api/worker_http.py) distinguishes `reflection` from decoder errors (`unexpected_result`), even when both surface as `upstream_failure`.
4. Update `presets` and `accounts` in the deployment and approve the generation including the implementation and dependencies. Use the regular entrance to check success, fixed errors and UID and access boundaries.

### Usage instructions (help.json)

In both cases, put `help.json` in the same directory as the definition. For each registered public operation, include a one-line description, input key descriptions, results and examples. Use a key allowlist to indicate which settings can be public. `portico.list` and `portico.help` answer from this file and the validation tables. See [discovery.md](discovery.md#registering-a-lane) for the format. Tests and the pre-install review fail if the file is missing, operations are missing or extra, or examples fail input validation.

## GitHub lane extension points

The GitHub lane registers REST and Git smart HTTP operations as typed operations. REST operations include listing Actions runs, jobs and issue comments. The lane handles the fixed API origin, request paths, argument validation and result projection. Configure repository and branch scope in the seat’s installation settings. The public entrances are the Portico CLI and `pgh`, which invokes it. Push and branch deletion use the same entrances. `pgh pr checks` combines commit statuses and Actions jobs on the client. [GitHub operations](../presets/github/README.md) [pgh](../clients/github/README.md)

## Implementing a session lane

Use a typed-operation definition and register the lane and its operation names
as usual. Add the same `sessions` object to its definition and registry entry.
The `uses` object maps each public session-use operation to its private worker
counterpart.

```json
{
  "create": "example.worker-create",
  "status": "example.worker-status",
  "delete": "example.worker-delete",
  "reconcile": "example.worker-reconcile",
  "uses": {"example.run": "example.worker-run"}
}
```

List these lane-qualified names in `operations` and return a contract for each
one from the driver registration function. The core adds the four common
`session.*` operations. Register create and delete as mutations and keep the
lifecycle operations unstaged. For use operations, give the public and private
contracts the same mutation and staged-mutation flags. A successful private use
must satisfy the public result validator. The public input includes
`session_id`. The private input wraps that original input in `input`, alongside
a trusted `session` object.

Lifecycle operations receive the trusted object directly. Its fields are
`session_id`, `client_request_id`, `max_age_s`, `idle_timeout_s`, `reference`
and `allow_create`. The reference can be null. Keep creation idempotent using
the exact public ID and UUID. Return `{"reference":"..."}` from create. Expose
`validate_reference(session_id, reference, parameters)` on the codec and raise
`ValueError` for references outside the expected account, resource namespace
or public ID. The daemon also checks the reference's size and character range.

Status and reconcile return `{"presence":"present","reference":"..."}`,
`{"presence":"absent"}` or `{"presence":"unknown"}`. Return `present` only after
proving the resource belongs to the exact creation attempt. A name match alone
cannot establish ownership. Return `absent` only when the parent is absent and
any previous creation attempt can no longer materialize. A partial inventory,
ambiguous absence, auth failure, name collision or incomplete create yields
`unknown` or a typed failure. Reconcile may replay the same creation only while
`allow_create` is true. A reply can include up to 100 `observed_ids`; the daemon
reports matching deployment IDs absent from the ledger. Results from an
inventory never add rows to the ledger or authorize deletion.

Delete must verify the parent reference and its ownership before changing
upstream state. Attempt child deletion where applicable and always try parent
deletion even if a child fails. Return an empty result on a successful request.
The daemon separately calls reconcile to confirm parent absence before releasing
the slot. Use an empty usage object for lifecycle results. Lifecycle operations run through the existing per-request worker exchange.

The common daemon takes the deployment base and lane runtime as `base` and
`runtime`. The reviewed lane account and runtime entries use a `sessions` object
with canonical UUIDs `deployment_id` and `subject_id`, plus a `seats` mapping.
Each seat requires an immutable `scope_id` UUID tied to the upstream account
and authorization, `max_age_s` and `idle_timeout_s`. The optional
`compute_units_per_hour` is used for estimates. To suspend new creation while
preserving status and recovery, set `create_enabled: false` first. Wait for
active sessions to be cleaned up before disabling the seat. While the seat
definition and its upstream configuration remain in the snapshot, status,
list, delete and recovery are available in all three seat states. Creating or
using sessions requires an enabled seat with creation enabled. Recover active
resources under the previous scope before changing the account, scope, driver
revision or seat parameters.

Provision the parent state directory so the dedicated daemon can create its
0700 lane directory, and isolate the worker from that directory in the platform
sandbox. Keep the initialized marker and ledger together for recovery. The
daemon serializes ledger work and worker execution under lane admission, with a
committed reservation before a creation is launched. The worker receives only its
assignment and request context. Credential material and session work data stay
outside SQLite.

Run a local sweep under the dedicated lane UID with
`python -m runtime.common.sessions.sweep BASE LANE IDENTITY_MODULE`. Supply the
platform lane daemon adapter as `IDENTITY_MODULE`. It implements `peer_uid` and
`lane_owners`. The command submits a private socket request and exits nonzero
on rejection or a ledger error. A sweep can leave a row occupying its slot
pending further reconciliation. Deployments supply the platform socket
permissions, state directory permissions and scheduling.

### OAuth refresh credentials

In a lane definition for an OAuth-capable driver, specify the exchange destination and scope in `credential`
separately from the fixed API `endpoint`. The following excerpt shows the definition.

```json
{
  "endpoint": "https://service.example.org/mcp",
  "credential": {
    "binding": "example.binding",
    "kind": "oauth-refresh",
    "token_endpoint": "https://oauth.example.org/token",
    "scope": "https://service.example.org/auth/access",
    "auth": "bearer",
    "additional_header": "x-goog-user-project"
  }
}
```

Match `binding` to the registered binding. Set `token_endpoint` to a fixed
HTTPS URL and `scope` to one required scope. The optional `additional_header`
takes its value from `credential_headers` in the reviewed deployment settings.
The key value is one line of JSON with integer `v` set to 1 and strings `client_id`,
`client_secret` and `refresh_token`. Current validation applies the Google format.
After trimming outer whitespace, the key bridge passes up to 1024 ASCII bytes through a dedicated channel.
The worker uses a fixed exchange form and repeats the exchange before the next request once expiry is 60 seconds away.
If the exchange response contains `refresh_token`, the worker returns `upstream_failure`.
It sends the issued Bearer token and configured extra header to the fixed API.

### Signing credentials

Match the deployment account’s `credential_format` to `credential.kind` in the lane definition.
Both formats use UTF-8 JSON key values and reject duplicate keys.
Store the unencrypted PKCS#8 PEM as a JSON string in `private_key`.
The worker reuses its Bearer token within the job. When 60 seconds remain on the monotonic clock, it generates a new token on the next request.

| Format | Key value | Lane definition `credential` and destinations |
| --- | --- | --- |
| `google-service-account` | The original service account JSON key from Google Cloud. At most 4096 bytes. RSA of at least 2048 bits. | `kind`, `binding`, `auth: "bearer"`, `token_endpoint: "https://oauth2.googleapis.com/token"`, `scope`. Outbound access includes the exchange destination and the fixed API destination. |
| `asc-jwt` | At most 2048 bytes. Four fields comprising integer `v: 1`, UUID `issuer_id`, `key_id` of 10 uppercase English letters or digits and P-256 `private_key`. | `kind`, `binding`, `auth: "bearer"`. Send only to the fixed API destination. |

For `google-service-account`, the worker checks `type: "service_account"`, the service account’s `client_email`,
a 40-digit hexadecimal `private_key_id`, a `token_uri` matching the fixed exchange destination and `private_key`.
Optional fields are `project_id`, `client_id`, `auth_uri`, `auth_provider_x509_cert_url`,
`client_x509_cert_url` and `universe_domain`. If you include the last field, set it to `googleapis.com`.
The worker signs an RS256 JWT valid for 3600 seconds of wall-clock time and exchanges it through a JWT bearer grant.
It uses `expires_in` from the exchange response for the resulting access token’s lifetime.

### Destinations from upstream responses

You can add `dynamic_origin` to an operation lane definition. The example below requires
exactly two DNS labels before the fixed suffix.

```json
{
  "dynamic_origin": {
    "scheme": "https",
    "labels": 2,
    "suffix": "prod.r.colab.dev",
    "port": 443,
    "path_prefixes": ["/api/contents/", "/files/"],
    "methods": ["GET"],
    "headers": ["x-colab-runtime-proxy-token"]
  }
}
```

The driver passes a sealed fixed API request to the worker’s `acquire_origin`,
along with a sequence of keys leading to an object in the JSON response, the URL field name
and a mapping from approved header names to token field names.
`exchange_origin` uses the returned handle and an approved method.
You can pass `path_suffix` when constructing a resource path.
The final path must still begin with an allowed prefix.
Keep URLs and authentication headers out of the caller’s input schema.

The worker rejects user information, IP literals, queries, fragments, dot segments and
ambiguous percent encoding. It verifies that all DNS answers are public addresses
and connects directly to a verified address. It uses the original DNS name for TLS verification
and inherits the deadline and response size limit. It rejects redirects.
The worker checks upstream responses and public results for reflection of access tokens,
refresh tokens, client secrets and connection tokens.

`dynamic_origin.request_headers` is an optional allowlist of additional outbound headers.
It currently accepts `{"content-type":"json","accept-encoding":"identity","range":"byte-range"}`.
The respective values are limited to `application/json`, `identity` and a single
`bytes=<start>-<end>` range whose end is at least its start. Connection token headers
and additional outbound headers cannot share names.

### Colab session implementation

Internal Colab operations create runtimes, check status, delete runtimes and reconcile state.
Creation and retries use the ledger’s public ID as `runtimeId` and a UUID4 derived
from the ledger UUID as `requestId`. Reconciliation checks each parent’s state separately
and collects IDs matching the ledger format from a bounded list. Child deletion is best effort.
Deletion completes when the parent is absent. Set the hourly CU rate in the shared per-seat session settings.

The worker reseals JSON-RPC requests to the same fixed URL as the assignment, initializes MCP
and then sends notifications and tool calls. It verifies response IDs in JSON or SSE.
For each file operation, the worker obtains Jupyter connection details from `get_runtime`
and keeps the validated root URL and connection token inside the worker. Specify the additional OAuth header
`x-goog-user-project` in `credential_headers` when deploying the seat.
Use an empty object for per-seat `parameters`. The lane implementation fixes the spec.
