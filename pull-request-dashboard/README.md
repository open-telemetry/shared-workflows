# Pull request dashboard

The dashboard groups a repository's open PRs by who should act next. Find the **Pull Request Dashboard** issue under the `dashboard` label. Once the dashboard is populated, it also posts live status comments on PRs. Repositories can opt in to Slack notifications.

## How to opt in

Open a PR adding your repository to [the dashboard's `repositories.json`](../.github/scripts/pull-request-dashboard/repositories.json). The dashboard runs in `open-telemetry/shared-workflows`; the target repository does not need its own workflow.

```json
[
  {
    "name": "example-repo",
    "approver_teams": ["example-approvers"]
  }
]
```

Use the repository name without `open-telemetry/` and the slugs of the teams whose members count as approvers. Ask a maintainer or administrator to grant the GitHub App access to your repository under [Repository access](https://github.com/organizations/open-telemetry/settings/installations/133550497).

After the configuration PR merges, the next hourly backfill picks up the repository. To start sooner, [run a manual backfill](#manual-backfill-run). The dashboard creates the issue and label if they do not already exist.

## Configuration

Only `name` and `approver_teams` are required. Set the other fields only if you want to change the defaults.

| Setting | Default | What it controls |
| --- | --- | --- |
| `required_approvals` | `1` | Active approvals needed before the dashboard marks a PR ready to merge. An approval does not count while the reviewer has a pending re-review request. |
| `labels_to_display` | `[]` | Case-sensitive label names or globs to display next to PR titles. Only use public labels because badge URLs include the label name and color. |
| `non_blocking_check_patterns` | `[]` | Check-name globs for optional failures to show in the status comment. They do not affect routing. |
| `require_clean_copilot_review_branches` | `[]` | Base branches where the dashboard requests and normally waits for a Copilot review of the current head before handoff. |
| `pre_handoff_review_branches` | `[]` | Base branches that enable the [one-time dashboard review](./using-the-dashboard.md#one-time-dashboard-review), independently of the Copilot review gate. A nonempty list enables `/dashboard review` across the repository. |
| `author_reminder_after_business_days` | `2` | Positive integer. Business days a PR must wait on its author before the dashboard posts a reminder, counting Monday through Friday in UTC. |
| `close_stale_after_days` | Disabled | Calendar days after the later of a delivered reminder or the live REST PR `updated_at` before the dashboard can close a PR still waiting on its author. It will not close a PR that has not received a reminder. |
| `author_stale` | Existing author defaults | Object with `remind_after_business_days`, optional `warn_after_days`, and `close_after_days`. Reminder and closure fields override their corresponding flat author timing settings above. See [stale policies](#stale-policies) for warning timing. |
| `reviewer_stale` | Disabled | Opt-in inactivity policy for PRs routed to reviewers, not maintainers. See [stale policies](#stale-policies). |
| `draft_stale` | Disabled | Opt-in inactivity policy for drafts, independent of dashboard status comments. See [stale policies](#stale-policies). |
| `slack_channel` | None | Slack channel for notifications. Omit to skip Slack notifications. |
| `slack_user_mapping` | `{}` | GitHub login to Slack user ID map for mentions. |

See [rollout compatibility](./operations.md#changing-the-workflow) before changing an existing `large_repo` entry.

### Stale policies

Adding `reviewer_stale` or `draft_stale` enables that policy. Both accept `warn_after_days`, default `21`, and `close_after_days`, default `7`. All intervals are positive integer calendar days. Optional `warning_message` and `close_message` replace the default Markdown for that policy only. The defaults describe the inactivity interval and closure deadline, with draft-specific wording for drafts.

A delivered warning starts the close interval. A fresh live PR update invalidates that warning and restarts inactivity. Posting the warning itself does not restart the clock. Warnings are separate for author, reviewer, and draft states and cannot authorize closure in another state. Maintainer-routed PRs have no stale warning or automatic closure.

The labels `never stale` and `never-stale`, matched case-insensitively, always suppress stale warnings and automatic closure across all policies. They do not suppress the friendly author reminder. No configuration is needed, and custom exemption-label lists are not supported.

Bot-authored PRs never receive author reminders, stale warnings, or automatic closure. This exclusion is unconditional and uses the live REST author's `type: "Bot"`, not a username pattern or dependency label. Automation running through a regular user account is not automatically exempt; apply a never-stale label when needed.

The friendly author reminder defaults to two continuous business days waiting on the author, counted in UTC. Author closure remains disabled unless configured. Without `author_stale.warn_after_days`, `close_after_days` retains the existing behavior: close after that many quiet calendar days from the later of the delivered reminder or live REST PR `updated_at`, without a separate warning.

Set `author_stale.warn_after_days` to add a separate closure warning. It counts quiet calendar days from the later of the delivered friendly reminder or the latest PR update. `close_after_days` then runs from the delivered warning instead. New activity invalidates that warning and restarts the warning interval, without repeating the friendly reminder. For example, this explicitly configures a warning after seven quiet days, followed by seven more quiet days before closure:

```json
{
  "author_stale": {
    "warn_after_days": 7,
    "close_after_days": 7
  }
}
```

The default author warning says the PR is still waiting on its author and gives the configured inactivity interval and closure deadline. Author warning and closure messages are not configurable. A warning requires a positive `close_after_days`; remove `warn_after_days` and set `close_after_days` to `0` to disable author closure explicitly. Missing or invalid live timestamps never permit closure.

#### Proposed GenAI configuration

This complete entry is a proposal, not a live opt-in. It preserves GenAI's existing repository settings. Only its reviewer policy uses the messages from [semantic-conventions-genai#817](https://github.com/open-telemetry/semantic-conventions-genai/pull/817); drafts use the shared default messages.

```json
{
  "name": "semantic-conventions-genai",
  "approver_teams": ["semconv-genai-approvers"],
  "required_approvals": 2,
  "labels_to_display": ["stabilization wave"],
  "require_clean_copilot_review_branches": ["main"],
  "author_stale": {
    "remind_after_business_days": 2,
    "close_after_days": 14
  },
  "reviewer_stale": {
    "warn_after_days": 21,
    "close_after_days": 7,
    "warning_message": "This PR has had no activity for 21 days and will close in 7 days.\n\nIf you'd like to pursue the proposal, share this PR in [#otel-genai-instrumentation](https://cloud-native.slack.com/archives/C06KR7ARS3X) with a short summary of the problem it solves, and ask if others have a similar need. You can also add it to the [GenAI SIG agenda](https://docs.google.com/document/d/1EKIeDgBGXQPGehUigIRLwAUpRGa7-1kXB736EaYuJ2M/edit) and join a [meeting](https://github.com/open-telemetry/community/blob/main/sigs.md#semantic-conventions-and-instrumentation-genai) to discuss it.\n",
    "close_message": "Closed because of inactivity.\n\nIf you'd like to pursue the proposal, share this PR in [#otel-genai-instrumentation](https://cloud-native.slack.com/archives/C06KR7ARS3X) with a short summary of the problem it solves, and ask if others have a similar need. You can also add it to the [GenAI SIG agenda](https://docs.google.com/document/d/1EKIeDgBGXQPGehUigIRLwAUpRGa7-1kXB736EaYuJ2M/edit) and join a [meeting](https://github.com/open-telemetry/community/blob/main/sigs.md#semantic-conventions-and-instrumentation-genai) to discuss it.\n\nIf there's interest in the proposal and agreement on how to proceed, an approver can reopen this PR, or you can open a new PR that reflects the discussion and links back to this one.\n"
  },
  "draft_stale": {
    "warn_after_days": 21,
    "close_after_days": 7
  }
}
```

#### Compatibility and cutover

Existing flat author timing settings remain supported. Nested author fields take precedence individually. Without an author warning, the queue worker passes resolved timing values through the existing flat environment inputs for mixed worker revisions. When an author warning is configured, scripts without warning support receive author closure disabled, so they cannot close without delivering the warning.

The legacy flat `close_stale_exempt_labels` input accepts only the built-in never-stale names for compatibility; it cannot add custom exemptions or disable either spelling. Older scripts receive both built-in names through their existing label environment input.

Older workers do not implement author warnings or reviewer and draft policies. Delivery version guards prevent an older publisher from taking over after the new publisher has claimed a repository. Explicit reminder overrides and existing closure settings are preserved.

Promote the supporting scripts through the [normal rollout](./operations.md#changing-the-workflow) before adding the new policies to live configuration. For GenAI, coordinate a later cutover that disables its `actions/stale` PR handling before enabling the proposed entry, so two automations cannot close the same PR. Keep `actions/stale` issue handling enabled. Existing `actions/stale` warnings do not authorize dashboard closure; the dashboard must deliver its own state-specific warning first. This change does not enable GenAI or retire any of its workflows.

## Use the dashboard

Start with the PR's status comment to see who needs to act and what they should do. Merge conflicts appear in the dashboard's Conflicts column and do not by themselves put the PR with the author. When feedback asks you to act, reply with what you did or decided. A promise to do more work leaves the action with you.

Post commands in a top-level PR comment. The PR author and configured approvers can use the routing commands. Only configured approvers can request a review:

| Command | When to use it |
| --- | --- |
| `/dashboard route:author` | Put the PR back with its author, for example when more work is planned. |
| `/dashboard route:reviewers` | Hand the PR to reviewers or maintainers without waiting for dashboard blockers. GitHub's merge protections still apply. |
| `/dashboard review` | Request a dashboard review on any open PR in an opted-in repository, including drafts and PRs targeting other branches. |

See [Using the pull request dashboard](./using-the-dashboard.md) for badge meanings, how replies change who's waiting, and when the dashboard sends reminders or closes PRs.

## Manual backfill run

Run the [Pull request dashboard workflow](https://github.com/open-telemetry/shared-workflows/actions/workflows/pull-request-dashboard.yml) from `main` with `repository` set to the target name and all other inputs blank. Leaving `repository` blank queues work for every enrolled repository. If you lack write access to `shared-workflows`, ask a maintainer to run it.

A successful run means the queue accepted the backfill, not that it published the dashboard. Use the IDs from the run summary to [check progress](./webhook-setup.md#5-workflow-dispatch-contract).

For webhook setup, rollout, and recovery, see the [operations guide](./operations.md).
