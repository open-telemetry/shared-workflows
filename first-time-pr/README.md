# First-time contributor

Reusable GitHub Actions workflow that posts a welcome comment when a first-time contributor opens a pull request. It can also add a label. The comment links to the calling repository's contributing guide, and the `custom_message` input adds repository-specific content such as SIG channels.

## How to use

Add a caller workflow to your repository, for example `.github/workflows/first-time-pr.yml`:

```yaml
name: First time contributor

on:
  pull_request_target: # zizmor: ignore[dangerous-triggers] — this workflow only calls the reusable shared workflow; no PR code is checked out or executed.
    types: [opened]

permissions: {}

jobs:
  welcome:
    permissions:
      pull-requests: write # required by the workflow to post the welcome comment
    uses: open-telemetry/shared-workflows/.github/workflows/first-time-pr.yml@<sha-or-tag>
```

Pin `<sha-or-tag>` to a commit SHA or release tag in this repository. The calling job must grant `pull-requests: write`, because a [reusable workflow can't have more permissions than its caller grants](https://docs.github.com/en/actions/using-workflows/reusing-workflows). No secrets are required. The workflow uses the built-in `GITHUB_TOKEN` and posts as `github-actions[bot]`.

The `zizmor: ignore[dangerous-triggers]` comment matters only if your repository runs [zizmor](https://github.com/zizmorcore/zizmor).

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `custom_message` | `''` | Markdown appended to the default welcome comment. |
| `label` | `''` | A label to add to the PR, which must already exist. No label is added by default. If labeling fails, the comment is still posted. |

## Default comment body

The default comment is:

> Welcome, contributor! Thank you for your contribution to `<repo-name>`.
>
> **Important reminders:**
>
> - Read our [Contributing Guidelines](https://github.com/`<owner/repo>`/blob/main/CONTRIBUTING.md).
> - Sign the [CLA](https://identity.linuxfoundation.org/projects/cncf) if you haven't already.
> - Follow the OpenTelemetry [Generative AI policy](https://github.com/open-telemetry/community/blob/main/policies/genai.md): disclose any AI use in your contribution, and communicate (PR descriptions, review replies) in your own words rather than AI-generated text.
> - Give reviewers at least a few days before pinging them for feedback.
> - If you need help with general setup, development process, or contributor etiquette, ask in [#opentelemetry-new-contributors](https://cloud-native.slack.com/archives/C09H3MNMBQV).

`<repo-name>` and `<owner/repo>` come from the caller's `github.event.repository.name` and `github.repository`.

## Example with a custom tail and a label

```yaml
jobs:
  welcome:
    permissions:
      pull-requests: write # required by the shared workflow to add a label and post the welcome comment
    uses: open-telemetry/shared-workflows/.github/workflows/first-time-pr.yml@<sha-or-tag>
    with:
      label: 'first-time contributor'
      custom_message: |
        - If your change isn't one of our [priority components](https://github.com/open-telemetry/opentelemetry-collector-contrib/issues/44130), reviews may take more time.
        - Raise technical or Collector-specific questions in [#otel-collector-dev](https://cloud-native.slack.com/archives/C07CCCMRXBK) or a [Collector SIG meeting](https://github.com/open-telemetry/community?tab=readme-ov-file#sig-collector).
```

## When it fires

The workflow only runs when **all** of the following are true:

- The event is `pull_request_target: opened` (draft-to-ready transitions do not re-trigger).
- The base repository is under `open-telemetry` (safety guard against `pull_request_target`'s elevated privileges on forks).
- The PR author's [`author_association`](https://docs.github.com/en/webhooks/webhook-events-and-payloads#pull_request) is `NONE`, meaning they have no prior association with the repository or the organization.
