# Agentscan

Reusable GitHub Actions workflow that runs [AgentScan](https://github.com/MatteoGabriele/agentscan), which analyzes a GitHub account's public activity and scores it based on how much it appears to rely on automation. There's no AI involved, just event analysis, powered by [identity](https://github.com/unveil-project/identity). It can add a label and a comment to the PR or issue, indicating it's result.

## How to use
Add a caller workflow to your repository, for example `.github/workflows/agentscan.yml`:

```yaml
name: Agentscan

on:
  pull_request_target:
    types: [opened, reopened, ready_for_review]

permissions: {}

jobs:
  agentscan:
    permissions:
      pull-requests: write # required by the workflow to post the result comment
      issues: write # required by the workflow to post the result comment
      contents: read
    uses: open-telemetry/shared-workflows/.github/workflows/agentscan.yml@<sha-or-tag>
```

Pin `<sha-or-tag>` to a commit SHA or release tag in this repository. The calling job must grant `pull-requests: write`, `issues: write`, `contents:read` because a [reusable workflow can't have more permissions than its caller grants](https://docs.github.com/en/actions/using-workflows/reusing-workflows). No secrets are required. The workflow uses the built-in `GITHUB_TOKEN` and posts as `github-actions[bot]`.