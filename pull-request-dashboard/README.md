# Pull Request Dashboard

A centralized shared workflow that builds and publishes a per-repository pull request triage dashboard for opted-in OpenTelemetry repositories. For each target repository, the workflow scans open PRs, classifies who has the next action, publishes the dashboard as a GitHub issue, and optionally sends Slack notifications.

The workflow runs from `open-telemetry/shared-workflows` and targets the repositories listed in [`repositories.json`](../.github/scripts/pull-request-dashboard/repositories.json). Target repositories do not need to host any workflow files.

Webhook-triggered incremental runs keep active dashboards close to real time. Hourly backfill runs provide a backstop for missed or failed targeted refreshes.

The classification cache reuses prior results for unchanged review threads, minimizing Copilot token usage.

## Data branch storage

The current dashboard state and delivery acknowledgements live on
`otelbot/pull-request-dashboard-state/*` and
`otelbot/pull-request-dashboard-delivery/*`. They must survive between runs,
but their previous Git versions are not needed.

Data writers always replace each branch with a single parentless commit
containing its complete current files. The Actions queue collector uses the
same snapshot protocol. The cutover preserved stored JSON and delivery receipts;
it did not migrate their formats.

The promoted stable processors and current canaries use unconditional snapshots.
`DATA_BRANCH_SNAPSHOTS` is no longer required, and the obsolete repository
variable can be deleted after the workflow environment cleanup is merged. See the
[storage and release requirements](../.github/scripts/pull-request-dashboard/WEBHOOK_SETUP.md#7-data-branch-snapshots).
Refresh schedules, notifications, and the stalled-run watchdog are unaffected.

## Classification runtime

Classification uses the Python Copilot SDK with a task-specific system prompt
and no tools or repository instructions. Each dashboard process reuses one
client, but every batch of up to ten items gets a fresh session. This removes
general coding-agent prompt overhead without sharing conversation history.

## Running classifier evaluation locally

Use Python 3.11 or later and install the SDK and its matching runtime from the
dashboard script directory:

```sh
cd .github/scripts/pull-request-dashboard
python -m pip install -r requirements.txt
python -m copilot download-runtime
python eval/score_reviewer_feedback.py --classifier reviewer_feedback --model gpt-6-luna
```

Add `--routing-overrides` to score adjudicated examples separately from the
recorded baseline. Each example links to the feedback, the dashboard status
comment, and the manual `/dashboard route:reviewers` command. The status timestamp
identifies the edit that listed the feedback under "Waiting on the author".
The command is a lead, not a label: some handoffs follow real work or a reply.
The scorer tests whether the cited item itself asks anything of the author.
Inline examples use the inline classifier with the cited comment as a
single-comment thread. The score does not replay later replies or the full
production routing decision.

Set `COPILOT_GITHUB_TOKEN` to a token with Copilot access. Local runs also accept
`GH_TOKEN` or `GITHUB_TOKEN` when no explicit Copilot token is set. Actions runs
use the workflow token with `copilot-requests: write`, not the dashboard app's
installation token.

The evaluation makes model calls and reports against the recorded cases without
rewriting them. It runs at most four model calls concurrently, with fresh
sessions and the same batching rules as production. Runtime telemetry is printed
when the client closes. Cache identities include the system prompt and execution
configuration; changing those settings cannot reuse results from the old configuration.

## Telemetry

The dashboard scripts have an optional OpenTelemetry setup for traces and the
logs bridge (`telemetry.py`). It is off by default in the code and does not
change the scripts' output, exit codes, or behavior. The dashboard workflows
turn it on (see **Workflow export**). This setup emits no log records yet.

- **Spans** follow the OpenTelemetry semantic conventions for CLI programs
  (status Development). Each entry point makes one `INTERNAL` span for its run.
  The span name is the script file name, for example `dashboard.py`.
  `process_queue_batch.py` also makes one `CLIENT` span for each command that
  it starts. The span name is the script file name (for example `state.py`) or
  the executable name (for example `gh`). The command gets this span as its
  parent. No span is made around the Copilot call.
  - Attributes: `process.executable.name`, `process.exit.code`, and
    `process.pid` (only on the `INTERNAL` span).
  - Any exit code that is not 0 sets the status to ERROR and sets `error.type`
    to the exit code. This includes the expected codes of `state.py` (1) and
    `dashboard.py` (2). An uncaught exception sets `error.type` to the
    exception class name.
  - The spans do not record command arguments, exception messages, or stack
    traces, because these can contain secrets.
  - When export is off, the spans are not recorded, and children get the same
    `TRACEPARENT` as the parent process.

- **Context propagation** uses the environment variables `TRACEPARENT`,
  `TRACESTATE`, and `BAGGAGE`, as the OpenTelemetry specification defines.
  An entry point extracts the parent context from its environment only when
  the OpenTelemetry packages are installed. The processes that
  `drain_queue.py` starts run in the virtual environment of
  `execution_code.py`, which installs `requirements.txt`. The workflow steps
  that export install `requirements-telemetry.lock` before they run (see
  **Workflow export**). Other workflow steps run the system `python3` without
  the packages. These steps only set `TRACEPARENT` for later use. Only `process_queue_batch.py` injects the context into the commands it starts
  (dashboard scripts and `gh`). `drain_queue.py` runs each job with a copy
  of the current context. Other children, for example the children of
  `drain_queue.py`, get `TRACEPARENT` only because they inherit the
  environment. The Copilot CLI child gets none of the `OTEL_EXPORTER_OTLP_*`
  settings. Of the trace context, it gets only `TRACEPARENT` and `TRACESTATE`.
- **Copilot SDK** propagates the current context in its RPC calls when
  `opentelemetry-api` is installed. It does this also when export is off.
- **Workflow steps** set `TRACEPARENT` with `github_traceparent.sh`. The script
  derives the same IDs as the Collector
  [GitHub receiver](https://github.com/open-telemetry/opentelemetry-collector-contrib/tree/main/receiver/githubreceiver)
  from the run ID, the run attempt, `job.check_run_id`, and the step name. The
  IDs match only when the receiver feature gate
  `receiver.githubreceiver.UseCheckRunID` is on. This gate is on by default
  since Collector contrib v0.151.0. With an older Collector, or with the gate
  off, the span IDs are different and the spans do not link. No error shows.
  Keep `OTEL_GITHUB_STEP_NAME` equal to the step's `name:`. A test checks this.
- **Export** starts only when `PR_DASHBOARD_OTEL_ENABLED=true` and
  `OTEL_EXPORTER_OTLP_ENDPOINT` (or a `_TRACES_`/`_LOGS_` signal endpoint) is
  set, and `OTEL_SDK_DISABLED` is not `true`. Exporters use OTLP over HTTP with the
  standard `OTEL_EXPORTER_OTLP_*` settings and SDK default shutdown.
- **Workflow export**: these workflow steps send traces (and, later, logs)
  over OTLP/HTTP:
  - `pull-request-dashboard.yml`: "Accept work or report request progress"
  - `pull-request-dashboard-drain.yml`: "Process owned queue work"
  - `pull-request-dashboard-refresh-author-nudges.yml`: "Accept author
    reminder sweep", "Refresh author reminders", and "Report GitHub App rate
    limits"

  Each of these steps sets the same four entries in its `env:` block. The
  flag is explicit in the workflow so that a reviewer can see it:

  ```yaml
  PR_DASHBOARD_OTEL_ENABLED: "true"
  OTEL_EXPORTER_OTLP_ENDPOINT: ${{ secrets.GHA_OTLP_ENDPOINT }}
  OTEL_EXPORTER_OTLP_PROTOCOL: http/protobuf
  OTEL_EXPORTER_OTLP_HEADERS: Authorization=Bearer%20${{ secrets.GHA_OTLP_TOKEN }}
  ```

  - `GHA_OTLP_ENDPOINT` and `GHA_OTLP_TOKEN` are repository secrets. The
    endpoint is the base URL. The SDK adds `/v1/traces` and `/v1/logs`.
  - `%20` is the space in the header value. The SDK decodes it.
  - If `GHA_OTLP_ENDPOINT` is empty or not set, export stays off and no
    stderr line shows.
  - Before each of these steps, the job runs `actions/setup-python` and
    installs `requirements-telemetry.lock` with
    `pip install --require-hashes --only-binary=:all: --no-deps`. The lock
    pins every package and its hashes. pip installs only wheels whose hashes
    match. The install command removes the OIDC variables
    `ACTIONS_ID_TOKEN_REQUEST_TOKEN` and `ACTIONS_ID_TOKEN_REQUEST_URL`.
  - `requirements-telemetry.txt` holds the top-level OpenTelemetry pins.
    `requirements.txt` includes it with `-r requirements-telemetry.txt`, so the
    versions are in one file. Do not add hashes to these two files. A hash
    turns on hash checking for the full `requirements.txt` install.
  - After you change `requirements-telemetry.txt`, regenerate the lock in
    `.github/scripts/pull-request-dashboard`. Use the command in the lock
    header:
    `uv pip compile requirements-telemetry.txt --generate-hashes --universal --python-version=3.15 --output-file=requirements-telemetry.lock`.
    Renovate updates the lock with the same command.
  - The install step has `continue-on-error: true`. If the install fails, the
    job does not fail. The scripts then run without export.
  - To stop export, remove the four entries from the steps.
  - A test checks the list of steps, the four values, the install command,
    and the install order.
- **Secrets in child processes**: `OTEL_EXPORTER_OTLP_HEADERS` holds the
  token. It is in `PREPARATION_SECRET_NAMES` in `drain_queue.py`, so the
  `pip install` of the execution code does not get it. The dashboard processes
  that `drain_queue.py` starts get it, because they export. The Copilot CLI
  child gets none of the `OTEL_EXPORTER_OTLP_*` settings. Of the trace
  context, it gets only `TRACEPARENT` and `TRACESTATE`.
- **Resource** has `service.name=pull-request-dashboard` (`OTEL_SERVICE_NAME`
  overrides it) plus the `vcs.*` and `cicd.pipeline.*` attributes from the GitHub
  Actions environment.
- **Failures** in telemetry do not change the script result. Each failed stage
  prints one line to stderr:
  `pull-request-dashboard telemetry: <stage> failed: <ExceptionType>`.
- **Missing packages**: when the OpenTelemetry packages are not installed,
  propagation does nothing. If export is enabled, stderr gets one line for each
  failed stage. These lines do not name the packages. There can be more than
  one line.

## Webhook queue

Webhook events are coalesced by repository and pull request before they start
GitHub Actions. One drain workflow keeps up to four repositories processing
concurrently on one runner, claiming a bounded group of the next eligible
repository's work as soon as any repository finishes; pull requests from the
same repository remain sequential. An event received while its pull request is being
processed marks that item dirty and schedules one follow-up pass.

Webhook events, draft opens, and targeted
PR/head refreshes use the live lane. Hourly/manual backfills and author-reminder
write sweeps use an independent maintenance lane. Each lane has its own
dispatcher lease and runner, so a maintenance batch cannot occupy live processing
slots. Both use the same processor and keep ownership through calculation,
accepted-state persistence, delivery, and issue publication. Failure retries the combined item.
GitHub concurrency does not own the drain.

The lanes can calculate and persist classifications concurrently. Delivery and
publication share a renewable per-repository lease, held only after calculation,
to serialize comments, notifications, reminder writes, and dashboard publication.

An enqueue workflow succeeding means work was accepted, not completed. Its
summary reports the item key, generation, and request ID. Run the dashboard
workflow on main with `request_item_key`, `request_generation`, and `request_id`
to inspect progress.

Stable repositories still use promoted release code; canaries use main.
Backfills retain their bounded cursor, closed-PR cleanup, initial-population
rules, and full-publication bookkeeping. Live refreshes received during initial
population or a state rebuild stay queued for a later drain, with at least a
one-minute delay that does not consume failure retries. Queue leases recover interrupted work,
and hourly backfills remain the backstop for missed events.

The operator-controlled `PR_DASHBOARD_EXECUTION_MODE` must be `owned` or `paused`.
Pausing accepts work but prevents new claims and successor dispatches.
Incompatible ownership changes and manual writes outside the queue require the
pause-and-retire procedure in
[`WEBHOOK_SETUP.md`](../.github/scripts/pull-request-dashboard/WEBHOOK_SETUP.md).
Removing retired legacy execution does not require another pause.
There is no direct-dispatch fallback or return-to-legacy execution mode.

## Dashboard columns

The dashboard groups open non-draft pull requests by who is expected to act next (e.g. *Waiting on reviewers*, *Waiting on authors*, *Waiting on maintainers*). Draft PRs are listed separately at the bottom. Within each group, rows are sorted longest-waiting first. Every row has these six columns:

- **PR** — Pull request number and title, followed by any configured matching labels. The number autolinks to the PR on GitHub. Configured labels are rendered inline for both active and draft PRs.
- **Author** — Effective author of the PR, including in the draft section. For Copilot-authored PRs, this is the human assignee or first-commit committer when available. The login is followed by at most one badge, checked in this order:
  - 🤖 bot account
  - 🛠️ approver or maintainer: a member of one of the repository's `approver_teams`, including members of their child teams such as the maintainers team
  - 🔭 other member of the `open-telemetry` organization
  - 🆕 first-time contributor to the repository
  - Organization membership and first-time status come from GitHub's author association for the PR, so they are not shown when a Copilot-authored PR is attributed to its human assignee or committer.
- **Reviewers** — Reviewers who have engaged with the PR, excluding the effective author even when assigned or requested for review, each annotated with one or more icons:
  - ✅ active approval
  - ✔️ active approval (non-code-owner — does **not** count toward `required_approvals`)
  - 💬 unresolved feedback from reviewer
  - 📌 has tracked top-level feedback that still needs author action
  - 🔴 requested changes
  - ⏳ waiting for a review. A human reviewer other than the effective author was requested again after reviewing, or a required Copilot review is pending. If Copilot holds the handoff, the badge appears as soon as the dashboard has a review to request, before GitHub lists Copilot as a requested reviewer.
  - Icons combine when multiple states apply. For example, 💬📌 means the reviewer has unresolved inline feedback and top-level feedback that still needs author action; ✅ may accompany either or both.
  - Copilot appears only with unresolved inline feedback (💬) or a pending review (⏳). Completed reviews alone do not add Copilot to the column.
- **CI** — Aggregate check status across the PR's required status checks. Optional checks do not affect this column:
  - ✅ all required checks passing
  - ⏳ at least one required check pending, none failing
  - ❌ at least one required check failing
  - `?` check data could not be fetched
- **Conflicts** — Whether the PR has merge conflicts against its base branch:
  - ✅ no conflicts
  - ❌ has conflicts
  - `?` could not be determined
- **Age** — How long the PR has been waiting on the current next-action owner,
  not the calendar age of the PR. For example, a six-month-old PR that received a
  reviewer comment yesterday shows `1d` when it is waiting on the author. When
  possible, this is based on the oldest pending thread for the routed party;
  otherwise it falls back to the latest activity from the opposite party, then
  to recent PR activity or PR creation time. An explicit
  `/dashboard route:reviewers` handoff starts the reviewer wait at the command's
  timestamp, even when older author activity or pending threads remain. Refreshes
  and pushes do not restart that wait while the handoff stays active.
  A later human review re-request starts a new wait at its GitHub event
  timestamp; a re-request before the command does not override the handoff.
  Format: `<1m`, `Xm`, `Xh`, or `Xd`.

If GitHub temporarily reports unknown mergeability, the dashboard keeps a
confirmed conflict visible for the same head commit and target branch until
GitHub confirms it is clear. A new head or target branch needs its own
mergeability result.

Merge conflicts remain visible without overriding normal CI, discussion, and
approval routing. A conflicted PR can therefore stay with reviewers or
maintainers when they can resolve it themselves. If missing required checks or a
missing Copilot review hold the PR with its author, the live status names the
conflict and the configured author reminder interval still applies. Missing
automation does not expire into a dashboard delivery failure while the PR is
conflicted.

## How to opt in

Open a pull request that adds your repository to [`.github/scripts/pull-request-dashboard/repositories.json`](../.github/scripts/pull-request-dashboard/repositories.json):

```json
[
  {
    "name": "example-repo",
    "approver_teams": ["example-approvers"],
    "required_approvals": 1,
    "non_blocking_check_patterns": [
      "markdown-link-check / link-check",
      "codecov/*"
    ],
    "require_clean_copilot_review_branches": ["main"],
    "pre_handoff_review_branches": ["main"],
    "author_reminder_after_business_days": 5,
    "close_stale_after_days": 14,
    "close_stale_exempt_labels": ["never-stale"],
    "labels_to_display": ["size/*", "breaking change"],
    "slack_channel": "#example-maintainers",
    "slack_user_mapping": {
      "octocat": "U0123456789"
    }
  }
]
```

Fields:

| Field | Required | Description |
| ----- | -------- | ----------- |
| `name` | yes | Name of the repository under `open-telemetry`. |
| `approver_teams` | yes | GitHub team slugs whose members count as approvers. Members, including those of child teams such as the maintainers team, are also shown with the 🛠️ badge in the dashboard's Author column. |
| `required_approvals` | no | Number of active approvals required for an open PR to be marked ready to merge. An approval stops counting while that reviewer has a pending re-review request. Defaults to `1`. |
| `labels_to_display` | no | Case-sensitive shell-style label name patterns to display inline after PR titles. Exact names such as `breaking change` and wildcard patterns such as `size/*` are supported. Defaults to `[]`, which displays no labels. |
| `non_blocking_check_patterns` | no | Check-name globs for non-required checks whose failures should be identified in the live PR status comment. When the PR is waiting on the author, matching failures are reported only when at least one required check is failing and are noted alongside those failures. On other routes, matching failures are shown separately. Matching checks remain informational and do not affect routing or the dashboard CI column. |
| `require_clean_copilot_review_branches` | no | List of base branch names for which a Copilot review of the current head is normally required before automatically routing a PR to reviewers or maintainers. Copilot findings use the same discussion rules as human feedback: a completed author reply resumes approval-based routing without requiring explicit thread resolution, while a commitment to more work keeps the action with the author. The live PR status links only threads needing author action. An effective `/dashboard route:reviewers` break-glass override bypasses this gate and every other routing blocker. The dashboard requests the first review on the first eligible refresh and re-requests review when a push has left the previous review stale. It keeps one active request per PR and does not duplicate a pending or uncertain request. Quota notices do not count as completed reviews; see the quota and delivery behavior below. A gate that never reports holds the PR for at most four hours; after that the PR routes anyway, its status comment says which gate the dashboard stopped waiting for, and the run reports the stall. A conflict resets this clock because GitHub may not start checks or reviews until the conflict is resolved. PRs targeting unlisted branches are never gated. Defaults to `[]` (no branches gated). |
| `pre_handoff_review_branches` | no | Base branches that opt in to the [one-time dashboard review](#one-time-dashboard-review). A nonempty list also enables `/dashboard review` for the entire repository. Independent of `require_clean_copilot_review_branches`. Defaults to `[]`. |
| `author_reminder_after_business_days` | no | Positive integer number of business days a PR must remain waiting on its author before the dashboard posts a reminder. Each business day is 24 hours of Monday-Friday time in UTC; weekends pause the clock and holidays are not excluded. Defaults to `5`. Java instrumentation uses `2`. Changing the interval preserves existing waiting clocks and does not repeat delivered reminders. |
| `close_stale_after_days` | no | Number of calendar days after the dashboard's author reminder at which a pull request that is still waiting on its author is automatically closed once this many days have passed since the later of that reminder and the latest substantive human activity (from the author or a reviewer; bots and comment edits do not count). The dashboard posts an explanatory comment linking the status comment, then closes the PR. Nothing is closed without a reminder having been posted first, so this interval starts after the configured business-day reminder delay. The PR is left open if it became a draft, its head or routing inputs changed since the dashboard last evaluated it, or it carries a label in `close_stale_exempt_labels`. Defaults to disabled. |
| `close_stale_exempt_labels` | no | Case-sensitive label names that exempt a PR from `close_stale_after_days`, for example `["never-stale"]`. Defaults to `[]`. |
| `slack_channel` | no | Slack channel for notifications. Omit to skip Slack processing for this repository. |
| `slack_user_mapping` | no | Map of GitHub login to Slack user ID for at-mentions. |
| `large_repo` | no | Deprecated. Pinned releases without automatic sizing use `true` to cap each non-draft section at 100 rows and omit drafts. The automatic publisher ignores this setting. Keep existing entries until automatic sizing has been promoted to stable. |

Dashboard sizing is automatic. All rows, including drafts, are shown whenever the complete Markdown body fits GitHub's 65,536-character issue-body limit. Otherwise, complete rows are removed from the bottom of the dashboard: drafts first, then unknown PRs, transient GitHub failures, PRs waiting on authors, PRs waiting on reviewers, and finally PRs waiting on maintainers. Each lower section is exhausted before the next section is trimmed. Non-draft sections keep their longest-waiting PRs; the draft section keeps the PRs that have been drafts longest.

A truncated dashboard includes a size-limit warning and a `_More X PRs not shown_` footer in each affected section. Section headings and omission counts remain even when all their rows are omitted. The introductory note explicitly says when all drafts are omitted. Notices and footers count toward the size limit. Truncation only affects the dashboard display, not PR processing, routing, or notifications.

Automatic sizing follows the canary-to-stable release rollout. Until its release is promoted, stable repositories retain the pinned publisher's behavior. The queue forwards `--large-repo` for configured repositories to preserve their sizing protection; the automatic publisher accepts the flag as a no-op. Remove the legacy configuration entries, flag forwarding, and compatibility flag only after the automatic publisher is promoted to stable.

Matching labels appear after the PR title as Shields.io badges in their GitHub colors. Each badge links to the repository's open PRs with that label. If GitHub doesn't return a valid color, the dashboard shows a text link instead. Only enable `labels_to_display` for public labels because the badge image URL contains the label name and color.

The dashboard lists matching labels in the order GitHub returns them and shows each label once. This setting does not filter pull requests or affect routing, notifications, or status comments.

For each listed branch, the dashboard requests initial Copilot reviews and
re-reviews using its GitHub App installation token with pull-request write
permission. An open, non-draft PR with no completed review is eligible on the
first dashboard refresh where it would otherwise route to reviewers or
maintainers. Merge conflicts and failing required checks block automatic
Copilot review requests; pending checks do not. Feedback that needs author
action normally blocks requests too, but `/dashboard route:reviewers` bypasses
that blocker.

Copilot's "encountered an error and was unable to review" notice does not count
as a completed review. The first error allows one retry on the next eligible
refresh without requiring a new commit, unless a request is already pending.
The error notice itself triggers a webhook refresh; hourly backfill is the
backstop for a missed refresh. There is no additional retry delay when GitHub
accepted the request. An uncertain send does not authorize a retry.

After two error notices for the same commit, automatic requests stop and the
Copilot gate releases immediately. The status comment explains why routing no
longer waits for Copilot. Required checks and findings needing author action still
apply. A new commit resets the error budget. The normal four-hour gate timeout
remains the backstop for reviews that never report.

Quota notices apply to the commit they report, not permanently to the PR.
Without a configured fallback token, a quota notice stops automatic requests
and releases the Copilot gate for that head. An uncertain send still waits for
coverage or its four-hour timeout. Required-check gates and actionable feedback,
including Copilot threads needing author action, still apply.

Maintainers can optionally configure the `COPILOT_REVIEW_FALLBACK_TOKEN` workflow
secret with a token allowed to request Copilot reviews. The owned drain
passes it to the selected processor for both channels and both lanes.
After the first quota notice, the dashboard switches review requests to this
fallback requester and keeps the Copilot gate active under its normal rules.
GitHub does not identify the triggering request or quota-paying requester on a
review. The dashboard therefore does not attribute quota notices to a fallback
attempt or declare that requester exhausted. A quota notice after fallback
selection does not trigger another quota retry or immediately release the gate.

The dashboard budgets three requests per tracked cycle: the initial
request, one generic-error retry, and one switch to the fallback credential.
Any completed review of the current head satisfies coverage, regardless of who
requested it. Findings still follow normal discussion routing. Later heads get
a fresh budget once the active request has settled or timed out. Returning to
a SHA whose cycle is no longer tracked can start a fresh cycle.

The delivery worker checks coverage and eligibility before saving a reservation.
It checks again after saving the reservation, then verifies that it still owns
the reservation and that the retry window is open. Git state retries update
records only. They never replay the review request.

| What happens | What the worker records |
|---|---|
| GitHub definitively rejects the request or the CLI cannot start | Restore the previous budget. |
| GitHub returns the preflight head | Record an accepted send, not a completed review. |
| GitHub returns a different head or the response is lost | Record an uncertain send against the preflight head. |
| The worker crashes before saving the outcome | Leave the reservation in place. |

Routing observations and dispatch reservations carry the complete before/after
cycle decision. A state retry applies that decision only if its before-state
still matches; it does not re-evaluate newer state using older GitHub reads.
A changed cycle defers the request until a fresh observation. Canceling a
proposed head reset preserves the preceding head's request budget.
Unreviewed head resets and request-window renewals stay with the dispatcher.
A sending reservation stays with its dispatcher until the outcome is recorded,
since the mutation can land on a different head.
GitHub takes a PR ID, not an expected head. The dispatcher counts the attempt
against the head that passed preflight. If GitHub returns a different head,
the response does not tell the dispatcher which commit Copilot will review.

An accepted request blocks another dashboard request across pushes until it
settles or until four hours after the send, even if the retry window has
already expired. A mismatched head or transport failure leaves an uncertain
request. That blocks another request until Copilot reviews the current head
or four hours pass after the send.
A crash before saving the outcome leaves a sending reservation for four hours
after reservation. These deadlines do not extend the router's gate hold. Failed
reservation rollbacks are reported and retain the saved barrier.

The cycle's four-hour window survives ordinary retries. Reaching the window or
request limit stops automatic requests for that head without bypassing the
router's normal gate timeout and alert. Idle quota-blocked cycles pause while
fallback credentials are absent, without starting another gate timeout.
A fresh generic error settles an accepted request before this pause is applied.
Configuring or restoring fallback credentials can start a new window, but does
not reset the request count. The renewed window is committed with the next
dispatch reservation. Credential changes do not cancel in-flight requests.
Coverage and same-head limits are saved even when no request is queued.
Delivery records current-head coverage even when an intent's head or routing
fingerprint no longer matches. Delivery reads request intents from the accepted
routing snapshot and writes only the dispatch journal for Copilot requests.

On first delivery, the worker copies legacy records from the accepted branch
if the delivery branch does not already have those files. Legacy attempts and
receipts seed one time-bounded uncertain request per PR. The worker uses
`copilot-review-dispatch-state.json` once it exists, even if it is empty.
Delivery leaves the legacy files intact so pinned calculators can still read
their own format. Historical and cached exhaustion flags do not disable future
heads. Required checks and actionable feedback are never bypassed.

Ask a maintainer or admin to add the repository under [Repository access](https://github.com/organizations/open-telemetry/settings/installations/133550497).

Once the PR is merged, the dashboard will pick up your repository on its next hourly backfill run. To run it sooner, see [Manual backfill run](#manual-backfill-run). The dashboard issue is discovered dynamically in your repository by the `dashboard` label and `Pull Request Dashboard` title; if it does not exist, the publish step creates the label and issue.

## Review feedback lifecycle

Inline review threads and top-level feedback have different lifecycles on
GitHub. Top-level feedback means a standalone PR comment or submitted review
summary that is not attached to an inline review thread.

- The dashboard reads each unresolved, current inline thread to decide who
  owes the next step. Informational notes and optional suggestions don't need
  a reply. An unclear thread does not by itself put the PR with the author.
  A completed author reply hands the action away from the author but does not
  close the thread on GitHub. If the PR has enough approvals, it can move to
  maintainers without reviewer confirmation; otherwise it waits on reviewers.
  A reply that commits to more work keeps the PR with the author. Author-only
  inline threads are treated as annotations rather than review feedback unless a
  non-author joins them. These rules apply equally to human and Copilot feedback.
  Long threads are classified on their own, without truncating comments.
  If a whole thread exceeds the 96,000-byte prompt limit, the refresh reports a
  classification failure and leaves the last accepted routing intact.
- Top-level feedback has no resolved state. The dashboard therefore tracks each
  item independently and only assigns it to the author when it identifies a
  concrete next step for them in this PR, such as answering a question or fixing
  a defect. Ambiguous comments, optional suggestions, and waits for someone
  else's review or approval don't count as author action. 📌 means that one or
  more items are waiting on the author.
- Reviewer badges reflect GitHub's latest review state. A `CHANGES_REQUESTED`
  state affects only the reviewer's badge; it does not affect dashboard
  classification or routing. 🔴 remains until a later approval or dismissal
  clears that state. Empty review summaries are ignored; any inline comments
  are tracked through their own threads.
- When a human reviewer is requested again, ⏳ replaces their previous approval
  badge and that approval stops counting toward `required_approvals`. The PR
  waits on reviewers unless its other active approvals meet the threshold. This
  is intentionally stricter than GitHub, which can continue to accept the old
  approval when the repository does not dismiss stale approvals. 🔴 stays
  alongside ⏳ while the changes-requested review blocks the merge. A later
  approval or dismissal clears 🔴, but ⏳ remains until the requested re-review
  arrives.

### Closing top-level feedback

An explicit author reply is the only thing that closes an actionable top-level
feedback item: a later standalone PR comment by the author that answers,
decides, clarifies, or reports what was done. The reply lets authors explain why
a suggestion was not applied, ask a clarifying question, or otherwise close the
dashboard action. If the author instead commits to future work in the current
PR, such as testing or making another change later, the item remains waiting on
the author. The dashboard intentionally treats a reply as a handoff signal, not
proof that the reviewer agrees with the outcome.

### Routing after a reply

| Item | Before an author reply | After an author reply | When it clears |
| ---- | ---------------------- | --------------------- | -------------- |
| Inline author action | Waiting on the author | A completed reply resumes approval-based routing; a commitment to more work remains with the author | The conversation is resolved or its code anchor becomes outdated |
| Top-level author action | Waiting on the author; 📌 is visible | Addressed; 📌 disappears and normal approval-based routing resumes | Immediately after an explicit author reply |

GitHub remains responsible for enforcing blocking review states when a
maintainer attempts to merge.

This can route an approved PR to maintainers before a reviewer confirms the
author's response. That handoff is deliberate: the open-thread badge remains
visible so maintainers can merge or defer to the reviewer, while the dashboard
avoids leaving an author marked as blocked after completing their part.

## Live PR status comment

After the first full dashboard run has populated repository state, a targeted
PR update creates a dashboard-managed status comment if needed and edits it
when there's something new to publish.
The comment shows when the dashboard last published its status in UTC and a
compact **Waiting on** and **Next step** summary. When the author has the next
action, pending review feedback is summarized as a count, with inline-thread
and top-level-feedback links under that next step,
followed by guidance for giving each item a clear outcome. When failing required
checks and feedback both need author action, the two are listed under **Next
steps**. At most 20 feedback links are shown across both groups; when more exist,
a note reports how many of the total are shown.
Draft PRs show that they are waiting for the author to move the PR out of draft
to request review.

A failing required status check routes a human-authored PR to the author ahead
of review and approval state. The live comment calls out required CI failures
explicitly and combines that reason with review feedback when both need author
action. When a repository configures `non_blocking_check_patterns`, matching
failed checks are named in a note alongside the required-check action when the
PR is waiting on the author because at least one required check is failing. On
other routes, matching failures are shown separately. Optional check failures
do not affect routing. When the base branch ruleset requires code scanning
results, the check GitHub publishes for each configured tool is treated as
required, including its neutral "could not determine the alerts introduced by
this pull request" outcome, which holds the merge even though GitHub does not
mark that check as required.
PRs from unattended automation do not route to their author because the
automation cannot act on a dashboard request. A Copilot-delegated PR can route
to a human author recovered from an assignee or the first commit's committer.
Known maintenance bots still route to maintainers after one approval.

A hidden marker lets the workflow update the comment in place and upgrade
existing one-time guidance comments rather than creating duplicates. A template
rollout checks every open PR, including inactive ones. If the only differences
are the refresh time and template revision, the dashboard records the check as
complete without editing the comment or bumping the PR's GitHub activity time.
Changes to the status, instructions, links, or routing and reminder markers
still update the comment.

Each repository checks up to 50 PRs per batch. If a batch makes progress and PRs
remain, it queues a comment-only continuation behind ready maintenance work.
The delivery lease is released between batches, and other repositories do not
have to finish their batches before a continuation can run. Failed batches
follow the queue's retry policy; hourly backfills revisit batches that made no
progress.

Clear outcomes keep stale or ambiguous feedback from being routed to the wrong
person. Reviewers should prefer inline comments for feedback requiring
explicit resolution. See
[`RATIONALE.md`](../.github/scripts/pull-request-dashboard/RATIONALE.md#top-level-feedback)
for the tradeoffs behind this behavior.

Targeted updates received before the first full dashboard run are ignored.

## One-time dashboard review

On opted-in branches, the dashboard runs an extra review just before it first
hands a PR to reviewers or maintainers. It waits for required checks, author
feedback, and the clean Copilot review gate if enabled. It skips PRs already
known to have reached reviewers and respects `/dashboard route:reviewers` as a
bypass. Pushes, drafts, and reopened PRs do not reset an automatic dispatch.

The opt-in takes effect once the repository's processor release supports
dashboard reviews. Older stable releases ignore the setting and continue
refreshing normally.

In an opted-in repository, a member of `approver_teams` can post
`/dashboard review` in a top-level comment on any open PR, including drafts
and PRs targeting other branches. Approvers can use the command on their own
PRs; authorship alone does not grant permission. Post a new command to run it
again.

Anyone with permission to dispatch workflows in `shared-workflows` can run
**Pull request dashboard review** from `main` and supply the PR URL:

```sh
gh workflow run pull-request-dashboard-review.yml -R open-telemetry/shared-workflows \
  -f pr_url=https://github.com/open-telemetry/opentelemetry-java-instrumentation/pull/123
```

Direct dispatch works on any open PR, including drafts, in a public
OpenTelemetry repository with `otelbot` installed. It does not require
dashboard opt-in or target-repository approver membership. Both manual entry
points leave the automatic review available.

The review checks for correctness and simplifications in separate passes and
verifies the findings before posting. The dashboard pins the PR head and
target branch commits when it dispatches a review. **Run workflow** pins both
when the review job starts. The review compares those commits from their
merge base and reads guidance from the pinned target checkout. A later push
does not change the snapshot. The sandbox has no publishing credentials.
`otelbot[bot]` publishes findings against the pinned head,
and the dashboard applies the same discussion rules as it does for Copilot
review findings. A clean review lets normal routing continue, as does a failed
review or one that has not reported after four hours. The target must be a
public OpenTelemetry repository with `otelbot` installed.

## Routing overrides

The pull request author or a member of the repository's `approver_teams` can
post either command in a top-level pull request comment:

- `/dashboard route:author` puts the pull request in *Waiting on authors*,
  even if there are enough approvals to merge. It keeps existing feedback and
  requires a human author who can act on the PR. Normal routing resumes on a
  successful refresh that sees a different head commit or finds a completed
  author reply to existing feedback. A reply can count even if the author
  resolves the thread before the next refresh. If the dashboard can't classify
  a resolved thread, it still refreshes using the other feedback. A promise to
  make changes later does not end the handoff. Use `/dashboard route:reviewers`
  to hand it back explicitly, including when there is no feedback to reply to.
- `/dashboard route:reviewers` hands the pull request to reviewers or
  maintainers, depending on approvals, without waiting on feedback, checks,
  Copilot review, or merge conflicts. The dashboard still requests missing or
  stale Copilot reviews on opted-in branches when eligible. The handoff retires
  older top-level feedback without resolving inline threads. It survives pushes
  and ends when newer actionable human reviewer feedback arrives or someone
  routes it back to the author. Praise, informational comments, and bot feedback
  don't end it.

The dashboard records the head it sees when it first reads the command. When
both commands are present, the newer authorized command takes precedence. When
that handoff ends, normal routing resumes without restoring an older command.

## Author reminder

The dashboard posts one reminder when a pull request remains in *Waiting on
authors* for `author_reminder_after_business_days`, which defaults to five business
days. Java instrumentation uses two business days. The clock counts only
Monday-Friday time in UTC, preserving time of day and pausing during weekends.
Holidays are not excluded. For example, a wait starting Friday at 12:00 UTC reaches
two business days on Tuesday at 12:00 UTC. A wait starting on a weekend begins
counting at 00:00 UTC on Monday.

The friendly reminder @-mentions the author, links to the
dashboard-managed status comment containing the current blockers, says that
answering the open items resumes normal approval-based routing, and advertises
`/dashboard route:reviewers` as a break-glass handoff for any other reason,
including the dashboard routing the pull request wrongly. The same reminder clock
applies while the author route is held on required checks, Copilot review, the
one-time dashboard review, or merge conflicts.

When the dashboard routes the pull request to approvers or maintainers, it
appends an italic note saying that the pull request is no longer waiting on the
author, then marks the comment **Outdated** so GitHub collapses it. The original
reminder remains available when the comment is expanded. If an episode reset
or removal from the dashboard ends the author-waiting
episode, the appended note says only that the reminder no longer reflects the
current dashboard state. Both notes link to the live status without naming the
next route, which may change again. Leaving *Waiting on authors* also resets the
reminder clock. If the pull request later returns to *Waiting on authors* and
remains there for the configured interval, the dashboard posts another reminder. Reminders
are delivered by hourly runs when the pull request is next refreshed, so a due
reminder in a large repository may wait for a later round-robin run.

## Configuration

The dashboard separates calculation from delivery. The update job uses
repository-scoped, read-only GitHub App access to calculate routing and persist
pending work. A serialized publishing job holds pull request and issue write
access and durably delivers status comments, author reminders, Copilot
re-review requests, Slack notifications, and the dashboard issue. Successful
delivery receipts live on a separate delivery branch. Each backfill records a
full-publish generation on the state branch. If GitHub cancels its pending
publisher, the next publisher for that repository performs a full delivery
and acknowledges the generation after publishing the issue. Otherwise,
webhook-triggered publishers continue to deliver status comments and Slack
only for their triggering PR. Subsequent publishers, including hourly runs,
retry outstanding full deliveries. Hourly failure reporting tolerates
cancellations but reports failed jobs. Pending generations are not separately
monitored for age.

Each repository can route Slack notifications to its own `slack_channel` and
map GitHub logins to Slack user IDs via `slack_user_mapping`. Repositories
without `slack_channel` configured do not send Slack notifications.

## Staged rollout

Dashboard changes reach repositories in two stages, so a regression shows up on
a small set of repositories before it reaches everyone.

- **Canary** repositories run processor scripts from the drain's immutable triggering
  commit and pick up a change as soon as it merges. The canary set is the
  `CANARY_REPOSITORIES` list in
  [`pull-request-dashboard-drain.yml`](../.github/workflows/pull-request-dashboard-drain.yml),
  which currently includes `opentelemetry-java-instrumentation`,
  `semantic-conventions-genai`, and `shared-workflows`.
- **Every other repository** runs them from the promoted release's commit SHA
  in [`stable-release.json`](../.github/scripts/pull-request-dashboard/stable-release.json).
  The file records one lowercase 40-character SHA and one stable semantic release.

Both channels always use the webhook queue. Release selection changes processor
code, not webhook routing or execution ownership.

Workers read the legacy accepted routing snapshot until they write
`dashboard-routing-state.json` on the accepted branch. The current processor
reads routing results and Copilot intents from that snapshot once it exists.
A drain still running the preceding release cannot overwrite it. The delivery
branch rejects workers with older delivery versions.

Repository configuration is never staged. `repositories.json` is always read
from the commit that triggered the run, so opting a repository in, or changing
its settings, takes effect on the next run in both channels.

### Promoting a change

1. Merge the change. Canary repositories pick it up on their next drain.
2. Let it soak.
3. Cut a release with the [Release workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/release.yml).
4. Run the [Promote pull request dashboard workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/promote-pull-request-dashboard.yml)
   from `main` and enter the release tag. It accepts only a newer, published,
   non-prerelease version and opens a pull request updating the SHA and release
   in `stable-release.json`. Both lanes load stable processor scripts and
   dependencies from that immutable commit.
5. Review and merge the generated pull request to promote the release. The merge
   selects the release for subsequent stable drains without redeploying the bridge.

The release configuration is not an action dependency and is not managed by
Renovate. Readers and the promotion helper reject mutable refs and malformed
releases. The promotion workflow uses the repo-specific
shared-workflows OTELBOT App to push the branch
and open the pull request so its normal checks run.

### Rolling back

Revert the promotion pull request to an earlier release commit. If the reverted
change bumped no delivery version, the stable channel resumes normally. If it
did, those repositories stop delivering rather than repeat reminders they can
no longer see as sent, so recovery is to roll forward with a fix. Canary
repositories are unaffected either way, since they never run pinned code.

### Changing the workflow

The owned worker loads stable scripts without replacing its own checkout.
Processor CLI changes must remain compatible with the pinned stable release.
`repositories.json` changes must be additive for one promotion cycle, because
pinned code reads live configuration. Renames and removals land after the code
that understands them has been promoted.

## Prerequisites

The target repository GitHub App must be installed on your repository. Follow
the repository-access step under [How to opt in](#how-to-opt-in).

## Manual backfill run

To manually run a dashboard backfill, open the
[Pull request dashboard workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/pull-request-dashboard.yml),
choose **Run workflow**, and populate the `repository` field with the target
repository name under `open-telemetry`, for example
`opentelemetry-java-instrumentation`. Leave `repository` empty to backfill every
configured repository. Each run processes at most 50 PRs per repository; run it
again to continue through larger repositories.
