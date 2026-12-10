# Workflow failure issue

Reusable GitHub Actions workflow that tracks the pass/fail state of another workflow (typically a scheduled one) by opening, commenting on, and closing a GitHub issue in the calling repository. The workflow runs only when the calling repository belongs to the `open-telemetry` organization, preventing runs in forks from creating failure issues.

This is useful because GitHub notifies only a single user of scheduled-workflow failures. Per the [GitHub docs on scheduled workflows](https://docs.github.com/en/actions/using-workflows/events-that-trigger-workflows#actor-for-scheduled-workflows):

> Notifications for scheduled workflows are sent to the user who last modified the cron syntax in the workflow file.

By opening a tracking issue instead, the failure is visible to the whole team.

Behavior:

- On failure, if no tracking issue is open, a new issue titled `Workflow failed: <workflow name> (#<run number>)` is created.
- On a subsequent failure while an issue is already open, a comment linking to the failing run is added.
- On success, any open tracking issue is closed.

## How to use

Add a final job to the workflow you want to monitor. It must run after the jobs you care about, use `if: always()` so it also runs when they fail, and grant `issues: write`:

```yaml
jobs:
  # ... your jobs (e.g. build) ...

  workflow-failure-issue:
    permissions:
      issues: write
    needs:
      - build
    if: always()
    uses: open-telemetry/shared-workflows/.github/workflows/workflow-failure-issue.yml@<sha-or-tag>
    with:
      success: ${{ needs.build.result == 'success' }}
```

Pin `<sha-or-tag>` to a commit SHA or release tag in this repository.

### Monitor a triggering workflow run

If the caller runs on `workflow_run`, set `use-triggering-run: true` to use the watched workflow's name, run number, and run link instead of the notification caller's. This mode requires a completed `workflow_run` event and fails before accessing issues if the event or run details are invalid.

```yaml
name: Notify workflow result
on:
  workflow_run: # zizmor: ignore[dangerous-triggers] Does not run code from the triggering run.
    workflows: ["Build"]
    types: [completed]
permissions: {}
jobs:
  notify:
    permissions:
      issues: write
    uses: open-telemetry/shared-workflows/.github/workflows/workflow-failure-issue.yml@<sha-or-tag>
    with:
      success: ${{ github.event.workflow_run.conclusion == 'success' }}
      use-triggering-run: true
```

The caller still decides which results to report and whether to pass `success: true` or `false`. To report only failures that exceed the automatic retry cap, see [Failed CI reruns](../ci-rerun/#notify-when-too-many-jobs-fail).

Issue updates are serialized by the monitored workflow name. Different watched workflows do not share the notification caller's concurrency group, and direct notifications from the watched workflow share its group.

### Inputs

| Name | Type | Required | Description |
| ---- | ---- | -------- | ----------- |
| `success` | boolean | yes | Whether the monitored jobs succeeded. Pass `true` to close any open tracking issue, `false` to open or comment on one. |
| `use-triggering-run` | boolean | no | Use the completed `workflow_run` event's workflow and run details. Defaults to `false`, which tracks the calling workflow. Requires only the same `issues: write` permission. |
