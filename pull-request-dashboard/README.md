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
| `author_reminder_after_business_days` | `5` | Positive integer. Business days a PR must wait on its author before the dashboard posts a reminder, counting Monday through Friday in UTC. |
| `close_stale_after_days` | Disabled | Calendar days after the later of a reminder or the latest substantive human activity before the dashboard can close a PR still waiting on its author. It will not close a PR that has not received a reminder. |
| `close_stale_exempt_labels` | `[]` | Exact, case-sensitive labels that exempt a PR from automatic closure. |
| `slack_channel` | None | Slack channel for notifications. Omit to skip Slack notifications. |
| `slack_user_mapping` | `{}` | GitHub login to Slack user ID map for mentions. |

See [rollout compatibility](./operations.md#changing-the-workflow) before changing an existing `large_repo` entry.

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
