# OpenTelemetry Shared Workflows

This repository contains GitHub Actions workflows shared across OpenTelemetry repositories. Each workflow is used in one of three ways:

- **Reusable workflow**: call it from your repository's workflow with `uses:`.
- **Opt-in**: it runs from this repository against repositories listed in its `repositories.json`.
- **Automatic**: it covers active public OpenTelemetry repositories without any setup.

Each workflow's README has its setup steps. See [`CONTRIBUTING.md`](./CONTRIBUTING.md) to propose a new shared workflow.

## Workflows

| Name | Description | How to use |
| ---- | ----------- | ---------- |
| [Changelog](./chloggen/) | Requires a validated `.chloggen` entry instead of direct changelog edits. | Reusable workflow |
| [Copilot review instructions](./copilot-review-instructions/) | Generates or updates Copilot review instructions from pull request review history. | Opt-in |
| [Failed CI reruns](./ci-rerun/) | Retries failed workflow jobs and reports jobs that pass on retry. | Reusable workflow |
| [First-time contributor](./first-time-pr/) | Posts a welcome comment on a first-time contributor's pull request and can add a label. | Reusable workflow |
| [FOSSA](./fossa/) | Runs [FOSSA](https://fossa.com/) license and dependency scanning. | Reusable workflow |
| [GitHub Actions queue data](./github-actions-queue/) | Collects per-job queue times for the [queue-time dashboard](https://open-telemetry.github.io/shared-workflows/github-actions-queue/). | Automatic |
| [Instruction audit](./instruction-audit/) | Audits a repository against its Copilot instructions and can open fix pull requests. | Opt-in |
| [OSSF Scorecard](./scorecard/) | Runs [OpenSSF Scorecard](https://github.com/ossf/scorecard) for the badge and code scanning. | Reusable workflow |
| [Pull request dashboard](./pull-request-dashboard/) | Maintains a pull request triage dashboard issue and optional Slack notifications. | Opt-in |
| [Security posture](./security-posture/) | Tracks public security posture and commitment levels across active public repositories. | Automatic |
| [Survey on merged PR](./survey-on-merged-pr/) | Posts a survey link when a new contributor's pull request is merged. | Reusable workflow |
| [Workflow failure issue](./workflow-failure-issue/) | Opens, updates, and closes an issue that tracks a workflow's failures. | Reusable workflow |
| [Zizmor](./zizmor/) | Checks GitHub Actions workflows for security issues with [zizmor](https://github.com/zizmorcore/zizmor). | Reusable workflow |

## Maintainers

- [Adriel Perkins](https://github.com/adrielp), Grainger
- [Marylia Gutierrez](https://github.com/maryliag), Grafana Labs
- [Pablo Baeyens](https://github.com/mx-psi), Datadog
- [Trask Stalnaker](https://github.com/trask), Microsoft

For more information about the maintainer role, see the [community repository](https://github.com/open-telemetry/community/blob/main/guides/contributor/membership.md#maintainer).

## Approvers

- [Alex Boten](https://github.com/codeboten), Grafana Labs
- [Piotr Kiełkowicz](https://github.com/Kielek), Splunk

For more information about the approver role, see the [community repository](https://github.com/open-telemetry/community/blob/main/guides/contributor/membership.md#approver).
