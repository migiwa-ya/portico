# pgh

Complete the [GitHub lane setup and checks](../../presets/github/README.md). Set `PORTICO_ROOT` to the deployment value. Replace `OWNER/REPO` and `NUMBER` with the target and its number. The first read example alone verifies connectivity. Run the subsequent write operations only after confirming the target and changes.

This Python CLI for the GitHub lane uses only the standard library. It starts the configured Portico CLI and passes operation JSON to standard input. Specify the seat with `--seat` or `PGH_SEAT` and the Portico launch command with `--portico` or `PGH_PORTICO`. Put global options before the subcommand.

```sh
# pgh and git-remote-portico default to /Library/Portico/portico on Mac and /usr/local/lib/portico-main/portico on Linux
export PGH_SEAT=github-repo-ops
export PGH_PORTICO="$PORTICO_ROOT/portico"

clients/github/pgh issue list OWNER/REPO --state open --label bug
clients/github/pgh --json pr get OWNER/REPO NUMBER
clients/github/pgh pr ready OWNER/REPO NUMBER
clients/github/pgh issue create OWNER/REPO --title 'Investigation results' --body-file report.md
clients/github/pgh issue comment OWNER/REPO NUMBER --body-file - < report.md
```

Use `pgh --help` to list operation groups and commands like `pgh issue update --help` to see each operation’s arguments. By default, pgh prints a short UTF-8 summary and writes any reason in the error details to standard error. `--json` prints the Portico envelope for results, usage and errors as ASCII JSON. For `pr checks`, `--json` prints an array of checks. Read the body as UTF-8 bytes with `--body-file FILE` or `--body-file -`. After `outcome_unknown`, read the current state before retrying.

If you omit `--sha`, `pr merge OWNER/REPO NUMBER` gets the head SHA with `pr get`. `--method` defaults to `merge`. `--skip-checks` skips CI checks when both the seat and caller allow it. `--delete-branch` requests head branch deletion after the merge. If the operation does not delete the branch, pgh displays the reason.

`pr ready OWNER/REPO NUMBER` first reads the PR to get its `node_id`, clears draft status and displays the PR summary. If the PR is already ready for review, it displays the current summary. With `--json`, the envelope contains the PR in `result.pull_request`.

Summaries for `pr list`, `pr get`, `pr create`, `pr update` and `pr ready` also include `merged_at`. A `state` of `closed` with a timestamp in `merged_at` indicates a merged PR. Closed, unmerged PRs have `null` in `merged_at`.

## Actions and issue comments

```text
pgh run list OWNER/REPO [--sha SHA] [--branch B] [--status S] [--event E] [--page PAGE] [--per-page N]
pgh run jobs OWNER/REPO RUN_ID [--filter latest|all]
pgh run log OWNER/REPO JOB_ID [--tail N]
pgh issue comments OWNER/REPO N [--page PAGE] [--per-page N]
```

`run jobs` defaults to `--filter latest`. The summary shows each job’s name, status, conclusion and failed step names. Use `--json` for all projected fields. Pagination defaults to page 1 with 20 items per page. Use `--page` with `issue comments` to read more comments. [Operation inputs, outputs and limits](../../presets/github/README.md#list-actions-and-issue-comments)

For `JOB_ID` in `run log`, use the job `id` from `run jobs`. `--tail` accepts 1–2,000 lines and defaults to 200. Normal output sends the body to standard output and truncation notices to standard error. `--json` returns an envelope with `result.log`, `result.truncated` and `result.total_bytes`. Successful retrieval exits with code 0 even with truncation. [Receive limits and deployment settings](../../presets/github/README.md#actions-job-logs)

## PR checks

```sh
pgh pr checks OWNER/REPO NUMBER
pgh --json pr checks OWNER/REPO NUMBER
```

pgh reads the PR head SHA with `pr.get` and combines commit statuses from `checks.get` with jobs from `actions.runs` and `actions.jobs` for that SHA. It includes both a commit status and a job if they share a name. Each row has `name`, `bucket`, `state`, `link` and `workflow`. `state` holds the commit status state or job status, using the conclusion for a completed job when available. `workflow` holds the run name or an empty string for commit statuses. `link` holds the source URL or `null` if omitted.

For runs with the same name, pgh picks the latest `created_at` and breaks ties with the larger run ID. For the same run ID, it prefers the larger `run_attempt` and treats a missing `run_attempt` as 1. It groups unnamed runs by `workflow_id`. It reads jobs for selected runs with `filter=latest` to exclude earlier attempts.

A run with jobs produces one row per job. A run with zero jobs produces one row from the run itself regardless of conclusion. `name` holds the run name or, if absent, `workflow_id` as a string. `workflow` holds the run name or `null`, and `link` holds the run’s `html_url`. For `completed` runs, `state` uses `conclusion` or `null` if absent. Otherwise it uses `status`.

| `bucket` | Actions job or run | Commit status |
| --- | --- | --- |
| `pass` | `success` | `success` |
| `fail` | `failure`, `timed_out`, `startup_failure`, `action_required`, `stale` | `failure`, `error` |
| `pending` | Incomplete, missing conclusion or unknown conclusion | `pending` or unknown state |
| `skipping` | `skipped`, `neutral` | — |
| `cancel` | `cancelled` | — |

`--json` writes a JSON array to standard output. A complete list gives exit code 0 regardless of whether checks passed. Zero entries produce `[]`. The combined list uses the first page of each list. If `checks.get`, `actions.runs` or any `actions.jobs` reports `truncated`, pgh prints the available entries, warns on standard error and exits with code 2. A failed read gives exit code 1 and prints the reason by default to standard error. With `--json`, pgh prints the failed read’s error envelope. In automated processing, verify exit code 0 before using the list.

## Create a release tag

`pgh tag create OWNER/REPO TAG --sha SHA` creates a lightweight tag in `v1.2.3` format at the tip of the default branch. Supply a 40-digit hexadecimal SHA. `pgh` gets the default branch name with `repo.get` and sets it as `branch` for `tag.create`. You cannot change existing tags. Use `pgh --json tag create OWNER/REPO TAG --sha SHA` for the JSON envelope.

Tag creation may trigger a production deployment. AI agents must confirm the target repository, tag name and SHA with the user before creating each tag. See also [lane permissions and checks after errors](../../presets/github/README.md#create-a-release-tag).

## Push and delete branches

Run these commands inside a local Git repository. `push` uses the specified local branch without requiring a checkout. Use a SHA-1 repository and a Git version that supports `--no-lazy-fetch`.

```sh
clients/github/pgh push OWNER/REPO work/topic
clients/github/pgh push OWNER/REPO work/topic --base origin/work/shared --base LOCAL_SHA
clients/github/pgh --json ref get OWNER/REPO work/topic
clients/github/pgh branch delete OWNER/REPO work/topic
```

For both creation and updates, push excludes commits, trees and blobs reachable from the target remote branch tip (if present), the remote default branch tip and every `--base`. Set the seat’s `default_branch_push` to `true` to allow `pgh push OWNER/REPO main` to fast-forward the default branch when it is `main`. In this case, the remote `main` tip supplies both `expected` and the starting point for exclusions. For example, for a work branch forked from remote `main`, pgh sends only the added commits and new trees and blobs.

You can repeat `--base`. Supply a local ref name or SHA whose history you know exists on the remote. The lane checks that omitted parent commits exist and stops before writing the ref if GitHub cannot find an object referenced by a tree.

If a starting commit is missing locally, pgh tells you to fetch first. It stops if the target remote tip is not an ancestor of the local branch and reports zero items if the tips match. Creating a branch or changing its tip requires at least one commit outside the starting history.

Signed commits, including merges made on GitHub, are sent with their signatures unchanged. Commits with SHA-256 signatures (`gpgsig-sha256`), encoding headers or other extra headers, commits containing submodules and shallow histories stop the push. Paths and commit text must use UTF-8. The lane also checks the seat’s allowed prefixes, default branch restrictions and limits on objects and input size. Deletion requests include the tip SHA read earlier. If an update or deletion returns `outcome_unknown`, read the state again with `ref get`.

[Operation inputs, outputs and seat scope](../../presets/github/README.md)

## Clone, fetch and pull

Add `clients/github` from the Portico checkout to `PATH` so Git can find the executable `git-remote-portico`. Use the same `PGH_SEAT` and `PGH_PORTICO` as above. Use Git protocol v2.

```sh
export PATH="/path/to/portico/clients/github:$PATH"
git clone portico::OWNER/REPO
```

In an existing checkout, switch `origin` and fetch.

```sh
git remote set-url origin portico::OWNER/REPO
git ls-remote origin
git fetch origin
git pull --ff-only
pgh push OWNER/REPO BRANCH
```

`git push` fails on this remote and directs you to `pgh push`. If pgh says the remote tip has not been fetched, run `git fetch origin` before updating the branch. `response_too_large` means one round trip exceeded the receive or result limit. `protocol_unsupported` means the upstream did not advertise Git protocol v2.
