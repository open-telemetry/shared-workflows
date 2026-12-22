# Operating security posture collection

## One-time setup

### Read-only collection GitHub App

Create a private organization-owned GitHub App (for example,
`OpenTelemetry Security Posture Collector`) with homepage
`https://github.com/open-telemetry/shared-workflows` and no webhooks.

Required permissions (read-only only; do **not** grant write or security
advisory permissions):

- Repository **Contents**: read-only
- Repository **Metadata**: read-only (automatic)
- Organization **Members**: read-only (to read `*-maintainers` teams for
  `community/people.yml` `slackMemberId` checks)

Install the App on **All repositories** in `open-telemetry` (or on opted-in
pilot repositories); the collector workflow explicitly scopes each minted token
to the target repositories resolved from
`.github/scripts/security-posture/repositories.json` (or `inputs.repositories`
on manual dispatch) so private repositories and non-opted-in repositories are
never granted access. Store its credentials in the `protected` environment of
`shared-workflows`:

- Variable `SECURITY_POSTURE_CLIENT_ID`
- Secret `SECURITY_POSTURE_PRIVATE_KEY`

### PR publication token (opt-in / pilot only)

PR publication is disabled on scheduled runs until explicitly turned on. When
dispatching with `publish_prs: true`, the separate `propose-prs` job runs in
the `protected` environment and uses `OPENTELEMETRYBOT_GITHUB_TOKEN`. Keep that
token's write access scoped strictly to `opentelemetrybot`'s own forks; it must
not have write access to target OpenTelemetry repositories.

## GitHub Pages coordination

`github-actions-queue-collector.yml` currently deploys the repository's GitHub
Pages site (`actions/deploy-pages`). Because each `deploy-pages` call replaces
the entire published site, `security-posture-collector.yml` does **not** call
`deploy-pages` directly yet.

Before publishing both dashboards under `open-telemetry.github.io/shared-workflows/`,
combine site assembly into a shared Pages job that stages both
`github-actions-queue/` and `security-posture/` from their respective data
branches so neither workflow overwrites the other.

## Data branch snapshots

Collected snapshots (30-day rolling retention under `snapshots/`), streak
history, and report outputs live on `otelbot/security-posture-data`. Follow the
[shared snapshot recovery rules](../pull-request-dashboard/operations.md#data-branch-snapshots).

Do not delete `history/streaks.json` unless you intend to reset 14-day grace
period counters and 30-day rolling Scorecard windows across all repositories.

## Pilot rollout order

1. Start with one opted-in repository in
   `.github/scripts/security-posture/repositories.json`
   (`opentelemetry-java-instrumentation`).
2. Verify read-only collection and inspect `report-data/summary.md` on
   `otelbot/security-posture-data` plus the `pr-plan.json` and dashboard
   artifacts from a `workflow_dispatch` run with `publish_prs: false`.
3. Run `workflow_dispatch` with `publish_prs: true` (optionally narrowing
   `pr_allowlist`) to verify fork PR formatting and CI behavior on the pilot
   repository before adding more repositories to `repositories.json`.
