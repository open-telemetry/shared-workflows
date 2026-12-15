# Maintaining the pull request dashboard

- Use [webhook setup](./webhook-setup.md) for the Netlify bridge, GitHub Apps, queue internals, and queue progress lookups.
- See the [processor context](../.github/scripts/pull-request-dashboard/context.md) for state files, live and maintenance lanes, delivery ownership, and module boundaries.
- See the [design rationale](../.github/scripts/pull-request-dashboard/rationale.md) for routing and delivery tradeoffs.

## Staged rollout

### Promoting a change

Confirm that the [canary drains](../.github/workflows/pull-request-dashboard-drain.yml) ran the intended commit and published the expected updates. Cut a release with the [Release workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/release.yml), then run [Promote pull request dashboard](https://github.com/open-telemetry/shared-workflows/actions/workflows/promote-pull-request-dashboard.yml) from `main` with the release tag. Verify the promotion PR pins the expected commit in [`stable-release.json`](../.github/scripts/pull-request-dashboard/stable-release.json) before merging it. Promotion does not redeploy the webhook bridge.

Before merging code that enables backfill state version 4 on canaries, pause execution as below and wait for every older drain, including queued attempts, to finish. Before promoting to stable, repeat the pause and wait. Resume only with the intended canary and stable refs for their respective repositories; never rerun older attempts. The v3 processor can overwrite v4 calculation state before its delivery fence. The separate quota-pending checkpoint protects an unfinished slice from an overlapping v3 writer, but does not make mixed-version operation safe.

### Rolling back

Revert the promotion PR only if the previous stable processor can read the current accepted state and delivery receipts. Otherwise, roll forward. Do not discard receipts or restore old Git history to make older code publish. Reverting the promotion does not change canary code.

Once a repository has written backfill state version 4, do not roll it back to a v3 processor; roll forward instead. Preserve `backfill-quota-pending.json`, routing state, delivery receipts, and queued work.

### Changing the workflow

Canary and stable processors both read the live `repositories.json`. Keep the processor CLI compatible with the pinned stable release. Promote code that handles a configuration rename or removal before changing the file.

Keep existing `large_repo` entries, `--large-repo` forwarding, and support for that flag until automatic sizing is promoted to stable.

## Pausing execution

Pausing requires operator approval. Pause before incompatible changes to execution lanes, delivery ownership, or acknowledgment fencing. Also pause for standalone commands that write dashboard state, GitHub, or Slack. Dry-run reminder sweeps don't need a pause.

1. Run the [webhook deploy workflow](../.github/workflows/pull-request-dashboard-deploy-webhook.yml) from `main` with `execution_mode=paused`. Confirm the bridge deployed successfully in paused mode before changing GitHub's mode.
2. Set the `PR_DASHBOARD_EXECUTION_MODE` repository variable to `paused`. This pauses execution, not enqueueing.
3. Wait for all existing drains in both lanes to finish, including runs waiting for a runner. Check the drain jobs, not just the enqueue runs. Cancelling a run requires separate approval. Do not run workers with incompatible ownership rules together or rerun old workflow attempts.
4. Make the change or run the maintenance command while paused. Verify any automatic bridge deployment also used `paused`. For a separate deployment, pass `execution_mode=paused` explicitly. Leave queued work and its receipts intact.
5. Set GitHub's repository variable back to `owned` before deploying the bridge with `execution_mode=owned`.
6. In both release channels, verify that live and maintenance drains use the intended code refs. Check full dashboard publication, queue acknowledgments, delivery receipts, and queue age before declaring the system recovered.

## Incomplete delivery

Check [queue progress](./webhook-setup.md#5-workflow-dispatch-contract), live GitHub or Slack state, and delivery receipts before replaying a failed write. A write can succeed before the worker records its receipt.

## Queue alerts

After a bridge change, wait for the [webhook bridge deployment](../.github/workflows/pull-request-dashboard-deploy-webhook.yml) to succeed before running the [monitor](../.github/workflows/pull-request-dashboard-monitor.yml) manually from `main`. Verify both lanes can read stats. Use a fresh manual run instead of rerunning an old attempt.

The monitor writes issues by default. Make sure the `dashboard-alert` label exists in `open-telemetry/shared-workflows` before enabling issue writes. Watch the repository's issues to receive notifications. To stop issue writes while keeping the probes running, set the repository variable `PR_DASHBOARD_ALERT_MODE` to `dry-run`. Dry run shows proposed changes in the job summary. Remove the override or set it to `issues` to resume issue writes.

The first run in issue mode reports every dead letter the queue still retains, not just new ones. Large batches split across issues so every reported item is listed. Triage and close those issues to set the baseline. Later runs report only dead letters that no alert issue lists.

Disable the monitor workflow before rolling the bridge back to a revision that does not authorize it. Dry run stops issue writes, but every probe still fails until the monitor is authorized again. Re-enable the workflow after the bridge authorizes the monitor again.

- **Dead letters.** Check the item keys and failure times against the drain runs and the Netlify `dashboard-queue-recover` logs. Verify delivery before replaying work. Close the issue after triage; closing it does not requeue anything. Leave its label and hidden marker intact so a later run does not report the same retained records. Put triage notes in comments because the monitor can update the issue body. If the queue evicts an entry on the open issue, the monitor leaves it intact and reports new failures separately.
- **Stats reads failing.** Check the named probe step, the bridge deployment and logs, and the monitor's `main` and `protected` OIDC claims. The issue means the monitor cannot read that lane, not that delivery has stopped. Three failed reads open an issue; two successful reads close it. Skipped probes and failed issue writes do not count as failed reads. An Actions history lookup can fail the run after the monitor has reported dead letters.

Long failure streaks and runnable work without an active dispatcher appear only in the summary, and only while the bridge is not paused. The monitor cannot detect missing webhooks or its own missed runs. A burst can also evict a dead-letter record before a probe sees it; the queue retains only 100 per shard.

Maintenance backfills deferred by a confirmed GitHub quota rejection log `maintenance backfill quota deferred` with the repository and delay. They remain queued without consuming the ordinary retry budget or creating a dead letter. Recovery dispatches them after their delay; repeated deferrals and growing maintenance queue age warrant investigation. The REST rate-limit snapshot is not the failing request's reset time. Preserve the backfill state and queued work when investigating; a webhook or manual replay is not needed for recovery.

## Data branch snapshots

Use parentless snapshots for `otelbot/github-actions-queue-data`, `otelbot/pull-request-dashboard-state/*`, and `otelbot/pull-request-dashboard-delivery/*`. Do not append ordinary commits. Follow [Pausing execution](#pausing-execution) before repairing a dashboard state or delivery branch.

Recover the latest accepted complete tree, including checkpoints or delivery receipts. An old backup can discard progress or cause duplicate notifications. Use a `Data-snapshot-generation` higher than the current head's and an exact Git lease against that head. If the lease rejects the push, reassess the repair against the new head before retrying.

Keep historical backups outside this repository so backup refs don't retain the discarded history.

## Copilot review delivery

Check the PR and `copilot-review-dispatch-state.json` on the delivery branch before treating a request without a confirmed response as unsent. Do not clear reservations to force a retry. Preserve older attempt and receipt files while pinned processors still use them.

If you configure `COPILOT_REVIEW_FALLBACK_TOKEN`, use a token authorized to request reviews. GitHub's quota notices don't identify the requester that paid for a review. Don't assume a notice after a fallback request means that requester is exhausted. Changing credentials does not cancel a request already in flight.

## Running classifier evaluation locally

Run the [reviewer-feedback scorer](../.github/scripts/pull-request-dashboard/eval/score_reviewer_feedback.py) with a token that has Copilot access, not the dashboard App's installation token. The recorded baseline includes standalone comments and review summaries for historical comparisons. Only inline threads affect live feedback routing.

For `--routing-overrides` examples, follow the feedback link and status timestamp to assess the cited item itself. A handoff after a reply or actual work doesn't show that the original item was non-actionable. The scorer does not replay the full discussion or routing decision.

## Telemetry

Keep `OTEL_GITHUB_STEP_NAME` equal to the step's `name:` and verify the Collector's [GitHub receiver](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/githubreceiver) has `receiver.githubreceiver.UseCheckRunID` enabled so the spans link.

For optional telemetry export, make two GitHub Actions secrets available to the dashboard jobs: `GHA_OTLP_ENDPOINT` for the collector's base URL without `/v1/traces` or `/v1/logs`, and `GHA_OTLP_TOKEN` for the bearer token.

Install telemetry dependencies with the GitHub OIDC token variables removed. Keep the OTLP authorization header out of the environment used to prepare processor code and out of the Copilot CLI subprocess.

To investigate GraphQL quota use, search Actions logs for `GitHub GraphQL operation=`. Group lines by `operation` and sum numeric `cost` values to see each operation's measured primary rate-limit points. PR metadata appears as `pr_metadata`. Each line covers one attempt, so pagination and retries appear separately. No telemetry exporter is needed.

`cost=unavailable` means the attempt failed or did not return `rateLimit.cost`. GitHub does not expose that field for mutations. Count unavailable attempts separately: the numeric sum is incomplete, not a measure of secondary throttling, and does not include GraphQL calls outside the dashboard's request wrapper.

Validate display-cache changes on the Java instrumentation canary before promotion. Compare the per-publish cache hit, refresh, failure, and overdue-age aggregates with the `pr_metadata` and total GraphQL operation costs from comparable publishes. A cold cache and targeted refreshes can cost more; expired entries are refreshed over subsequent publishes. Investigate sustained overdue or unavailable entries and failed fetches before promoting. Cache entries are disposable display data on the delivery branch, not routing state or delivery receipts; preserve the rest of the branch during any repair.
