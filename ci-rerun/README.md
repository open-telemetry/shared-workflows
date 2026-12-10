# Failed CI reruns

Automatically retry failed jobs for selected workflows on GitHub.com. The optional flake report shows jobs that failed and then passed on an automatic retry, even if another job still failed.

## Enable automatic retries

Add `.github/workflows/rerun-failed-ci.yml` to your default branch. Replace `Build pull request` with the workflow names to watch and `<sha-or-tag>` with a commit or release containing this workflow.

```yaml
name: Rerun failed CI
on:
  workflow_run: # zizmor: ignore[dangerous-triggers] Does not run code from the triggering run.
    workflows: ["Build pull request"]
    types: [completed]
permissions: {}
jobs:
  rerun:
    permissions:
      actions: write
      contents: read
    uses: open-telemetry/shared-workflows/.github/workflows/ci-rerun.yml@<sha-or-tag>
```

The workflow requests up to two retries when the latest attempt fails and at least one job has a `failure` conclusion. It skips runs with more than five failed jobs by default. To change that limit, set `with.failed-job-limit` on the caller job to a positive integer:

```yaml
    with:
      failed-job-limit: 8
```

Jobs whose names end in `required-status-check` don't count toward the cap. GitHub reruns the failed jobs and their dependent jobs. Runs that are cancelled or that still fail after the retry limit stay visible in Actions. The retry workflow itself does not post issues or comments.

You need permission to change workflows in your repo. Your repo and organization must allow the shared workflow and its `actions: write` permission. The retry job uses your repo's built-in token; no extra secrets are needed. It does not check out or execute code from the failed run. Don't include the retry caller itself in the watch list.

### Notify when too many jobs fail

The reusable workflow exposes `outputs.outcome`:

| Value | Meaning |
| --- | --- |
| `rerun-requested` | A retry was requested. |
| `failed-job-limit-exceeded` | The attempt is still a current, completed failure and eligible for a retry, but too many non-required-status jobs failed. |
| `skipped` | The retry limit was reached, the run changed, or no eligible jobs failed. |

The output is empty when the retry job does not run, such as on a successful run. API errors fail the job rather than returning a retry decision.

OpenTelemetry repositories can add a separate notification job to the retry caller. This opens or updates a tracking issue for the **watched workflow**, linked to its original run, when the failed-job cap prevents a retry:

```yaml
  notify-failed-job-limit:
    needs: rerun
    if: needs.rerun.outputs.outcome == 'failed-job-limit-exceeded'
    permissions:
      issues: write
    uses: open-telemetry/shared-workflows/.github/workflows/workflow-failure-issue.yml@<sha-or-tag>
    with:
      success: false
      use-triggering-run: true
```

Only the notification job needs `issues: write`. The retry job's permissions stay unchanged. See [Workflow failure issue](../workflow-failure-issue/) for issue behavior and closing the issue on success. Keep any existing final-attempt failure notifications and success notifications, since this job only handles the failed-job cap.

## Review recovered jobs

Add `.github/workflows/ci-flake-report.yml` to your default branch. Use the **filenames** of the same workflows in the report input.

```yaml
name: CI flake report
on:
  schedule:
    - cron: '23 8 * * 1'
  workflow_dispatch:
permissions: {}
jobs:
  report:
    permissions:
      actions: read
      contents: read
    uses: open-telemetry/shared-workflows/.github/workflows/ci-rerun-report.yml@<sha-or-tag>
    with:
      workflows: '["build-pr.yml"]'
```

Go to **Actions > CI flake report**, open the latest run, and select **Summary**. The report runs every Monday at 08:23 UTC. You can also select **Run workflow** to get a fresh report.

The summary covers runs started in the last 30 days. It groups recoveries by workflow filename and job name, with counts and up to three examples that link to the failed and passing jobs. A recovery can point to a flaky test or runner problem; the report does not determine the cause.

The report counts a job when it changes from `failure` to `success` in consecutive attempts of the same run and GitHub attributes the retry to `github-actions[bot]`. This includes retries made by other workflows using the built-in token, but excludes manual retries. It skips required-status jobs and job names that aren't unique within an attempt. The report uses GitHub's retained run history and makes no changes to the repository.
