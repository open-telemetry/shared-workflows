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
      pull-requests: read
    uses: open-telemetry/shared-workflows/.github/workflows/ci-rerun.yml@<sha-or-tag>
```

The workflow requests up to two retries when the latest attempt fails and at least one job has a `failure` conclusion. It skips runs with more than five failed jobs by default. To change that limit, set `with.failed-job-limit` on the caller job to a positive integer:

```yaml
    with:
      failed-job-limit: 8
```

Jobs whose names end in `required-status-check` don't count toward the cap. GitHub reruns the failed jobs and their dependent jobs. Runs that are cancelled or that still fail after the retry limit stay visible in Actions. No issues or comments are posted.

For `pull_request` runs, immediately before requesting a retry, the workflow checks that the failed run's commit is still the head of its open pull request. Fork pull requests are supported even when GitHub omits the run's pull request associations, provided the head repository and branch identify one open pull request. Stale, closed, deleted, ambiguous, or unverifiable pull requests are skipped with a reason in the retry step's log.

Other event types retain the same retry behavior without a live-head check. For example, a failed push run on an older `main` commit can still be retried after `main` advances. The pull request head lookup and retry request are separate API calls, so a newer commit can still arrive between them.

You need permission to change workflows in your repo. Your repo and organization must allow the shared workflow and its `actions: write`, `contents: read`, and `pull-requests: read` permissions. Existing callers must grant `pull-requests: read` when updating to this version. The retry job uses your repo's built-in token; no extra secrets are needed. It does not check out or execute code from the failed run. Don't include the retry caller itself in the watch list.

## Act on a final failure

The reusable workflow exposes `outcome` so a caller can run a later job only when automatic retries will not follow:

```yaml
  final-failure:
    needs: rerun
    if: needs.rerun.outputs.outcome == 'final-failure'
    runs-on: ubuntu-latest
    steps:
      - name: Show the failed run
        env:
          RUN_URL: ${{ github.event.workflow_run.html_url }}
        run: |
          printf 'Final CI failure: %s\n' "$RUN_URL"
```

Add this job alongside `rerun` in the caller above. Replace its step with your own notification or follow-up action and grant any permissions that action needs. The shared workflow does not send notifications or create issues.

`outcome` is `retried` after GitHub accepts a retry request, `final-failure` when the current completed failure has exhausted its retries, exceeds the failed-job limit, or has no eligible failed jobs, and `skipped` when the attempt is superseded or the pull request is stale, closed, or unverifiable. A skipped retry job leaves the output empty. Infrastructure errors fail the job without reporting a final failure.

Terminal failures pass the same current-attempt and live PR head checks as retries. Live-head checks apply only to `pull_request` runs, not other event types. These checks and any caller follow-up are separate operations, so a newer attempt or commit can arrive after the checks.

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
