# GitHub Actions queue data reference

Use this guide to interpret the [queue-time dashboard](https://open-telemetry.github.io/shared-workflows/github-actions-queue/)
or query the [raw job records](https://github.com/open-telemetry/shared-workflows/tree/otelbot/github-actions-queue-data).

## Queue time

Queue time is measured per job:

```text
queue_seconds = job_started_at - job_created_at
```

Matrix jobs are separate records. Jobs that never receive a runner or have a
negative queue interval are not stored because they have no usable runner
queue time. This excludes skipped jobs, jobs cancelled before assignment, and
check runs created only to publish results.

When only failed jobs are rerun, GitHub also returns cloned records for jobs
that did not execute again. The clones have a later `created_at` but retain the
original execution timestamps, producing a negative queue interval that the
collector discards.

## Runner categories

The self-hosted category matches runner labels case-insensitively against:

```text
self-hosted
cncf-*
oracle-*
*-s390x
```

These patterns cover the special self-hosted runners in the
[OpenTelemetry community asset inventory](https://github.com/open-telemetry/community/blob/main/assets.md#special-github-action-runners).
All other assigned runners are classified as GitHub-hosted. That includes
`otel-windows-latest-8-cores`, even though it uses an organization-defined
runner group.

## Job record schema

Collection files are immutable, gzip-compressed JSON Lines:

```text
jobs/date=2026-09-15/collection-123456789-1.jsonl.gz
```

`state.json` and `backfill-state.json` are collector checkpoints, not
reporting data. Each job line contains:

| Field | Meaning |
| ----- | ------- |
| `schema_version` | Job-record schema version. |
| `organization` | GitHub organization, currently `open-telemetry`. |
| `repository` | Repository name under `open-telemetry`. |
| `repository_id` | Stable GitHub repository ID when the runs API supplies it. |
| `workflow_name`, `workflow_id` | Workflow identity. |
| `run_id`, `run_attempt`, `run_created_at` | Workflow run identity and creation time. |
| `event`, `from_fork` | Trigger and whether the head repository was a fork. `from_fork` is null when GitHub no longer provides the head repository. |
| `head_branch`, `head_sha` | Source revision. |
| `job_id`, `job_name` | Individual job identity. Matrix values normally appear in `job_name`. |
| `job_status`, `job_conclusion` | GitHub's reported state and result. A terminal job can retain a stale `in_progress` or `queued` status. |
| `job_created_at`, `job_started_at`, `job_completed_at` | GitHub job timestamps. |
| `queue_seconds` | Start minus creation time. |
| `runner_assigned` | Always true for retained queue records. |
| `runner_labels`, `runner_name`, `runner_group_name` | Runner classification. |
| `html_url` | Direct link to the job. |
| `collected_at` | Time the collector finalized the record. |

The records include self-hosted jobs, actual retries, fork runs, and large
queue values. Filter those dimensions when building reports.

## Coverage limits

The runs API filters by original creation time, not the time of a later rerun.
The collector preserves all attempts returned when it finalizes a discovered
run, but a rerun requested after that run leaves the pending set can fall
outside later collection windows.

GitHub announced that organization retention settings would cover workflow runs
created on or after October 1, 2026, without changing retention for older
runs. The January 2026 workflow-run and job metadata needed for the backfill was
verified before collection began.
