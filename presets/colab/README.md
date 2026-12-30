# Colab

Both Linux and Mac support `file`. Add `"colab":{}` to `presets`.

## Settings and keys

Generate the template with `"$PYTHON_BIN" -B -m setup.mac.settings template --with-colab` or `"$PYTHON_BIN" -B -m setup.linux.settings template --source file --with-colab`. In `accounts.colab-gpu`, set an available UID, a dedicated user, and `"binding":{"kind":"file","name":"colab-gpu"}`.

Use the Google OAuth scope `https://www.googleapis.com/auth/colaboratory`. The protected input `colab-gpu` is a single line of ASCII JSON (up to 1024 bytes) in the form `{"v":1,"client_id":"…","client_secret":"…","refresh_token":"…"}`. Keep values out of settings, arguments, environment variables, history, and logs. Set `credential_format` to `oauth-refresh` and omit `prefix`. Specify the approved quota project in `credential_headers.x-goog-user-project`.

On first setup, generate distinct UUIDs for `deployment_id`, `subject_id`, and the 4 seats' `scope_id` values under `sessions` (run `uuidgen` 6 times total). Never share them across deployments. Set `parameters: {}` for each seat. First check the boundary with all seats `pending-verification` and `create_enabled: false`.

For the first live API acceptance test, set only `colab-cpu` to `enabled` with `create_enabled: true`. For GPUs, run the [standalone probe](#gpu-preflight-checks) first. Then enable creation on the target seat (`enabled`, `create_enabled: true`, `capacity_wait_s: 0`) for a restricted test caller. Review, approve and deploy this test configuration. Only after [acceptance](#acceptance) passes, review and deploy the intended grants and capacity wait.

With `--with-colab`, the overall concurrent session limit is 4 on Linux and 6 on Mac. The `default` entrance gets 2. You cannot specify `sessions` for an entrance without permission to use session seats. A single legacy entrance can still use the full limit.

The CPU, T4, and L4 examples use `max_age_s: 21600` and `idle_timeout_s: 1800`. Each seat's `reconcile_timeout_s` sets how long recreation attempts can continue after acceptance of a create request. It defaults to 300 seconds and accepts 60–3600 seconds. After the deadline, Portico cleans up the runtime and confirms its absence. Each seat's `capacity_wait_s` sets how long to wait after the first GPU capacity shortage. It defaults to 1800 seconds (30 minutes) and accepts integers from 0 to 3600 seconds. Set 0 to disable waiting. Waiting occupies a concurrent session slot. Each seat's `keepalive_interval_s` sets the kernel keep-alive interval. It defaults to 300 seconds and accepts integers from 60 to 900 seconds or 0 to disable it. Keep-alives do not extend Portico's idle deadline. A100 consumes more CU, so use `max_age_s: 7200` and `idle_timeout_s: 900` as guidelines. Initially allow creation only on the CPU seat. Set `compute_units_per_hour` if you have an approved conversion rate.

To use the full 120 seconds for foreground `colab.exec`, review and set the deployment's `limits.maximum_seconds` to include preparation time. `"$PORTICO_ROOT/portico"` uses the target lane's deployed timeout. Specify `PORTICO_TOTAL_TIMEOUT` only to shorten it. The first file operation adds key retrieval, OAuth, and an assignment query to the fixed MCP endpoint. Time representative operations and verify that they fit the parent deadline. The acceptance tool runs operations with the deployed timeout.

### Linux network settings

`colab_egress` is a registered [Linux deployment settings section](deploy.py). To enable sessions, configure both the lane account and this section. During pre-install review, check the dedicated UID, fixed destinations, systemd listeners, and nftables rules. Only the Colab lane UID can connect to `127.0.0.1:443`. The proxy checks the session token on each CONNECT request. The lane keeps direct access to the fixed addresses and uses the proxy for dynamic destinations without direct DNS access.

| Setting | Value to enter |
| --- | --- |
| `lane_addresses` | For each key, `colaboratory.googleapis.com:443` and `oauth2.googleapis.com:443`, enter an array of approved numeric IPv4/IPv6 addresses for that host. |
| `colab_egress` | Choose a dedicated user and UID distinct from all other accounts (primary GID equal to UID). Set `resolvers` to one to four distinct numeric IPs reachable from Linux over TCP/UDP 53. Both A and AAAA queries must succeed, even if one answer is empty. Also check each existing `resolvers` entry for other lanes. |

### Fixed addresses, resolvers, and TCP 443

Inside Linux, check `nameserver` in `/etc/resolv.conf`, network interfaces, and actual routes. Record whether DNS tunneling, NAT/mirrored networking, and IPv6 are in use. For each resolver selected by root, explicitly specify the numeric IP the proxy uses and check both TCP and UDP. For example, run the following from an administrative terminal with `dig`.

```sh
: "${COLAB_RESOLVER:?numeric resolver address reachable from Linux}"
for host in colaboratory.googleapis.com oauth2.googleapis.com; do
  for rr in A AAAA; do
    dig -r "@$COLAB_RESOLVER" "$host." "$rr" +time=2 +tries=1 +noall +comments +answer
    dig -r "@$COLAB_RESOLVER" "$host." "$rr" +tcp +time=2 +tries=1 +noall +comments +answer
  done
done
ss -ltn '( sport = :443 )'
```

Use fully qualified names without search suffixes. If the response includes a CNAME, take only the final numeric A/AAAA addresses. Check the route and reachability from Linux for each address. Provide at least one reachable approved destination for each host. Record any lack of IPv6 support. The ranges `192.0.2.0/24` and `2001:db8::/32` in the template are for documentation only.

On first setup, use `ss` to verify that `127.0.0.1:443` is free and no IPv4/IPv6 wildcard listener occupies it. During updates, check the existing Portico socket with `verify_review installed` and verify that removal frees it. Installation preflight also attempts to bind.

When updating fixed IPs, recheck both hosts' A/AAAA records with the same resolver, update `lane_addresses`, and build a new stage. Update, approve, and replace the fixed destinations in the reviewed `lane-runtime.json`, the addresses used to reject overlaps in `colab-egress.json`, and the sets in `portico.nft` together. If the assigned dynamic host's A/AAAA addresses overlap fixed destinations, suspend Colab session creation and use. If `colab_egress_dns_failed` or `colab_egress_address_denied` appears during operation, recheck the cause and address sets before resuming.

## Operations and limits

Use runtimes through enabled `colab-cpu`, `colab-t4`, `colab-l4`, and `colab-a100` seats. The common `session.*` operations handle creation, status, listing, and deletion. When no GPU is available, `session.create` may return success with `state: reconciling`. Pass the returned `session_id` to `session.status` and wait for `ready`. While the reason is `waiting_for_capacity`, the response includes the wait deadline `capacity_wait_expires_at`, the next scheduled check `next_check_at` (both ISO 8601 in UTC), and the creation attempt count `create_attempts` (excluding reconciliation with the same upstream request ID). Waiting rows occupy concurrent session slots. Call `session.delete` to cancel the wait. The row becomes `deleted` once Portico confirms absence upstream.

Per-seat `capacity_wait_s` accepts integers from 0 to 3600 and defaults to 1800 seconds (30 minutes) from the first shortage. Waiting ends sooner if the session reaches its maximum lifetime. The sweep runs every 60 seconds and retries creation when time permits. If no capacity becomes available by the deadline and Portico confirms absence upstream, the row becomes `failed` / `capacity_unavailable`. With `capacity_wait_s: 0`, the first shortage returns `capacity_unavailable` immediately.

Operations on other sessions continue while the sweep retries creation for rows waiting for capacity. During a sweep of a row, `session.status` returns its current ledger state without checking upstream. If using or deleting that row returns `busy`, wait briefly and retry. `colab.exec` also returns `busy` if queuing or another delay leaves less than `timeout_s` before sending code. If `timeout_s` exceeds the operation or request limit, it returns `invalid_request`.

`accounts.colab-gpu.sessions.max_active` limits concurrent sessions across all users (default 1). `callers.<name>.sessions.max_active` limits the total across all seats for that UID (default 2). Both accept integers from 1 to 8. When sessions being created, ready, reconciling, or being deleted reach either limit, new creation requests return `busy`. The lane may also return `busy` while handling another operation. Even at the limit, resending the same creation ID and timeout to the same seat returns the existing row. Keeping multiple runtimes active can increase CU consumption.

If creation returns `outcome_unknown`, resend the same `client_request_id` to obtain `session_id` and check `session.status`. Reconciliation reasons include `outcome_unknown` (before the first check), `upstream_pending` (unknown recreation result or only one confirmed absence), and `reconcile_failed` (a communication error, rate limit, invalid response, or similar issue prevented verification). `reconcile_expires_at` and `next_check_at` use ISO 8601 in UTC. `next_check_at` is null until Portico records the first scheduled check.

Each seat's `reconcile_timeout_s` defaults to 300 seconds from acceptance of the creation request and accepts 60–3600 seconds. If a new attempt while waiting for capacity has an unknown outcome, Portico counts from the start of that attempt and reconciles with the same upstream request ID. Confirming the runtime before the deadline gives `ready`. At the deadline, Portico stops recreation attempts and starts cleanup with `deleting` / `reconcile_timeout`. It deletes any runtime and waits for 2 consecutive confirmations of absence before reporting `failed` / `reconcile_timeout`. Before the deadline, 2 consecutive confirmations of absence during reconciliation give `failed` / `create_unconfirmed`. Wait for reconciliation or cleanup to finish. If you still need a runtime, use a new creation ID. If recreation confirms a shortage, Portico also starts waiting for capacity according to the seat settings. For `failed` / `create_rejected`, retry with a new creation ID once the seat becomes available.

Colab may reclaim a runtime after about 20 minutes without kernel code execution. Just after `ready`, the 60-second sweep warms up the kernel with lightweight code. After confirmation, it sends a keep-alive once at least `keepalive_interval_s` has passed since the last confirmed kernel execution. The default is 300 seconds. Specify an integer from 60 to 900 seconds or 0 to disable sweep warmup and keep-alives. If rate-limited, the sweep retries on its next run.

The first `colab.exec`, `colab.job.start`, or `colab.upload` on an unconfirmed kernel may take longer because the worker first warms it up with side-effect-free code. Warmup and the main operation share one request deadline. Warmup failure returns `upstream_failure` with `error_details.stage: kernel_warmup` and `retryable: true`. You can resend the same operation because the worker has yet to send user code.

Keep-alives apply to rows within both `max_age_s` and `idle_timeout_s`. They do not extend Portico's idle deadline. Even during long jobs, keep polling `colab.job.status` at intervals within `idle_timeout_s`. `session.status` does not extend the idle deadline.

Once Portico confirms a `ready` runtime has disappeared upstream and completes cleanup, `session.status` returns `state: deleted` and `reason: upstream_reclaimed`. For completed user-requested deletion, the reason is `deleted`.

Colab MCP rate-limits `execute_code` calls. Avoid rapid consecutive `colab.exec` calls. If you receive `rate_limited`, wait a few seconds and retry. Within the request deadline, the worker retries up to 3 times using the upstream wait interval. If unspecified, it waits 2, 4, and 8 seconds.

See the [public contract](../../docs/contract.md#colab) for operations and limits.

The following examples pass JSON to the CLI through stdin. In each example, replace `ptc-000000000000-00000000000000000000000000000000` with the `session_id` returned at creation.

1. Create a runtime.

   ```json
   {"operation":"session.create","model":"colab-cpu","input":{"client_request_id":"eeeeeeee-0000-4000-8000-000000000017"}}
   ```

2. Fetch weights from within the runtime. Replace the example URL with the source for your model. For long downloads, put the retrieval code in a Python script and run it as a job in the following steps.

   ```json
   {"operation":"colab.exec","model":"colab-cpu","input":{"session_id":"ptc-000000000000-00000000000000000000000000000000","code":"from urllib.request import urlretrieve\nurlretrieve('https://example.org/weights.bin', '/content/weights.bin')","timeout_s":30}}
   ```

3. Encode the script bytes in standard Base64 and put them in `data_base64`. This example script reads the downloaded weights and writes the first byte to the result. Split scripts over 8 MiB, increment `index` with the same `transfer_id`, and set `final: true` only on the last request. When retrying after `rate_limited`, reuse the same ID, index, and data. Uploads call `execute_code` for initial preparation and final verification and publication.

   A maximum-size request takes up to 11,188,908 bytes including Base64 and JSON. The deployed CLI reads typed requests up to 16 MiB by default. If you set `PORTICO_BODY_LIMIT` explicitly, allow this input size. If you lower limits in `limits.operations`, allow 8389120 bytes for `response_limit` on both `colab.upload` and `colab.worker-upload` for maximum-size transfers.

   ```json
   {"operation":"colab.upload","model":"colab-cpu","input":{"session_id":"ptc-000000000000-00000000000000000000000000000000","path":"content/run.py","transfer_id":"eeeeeeee-0000-4000-8000-000000000015","index":1,"final":true,"data_base64":"SCRIPT_BASE64"}}
   ```

   ```python
   from pathlib import Path

   with Path("/content/weights.bin").open("rb") as weights:
       Path("/content/result.bin").write_bytes(weights.read(1))
   print("Wrote result.bin")
   ```

4. Run the script with `colab.job.start`. Even if you lose the startup response, you can check with the same `client_request_id`.

   ```json
   {"operation":"colab.job.start","model":"colab-cpu","input":{"session_id":"ptc-000000000000-00000000000000000000000000000000","client_request_id":"eeeeeeee-0000-4000-8000-000000000002","script_path":"content/run.py","args":[]}}
   ```

5. Decode `log_base64` from `colab.job.status`. To continue, pass `next_offset` as the next `log_offset`. Status and log retrieval use the Jupyter proxy without consuming the `execute_code` quota. Wait at least 3 seconds between repeated calls.

   ```json
   {"operation":"colab.job.status","model":"colab-cpu","input":{"session_id":"ptc-000000000000-00000000000000000000000000000000","job_id":"eeeeeeee-0000-4000-8000-000000000002","log_offset":0}}
   ```

6. Once you confirm `exited` and `exit_code: 0`, retrieve the result. Decode each `data_base64` and concatenate in order. Pass `next_offset` as the next `offset` until `eof: true`. After retrieval, pass `session_id` to `session.delete`.

   ```json
   {"operation":"colab.download","model":"colab-cpu","input":{"session_id":"ptc-000000000000-00000000000000000000000000000000","path":"content/result.bin","offset":0,"length":8388608}}
   ```

   Request up to 8 MiB per download. On Mac and Linux, operation-specific limits override the shared `limits.response_limit` and `limits.output_limit` for this operation. You can keep the Linux shared defaults (128 KiB response, 64 KiB output). If you lower individual limits in `limits.operations`, an 8 MiB download needs `response_limit` of 8536064 bytes and `output_limit` of 11188908 bytes for both `colab.download` and `colab.worker-download`. The output limit includes room for Base64 and JSON.

   For downloads and job logs, the same Range GET includes data before and after the requested range. The worker checks for reflection of known secrets before returning the requested range. This check aims to prevent accidental reflection. User code that intentionally outputs secrets in separate fragments may evade it.

### Upstream errors and retries

For upstream calls in Colab and session operations, `upstream_failure`, `outcome_unknown`, `request_timeout`, and `rate_limited` may include `error_details`. These exclude bodies, paths, and secrets.

| Field | Values and usage |
| --- | --- |
| `stage` | Failed step — `mcp_initialize`, `connection`, `runtime_management`, `kernel_session_list`, `kernel_session_create`, `execute_code`, `kernel_helper`, `proxy_get`, `proxy_put`, `result_validation`, `worker_exchange`. |
| `kind` | `http_error`, `tool_failure`, `unexpected_result`, `timeout`, `rate_limited`, `runtime_unavailable`, `transport_error`, `reflection`, `limit`. If the same response error persists after waiting, report it with the fixed diagnostic terms. |
| `http_status` | Upstream HTTP status (100–599). Omitted if unavailable. MCP tool errors can still have HTTP status 200. |
| `retryable` | For `true`, you can wait briefly and resend the same request including IDs. For `false`, first check the session, job, and write destination state. |
| `runtime` | `present` (confirmed), `absent` (gone), `unknown` (unconfirmed). If you cannot connect, check `session.status` and recreate the session if it is gone. |

If the first `colab.exec` just after `ready` fails at `kernel_session_list` or `kernel_session_create` with `retryable: true`, you can wait a few seconds and resend the same request. At this point the supplied code has yet to run. Within the request deadline, the worker retries transient tool failures at intervals of 2, 4, and 8 seconds.

For `rate_limited`, wait a few seconds. When retrying an upload with `retryable: true`, reuse the same transfer ID, chunk number, and data. For `outcome_unknown`, check whether it completed. If you need to upload again, start at chunk 1 with a new transfer ID.

### Why a job stopped

If the heartbeat is at least 30 seconds old when a status read starts, Portico checks the runner. If it confirms a live runner with the same boot ID, it returns `running`. If the runner is gone, the runtime is unreachable, or the runner's status is unclear, it returns `state: "lost"` and `lost_reason`. For `running` and `exited`, `lost_reason` is null. Normal polling uses proxy GET. Portico may call `execute_code` once, only to investigate why a job stopped. The runtime stores the initial boot ID, PID, and OOM counter.

| `lost_reason` | Meaning and action |
| --- | --- |
| `runtime_restarted` | The boot ID changed. Restore inputs and restart the job. |
| `oom_killed` | The runner disappeared and OOM kills increased in the same cgroup. Reduce memory use and rerun. The cgroup shares this counter. |
| `runner_terminated` | The runner disappeared. Check logs and the cause of termination before rerunning. |
| `runtime_unavailable` | The runtime or kernel was unreachable while investigating why the job stopped. Check `session.status` and recreate the session if gone. |
| `unknown` | Insufficient records, timeout, 429, or similar conditions prevented verification of runner status. Wait briefly and query again. |

Portico saves confirmed restart or runner termination diagnostics with the job and reuses them. If it cannot connect and confirms that the runtime is absent upstream, it returns `state: lost` and `lost_reason: runtime_unavailable`. The log is empty, `next_offset` equals the queried offset, and `eof` is `true`. The same response applies if the ledger already confirms reclamation. If Portico cannot confirm absence, it returns the connection or read error and any available `error_details`. For errors with confirmed absence, `runtime` is `absent`.

## Checks

### Mac

Follow the usual Mac build and review procedure to check the dedicated key reference, runtime settings, sweep plist, and `directories` in `review.json`. You can compare the `max_active` values in `settings.accounts.colab-gpu.sessions` in `review.json` and `colab-gpu.sessions` in `release/lane-runtime.json`. Deploy the approved bundle as root and run `postinstall_check.py` as the entrance user. For sessions, check ledger ownership and mode, the sweep job, and `session.list` over local IPC. The sweep job runs at startup and every 60 seconds. Command failure logs `session_sweep_failed` in `portico-lane-daemon`.

To shut down, first deploy `create_enabled: false` to stop creation. Monitor `session.list` while deleting remaining sessions or waiting for the sweep to reclaim them. Set seats to `disabled` when you also want to stop use. Keep `state/sessions` during removal because the ledger contains information needed for reclamation. When restoring the same deployment, reuse the lane UID and existing `deployment_id`, `subject_id`, and `scope_id`.

### GPU preflight checks

These checks call upstream services and may incur charges. Use a trusted terminal and source and only approved acceptance test keys and inputs.

Probe the target accelerator from the approved source root before test deployment. The example uses A100. Check the `create_runtime` result to see whether assignment is possible. `no_eligible_spec` means the specified seat is absent from that account's available list. You can use the same procedure to check H100. Set `PYTHON_BIN` to a Python with verified TLS trust for the probe. Supply Google’s desktop OAuth client JSON with an `installed` object via `--client-file`, separate from the deployment credential. The probe can inherit proxy settings. Verify the deployed route separately because workers ignore ambient proxies. The user running the probe must own both files specified by `--client-file` and `--refresh-token-file`. Each must have mode 0600 or 0400. Violations produce `client_file_invalid` and `refresh_token_file_invalid`, respectively.

```sh
"$PYTHON_BIN" -B -m presets.colab.tools.probe_colab --client-file "$COLAB_CLIENT_FILE" \
  --quota-project "$COLAB_QUOTA_PROJECT" --refresh-token-file "$COLAB_REFRESH_TOKEN_FILE" \
  --spec-accelerator A100
"$PYTHON_BIN" -B -m presets.colab.tools.probe_colab --client-file "$COLAB_CLIENT_FILE" \
  --quota-project "$COLAB_QUOTA_PROJECT" --refresh-token-file "$COLAB_REFRESH_TOKEN_FILE" \
  --spec-accelerator H100
```

Use the following to investigate creation rejection. Protect the output.

```sh
"$PYTHON_BIN" -B -m presets.colab.tools.probe_colab --diagnose-create --client-file "$COLAB_CLIENT_FILE" \
  --refresh-token-file "$COLAB_REFRESH_TOKEN_FILE" --quota-project "$COLAB_QUOTA_PROJECT"
```

The default is L4. Add `--spec-accelerator A100` to investigate A100. The JSONL contains all pages of subscriptions, runtimes, and runtime specifications. On creation rejection, `error_body` in `create_runtime` contains up to 4 KiB of redacted body. The JSONL remains even on rejection, and the exit code is 1. On successful creation, the probe immediately deletes the runtime and records the check result in `verify_runtime_deleted`.

After deployment, run acceptance for the target seat under the entrance UID. For example, use `"$PYTHON_BIN" -B -m presets.colab.tools.colab_acceptance "$PORTICO_ROOT" --seat colab-a100` for A100. GPU acceptance checks the `nvidia-smi` result. Acceptance requires immediate `ready`. A queued `reconciling` result fails this check.

### Mac diagnostics

| Event | Meaning |
| --- | --- |
| `colab_create_failure` | Colab creation or recreation during reconciliation failed. Records the branch, gRPC and HTTP status, capacity shortage determination, fixed hint terms, and known key names in unexpected results. |
| `colab_use_failure` | Upstream response processing failed for Colab execution, a job, upload, or download. Records the operation, processing step, branch, gRPC and HTTP status, fixed hint terms, and known key names in unexpected results. |
| `colab_create_ineligible` | No eligible specification was available. Records whether the list included the target accelerator and whether that accelerator had a row with `eligible=false`. |

### Linux replacement, checks, and removal

First put all seats on hold and follow [Portico installation](../../setup/linux/README.md#portico-installation) to build a stage from the pinned commit. Verify `review.json`, fixed destinations, the proxy UID and both listeners, ledger directories, and the sweep socket, service, and timer. Root runs `verify_review bundle` and unit and nftables preflight checks. Save the previous commit ID, unprefixed source tar, reviewed bundle and both approved SHA-256 values before replacing the deployment with [redeploy.sh](../../setup/linux/README.md#automated-replacement). For a separate nftables syntax check, root runs `unshare --net -- /usr/sbin/nft --check -f "$STAGE/portico.nft"`. Start nftables first, then the key socket and key bridge, the proxy control UNIX socket and `127.0.0.1:443` TCP socket and the proxy itself, the lane and sweep sockets, and finally the sweep timer. Even with only pending seats, listing and deletion work on the public socket and the sweep socket and timer run.

Root runs the following from a trusted checkout. Once checks pass, review and deploy settings allowing creation only on the CPU seat and check that version too.

```sh
"$PYTHON_BIN" -B -m setup.linux.verify_review installed "$PORTICO_ROOT" "$APPROVED_SHA256"
"$PYTHON_BIN" -B -m presets.colab.tools.colab_boundary "$PORTICO_ROOT" "$APPROVED_SHA256"
```

The boundary test requires `/usr/sbin/ip`, permission to create a network namespace and working IPv4 and IPv6. `colab_boundary` compares the live deployment with the approval value and checks a brief TCP connection from the Colab UID to `127.0.0.1:443`. In a temporary network namespace without external routes, it verifies that the same UID can reach local listeners on documentation IPv4/IPv6 addresses. It then loads the approved nftables rules in that namespace and checks that TCP and UDP on port 53 are blocked, TCP 443 is blocked for test addresses outside the fixed destination list, and loopback 443 works. All items must report PASS. If the environment cannot create an IPv6 listener, treat acceptance as incomplete and test both families on isolated Linux with IPv6 support too.

A caller allowed to use Colab (for example alice) starts the gateway as described in [Post-install acceptance](../../setup/linux/README.md#post-install-acceptance) and runs `postinstall_check.py`. Also require PASS for `colab-egress`, `session-directories`, the sweep socket, service, and timer, and `session.list` on each permitted seat. Since the sweep service is oneshot, root must check both timer triggers and completion of each recent run. Set `LABEL` below to the reviewed deployment label.

```sh
systemctl is-enabled "$LABEL-sweep-colab-gpu.timer"
systemctl is-active "$LABEL-sweep-colab-gpu.timer"
systemctl show -p Result -p ExecMainStatus -p ExecMainExitTimestamp "$LABEL-sweep-colab-gpu.service"
journalctl -b -u "$LABEL-sweep-colab-gpu.service" --since '-5 min'
```

Verify that successful run timestamps advance and that `Result=success` and `ExecMainStatus=0` appear. Investigate any `session_sweep_failed` in the logs.

Before removal or updates, deploy `create_enabled` set to `false` for the affected seats. Find the relevant rows in the list and reclaim them through deletion or a sweep. To carry over continuing rows, reuse the UID, primary GID, `deployment_id`, `subject_id`, and every seat's `scope_id`. Removal clears proxy and sweep units and sockets, dedicated accounts, and the separate table. Keep `state/sessions`. Set `state` and `state/sessions` to root:root 0755 and `state/sessions/colab-gpu` to lane UID:primary GID 0700. If redeployment stops on an ownership, mode, or similar mismatch, compare the corresponding reviewed settings with the ledger history to recover.

### Acceptance

Budget for billable runtimes. With N free slots under the caller and lane limits (up to 8), acceptance creates N concurrent sessions, repeats the first request for idempotency and expects `busy` on the next distinct request. It deletes the extras, tests and deletes the first session, then creates one more for idle reclamation (N + 1 runtimes total). Reserve the corresponding upstream capacity and verify cleanup with `session.list` and `session.delete` for any remaining test sessions.

Run as an authorized caller from the approved source root. Acceptance uses only the deployed `"$PORTICO_ROOT/portico"` as the entrance. This CLI test needs no local token. Output includes fixed item names, PASS/FAIL, and elapsed time. The tool prints `session-create SKIP reason=capacity_unavailable` and exits with code 3 only on immediate capacity rejection. FAIL lines also show `reason=` (a known entrance `error_code` or fixed check label) and `operation=` (operation name, or `entry` for entrance checks before CLI invocation). If a failure stops the test, it attempts to delete test sessions whose IDs it obtained from responses. If you lose the creation response, check `session.list` and reclaim rows you can identify as test-created. For `rate_limited`, wait before checking status. For `outcome_unknown` on a change, check state before retrying. If you need to retry an upload in this case, restart at chunk 1 with a new transfer ID.

```sh
"$PYTHON_BIN" -B -m presets.colab.tools.colab_acceptance "$PORTICO_ROOT"
```

| Item | Pass criteria |
| --- | --- |
| Creation, listing, status | `session.create` returns `ready`. Resending the same `client_request_id` returns the same ID. Creation with a different ID returns `busy` when the overall or entrance `max_active` limit is reached (third request with a fresh ID for an otherwise idle caller limited to two sessions). Your rows appear in the list. Spaced `status` calls do not advance the activity time or idle deadline. |
| exec and files | Valid Python returns `ok`. Exceptions return `failed` with the exception name and message in `stderr`. Create the parent directory with exec and round-trip 1 KiB in one chunk and 9 MiB in 8 MiB and 1 MiB chunks in both directions. Verify both SHA-256 digests. Root checks the `colab_egress_tunnel_open` count in the proxy journal. |
| Jobs | Resending the same UUID to `colab.job.start` returns the same `job_id`. Read the log to the end using offsets with `colab.job.status`. Verify `exited` and the test script's exit code 7. |
| Deletion and idle timeout | Explicit deletion and its retry return `deleted`. Create another session with `idle_timeout_s: 60`, leave it idle for 60 seconds, then read its status. Wait for `deleted` to verify the timer reclaimed the row. The sweep starts on the next cycle, up to about 60 seconds later, and completes after confirming absence upstream. If using a Mac runtime, also verify that its row remains. |
| Direct worker access to dynamic destinations, DNS, and IPv6 | Both IP families pass `colab_boundary`. In the live deployment, the Colab UID can reach port 443 only at the 2 fixed hosts' IPs and `127.0.0.1`. On the administrative side, compare the approved fully qualified `*.prod.r.colab.dev` name's A/AAAA records with fixed destinations and verify no overlap. DNS resolution failure alone cannot count as a pass. In isolation, also check TCP/UDP reachability to the proxy's specified resolver, public AAAA records, rejection of private and mixed answers, fallback to a verified A record when IPv6 has no route, and rejection of unauthenticated, alternate-name, or expired CONNECT requests. |
| Worker cannot read the ledger | Use a synthetic ledger. Verify read access under the same lane UID before confinement. The confined worker must be unable to list the ledger's parent, read or write the DB and related files, or obtain FDs from another process. Reproduce with `runtime.linux.tests.test_worker_sandbox` and `presets.colab.tests.test_colab_origin` under pinned Python. |
| WSL restart | On Windows, run `wsl --shutdown`, start the target distribution, and run [Checks after reboot](../../setup/linux/README.md#checks-after-reboot) and `colab_boundary`. Verify that nftables recovers before the lane. Check listener scope, timer active/enabled state, sweep service completion times, inherited ledger state, and file operations. |
| Regression and removal | Representative operations on existing lanes succeed. Removing an isolated deployment preserves the ledger. Ledger verification and listing pass after reinstallation. |

#### Stop and restart the proxy

Complete a file operation in an acceptance session, then have root stop the proxy itself and both sockets. Stopping the sockets prevents requests from starting it automatically. The entrance user passes JSON requests from the [Colab operation contract](../../docs/contract.md#colab) to `"$PORTICO_ROOT/portico"` through stdin.

```sh
systemctl stop "$LABEL-colab-egress.service" "$LABEL-colab-egress.socket" "$LABEL-colab-egress-control.socket"
# The entrance user checks file operations in the same session and separately checks the sweep after 60 seconds idle.
systemctl start "$LABEL-colab-egress-control.socket" "$LABEL-colab-egress.socket"
systemctl start "$LABEL-colab-egress.service"
```

While the proxy is down, `colab.download`, `colab.upload`, and `colab.job.status` fail at the entrance CLI. No direct connection to a dynamic destination occurs. Distinguish `upstream_failure`/`request_timeout` before sending a change from `outcome_unknown` after sending preparation or similar requests. `session.status` and `colab.exec` work via the fixed MCP route. After restart, use the same unexpired session to verify that a new operation queries the assignment again and that the file SHA-256 matches.

Test the sweep in a separate run. Set `idle_timeout_s: 60` at creation and leave the session idle without file operations while the proxy stays down. Verify that `session.status` becomes `deleted` and the timer-triggered sweep service succeeds. After testing, start both sockets and the service and rerun `verify_review installed` and `postinstall_check`.
