# Maintaining the pull request dashboard

- Use [webhook setup](./webhook-setup.md) for the Netlify bridge, GitHub Apps, queue internals, and queue progress lookups.
- See the [processor context](../.github/scripts/pull-request-dashboard/context.md) for state files, live and maintenance lanes, delivery ownership, and module boundaries.
- See the [design rationale](../.github/scripts/pull-request-dashboard/rationale.md) for routing and delivery tradeoffs.

## Staged rollout

The [drain workflow](../.github/workflows/pull-request-dashboard-drain.yml) lists canaries in `CANARY_REPOSITORIES`. They run processor scripts from the commit that triggered the drain. Other repositories run the immutable commit pinned in [`stable-release.json`](../.github/scripts/pull-request-dashboard/stable-release.json). Both channels use the same queue. Changes to `repositories.json` take effect on the next run in both channels, even before promotion.

### Promoting a change

1. Merge the change and let the canaries run it.
2. Cut a release with the [Release workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/release.yml).
3. Run [Promote pull request dashboard](https://github.com/open-telemetry/shared-workflows/actions/workflows/promote-pull-request-dashboard.yml) from `main` with the release tag. It accepts only a newer, published, non-prerelease version and opens a PR updating the release and commit in `stable-release.json`.
4. Review and merge the promotion PR. Stable drains pick up that release without redeploying the webhook bridge.

### Rolling back

Revert the promotion PR to return stable repositories to an earlier processor release. If delivery state was bumped, older workers refuse to deliver rather than repeat actions whose receipts they cannot read. Roll forward with a fix in that case. Promotion and rollback do not change canary code.

### Changing the workflow

Keep the processor CLI compatible with the currently pinned stable release. `repositories.json` changes must be additive for one promotion cycle. Promote code that handles a rename or removal before changing the live configuration.

Older publishers used `large_repo: true` to cap each non-draft section at 100 rows and omit drafts. The automatic publisher ignores the flag. Keep existing `large_repo` entries and `--large-repo` forwarding until automatic sizing is promoted to stable. Remove the compatibility flag only after promotion.

## Pausing execution

These steps change production behavior and require operator approval. Pause execution before an incompatible change to execution lanes, delivery ownership, or acknowledgment fencing. Also pause for any standalone command that writes dashboard state, GitHub, or Slack, such as a direct draft-status update or a reminder write sweep. Dry-run reminder sweeps don't need a pause.

1. Pause the bridge first, independently of GitHub's current mode:

   ```sh
   gh workflow run pull-request-dashboard-deploy-webhook.yml \
     --repo open-telemetry/shared-workflows --ref main \
     -f execution_mode=paused
   ```

   Wait for that deployment to finish. Webhooks now persist refreshes without requesting a dispatcher.
2. Set GitHub's mode to paused:

   ```sh
   gh variable set PR_DASHBOARD_EXECUTION_MODE \
     --repo open-telemetry/shared-workflows --body paused
   ```

   Already claimed work can finish with its existing heartbeat and receipts. A paused finish releases ownership without dispatching a successor. New scheduled and manual backfills and sweeps still enqueue.
3. Let every running drain in both lanes finish, including runs waiting for a runner. Inspect all jobs, not only enqueue completion. Cancelling a specific run requires separate approval. Do not run workers with different ownership rules concurrently or rerun old workflow attempts.
4. Deploy the change or run the maintenance command. A main-branch merge that changes bridge files deploys the bridge using the paused repository setting, so confirm that deployment completed in paused mode. For a separate deployment, use the `execution_mode=paused` override. Keep execution paused until a maintenance command exits. Queued items, request IDs, generations, control items, and completion receipts stay in their shards. No migration or deletion is needed.
5. Restore GitHub's repository variable to `owned`, then deploy the bridge with `execution_mode=owned`. The paused bridge accepts work during that interval but grants no new claims. A new enqueue or scheduled recovery starts each lane independently.
6. Follow live and maintenance work in both release channels through completion. Confirm immutable code refs, delivery receipts, full-publication progress, and queue age.

Recover execution problems while paused, or roll forward. A processor-code rollback must respect the accepted-state and delivery-version guards. Do not discard receipts or restore old Git history to make older code publish.

### Lease loss and delivery limits

The heartbeat monitor stops execution before lease expiry and terminates the subprocess tree on lease loss. Expired or superseded workers cannot activate, claim, heartbeat, or acknowledge newer work. Failed work retries the combined processing path with bounded backoff. Repeated abandonment eventually becomes a dead letter rather than an endless redispatch.

Delivery is not exactly once. A GitHub or Slack call can succeed immediately before worker death or receipt persistence failure. Existing comment markers, live-state reconciliation, and durable delivery receipts suppress ordinary duplicates, but that external-success/receipt-loss window remains.

## Data branch snapshots

Writers replace `otelbot/github-actions-queue-data`, `otelbot/pull-request-dashboard-state/*`, and `otelbot/pull-request-dashboard-delivery/*` with parentless commits containing their complete current trees. CI records, collection checkpoints, dashboard state, and delivery acknowledgements live in those files, not in branch history.

Snapshot commits have a monotonically increasing `Data-snapshot-generation` trailer. Dashboard fetches use it to reject stale snapshots, and every push uses the exact SHA loaded before processing as its force-with-lease expectation. A rejected dashboard update refetches and reapplies its changes. A rejected collector push fails the job, and the next run resumes from the accepted checkpoint. Unchanged snapshots do not create commits.

Readers compare snapshot generations, reject conflicting generations, and keep a newer local ref when a fetch returns a stale head. They reject ordinary history appended after a snapshot, including in a fresh checkout. The collector fetches full history for heads without snapshot metadata so it can detect appended history even when its initial fetch was shallow.

### Recovery and clone size

Before writing a recovery snapshot, stop and drain the writer for the affected branch. For dashboard state and delivery branches, follow [Pausing execution](#pausing-execution). For `otelbot/github-actions-queue-data`, follow [Pausing the collector](../github-actions-queue/operations.md#pausing-the-collector).

Restoring an old backup can discard CI checkpoints or repeat notifications. Recover the latest accepted complete tree instead, with a snapshot generation higher than the current head and an exact lease against that head. Keep historical backups outside this repository rather than advertising refs that retain old data history.

Existing clones keep old history in local refs, reflogs, and packed objects. A fresh clone is the safest way to reclaim that space. GitHub may retain unreachable objects and pull request refs separately.

## Copilot review delivery

The queue uses the target GitHub App's installation token for review requests. The optional `COPILOT_REVIEW_FALLBACK_TOKEN` secret lets both lanes use another authorized requester after a quota notice. GitHub does not say which requester paid for a review, so a quota notice after fallback selection does not identify the fallback as exhausted or trigger another quota retry. Removing or restoring the secret does not cancel in-flight requests. Restoring it can renew a paused cycle's window without resetting the request count.

The dispatcher budgets three requests per tracked cycle: an initial request, one generic-error retry, and one switch to the fallback. A completed review of the current head counts regardless of requester. Later heads get a fresh budget once the active request settles or times out.

| Dispatch result | What the worker records |
| --- | --- |
| GitHub definitively rejects the request or the CLI cannot start | Restore the previous budget. |
| GitHub returns the preflight head | Record an accepted send, not a completed review. |
| GitHub returns a different head or the response is lost | Record an uncertain send against the preflight head. |
| The worker exits before saving the outcome | Leave the sending reservation in place. |

An accepted send blocks another dashboard request across pushes until it settles or four hours pass after the send. An uncertain send blocks until the current head has review coverage or four hours pass after the send. If the dispatcher never records an outcome, its sending reservation blocks new requests for four hours from the reservation time. These deadlines do not extend the routing hold.

Coverage and quota observations cannot clear a sending reservation. A journal write retry applies a prepared cycle update only if its before-state still matches. It does not re-evaluate newer state using earlier GitHub reads or repeat the GitHub request. See [`copilot_review_delivery.py`](../.github/scripts/pull-request-dashboard/copilot_review_delivery.py) for preflight and reservation checks.

The delivery branch uses `copilot-review-dispatch-state.json` once it exists, even if it is empty. On first delivery, legacy attempts and receipts can seed a time-bounded uncertain request per PR. The worker leaves legacy files intact for pinned processors.

## Running classifier evaluation locally

The dashboard shares one Python Copilot SDK client across a process and starts a fresh session for each batch of up to ten items. Classifiers use task-specific prompts without tools or repository instructions.

Use Python 3.11 or later:

```sh
cd .github/scripts/pull-request-dashboard
python -m pip install -r requirements.txt
python -m copilot download-runtime
python eval/score_reviewer_feedback.py --classifier reviewer_feedback --model gpt-6-luna
```

Set `COPILOT_GITHUB_TOKEN` to a token with Copilot access. Locally, the scorer also accepts `GH_TOKEN` or `GITHUB_TOKEN` when no explicit token is set. Actions uses the workflow token with `copilot-requests: write`, not the dashboard App's installation token.

Add `--routing-overrides` to score adjudicated examples separately from the recorded baseline. Follow each example's feedback link and status timestamp to see the item that appeared under **Waiting on the author**. The override command is a lead, not a label: a handoff can follow actual work or a reply. The scorer asks whether the cited item itself requires action. It scores inline examples as single-comment threads and does not replay later replies or full routing decisions.

The scorer makes model calls without rewriting fixtures. It runs up to four calls concurrently and prints runtime telemetry when the client closes. Cache entries depend on the system prompt and execution settings.

## Telemetry

[`telemetry.py`](../.github/scripts/pull-request-dashboard/telemetry.py) creates `INTERNAL` spans for entry points and `CLIENT` spans for commands started by `process_queue_batch.py`. Spans record executable names and exit codes, not command arguments, exception messages, or stack traces. Nonzero exit codes set error status even when the caller expects them. The scripts currently do not emit OpenTelemetry log records.

Entry points extract `TRACEPARENT`, `TRACESTATE`, and `BAGGAGE` when the OpenTelemetry packages are installed. `process_queue_batch.py` injects the context into its child commands. The Copilot SDK propagates its current context on RPC calls when `opentelemetry-api` is installed, even if export is off.

Workflow steps use [`github_traceparent.sh`](../.github/scripts/pull-request-dashboard/github_traceparent.sh) to derive IDs from the Actions run ID, attempt, job check run ID, and step name. Keep `OTEL_GITHUB_STEP_NAME` equal to the step's `name:`. The Collector's [GitHub receiver](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/githubreceiver) must have `receiver.githubreceiver.UseCheckRunID` enabled for the spans to link. Collector contrib v0.151.0 enables it by default.

### Workflow export

The enqueue step, owned queue processing step, and author-reminder acceptance, refresh, and rate-limit steps set:

```yaml
PR_DASHBOARD_OTEL_ENABLED: "true"
OTEL_EXPORTER_OTLP_ENDPOINT: ${{ secrets.GHA_OTLP_ENDPOINT }}
OTEL_EXPORTER_OTLP_PROTOCOL: http/protobuf
OTEL_EXPORTER_OTLP_HEADERS: Authorization=Bearer%20${{ secrets.GHA_OTLP_TOKEN }}
```

`GHA_OTLP_ENDPOINT` is the base URL. The SDK appends `/v1/traces` and `/v1/logs`. Export stays off when no OTLP endpoint is set or when `OTEL_SDK_DISABLED=true`. To disable export for a step, remove the four entries above. The service name defaults to `pull-request-dashboard`; `OTEL_SERVICE_NAME` overrides it. Resources include `vcs.*` and `cicd.pipeline.*` attributes from Actions.

The export steps install `requirements-telemetry.lock` with `pip install --require-hashes --only-binary=:all: --no-deps` after removing the GitHub OIDC token variables. Installation failure does not fail the job. Change top-level pins in `requirements-telemetry.txt`, which `requirements.txt` includes, and regenerate the lock from the dashboard scripts directory:

```sh
uv pip compile requirements-telemetry.txt --generate-hashes --universal --python-version=3.15 --output-file=requirements-telemetry.lock
```

Keep hashes in the lock only. Renovate uses the same command. Telemetry failures leave script results unchanged and write `pull-request-dashboard telemetry: <stage> failed: <ExceptionType>` to stderr. The preparation environment must not receive the OTLP authorization header. The Copilot CLI child gets `TRACEPARENT` and `TRACESTATE`, not exporter settings.
