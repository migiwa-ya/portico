# GitHub API lane

Linux and Mac support `file`. Add `"github":{}` to `presets`.

## Configuration and keys

Generate the template without `--enabled-only`. In `accounts.github-repo-ops`, set a dedicated UID, `"binding":{"kind":"file","name":"github-repo-ops"}` and `"prefix":"github_pat_"`.

In `accounts.github-repo-ops.seats.github-repo-ops`, list target `owner/repo` values in `parameters.repositories`. If omitted, PAT permissions determine access. Enter allowed PR head prefixes in `parameters.branch_prefixes`. The default for `allow_merge`, `allow_merge_check_bypass`, `allow_release_tag` and `default_branch_push` is `false`. In `parameters.merge_checks`, specify up to 32 unique names to check before merging. Each name must use printable characters and occupy 1–256 UTF-8 bytes. Omission gives an empty list and skips checks. `allow_merge_check_bypass` allows `skip_checks` to bypass checks. For seats that allow release tags, also configure [per-caller restrictions](#create-a-release-tag). To allow fast-forward updates to the default branch, set `parameters.default_branch_push` to `true`. Keep `state: "pending-verification"` while assembling the pre-install review.

In `callers.<name>.parameters`, you can specify restrictions for each allowed seat ID.
For example, if the seat allows `work/`, narrow it with `"parameters": {"github-repo-ops": {"branch_prefixes": ["work/alice/"]}}`.
Caller overrides for repositories and branch prefixes must be nonempty. At seat level, `branch_prefixes: []` is valid. Portico rejects settings that expand the seat’s scope.
You can enable `allow_merge`, `allow_merge_check_bypass`, `allow_release_tag` and `default_branch_push` only when the seat permits them. Omitted fields inherit the seat values. The caller’s `merge_checks` must include all seat entries and may add more.

Save an expiring fine-grained PAT restricted to the target repositories in the protected file of the same name, without a newline. Grant Metadata (Read), Contents (Read and write), Issues (Read and write), Pull requests (Read and write), Commit statuses (Read), Checks (Read) and Actions (Read). `checks.get` reads both commit statuses and check runs. Also grant Workflows (Read and write) to the PAT of each caller who pushes commits that change `.github/workflows/`. For separate PATs per caller, specify each filename in `callers.<name>.credentials.github-repo-ops.item` in the deployment configuration. Callers without an override use `binding.name`. To restrict access in Portico too, list allowed repositories in the seat’s `repositories`.

A fetch-only PAT needs just Contents (Read) on the target repositories. Seats that push over REST require Contents (Read and write).

### Linux destinations

REST and Git smart HTTP use the same UID, seat and key. List approved IPv4/IPv6 addresses for `api.github.com:443` and `github.com:443` in `lane_addresses`, replacing the template’s documentation addresses with real values. Verify that the generated `portico.nft` allows that UID to reach both origins’ addresses on TCP 443. If DNS assignments change, review the address set and redeploy.

To relay Actions job logs, generate the Linux template with `--with-github-log-egress`. Omit the top-level `github_log_egress` section to disable this feature. The GitHub account and fixed destinations above are required. Colab is optional.

```json
{
  "github_log_egress": {
    "user": "portico_github_log",
    "uid": 63203,
    "resolvers": ["192.0.2.53"]
  }
}
```

Choose an unused dedicated user and UID with the same numeric primary GID. Replace the example address with numeric DNS servers reachable over TCP and UDP 53. Check that `127.0.0.1:14443` is free. Review `github_log_proxy` in the GitHub row of `lane-runtime.json`, both UIDs and the blocked fixed destinations in `github-log-egress.json`, the dedicated service and socket, and the nft rule allowing only the GitHub lane UID to connect.

## Operations and limits

Seat `github-repo-ops` starts as `pending-verification` with `explicit-only` selection. Call it through the Portico CLI JSON entrance on Mac or Linux. For REST and GraphQL operations, the worker uses the credential from the key bridge in a Bearer header and sends requests to the fixed destination `https://api.github.com`. Accept is `application/vnd.github+json` and the API version is `2022-11-28`. For job logs, the worker retrieves the body from a validated redirect destination.

```json
{"operation":"github.repo.get","model":"github-repo-ops","input":{"owner":"OWNER","repo":"REPO"}}
```

Branch names use `[A-Za-z0-9_./-]{1,255}` and `content.get` paths use `[A-Za-z0-9_./ @+-]{1,512}`, subject to further component checks. Git object transfers support UTF-8 tree entry names.

Every operation requires `owner` and `repo`. The table lists additional arguments. If you omit `repositories`, Portico checks only the `owner/repo` format and PAT permissions determine repository access. A caller can narrow access with an optional list. If the seat specifies a list, the caller can specify only a subset. Repository matching ignores case. `branch_prefixes` is case-sensitive. To create, update or mark a PR ready for review, the head must be a branch in the same repository with an allowed prefix. An empty prefix list blocks these operations.

| Operation (prefix `github.`) | Required | Optional | Result |
| --- | --- | --- | --- |
| `repo.get` | — | — | `repository` with `full_name`, `default_branch`, `private`, `html_url` |
| `ref.get` | `branch` | — | `ref` with the ref name and `object.sha` |
| `issue.list` | — | `state`, `labels`, `page`, `per_page` | `issues`, `truncated`. Excludes PRs |
| `issue.get` | `number` | — | `issue`, `comments`, `truncated` |
| `issue.comments` | `number` | `page`, `per_page` | `comments`, `truncated`. Same comment fields as `issue.get` |
| `issue.create` | `title` | `body`, `labels` | `issue` |
| `issue.update` | `number` | `title`, `body`, `state`, `state_reason`, `labels` | `issue` |
| `issue.comment` | `number`, `body` | — | `comment`. Also works in PR conversations |
| `pr.list` | — | `state`, `head`, `base`, `page`, `per_page` | `pull_requests`, `truncated` |
| `pr.get` | `number` | — | `pull_request`, `reviews`, `review_comments`, `files`, `truncated` |
| `pr.create` | `title`, `head`, `base` | `body`, `draft` | `pull_request` |
| `pr.update` | `number` | `title`, `body`, `state`, `base` | `pull_request` |
| `pr.ready` | `number`, `node_id` | — | `pull_request` |
| `pr.merge` | `number`, `sha`, `method` | `skip_checks`, `delete_branch` | `merge` with `sha` and `merged`, plus `head_branch` |
| `checks.get` | `ref` | — | `statuses`, `check_runs`, `check_runs_available`, `truncated` |
| `actions.runs` | — | `head_sha`, `branch`, `event`, `status`, `page`, `per_page` | `runs`, `total_count`, `truncated` |
| `actions.jobs` | `run_id` | `filter`, `page`, `per_page` | `jobs` (including steps), `total_count`, `truncated` |
| `actions.job_logs` | `job_id` | `tail_lines` | `log`, `truncated`, `total_bytes` |
| `content.get` | `path` | `ref` | `file` with `name`, `size`, `encoding: "base64"` and `content`, or `entries` with `name` and `type`, plus `truncated` |

- `state` accepts `open` or `closed`. Lists also accept `all`. Issue `state_reason` accepts `completed`, `not_planned` or `reopened`. Specify at least one changed field for updates. Before updating an issue, the lane verifies that the target is an issue.
- `pr.ready` checks that the PR head is allowed and that the PR’s `node_id` matches the supplied value. For drafts, it marks the PR ready for review with a fixed GraphQL mutation whose body is finalized at request time. For PRs already ready for review, it only reads. In either case it rereads and returns the PR. This operation works regardless of the seat’s `allow_merge` setting.
- Merging requires effective `allow_merge: true`, the expected 40-digit hexadecimal head SHA and one of `merge`, `squash` or `rebase`. Omitted `allow_merge` defaults to false. Before merging, the lane reads the PR and verifies that the head is a branch in the same repository with an allowed prefix and a matching SHA.
- UTF-8 limits are 16,384 bytes for bodies, 256 bytes for titles and 50 bytes each for up to 20 labels. Branches and refs can have up to 255 characters and file paths up to 512. Use a short ref name or commit SHA for a ref.
- Specify up to 32 unique check names in the seat’s `merge_checks`. Each must use printable characters and occupy 1–256 UTF-8 bytes. Callers can add names and must retain all check names specified by the seat. Omission inherits the seat list, which defaults to empty.
- An empty list skips CI reads. Otherwise the lane reads commit statuses and Actions for the head SHA. Like `pgh pr checks`, it uses jobs from the latest run per name (or `workflow_id` if unnamed). If there are no jobs, it uses the run. A name with no exact match passes. All matching rows must succeed.
- `skip_checks: true` skips checks only when the effective `allow_merge_check_bypass` is `true`. It defaults to `false`. Callers can enable it only when the seat allows it.
- `delete_branch: true` attempts to delete the head branch after a successful merge. The result’s `head_branch` contains the branch name `ref`, deletion status `deleted` and reason `reason`. Successful deletion gives `null` as the reason. Otherwise the reason is the default branch (`default_branch`), a changed tip SHA (`head_moved`), prior deletion (`already_deleted`), no merge (`not_merged`) or a failed read or deletion (`delete_failed`). Deletion success has no effect on the merge result. Without a deletion request, `head_branch` is `null`.
- `checks.get` reads commit statuses first. If it retrieves check-runs, it returns the array and `check_runs_available: true`. For a check-runs 403/404, it returns `check_runs: null` and `check_runs_available: false` along with commit statuses as usual. Rate limits and other errors fail the entire operation. A commit status 403/404 returns `not_found_or_forbidden`.
- `pgh pr checks` combines commit statuses and Actions jobs on the client for the head SHA from `pr.get`. It fetches jobs for selected runs with `filter=latest`. For zero jobs, it emits one row from the run itself. `name` holds the run name or `workflow_id` as a string if unnamed, `workflow` holds the run name or `null` if unnamed, and `link` holds the run’s `html_url`. `state` uses `conclusion` for completed runs and `status` otherwise. The same rules as for jobs determine `bucket`. [pgh output and exit codes](../../clients/github/README.md#pr-checks)
- Lists retrieve only the specified page. `page` ranges from 1 to 100 and `per_page` from 1 to 20 (default 20). Related lists and directory listings each allow up to 10 entries. Pages at the limit and results with omissions due to item limits or byte limits after projection return `truncated: true`. Files can take up to 32,768 decoded bytes. Output for these lists and files is limited to 65,536 bytes or the deployment output limit, whichever is lower. The deployment response limit also applies to the entire upstream response.
- Issues and PRs return number, title, body, state, label names, author login, creation and update times and URL. Reviews and comments include fields such as ID, body, author, timestamp and URL. File changes include only filename, status and counts of added and deleted lines. `usage` is an empty object.
- PRs from `pr.list`, `pr.get`, `pr.create`, `pr.update` and `pr.ready` also return `node_id` (`^[A-Za-z0-9_=-]{1,128}$`), head and base refs and SHAs, draft and `merged_at`. `merged_at` is a string of up to 64 UTF-8 bytes or `null`. A merged PR has `state: closed` and a non-`null` `merged_at`.
- After `outcome_unknown`, check the current state with a list or get operation before retrying. Newly created resources may take time to appear. For `invalid_state` on 409 or 422, also fetch related resources and check their state. Portico never exposes upstream error bodies.

## Error details

The CLI error envelope includes any identifiable rejection reason in `error_details.reason`. `pgh` normally writes the reason to standard error. With `--json` it prints the envelope.

| Error code | `reason` | Condition |
| --- | --- | --- |
| `invalid_request` | `repository_not_allowed` | The repository is absent from the seat’s `repositories` |
| `invalid_state` | `branch_not_allowed` | The branch fails to match the seat’s `branch_prefixes`. The details include the configured values as an `allowed_prefixes` array. An empty array means no allowed prefixes |
| `invalid_state` | `checks_not_passed` | `error_details.checks` lists names that have yet to pass |
| `invalid_state` | `checks_unavailable` | CI retrieval failed or the list was truncated |
| `invalid_state` | `head_mismatch` | The tip SHA or the presence or absence of the ref differs from expectations during merge, push or deletion |
| `invalid_state` | `ref_mismatch` | GitHub’s verification response points to a different ref |
| `invalid_state` | `parent_not_found` | A parent commit in the push is missing from GitHub |
| `invalid_state` | `default_branch_delete`, `default_branch_push_disabled`, `default_branch_create` | The lane rejected default branch deletion, a default branch update disabled by the seat or default branch creation, respectively |
| `invalid_state` | `release_tag_disabled` | The seat or caller settings disable release tag creation |
| `invalid_state` | `tag_not_default_head` | The branch name differs from the default branch or the tip ref or SHA differs |
| `invalid_state` | `tag_exists` | Looking up a tag of the same name returned 200 |
| `invalid_state` | `pr_identity_mismatch`, `pr_still_draft` | When marking a PR ready, the PR number or node ID differs, or the PR remains a draft afterward |
| `invalid_state` | `pr_head_repository_mismatch`, `pr_head_invalid` | The PR head is outside the target repository or the head branch name is invalid |
| `invalid_state` | `issue_is_pull_request` | The issue update targets a PR |
| `invalid_state` | `upstream_rejected` | GitHub returned 409 or 422 |

A rejected job log redirect returns `upstream_failure` and `log_host_not_allowed`. If the hostname parses, it appears in `error_details.host`. Use `ref.get` to verify the tip.

## List Actions and issue comments

`actions.runs`, `actions.jobs` and `issue.comments` are read operations. Both the entrance and the worker check `repositories` if present. Page through `issue.comments` to read comments beyond the limit on comments included with `issue.get`.

- For `actions.runs`, `head_sha` is a 40-digit hexadecimal value. `branch` is a short branch name as in `ref.get`. `event` contains 1–64 lowercase English letters, digits or underscores and starts with a lowercase letter. `status` accepts `completed`, `action_required`, `cancelled`, `failure`, `neutral`, `skipped`, `stale`, `success`, `timed_out`, `in_progress`, `queued`, `requested`, `waiting` or `pending`. [GitHub workflow runs list API](https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28#list-workflow-runs-for-a-repository)
- For `actions.jobs`, `run_id` is an integer from 1 to 2⁶³−1. `filter` accepts `latest` (default) or `all`. For `issue.comments`, `number` is an integer from 1 to 2³¹−1. All lists default to page 1 with a default and maximum of 20 entries per page.
- `runs` includes `id`, `name`, `workflow_id`, `head_branch`, `head_sha`, `event`, `status`, `conclusion`, `run_number`, `run_attempt`, `created_at`, `updated_at` and `html_url`.
- `jobs` includes `id`, `run_id`, `name`, `status`, `conclusion`, `started_at`, `completed_at`, `html_url` and `steps`. Each step has `number`, `name`, `status` and `conclusion`. The lane returns up to 50 steps per job and sets `truncated: true` if there are more. It excludes job logs.
- `total_count` is the count GitHub returns. Actions lists also return `truncated: true` when the count indicates more entries.

## Actions job logs

`actions.job_logs` is a read operation restricted to `repositories` if present. Use a PAT with Actions read permission. A GitHub API 403/404 returns `not_found_or_forbidden`. Supply the job `id` from `actions.jobs` as `job_id` (1–2⁶³−1). `tail_lines` accepts 1–2,000 lines and defaults to 200.

On a GitHub API 302, the worker checks the host rules in `definition.json`. It allows HTTPS on port 443 for `productionresultssa<digits>.blob.core.windows.net` and `*.actions.githubusercontent.com` (one label on the left). The redirect GET omits the Authorization header and follows no further redirects. Errors and diagnostics omit the signed URL query. Existing credential reflection checks apply to the received body and the returned result.

The worker tries a Range request for the last 8 MiB. If the server rejects Range with 400/416, the worker retries without Range. For a 200 response, it reads up to the first 8 MiB. Tail lines then refer to the end of the retrieved portion. The worker reads the body as UTF-8, replacing invalid bytes. It applies the line limit and a 256 KiB body limit and keeps the tail even when JSON escaping pushes the result over the worker’s result limit. Any omission yields `truncated: true`. `total_bytes` gives the original body size in bytes or `null` if unknown.

### Deployment

- Mac uses the existing worker Seatbelt permission for port 443 and the worker’s redirect destination checks. Update the lane definition, worker and `pgh`.
- On Linux, ensure the dedicated relay can resolve both allowed domains. After reboot or nftables recovery, start `<label>-github-log-egress.socket` and `<label>-github-log-egress.service` alongside the other reviewed units before checking the installation. Verify that `<label>-github-log-egress.service` runs under its own UID and that the post-install check reports `github-log-egress PASS`.
- Repeat the Linux pre-install review and installation to apply nftables and `<label>-github-log-egress.socket` (`127.0.0.1:14443`). The proxy accepts connections from the GitHub UID on a dedicated socket and cross-checks the CONNECT and TLS SNI hosts. Fixed GitHub API destinations keep their existing route. After deployment, verify with `pgh run jobs` and `pgh run log` on the target seat.

## Create a release tag

`github.tag.create` requires `owner`, `repo`, `tag`, `sha` and `branch`. Set `branch` to the default branch name from `github.repo.get`. Use `vX.Y.Z` for the tag name. Each component must be 0 or 1–9 ASCII digits without a leading zero. Normalize the 40-digit hexadecimal SHA to lowercase.

The seat’s `allow_release_tag` defaults to `false`. To allow only specific UIDs, set it to `true` on the seat and explicitly set `callers.<name>.parameters.github-repo-ops.allow_release_tag` to `false` for every other caller. Omission inherits the seat value. Callers cannot enable features disabled on the seat.

Creating a tag can start a production deployment. AI agents must confirm the target repository, tag name and SHA with the user in conversation every time before running `pgh tag create OWNER/REPO TAG --sha SHA`.

The worker checks that the default branch name on GitHub matches `branch` and reads its tip. It creates a lightweight tag only if the supplied SHA matches the tip and looking up the same tag name returns 404. Any HTTP error other than 404 during lookup stops the operation with a reason based on the upstream error. Ancestor commits are ineligible. The worker never updates or deletes existing tags. The branch may move between verification and creation. If the creation response ref and SHA match, the worker returns `tag`, `sha` and `created: true`. If verification fails with `outcome_unknown`, check the tag and its target on GitHub before retrying.

## Push and delete branches

| Operation (prefix `github.`) | Required | Result |
| --- | --- | --- |
| `push` | `branch`, `expected`, `tip`, `commits`, `trees`, `blobs` | `branch`, `sha`, `created` and counts of `commits` and `blobs` |
| `branch.delete` | `branch`, `sha` | `branch`, `sha`, `deleted: true` |

Regular pushes and deletions require branches matching the seat’s `branch_prefixes`. Set the seat boolean `default_branch_push` (default `false`) to `true` to allow fast-forward updates regardless of prefix only for the default branch the worker retrieves from GitHub. The lane always rejects default branch creation and deletion. `expected` is the tip SHA before the push or `null` for a new branch. Deletion requires the expected tip `sha`. A tip mismatch returns `invalid_state` with `head_mismatch`. Push rereads the tip before the final ref update and updates with `force: false`. GitHub’s ref deletion API takes no expected SHA, so external updates between verification and deletion remain possible.

- Order `commits` from parent to child. Each entry requires `sha`, `tree`, `parents`, `author`, `committer` and `message`. A signed commit also needs `signature`, the exact value of its `gpgsig` header without the continuation spaces. The final commit must match `tip`. The worker verifies upstream that parents exist unless they appear earlier in the input or match `expected`. Author and committer each have `name`, `email` and an RFC 3339 `date` with a time zone offset.
- Supply one Git tree per directory in `trees`, children before parents. Each tree has `sha` and `entries`. Each entry has a single-component `path`, `mode`, `type` and `sha`. Reference subdirectories with mode `040000` and the actual tree SHA to reproduce empty trees and shared subtrees faithfully. Use `100644` for files, `100755` for executables and `120000` for symlinks, all with `type: "blob"`. The lane rejects submodules.
- Each `blobs` entry has `sha` and base64 `content`. Use 40 hexadecimal digits for SHAs. The worker creates blobs, trees and commits in that order and checks each response SHA. A mismatch returns `upstream_failure` and stops before the ref write.
- Each push allows up to 4 MiB of JSON overall, 64 blobs totaling up to 2 MiB decoded, 32 trees totaling up to 1,024 entries and 20 commits. Each commit allows up to 32 parents. At most 32 parents in total can require upstream checks. Commit messages can take up to 65,536 UTF-8 bytes each and signatures up to 16,384.
- Exceeding the deadline during object creation returns `request_timeout`. An unknown result after sending the ref write returns `outcome_unknown`. Verify the SHA afterward with `ref.get`. GitHub rejects Git Data writes to completely empty repositories with 409, so first create an initial commit on the default branch on GitHub.

## Git smart HTTP

Both operations are reads. The entrance and worker check `repositories` if present. The fixed smart HTTP origin is `https://github.com`. The worker uses the same PAT for Basic authentication. The username comes from `smart_http.basic_username` in the lane definition (`x-access-token`) and the password is the PAT. Authentication and protocol v2 responses remain unverified against live GitHub.

| Operation | Input | Fixed destination | Result |
| --- | --- | --- | --- |
| `github.git.advertise` | `owner`, `repo` | `GET /{owner}/{repo}.git/info/refs?service=git-upload-pack` | Base64 advertisement in `body` |
| `github.git.upload_pack` | `owner`, `repo`, Base64 `request` | `POST /{owner}/{repo}.git/git-upload-pack` | Base64 response in `body` |

Both send `Git-Protocol: version=2`. POST uses Content-Type `application/x-git-upload-pack-request` and Accept `application/x-git-upload-pack-result`. The worker sends HTTP itself and accepts only `ls-refs` and `fetch` v2 pkt-line requests. It builds the URL and service from the table templates and follows no redirects, leaving no route to smart HTTP receive-pack. The worker checks the response pkt-line structure, size and reflection of the PAT in plaintext and known encodings. A missing v2 advertisement returns `protocol_unsupported`.

Advertisement limits are 64 KiB for the response and 88 KiB for result JSON. For upload-pack, limits are 4 MiB for the decoded request, 64 MiB for the upstream response and 86 MiB for result JSON. The 64 MiB cap covers the entire response including pkt-lines, or about 85.33 MiB after Base64 encoding. In the deployment configuration, use `limits.operations` to lower `response_limit` and `output_limit` in bytes per operation. Exceeding a limit returns `response_too_large`.

## Checks

Set `PLATFORM` to `mac` or `linux`.

```sh
"$PYTHON_BIN" -B -m unittest presets.github.tests.test_github presets.github.tests.test_smart_http presets.github.tests.test_deployment
"$PYTHON_BIN" -B -m "setup.$PLATFORM.verify_review" bundle "$STAGE" "$APPROVED_SHA256"
```

REST and Git smart HTTP use the same UID, seat and key. On Mac, both origins use TCP 443 as allowed by Seatbelt. The worker binding verifies the HTTPS host. `"$PORTICO_ROOT/portico"` handles these typed operations and uses the target lane’s `limits.maximum_seconds` as the deadline. A deployment value of `300` allows up to 300 seconds per round trip. Set `PORTICO_TOTAL_TIMEOUT` only to shorten the deadline. To lower byte limits, for example, set `{"github.git.upload_pack": {"response_limit": 33554432, "output_limit": 46137344}}` in `limits.operations`.

Before enabling the seat, check its scope in `review.json`, `api.github.com:443` and `github.com:443` under `egress` in `lane-runtime.json`, and the dedicated item and `credential_shape` in `lane-bindings.json`. After verification, change to `state: "enabled"`, rebuild the review, approve the new hash and replace the deployment using the procedure for each OS. After installation, verify with the existing `postinstall_check.py` and the following reads.

```sh
export PGH_SEAT=github-repo-ops
export PGH_PORTICO="$PORTICO_ROOT/portico"
clients/github/pgh --json repo get OWNER/REPO
clients/github/pgh --json ref get OWNER/REPO DEFAULT_BRANCH
```

See the [client instructions](../../clients/github/README.md#clone-fetch-and-pull) for Git remote and PATH setup.
