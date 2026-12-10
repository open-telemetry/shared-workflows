# GitHub Actions queue data

Use the [queue-time dashboard](https://open-telemetry.github.io/shared-workflows/github-actions-queue/) to see how long jobs wait for GitHub Actions runners. The collector covers public repositories in `open-telemetry` that are not archived or disabled. Target repositories do not need to opt in or add a workflow.

## Dashboard

The dashboard starts with the latest seven days of GitHub-hosted runner data. Filter by runner category, runner label, repository, or inclusive UTC dates. The chart shows hourly p50, p90, p95, and p99 queue times. The summary shows the same percentiles across the selected range. Copy the URL to share the current filters.

See [runner categories](./data-reference.md#runner-categories) for how runner labels distinguish GitHub-hosted and self-hosted jobs.

## Query the raw data

The [data branch](https://github.com/open-telemetry/shared-workflows/tree/otelbot/github-actions-queue-data) stores one record per completed runner-assigned job in gzip-compressed JSON Lines files under `jobs/date=YYYY-MM-DD/`. Queue time is the job start time minus its creation time. Matrix jobs and actual reruns count separately. Jobs that never get a runner and records with negative queue times are excluded.

See the [job record schema](./data-reference.md#job-record-schema) and [coverage limits](./data-reference.md#coverage-limits) before building a report from the raw data.

For GitHub App setup, Pages deployment, or collector maintenance, see the [operations guide](./operations.md).
