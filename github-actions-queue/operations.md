# Operating the GitHub Actions queue collector

See the [data reference](./data-reference.md) for job records, runner categories,
and what the collector can miss.

## Data branch

Data writers always retain only the latest parentless Git snapshot of the data
branch. All historical job measurements in the current files, collection
checkpoints, and report inputs remain intact. See the
[shared storage requirements](../pull-request-dashboard/operations.md#data-branch-snapshots).

### Pausing the collector

With operator approval, open the [queue collector workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/github-actions-queue-collector.yml)
in GitHub Actions and select **Disable workflow** before writing a recovery
snapshot to `otelbot/github-actions-queue-data`. Wait for all queued and
running collector runs to finish. Pausing the pull request dashboard doesn't
stop the collector.

Re-enable the workflow after recovery. The next run resumes from the
checkpoint in the recovered snapshot.

## GitHub Pages

The collector incrementally updates `report-state.json.gz` and daily report
partitions under `report-data/` on the data branch. The Pages artifact includes
only the dashboard assets and those derived partitions, not the raw job files
or collector checkpoints.

Repository administrators must enable GitHub Pages once in the repository
settings and select **GitHub Actions** as the source. The deployment uses the
standard `github-pages` environment and needs no new GitHub App permission,
token, or secret.

## GitHub App

Use the private organization-owned GitHub App named
`OpenTelemetry Actions Telemetry`. Its homepage is
`https://github.com/open-telemetry/shared-workflows`, and it has no webhook or
event subscriptions.

The App requires only:

- Actions: read-only
- Metadata: read-only, granted automatically

Install it for **All repositories** so one installation token can read Actions
data across the organization and new repositories are covered automatically.
It requests no webhook events and no write permissions. The collector lists
only public repositories and rejects an explicitly selected repository unless
GitHub reports `private: false`.

Store its credentials in the `protected` environment of `shared-workflows`:

- Variable `ACTIONS_TELEMETRY_CLIENT_ID`
- Secret `ACTIONS_TELEMETRY_PRIVATE_KEY`

The workflow creates a short-lived installation token for API reads. Its
built-in `GITHUB_TOKEN`, scoped to `shared-workflows`, writes the data branch.

## Collection

`.github/workflows/github-actions-queue-collector.yml` runs at minute 17 of
every hour. It discovers active public repositories dynamically, then processes
closed one-hour workflow-run windows. A repository checkpoint lets the next run
resume an incomplete window without re-emitting repositories already committed.

The collector prioritizes live data, then uses the remaining run budget to
backfill from `2026-09-17T02:00:00Z` toward `2026-01-01T00:00:00Z`. Backfill
processes newer hours first and continues automatically on each schedule.
`backfill-state.json` stores the oldest complete hour plus partial repository
progress, independently of the live `state.json` cursor.

Up to four repositories are processed concurrently. Workflow invocations stop
after at most 20 total windows, 12,000 requests, or 40 minutes of collection.
These limits leave room below the App's 15,000-request hourly quota and the
workflow's 50-minute timeout. A stopped run commits its records and checkpoints
before the next schedule resumes it.

Runs that have not reached a terminal state are saved in `state.json`. Later
collections revisit them and emit their jobs only after the parent run is
completed and every runner-assigned job is terminal. Runnerless jobs are
excluded before this completion check, so they do not block measurable sibling
jobs. Completed runs containing only runnerless jobs leave the pending set
without emitting records.
A job reported as `in_progress` or `queued` is also terminal when GitHub
supplies both a completion timestamp and a terminal conclusion. Such assigned
jobs missing either piece of evidence still block the entire run. Records retain
GitHub's reported job status and conclusion.
Job listing uses `filter=all`, so actual executions from every
available attempt are retained when the run is finalized. Carry-forward clones
created by partial reruns are not stored.

Each live or backfill collection selects up to 25 saved pending runs before
collecting windows. Five slots are reserved for unresolved API failures and
20 for other unfinished runs; unused slots are shared. Both groups use the
oldest last-attempt time, falling back to creation time for unattempted runs.
Selected runs are processed in that same chronological order, within the
request, runtime, and REST quota limits. Backfill retries run only after live
collection catches up without pausing and leaves a window budget.

The collector tracks the installation's REST quota. If it exhausts the quota,
it commits the partial checkpoint and resumes during the next scheduled run.

The completed runnerless and negative-queue cleanup is recorded in
`migrations/remove-unmeasurable-jobs-v1.json` on the data branch.

GitHub limits a filtered workflow-run search to 1,000 results. The collector
splits busy one-hour windows into smaller ranges until each result can be
paginated safely. Repository and workflow-run pages contain up to 100 results.
Job pages contain up to 50 results to reduce GitHub jobs-API server errors on
large pages. The collector checks that all pages yield the reported number of
unique jobs before finalizing a run.

## Local use

Set `GH_TOKEN`, `GITHUB_AUTH_TOKEN`, or `GITHUB_TOKEN`, then use a temporary
state and output directory:

```bash
python3 .github/scripts/github-actions-queue/collect.py \
  --repository shared-workflows \
  --start 2026-09-15T00:00:00Z \
  --state /tmp/actions-queue-state.json \
  --output-dir /tmp/actions-queue-jobs \
  --collection-id local-test \
  --max-windows 1
```

The command prints a JSON summary containing the request count plus starting and
ending `limit`, `remaining`, and `reset` values. The starting snapshot comes
from the first ordinary API response because GitHub's `/rate_limit` response
can lag the bucket reported by repository endpoints. The summary also reports
the lowest remaining fraction observed because GitHub can return fluctuating
quota headers across sequential public-repository requests.

The summary's `exclusions` contains `runnerless_jobs`, `runnerless_runs`, and
`negative_queue_jobs` counts across live and backfill collection, including
pending retries. `runnerless_runs` counts completed, nonempty runs containing
only runnerless jobs. Counts cover finalized runs in checkpointed repository
windows and resolved pending retries, not runs still waiting for assigned jobs
or discarded partial repository work.

## Failed job lookups

Failed job lookups are retained in `state.json` with their failure count, last
error, and last attempt time. Backfill failures are retained in
`backfill-state.json` the same way. Later collections retry them while
continuing to discover other runs. The workflow emits a warning as long as any
failed lookup remains unresolved. A successful job listing clears its last
error even if jobs are still unfinished, while retaining the historical failure
count. The summary's `pending_run_failures` counts unresolved errors, not errors
encountered only in the current collection. Failures are never converted into
successful empty records.
