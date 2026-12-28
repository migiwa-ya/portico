# OpenAI image generation and editing

Both platforms support the bundled `file` adapter. Linux requires a fixed credential reference (`fixed_item = True`). With `file`, the reviewed name selects a protected systemd credential.

The seat ID is `openai-image`. The upstream model is `gpt-image-2.6-sunburst`. Set the state of `accounts.openai-image.seats.openai-image` to `enabled` in the deployment to allow explicit selection from an authorized CLI. The definition starts at `pending-verification`.

## Settings and keys

Set `presets.openai_image` to `{}`. You can deploy images alone. Complete the [OpenAI API preflight checks](../openai_compatible/README.md#openai-api-preflight-checks). On Mac, the image lane can use its own key and prefix. For example, set `binding` to `{"kind":"file","name":"openai-image"}`, store only the API key in that input and specify a prefix safe to disclose. Use separate dedicated UIDs even when sharing a key.

Verify that the configured UID/GID and names are available. Generate a Mac template with `"$PYTHON_BIN" -m setup.mac.settings template --with-openai-image`. Check that `_portico_openai_image` has a UID unused by other lanes. The installer creates a dedicated user and group. It prepares both scratch `jobs/openai-image` and the ledger directory `state/sessions/openai-image` with the configured UID, a primary GID of the same number, and mode 0700. On reinstallation, match the retained ledger's owner. The daemon uses the ledger DB, initialization marker, SQLite auxiliary files, and lock. The worker starts under the daemon's UID, but Seatbelt denies reads and writes under `state/sessions`.

Replace every `null` in `image_budget.pricing` with a measured, approved value. Missing values prevent builds even while the seat is pending. Specify the 3 rates in `usd_per_million_tokens` as positive decimal strings (up to 6 decimal places) in USD per million tokens. In `max_output_image_tokens`, include only the per-image upper bounds for approved size and quality combinations. In `max_reference_image_tokens`, enter the upper bound for one allowed reference image. Both require positive integers. Match `version` to the table version (1–64 alphanumeric characters or `_.-`).

## Example deployment settings

Daily limits are $5 and 30 images. The rates below are for reference. The token upper bounds illustrate the format. Replace them with measured and verified bounds before deployment. Output and reference bounds both apply per image. Configure the seat and budget under `accounts.openai-image`.

```json
{
  "seats": {"openai-image": {"state": "pending-verification", "parameters": {"max_n": 1}}},
  "image_budget": {
    "daily_images": 30,
    "daily_usd": "5.000000",
    "timezone": "UTC",
    "pricing": {
      "model": "gpt-image-2.6-sunburst",
      "version": "example-2026-12",
      "usd_per_million_tokens": {"text_input": "5", "image_input": "8", "image_output": "30"},
      "max_output_image_tokens": {"1024x1024": {"low": 2048}},
      "max_reference_image_tokens": 16384
    }
  }
}
```

Specify the following limits explicitly in the deployment's `limits.operations`.

```json
{
  "image.generate": {"response_limit": 16777216, "output_limit": 16777216},
  "image.edit": {"response_limit": 16777216, "output_limit": 16777216},
  "image.budget": {"response_limit": 16777216, "output_limit": 16777216}
}
```

The ledger path is `state/sessions/openai-image/ledger.sqlite3`. The daemon owns the directory with mode 0700. Use 0600 for the DB, identity marker, lock file, and sidecars. Seatbelt blocks image worker access to the ledger. `image_budget.timezone` defaults to `UTC`. Set it explicitly to the ledger’s existing zone when updating a deployment. Changing the time zone while reusing an existing ledger stops request admission.

During review, check the ledger directory in `review.json`, the dedicated `<label>.openai-image.plist` and `run/openai-image.sock`, the seat, price table, and limits in `lane-runtime.json`, and the dedicated UID and credential reference in `lane-bindings.json`. Seatbelt uses the existing `*:443` egress rule. The worker restricts the HTTPS destination and route to the image API at `api.openai.com`.

### Linux with a fixed secret source

Generate a template with `"$PYTHON_BIN" -m setup.linux.settings template --source file --with-openai-image`. You can deploy without the OpenAI API lane or give the two lanes different keys. Each deployment has its own ledger. Totals stay separate even with the same key.

- An example dedicated user is `portico_openai_image`. The UID depends on registered lanes. Before first installation, use `getent passwd` and `getent group` to verify that the name, UID, and primary GID with the same number are available. Choose a free number on conflict. Start the seat with `{"state":"pending-verification","parameters":{"max_n":1}}` and specify the maximum image count per request explicitly.

Replace `lane_addresses["api.openai.com:443"]` with an array of approved numeric A/AAAA addresses reachable from Linux. Check `portico.nft` to verify that the image UID can use TCP 443 only to this set and DNS only to the specified resolver, with a final `drop`. The worker restricts HTTPS routes to the image generation and editing APIs. If DNS assignments change, reassess IPs, review again, and redeploy.

During [Portico installation](../../setup/linux/README.md#portico-installation), verify `directories` and the file list in `review.json`, the seat, price table, and limits in `lane-runtime.json`, the dedicated UID, reference, and prefix in `lane-bindings.json`, and nft rules. Also verify the nft check in `ExecStartPre` in `<label>-lane-openai-image.service` and `run/openai-image.sock` (root:request-socket-GID, 0660) in the matching `.socket`. There is no image sweep timer.

The installer creates a dedicated user and primary group and prepares scratch `jobs/openai-image` and ledger `state/sessions/openai-image` with that UID:primary GID and mode 0700. The daemon uses the DB, initialization marker, SQLite auxiliary files, and lock. The worker runs under the same UID with a Landlock read allowlist and a ban on writes outside scratch. The ledger survives removal. Preserve the same UID, primary GID, time zone, and ledger across updates. Keep the account settings corresponding to the ledger even when returning to pending status.

## CLI input and output

Pass one JSON object through stdin. This example generates an image.

```json
{"operation":"image.generate","model":"openai-image","input":{"prompt":"A white origami crane against a pale blue background","size":"1024x1024","quality":"low"}}
```

For editing, switch to `image.edit` and add `"images":[{"mime_type":"image/png","b64":"<standard base64 of PNG>"}]` to `input`. Use 1–2 reference images totaling up to 8 MiB after decoding. Width and height may each reach 4096 pixels. The prompt limit is 8192 UTF-8 bytes. Choose a size and quality combination listed in the price table. `n` defaults to 1 and cannot exceed the seat's `max_n`. Omit `background` to use the upstream default or specify `auto`, `opaque`, or `transparent`. Output format is `png`.

On success, `result.images` contains an array of `{"b64":"…","mime_type":"image/png"}` objects. Images with upstream prompt revisions include `revised_prompt`. `usage.tokens` contains the validated upstream breakdown or `null` if missing. `estimated_cost_usd` is a decimal string in USD. `accounting` is `settled` for settlement based on measured usage or `reserved` when the reservation remains. The response also includes `price_table_version` and the `budget` for the reservation date.

```json
{"operation":"image.budget","model":"openai-image","input":{}}
```

A query returns the remaining allowance in `result.budget` without starting a worker. Here is an example response.

```json
{"operation":"image.budget","model":"openai-image","result":{"budget":{"day":"2026-12-09","timezone":"UTC","used_usd":"0.024800","limit_usd":"5.000000","used_images":1,"limit_images":30,"remaining_usd":"4.975200","remaining_images":29,"warning":false}},"usage":{}}
```

- `invalid_request` includes fixed terms in `error_details`. A mask produces `{"field":"mask","reason":"unsupported_field"}` and excessive n produces `{"field":"n","reason":"above_maximum"}`. Portico also rejects URLs and unregistered fields.
- `budget_exhausted` indicates insufficient daily allowance or a halt after measured cost exceeded the reservation. `budget_unconfigured` indicates missing or invalid limits or price table. `budget_ledger_unavailable` indicates a ledger problem or a large backward clock jump.
- If Portico cannot confirm the outcome of a submission, it keeps the reservation without retrying or automatically refunding it. Exceeding the upstream receive limit yields `outcome_unknown`. Exceeding the return limit after settlement yields `response_too_large`.

## Preflight checks

These checks call upstream services and may incur charges. Use a trusted terminal and source and only approved acceptance test keys and inputs.

The probe creates JSONL and saved images with mode 0600. Choose an output directory other users cannot traverse. Enter the approved image key at the hidden-input prompt each time.

1. Retrieve the model list.

   ```sh
   "$PYTHON_BIN" -B presets/openai_image/tools/probe_openai_image.py --stages models
   tail -n 1 "$HOME/openai-image-probe.jsonl"
   ```

2. Select an image model to verify from the list. If the probe reports “unverified” for operations or parameters, check the selected model's specifications and choose the smallest supported size and lowest supported quality.
3. Try generation and editing once each, up to 2 images total. The command below prompts for model, size, and quality in order. Just before each submission, it displays the settings and image count. Press Enter to proceed. Any failure stops the command immediately.

   ```sh
   (
     printf '%s' 'Model: '
     IFS= read -r model
     printf '%s' 'Size: '
     IFS= read -r size
     printf '%s' 'Quality: '
     IFS= read -r quality
     "$PYTHON_BIN" -B presets/openai_image/tools/probe_openai_image.py \
       --stages generate,edit --spend-ok --max-images 2 \
       --model "$model" --size "$size" --quality "$quality" \
       --save-dir "$HOME/openai-image-probe-images"
   )
   ```

The default editing reference is a synthetic 512×512 PNG. To use local PNGs, specify `--reference PATH` up to 2 times, totaling at most 8 MiB. The multipart field name defaults to `image[]`. Change it with `--image-field image`.

The probe saves generated and edited PNGs only with `--save-dir`. Use `--output PATH` to change where it appends JSONL. Set the destination directory to 0700 and restrict viewing access.

To record cost estimates, use `--price-table PATH` with JSON matching the model and test conditions. The example below shows the format with placeholder rates. Specify nonoverlapping usage token categories as dot-separated paths and set the USD rate per million tokens for each category. If the response lacks a specified category, the estimate field is null. Verify actual charges against the bill.

```json
{"version":"example","usd_per_million_tokens":{"input_tokens_details.text_tokens":"1","input_tokens_details.image_tokens":"2","output_tokens":"3"}}
```

## Acceptance

On Mac, check the system log in place of the journal. After testing with the example daily limit lowered to 1 image, restore $5 and 30 images.

1. In the approved test deployment, change `accounts.openai-image.seats.openai-image.state` to `enabled`, review, and install. Root runs `verify_review installed`. Under the entrance UID, run `postinstall_check.py` following the OS-specific post-install acceptance procedure. Verify PASS for `scratch-metadata/openai-image`, `session-directories` including the ledger, and `image.budget/openai-image` when enabled. Automated checks incur no generation or editing charges.
2. The following generation and editing requests incur actual charges. Within the approved scope, the entrance user passes one line per invocation to `"$PORTICO_ROOT/portico"` through stdin. Use the smallest size and lowest quality in the approved table. For editing, use `result.images[0].b64` from generation. Limit reference PNGs to 4096 pixels per side and 8 MiB total.

   ```jsonl
   {"operation":"image.budget","model":"openai-image","input":{}}
   {"operation":"image.generate","model":"openai-image","input":{"prompt":"A simple blue circle on a white background","size":"1024x1024","quality":"low","n":1}}
   {"operation":"image.edit","model":"openai-image","input":{"prompt":"Change the circle to green","size":"1024x1024","quality":"low","n":1,"images":[{"mime_type":"image/png","b64":"<base64 of generated PNG>"}]}}
   {"operation":"image.budget","model":"openai-image","input":{}}
   ```

3. Verify one PNG each for generation and editing, the edit itself, and the price table version, accounting, and remaining allowance in `usage`. With the same ledger, lower the test `daily_images` to a positive integer at or below the number already used. Obtain fresh approval and redeploy. On the same date in the configured time zone, verify that generation yields `budget_exhausted` and accounting stays unchanged across rejection. Root checks the image service and bridge journals to verify that the attempt started no worker and issued no key. After acceptance, restore approved normal limits, review again, and redeploy.

## Image failures and daily budget

Before generation or editing, `openai-image` reserves the image count and estimated cost. On failure, it adjusts accounting for the reservation date as follows. Check the remaining allowance with `image.budget`.

| Failure | Image count | Amount |
|---|---|---|
| Confirmed that nothing went upstream | Cancel reservation | Cancel reservation |
| Upstream returned 401, 403, 404, or 429 | Cancel reservation | Cancel reservation |
| Upstream returned another failure (400, 5xx, etc.) | 0 images | Keep the estimate because charges are uncertain |
| Unknown outcome (timeout or disconnect after submission, response validation rejection, worker cleanup failure, etc.) | Keep reserved count | Keep estimate |

Both reservations also remain if communication with the worker stops without evidence that nothing was sent or if the ledger cannot be updated.

## Resume after a reservation overrun

### Mac

1. Investigate the difference between the reservation and measured cost. Verify output and reference token upper bounds, rates, and allowed combinations. Give the corrected table a new version. Keep the same time zone and ledger, obtain approval, and redeploy. Check accounting and remaining allowance including unknown outcomes. Keep spending suspended until you can verify the upper bounds.
2. Root stops the image job with `launchctl bootout system <image plist path>` and verifies that the daemon and worker have exited. Back up the entire ledger directory to storage readable only by root. Verify the installed settings, price table version, and approval hash.
3. From the approved trusted checkout, run the following as the dedicated user. Pass the corrected price table version as the second argument. This operation verifies the existing ledger and marker, locks the ledger, and clears the suspension flag.

   ```sh
   sudo -u _portico_openai_image "$PYTHON_BIN" -B - "$PORTICO_ROOT" '<corrected version>' <<'PY'
   import json
   from pathlib import Path
   import sys
   from time import monotonic

   from presets.openai_image.pricing import load_image_budget
   from portico.contracts import Deadline
   from presets.openai_image.image_budget import Ledger

   root = Path(sys.argv[1])
   runtime = json.loads((root / "lane-runtime.json").read_bytes())["openai-image"]
   policy = load_image_budget(runtime["image_budget"])
   if policy.version != sys.argv[2]:
       raise SystemExit("unexpected price table version")
   ledger = Ledger(root, policy.timezone)
   if not ledger.path.is_file() or not (ledger.directory / "initialized").is_file():
       raise SystemExit("image ledger or identity marker missing")
   with ledger.transaction(Deadline(monotonic() + 5)) as (db, _, stopped):
       if not stopped:
           raise SystemExit("image budget is already active")
       db.execute("UPDATE metadata SET stopped = 0")
   PY
   ```

4. Restore the job with `launchctl bootstrap system <image plist path>`. Use `image.budget` to verify that spending and image counts remain intact. If the daily budget is exhausted, spending operations continue to return `budget_exhausted` until the next daily window.

### Linux

1. If measured cost exceeds the reservation, spending operations remain suspended even after the date changes. Recheck rates, output and reference token upper bounds, and allowed combinations. Give the corrected table a new version. Keep spending suspended until you verify the upper bounds. Preserve the same ledger and time zone, obtain fresh approval, and redeploy. Use `image.budget` to record amounts and counts used and remaining, including unknown outcomes.
2. From the trusted checkout, root runs `verify_review installed` to verify the approval value. Set the variables below to the installed label, dedicated username, and corrected price table version. Stop new requests, then stop both socket and service in a root shell.

   ```sh
   : "${LABEL:?deployment label}" "${IMAGE_USER:?dedicated image lane user}" "${PRICE_VERSION:?approved new version}"
   IMAGE_UNIT="$LABEL-lane-openai-image"
   "$PYTHON_BIN" -B -m setup.linux.verify_review installed "$PORTICO_ROOT" "$APPROVED_SHA256"
   systemctl stop "$IMAGE_UNIT.socket" "$IMAGE_UNIT.service"
   systemctl show -p ActiveState "$IMAGE_UNIT.socket" "$IMAGE_UNIT.service"
   ```

3. Verify that both units are `inactive` and the daemon and worker have exited. Back up all of `$PORTICO_ROOT/state/sessions/openai-image` to storage readable only by root. Preserve the DB, marker, auxiliary files, and lock. The next command runs installed code under the dedicated UID. It verifies the price table version, ledger identity, and suspension state and clears only the suspension flag under lock.

   ```sh
   runuser -u "$IMAGE_USER" -- "$PYTHON_BIN" -I -B - "$PORTICO_ROOT" "$PRICE_VERSION" <<'PY'
   import json
   from pathlib import Path
   from runpy import run_path
   import sys
   from time import monotonic

   root = Path(sys.argv[1])
   source = root / "python"
   run_path(str(source / "runtime/common/isolated.py"))["load_packages"](source)
   from presets.openai_image.pricing import load_image_budget
   from portico.contracts import Deadline
   from presets.openai_image.image_budget import Ledger

   runtime = json.loads((root / "lane-runtime.json").read_bytes())["openai-image"]
   policy = load_image_budget(runtime["image_budget"])
   if policy.version != sys.argv[2]:
       raise SystemExit("unexpected price table version")
   ledger = Ledger(root, policy.timezone)
   if not ledger.path.is_file() or not (ledger.directory / "initialized").is_file():
       raise SystemExit("image ledger or identity marker missing")
   with ledger.transaction(Deadline(monotonic() + 5)) as (db, _, stopped):
       if not stopped:
           raise SystemExit("image budget is already active")
       db.execute("UPDATE metadata SET stopped = 0")
   PY
   ```

4. After success, root runs the following. Recheck `postinstall_check.py` and `image.budget` under the entrance UID. Spending and image counts remain intact. If the daily limit has been reached, `budget_exhausted` continues until the next daily window.

   ```sh
   systemctl start "$IMAGE_UNIT.socket" "$IMAGE_UNIT.service"
   "$PYTHON_BIN" -B -m setup.linux.verify_review installed "$PORTICO_ROOT" "$APPROVED_SHA256"
   ```
